#!/usr/bin/env python3
"""Read-Only SSI & TCBS MCP Connector and Live Institutional Microstructure Engine.

Provides deep per-symbol and bulk market microstructure analysis:
- Active Buy vs Active Sell orderflow (Mua chủ động BU vs Bán chủ động SD)
- Foreign Investor Net Flow in billion VND (Khối ngoại mua/bán ròng tỷ đồng)
- 3-Level Orderbook Depth Imbalance (Áp lực kê lệnh Bid 1..3 vs Ask 1..3)
- True Session Intraday VWAP & Put-Through Block Trades (Giao dịch thỏa thuận)
- Exchange Control / Warning Flags (Cảnh báo / Kiểm soát / Hạn chế giao dịch)
- External SSI & TCBS MCP JSON-RPC 2.0 tool discovery & execution (`SSI_MCP_ENDPOINT`, `TCBS_MCP_ENDPOINT`)

Security Guarantee:
- 100% READ-ONLY. Actively blocks any live trading private keys, PINs, or OTP variables
  via ``macro_catalyst.assert_account_safety()``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import fetcher
import macro_catalyst

logger = logging.getLogger("thieucutoo.broker_intel")
VN_TZ = timezone(timedelta(hours=7))
BROKER_CACHE_DIR = Path(os.getenv("BROKER_CACHE_DIR", "data/cache/broker"))

_MEMORY_BOARD_CACHE: dict[str, Any] = {"fetched_at": 0.0, "rows": {}}
_MCP_TOOLS_CACHE: dict[str, tuple[float, set[str]]] = {}
_MCP_CIRCUIT_UNTIL: dict[str, float] = {}


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        num = float(value)
        return num if math.isfinite(num) else default
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    return int(round(_safe_float(value, float(default))))


def _to_quote_price(raw_price: Any, symbol: str = "") -> float:
    val = _safe_float(raw_price, 0.0)
    if val <= 0:
        return 0.0
    if str(symbol).upper() in fetcher.INDEX_SYMBOLS:
        return round(val, 2)
    return round(val / 1000.0, 2) if val >= 500.0 else round(val, 2)


def discover_broker_mcp_tools(broker: str, *, force: bool = False) -> set[str]:
    """Query ``tools/list`` on a configured Read-Only SSI or TCBS MCP endpoint with circuit breaker."""
    macro_catalyst.assert_account_safety()
    norm = str(broker or "").strip().upper()
    endpoint = os.getenv(f"{norm}_MCP_ENDPOINT", "").strip()
    if not endpoint:
        return set()
    now = time.monotonic()
    if not force and now < _MCP_CIRCUIT_UNTIL.get(norm, 0.0):
        return set()
    if not force and norm in _MCP_TOOLS_CACHE:
        cached_at, cached_tools = _MCP_TOOLS_CACHE[norm]
        if (now - cached_at) <= 600.0:
            return cached_tools

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "THIUCUBU/4.0 (Read-Only MCP Client)",
    }
    api_key = os.getenv(f"{norm}_MCP_API_KEY", "").strip()
    if api_key:
        headers["x-api-key"] = api_key
        headers["Authorization"] = f"Bearer {api_key}"

    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    try:
        resp = fetcher.get_http_client().post(endpoint, headers=headers, json=body)
        resp.raise_for_status()
        payload = resp.json()
        tools = ((payload.get("result") or {}).get("tools") or []) if isinstance(payload, Mapping) else []
        names = {str(t.get("name")) for t in tools if isinstance(t, Mapping) and t.get("name")}
        _MCP_TOOLS_CACHE[norm] = (now, names)
        _MCP_CIRCUIT_UNTIL[norm] = 0.0
        return names
    except Exception as exc:
        _MCP_CIRCUIT_UNTIL[norm] = now + 180.0
        logger.debug("[%s_MCP] tools/list circuit tripped 180s: %s", norm, type(exc).__name__)
        return set()


def try_broker_mcp_enrichment(symbol: str, *, prefer: str = "SSI") -> dict[str, Any] | None:
    """Attempt deep ticker enrichment from configured SSI / TCBS MCP servers."""
    macro_catalyst.assert_account_safety()
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    order = ["SSI", "TCBS"] if str(prefer).upper() != "TCBS" else ["TCBS", "SSI"]
    candidate_tools = (
        "analyze_ticker",
        "get_orderflow",
        "get_stock_snapshot",
        "get_quote",
        "get_ticker_overview",
    )
    merged: dict[str, Any] = {}
    used_sources: list[str] = []

    for broker in order:
        endpoint = os.getenv(f"{broker}_MCP_ENDPOINT", "").strip()
        if not endpoint or time.monotonic() < _MCP_CIRCUIT_UNTIL.get(broker, 0.0):
            continue
        advertised = discover_broker_mcp_tools(broker)
        tools_to_try = [t for t in candidate_tools if not advertised or t in advertised] or ["get_quote"]
        for tool_name in tools_to_try[:2]:
            try:
                data = macro_catalyst.call_broker_mcp(broker, tool_name, {"symbol": sym})
                if isinstance(data, Mapping) and data:
                    merged[f"{broker.lower()}_mcp_{tool_name}"] = dict(data)
                    if f"{broker}_MCP" not in used_sources:
                        used_sources.append(f"{broker}_MCP")
                    break
            except Exception as exc:
                logger.debug("[%s_MCP] %s(%s) skipped: %s", broker, tool_name, sym, type(exc).__name__)

    if not merged:
        return None
    return {
        "symbol": sym,
        "mcp_sources": used_sources,
        "mcp_payloads": merged,
    }


def normalize_ssi_stock_row(item: Mapping[str, Any], exchange_hint: str = "") -> dict[str, Any] | None:
    """Normalize one SSI iBoard stock payload into canonical institutional microstructure metrics."""
    sym = str(item.get("stockSymbol") or item.get("symbol") or "").strip().upper()
    if not sym:
        return None

    price = _to_quote_price(item.get("matchedPrice") or item.get("priorClosePrice") or item.get("refPrice"), sym)
    ref_price = _to_quote_price(item.get("refPrice") or item.get("priorClosePrice"), sym)
    ceiling = _to_quote_price(item.get("ceiling"), sym)
    floor = _to_quote_price(item.get("floor"), sym)
    avg_price = _to_quote_price(item.get("avgPrice"), sym)
    high = _to_quote_price(item.get("highest"), sym)
    low = _to_quote_price(item.get("lowest"), sym)

    bu_vol = max(0, _safe_int(item.get("stockBUVol")))
    sd_vol = max(0, _safe_int(item.get("stockSDVol")))
    classified_vol = bu_vol + sd_vol
    has_active_flow = classified_vol > 0
    active_buy_pct = round(bu_vol / classified_vol * 100.0, 1) if has_active_flow else 50.0

    f_buy_vol = max(0, _safe_int(item.get("buyForeignQtty")))
    f_sell_vol = max(0, _safe_int(item.get("sellForeignQtty")))
    f_buy_val = _safe_float(item.get("buyForeignValue"))
    f_sell_val = _safe_float(item.get("sellForeignValue"))
    if f_buy_val == 0 and f_sell_val == 0 and (f_buy_vol or f_sell_vol) and price > 0:
        unit_vnd = price * 1000.0 if sym not in fetcher.INDEX_SYMBOLS else price
        f_buy_val = f_buy_vol * unit_vnd
        f_sell_val = f_sell_vol * unit_vnd
    foreign_net_bn = round((f_buy_val - f_sell_val) / 1e9, 2)

    bid_vol_3 = (
        max(0, _safe_int(item.get("best1BidVol")))
        + max(0, _safe_int(item.get("best2BidVol")))
        + max(0, _safe_int(item.get("best3BidVol")))
    )
    ask_vol_3 = (
        max(0, _safe_int(item.get("best1OfferVol")))
        + max(0, _safe_int(item.get("best2OfferVol")))
        + max(0, _safe_int(item.get("best3OfferVol")))
    )
    orderbook_imbalance = round(bid_vol_3 / max(ask_vol_3, 1), 2) if (bid_vol_3 or ask_vol_3) else 1.0

    total_vol = max(0, _safe_int(item.get("nmTotalTradedQty") or item.get("stockVol")))
    total_val_bn = round(_safe_float(item.get("nmTotalTradedValue")) / 1e9, 2)
    pt_val_bn = round(_safe_float(item.get("ptTotalTradedValue")) / 1e9, 2)

    vs_vwap_pct = round((price / avg_price - 1.0) * 100.0, 2) if (price > 0 and avg_price > 0) else 0.0
    change_pct = round(_safe_float(item.get("priceChangePercent")), 2)
    if change_pct == 0.0 and price > 0 and ref_price > 0:
        change_pct = round((price / ref_price - 1.0) * 100.0, 2)

    admin_status = str(item.get("adminStatus") or "NRM").strip().upper()
    perma_halt = bool(item.get("permaHalt", False))

    # Synthesize institutional flow verdict
    if has_active_flow and active_buy_pct >= 58.0 and foreign_net_bn >= 2.0 and vs_vwap_pct >= -0.2:
        verdict = "DONG_TIEN_LON_GOM"
        verdict_label = "Dòng tiền lớn & Ngoại cùng gom"
    elif has_active_flow and active_buy_pct >= 56.0 and vs_vwap_pct >= 0.0:
        verdict = "MUA_CHU_DONG_UU_THE"
        verdict_label = "Mua chủ động áp đảo"
    elif has_active_flow and active_buy_pct <= 41.0 and total_val_bn >= 5.0:
        verdict = "AP_LUC_BAN_CHU_DONG"
        verdict_label = "Áp lực bán chủ động mạnh"
    elif foreign_net_bn <= -15.0:
        verdict = "KHOI_NGOAI_XA_MANH"
        verdict_label = "Khối ngoại bán ròng mạnh"
    else:
        verdict = "CAN_BANG"
        verdict_label = "Cung cầu cân bằng"

    bits: list[str] = []
    if has_active_flow:
        bits.append(f"Mua CĐ {active_buy_pct:.0f}%")
    if abs(foreign_net_bn) >= 0.3:
        bits.append(f"Ngoại {foreign_net_bn:+.1f}tỷ")
    if avg_price > 0:
        bits.append(f"VWAP {avg_price:.2f} ({vs_vwap_pct:+.1f}%)")
    if pt_val_bn >= 5.0:
        bits.append(f"Thỏa thuận {pt_val_bn:.1f}tỷ")
    if admin_status not in {"", "NRM"}:
        bits.append(f"⚠️Sàn:{admin_status}")

    return {
        "symbol": sym,
        "exchange": str(item.get("exchange") or exchange_hint or "").upper(),
        "company_name": str(item.get("companyNameVi") or item.get("clientName") or ""),
        "source": "SSI_IBOARD_LIVE",
        "read_only": True,
        "has_live_orderflow": bool(has_active_flow or total_vol > 0),
        "price": price,
        "ref_price": ref_price,
        "ceiling": ceiling,
        "floor": floor,
        "high": high,
        "low": low,
        "change_pct": change_pct,
        "intraday_vwap": avg_price if avg_price > 0 else None,
        "vs_intraday_vwap_pct": vs_vwap_pct,
        "total_volume": total_vol,
        "total_value_bn": total_val_bn,
        "put_through_bn": pt_val_bn,
        "active_buy_vol": bu_vol,
        "active_sell_vol": sd_vol,
        "active_buy_pct": active_buy_pct,
        "foreign_buy_vol": f_buy_vol,
        "foreign_sell_vol": f_sell_vol,
        "foreign_net_vol": f_buy_vol - f_sell_vol,
        "foreign_net_bn": foreign_net_bn,
        "remain_foreign_room": max(0, _safe_int(item.get("remainForeignQtty"))),
        "orderbook_bid_vol_3": bid_vol_3,
        "orderbook_ask_vol_3": ask_vol_3,
        "orderbook_imbalance": orderbook_imbalance,
        "admin_status": admin_status,
        "perma_halt": perma_halt,
        "flow_verdict": verdict,
        "flow_verdict_label": verdict_label,
        "summary_vi": " · ".join(bits) if bits else "Chưa có khớp lệnh trong phiên",
    }


def fetch_ssi_bulk_orderflow(
    symbols: Iterable[str] | None = None,
    *,
    ttl_seconds: int = 180,
    force_refresh: bool = False,
) -> dict[str, dict[str, Any]]:
    """Fetch bulk 3-exchange microstructure snapshot from SSI iBoard in 3 lightweight GETs."""
    macro_catalyst.assert_account_safety()
    wanted = {str(s).strip().upper() for s in (symbols or []) if s}
    now = time.time()

    if not force_refresh and _MEMORY_BOARD_CACHE["rows"] and (now - float(_MEMORY_BOARD_CACHE["fetched_at"]) <= ttl_seconds):
        cached_rows: dict[str, dict[str, Any]] = _MEMORY_BOARD_CACHE["rows"]
        return {k: v for k, v in cached_rows.items() if not wanted or k in wanted}

    disk_cache = BROKER_CACHE_DIR / "ssi_exchange_board.json"
    if not force_refresh and disk_cache.exists():
        try:
            if now - disk_cache.stat().st_mtime <= ttl_seconds:
                loaded = json.loads(disk_cache.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded:
                    _MEMORY_BOARD_CACHE["fetched_at"] = now
                    _MEMORY_BOARD_CACHE["rows"] = loaded
                    return {k: v for k, v in loaded.items() if not wanted or k in wanted}
        except (OSError, json.JSONDecodeError):
            pass

    all_rows: dict[str, dict[str, Any]] = {}
    client = fetcher.get_http_client()

    def _pull_exchange(exchange: str) -> list[dict[str, Any]]:
        url = f"https://iboard-query.ssi.com.vn/stock/exchange/{exchange}"
        resp = client.get(url, headers=fetcher.SSI_HEADERS)
        resp.raise_for_status()
        payload = resp.json()
        items = payload.get("data") if isinstance(payload, Mapping) else []
        parsed_rows: list[dict[str, Any]] = []
        if isinstance(items, list):
            for raw in items:
                if isinstance(raw, Mapping):
                    parsed = normalize_ssi_stock_row(raw, exchange_hint=exchange)
                    if parsed is not None:
                        parsed_rows.append(parsed)
        return parsed_rows

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = {pool.submit(_pull_exchange, ex): ex for ex in ("hose", "hnx", "upcom")}
        for fut in as_completed(futs):
            ex = futs[fut]
            try:
                for row in fut.result():
                    all_rows[row["symbol"]] = row
            except Exception as exc:
                logger.debug("SSI bulk board %s skipped: %s", ex, type(exc).__name__)

    if all_rows:
        _MEMORY_BOARD_CACHE["fetched_at"] = now
        _MEMORY_BOARD_CACHE["rows"] = all_rows
        try:
            disk_cache.parent.mkdir(parents=True, exist_ok=True)
            disk_cache.write_text(json.dumps(all_rows, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    return {k: v for k, v in all_rows.items() if not wanted or k in wanted}


def fetch_single_symbol_orderflow(symbol: str, *, prefer: str = "SSI") -> dict[str, Any]:
    """Fetch read-only microstructure & MCP intelligence for a single Vietnamese stock."""
    macro_catalyst.assert_account_safety()
    sym = str(symbol or "").strip().upper()
    result: dict[str, Any] = {"symbol": sym, "read_only": True, "has_live_orderflow": False}

    # 1. Merge custom SSI / TCBS MCP tool payloads when configured
    mcp_enrichment = try_broker_mcp_enrichment(sym, prefer=prefer)
    if mcp_enrichment:
        result.update(mcp_enrichment)

    # 2. Check memory/bulk board cache first, then single-stock SSI endpoint
    if _MEMORY_BOARD_CACHE["rows"] and sym in _MEMORY_BOARD_CACHE["rows"]:
        result.update(_MEMORY_BOARD_CACHE["rows"][sym])
        if mcp_enrichment:
            result["source"] = "+".join([*mcp_enrichment["mcp_sources"], "SSI_IBOARD_LIVE"])
        return result

    try:
        resp = fetcher.get_http_client().get(
            f"https://iboard-query.ssi.com.vn/stock/{sym}",
            headers=fetcher.SSI_HEADERS,
        )
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if isinstance(data, Mapping) and data:
            parsed = normalize_ssi_stock_row(data)
            if parsed:
                result.update(parsed)
                if mcp_enrichment:
                    result["source"] = "+".join([*mcp_enrichment["mcp_sources"], "SSI_IBOARD_LIVE"])
                return result
    except Exception as exc:
        logger.debug("SSI single stock %s fallback to snapshot: %s", sym, type(exc).__name__)

    fallback = macro_catalyst.fetch_ssi_tcbs_snapshot(sym, prefer=prefer)
    result.update(fallback)
    return result


def fetch_session_broker_flows(symbols: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Best-effort bulk orderflow map for scanner runs.

    Disabled automatically inside pytest unless ``BROKER_LIVE_FETCH_ENABLED=1`` is
    explicitly set, keeping offline test suites fast and deterministic.
    """
    explicit = os.getenv("BROKER_LIVE_FETCH_ENABLED", "").strip().lower()
    if explicit in {"0", "false", "no", "off"}:
        return {}
    if os.getenv("PYTEST_CURRENT_TEST") and explicit not in {"1", "true", "yes", "on"}:
        return {}
    try:
        return fetch_ssi_bulk_orderflow(symbols)
    except Exception as exc:
        logger.debug("Broker bulk orderflow unavailable: %s", exc)
        return {}


def deep_analyze_symbol(
    symbol: str,
    *,
    results: Mapping[str, Any] | None = None,
    metrics: Mapping[str, Mapping[str, Any]] | None = None,
    prefer_broker: str = "SSI",
    live_fetch: bool = True,
) -> dict[str, Any]:
    """Produce a comprehensive multi-layer technical + strict audit + SSI/TCBS orderflow report for one ticker."""
    import market_intel as intel
    import regime_gate
    import scan
    import scoring

    macro_catalyst.assert_account_safety()
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise ValueError("Missing symbol")

    orderflow = fetch_single_symbol_orderflow(sym, prefer=prefer_broker) if live_fetch else {}
    res_obj = (results or {}).get(sym)
    metric_obj = dict((metrics or {}).get(sym) or {})

    if (res_obj is None or not metric_obj.get("institutional_audit") or not metric_obj.get("mtf_confluence")) and live_fetch:
        df = scan.fetch_ohlcv(sym, bars=scan.SCAN_HISTORY_BARS, force_refresh=False)
        idx_df = scan.fetch_ohlcv("VNINDEX", bars=scan.SCAN_HISTORY_BARS, force_refresh=False)
        df_1h = fetcher.fetch_hourly_ohlcv(sym, bars=140) if sym not in fetcher.INDEX_SYMBOLS else None
        if df is not None:
            fresh_res = scan.analyze_index(sym, df) if sym in fetcher.INDEX_SYMBOLS else scan.analyze_symbol(sym, df)
            if fresh_res is not None:
                res_obj = fresh_res
                reg = intel.market_regime(idx_df)
                metric_obj = intel.advanced_signal(
                    sym,
                    df,
                    res_obj,
                    idx_df,
                    reg,
                    broker_flow=orderflow,
                    df_1h=df_1h,
                )

    if res_obj is None:
        return {
            "symbol": sym,
            "status": "NO_OHLCV_DATA",
            "account_safety": macro_catalyst.verify_account_safety(),
            "broker_orderflow": orderflow,
        }

    if orderflow and not metric_obj.get("broker_flow"):
        metric_obj["broker_flow"] = orderflow
        inst = metric_obj.get("institutional_audit")
        if isinstance(inst, dict) and inst.get("evaluated"):
            re_audit = scoring.audit_strict_score(
                int(inst.get("score_audit", {}).get("raw_score", metric_obj.get("advanced_score", res_obj.win_score))),
                inst,
                strict_conviction=bool((metric_obj.get("breakout_acceleration") or {}).get("strict_conviction")),
                risk_reward=(metric_obj.get("trade") or {}).get("risk_reward"),
                broker_flow=orderflow,
            )
            metric_obj["advanced_score"] = re_audit["final_score"]
            metric_obj["grade"] = scoring.grade(int(re_audit["final_score"]))
            inst["score_audit"] = re_audit

    gate = regime_gate.signal_gate(res_obj, metric_obj)
    adv_score = int(metric_obj.get("advanced_score") or getattr(res_obj, "win_score", 0))
    trade = metric_obj.get("trade") or {}
    accel = metric_obj.get("breakout_acceleration") or {}
    inst_audit = metric_obj.get("institutional_audit") or {}
    structure = metric_obj.get("market_structure") or {}
    mtf_conf = metric_obj.get("mtf_confluence") or {}
    early_v4 = metric_obj.get("early_accumulation") or {}
    redist = metric_obj.get("redistribution") or {}

    import memory_engine

    p_mem = memory_engine.inspect_portfolio_memory(None, results)
    budget = memory_engine.compute_capital_budget(metric_obj.get("regime"), metric_obj.get("systemic_regime"), p_mem)
    sizing = memory_engine.compute_stream_entry_sizing(
        sym,
        stream="early" if early_v4.get("elite_eligible") and adv_score < 74 else "opportunity",
        score=int(early_v4.get("elite_score") or adv_score) if early_v4.get("elite_eligible") and adv_score < 74 else adv_score,
        sector=str(getattr(res_obj, "sector", "Other")),
        mtf_confluence=mtf_conf,
        gate=gate,
        budget=budget,
        portfolio_mem=p_mem,
        strict_conviction=bool(accel.get("strict_conviction")),
        early_stage=str(early_v4.get("elite_tier") or ""),
    )

    return {
        "symbol": sym,
        "sector": getattr(res_obj, "sector", "Other"),
        "close": getattr(res_obj, "close", None),
        "account_safety": macro_catalyst.verify_account_safety(),
        "scores": {
            "strict_advanced_score": adv_score,
            "grade": scoring.grade(adv_score),
            "base_win_score": getattr(res_obj, "win_score", 0),
            "trade_score": getattr(res_obj, "trade_score", 0),
            "position_score": getattr(res_obj, "position_score", 0),
            "acceleration_score": accel.get("acceleration_score", 0),
            "elite_stream3_score": early_v4.get("elite_score", 0),
            "confidence": getattr(res_obj, "confidence", 0),
        },
        "decision_gate": gate,
        "entry_capital_sizing": sizing,
        "mtf_1h_1d_1w_confluence": mtf_conf,
        "elite_stream3_4gate": early_v4,
        "redistribution_check": redist,
        "trade_plan": {
            "action": sizing.get("execution_action") or getattr(res_obj, "action", "THEO_DOI"),
            "horizon": getattr(res_obj, "horizon", "WATCH"),
            "support": (metric_obj.get("levels") or {}).get("support"),
            "resistance": (metric_obj.get("levels") or {}).get("resistance"),
            "stop_loss": trade.get("stop_loss"),
            "chandelier_trailing_stop": trade.get("chandelier_stop"),
            "take_profit": trade.get("take_profit"),
            "risk_reward": trade.get("risk_reward"),
            "position_fill_pct": sizing.get("position_fill_pct"),
            "position_fill_label": sizing.get("position_fill_label"),
            "suggested_nav_pct": sizing.get("recommended_nav_pct") or trade.get("suggested_weight_pct"),
            "position_sizing_guide": trade.get("position_size"),
        },
        "institutional_audit_8_pillars": inst_audit,
        "strict_6_gate_acceleration": accel,
        "multi_timeframe_structure": structure,
        "broker_orderflow_ssi_tcbs": orderflow,
    }


def summarize_market_foreign_and_active_flow(
    broker_flows: Mapping[str, Mapping[str, Any]] | None,
    *,
    top_n: int = 5,
) -> dict[str, Any]:
    """Aggregate top foreign net buy/sell and active buy leaders across the scanned universe."""
    rows = [dict(v) for v in (broker_flows or {}).values() if isinstance(v, Mapping) and v.get("has_live_orderflow")]
    if not rows:
        return {"available": False}

    total_foreign_bn = round(sum(_safe_float(r.get("foreign_net_bn")) for r in rows), 2)
    avg_active_buy = round(
        sum(_safe_float(r.get("active_buy_pct"), 50.0) for r in rows if _safe_float(r.get("total_value_bn")) >= 2.0)
        / max(1, sum(1 for r in rows if _safe_float(r.get("total_value_bn")) >= 2.0)),
        1,
    )
    top_foreign_buy = sorted(
        (r for r in rows if _safe_float(r.get("foreign_net_bn")) >= 1.0),
        key=lambda r: _safe_float(r.get("foreign_net_bn")),
        reverse=True,
    )[:top_n]
    top_foreign_sell = sorted(
        (r for r in rows if _safe_float(r.get("foreign_net_bn")) <= -1.0),
        key=lambda r: _safe_float(r.get("foreign_net_bn")),
    )[:top_n]
    top_active_buy = sorted(
        (r for r in rows if _safe_float(r.get("total_value_bn")) >= 8.0 and _safe_float(r.get("active_buy_pct")) >= 56.0),
        key=lambda r: (_safe_float(r.get("active_buy_pct")), _safe_float(r.get("total_value_bn"))),
        reverse=True,
    )[:top_n]

    return {
        "available": True,
        "tracked_count": len(rows),
        "total_foreign_net_bn": total_foreign_bn,
        "avg_liquid_active_buy_pct": avg_active_buy,
        "top_foreign_buy": [
            {"symbol": r["symbol"], "foreign_net_bn": r["foreign_net_bn"], "active_buy_pct": r["active_buy_pct"]}
            for r in top_foreign_buy
        ],
        "top_foreign_sell": [
            {"symbol": r["symbol"], "foreign_net_bn": r["foreign_net_bn"], "active_buy_pct": r["active_buy_pct"]}
            for r in top_foreign_sell
        ],
        "top_active_buy": [
            {
                "symbol": r["symbol"],
                "active_buy_pct": r["active_buy_pct"],
                "total_value_bn": r["total_value_bn"],
                "foreign_net_bn": r["foreign_net_bn"],
            }
            for r in top_active_buy
        ],
    }


def format_broker_flow_dashboard(summary: Mapping[str, Any] | None) -> list[str]:
    """Render a crisp Telegram dashboard block for SSI/TCBS foreign & active orderflow."""
    if not summary or not summary.get("available"):
        return []
    net_bn = _safe_float(summary.get("total_foreign_net_bn"))
    avg_bu = _safe_float(summary.get("avg_liquid_active_buy_pct"), 50.0)
    net_icon = "🟢" if net_bn > 5 else "🔴" if net_bn < -5 else "⚪"
    lines = [
        "*🏦 VI CẤU TRÚC DÒNG TIỀN TRỰC TIẾP (SSI / TCBS READ-ONLY)*",
        f"{net_icon} Khối ngoại ròng nhóm quét: *{net_bn:+.1f} tỷ* | Mua chủ động TB: *{avg_bu:.1f}%*",
    ]
    fb = summary.get("top_foreign_buy") or []
    if fb:
        lines.append(
            "▸ *Ngoại gom mạnh:* "
            + ", ".join(f"`{x['symbol']}` ({x['foreign_net_bn']:+.1f}tỷ · CĐ {x['active_buy_pct']:.0f}%)" for x in fb[:5])
        )
    fs = summary.get("top_foreign_sell") or []
    if fs:
        lines.append(
            "▸ *Ngoại xả ròng:* "
            + ", ".join(f"`{x['symbol']}` ({x['foreign_net_bn']:+.1f}tỷ)" for x in fs[:5])
        )
    ab = summary.get("top_active_buy") or []
    if ab:
        lines.append(
            "▸ *Mua chủ động áp đảo:* "
            + ", ".join(f"`{x['symbol']}` ({x['active_buy_pct']:.0f}% · {x['total_value_bn']:.0f}tỷ)" for x in ab[:5])
        )
    return lines
