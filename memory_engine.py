#!/usr/bin/env python3
"""Dual-Memory Engine & Multi-Timeframe Capital Allocator (THIUCUBU v4.0).

Manages two strictly separated persistent memories:
1. Memory 1 — Portfolio & Mandatory Notes Memory (``data/portfolio.json`` + ``data/notes.json``):
   - Read-only view for capital budgeting (Stream 1 logic remains untouched).
   - Tracks active holdings, sector exposure, and committed % NAV.
2. Memory 2 — Candidate Staging Memory (``data/candidate_memory.json``):
   - Ingests early-bottom & healthy-reaccumulation tickers discovered by Stream 4.
   - Feeds candidate tickers to Stage-2 selective 1H OHLCV fetching for deep
     1H–1D–1W evaluation in Stream 2 (Immediate Buy/Sell) and Stream 3 (Deep-Discount Base).
   - Automatically evicts and places a cooldown on any ticker that enters Stream 5
     (Redistribution, Top Divergence / Weakening, or Failed Breakout).
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

logger = logging.getLogger("thieucutoo.memory_engine")
VN_TZ = timezone(timedelta(hours=7))
SCHEMA_VERSION = "thieucubu.dual_memory.v4"

DEFAULT_COOLDOWN_SESSIONS = 5
DEFAULT_MAX_STALE_SESSIONS = 20
DEFAULT_STAGE2_MAX_SYMBOLS = 90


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


def _now_vn() -> datetime:
    return datetime.now(VN_TZ)


def default_memory_path(data_dir: Path | None = None) -> Path:
    base = data_dir or Path(os.getenv("DATA_DIR", "data"))
    return Path(os.getenv("CANDIDATE_MEMORY_FILE", str(base / "candidate_memory.json")))


def empty_candidate_memory() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": None,
        "last_trading_date": None,
        "active_candidates": {},
        "evicted_cooldown": {},
        "last_run_delta": {
            "newly_added_from_l4": [],
            "promoted_to_l2_l3": [],
            "evicted_by_l5": [],
            "expired_stale": [],
        },
    }


def load_candidate_memory(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else default_memory_path()
    base = empty_candidate_memory()
    if not target.exists():
        return base
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return base
        active = raw.get("active_candidates")
        evicted = raw.get("evicted_cooldown")
        delta = raw.get("last_run_delta")
        base["updated_at"] = raw.get("updated_at")
        base["last_trading_date"] = raw.get("last_trading_date")
        if isinstance(active, Mapping):
            base["active_candidates"] = {
                str(k).strip().upper(): dict(v)
                for k, v in active.items()
                if str(k).strip() and isinstance(v, Mapping)
            }
        if isinstance(evicted, Mapping):
            base["evicted_cooldown"] = {
                str(k).strip().upper(): dict(v)
                for k, v in evicted.items()
                if str(k).strip() and isinstance(v, Mapping)
            }
        if isinstance(delta, Mapping):
            for key in base["last_run_delta"]:
                if isinstance(delta.get(key), list):
                    base["last_run_delta"][key] = list(delta[key])
        return base
    except Exception as exc:
        logger.warning("Cannot read candidate memory %s: %s", target, exc)
        return base


def save_candidate_memory(memory: Mapping[str, Any], path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else default_memory_path()
    payload = dict(empty_candidate_memory())
    payload.update(dict(memory))
    payload["schema_version"] = SCHEMA_VERSION
    payload["updated_at"] = _now_vn().isoformat(timespec="seconds")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
    except OSError as exc:
        logger.warning("Cannot persist candidate memory %s: %s", target, exc)
    return payload


# ---------------------------------------------------------------------------
# Memory 1: Portfolio & Notes Read-Only Snapshot (Stream 1 untouched)
# ---------------------------------------------------------------------------


def inspect_portfolio_memory(
    watch_items: Mapping[str, Mapping[str, Any]] | None,
    results: Mapping[str, Any] | None = None,
    *,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a read-only capital & sector snapshot of Memory 1 (Portfolio & Notes)."""
    base = data_dir or Path(os.getenv("DATA_DIR", "data"))
    raw_portfolio: list[Mapping[str, Any]] = []
    p_file = base / "portfolio.json"
    if p_file.exists():
        try:
            loaded = json.loads(p_file.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                raw_portfolio = [x for x in loaded if isinstance(x, Mapping)]
        except Exception:
            raw_portfolio = []

    raw_by_sym = {
        str(item.get("symbol") or "").strip().upper(): item
        for item in raw_portfolio
        if str(item.get("symbol") or "").strip()
    }
    watches = dict(watch_items or {})
    for sym, item in raw_by_sym.items():
        watches.setdefault(sym, item)

    held_symbols: list[str] = []
    watch_only_symbols: list[str] = []
    sector_exposure: dict[str, dict[str, Any]] = {}
    committed_nav_pct = 0.0

    for sym_key, cfg in sorted(watches.items()):
        sym = str(sym_key).strip().upper()
        if not sym or sym == "VNINDEX":
            continue
        merged_cfg = {**dict(raw_by_sym.get(sym) or {}), **(dict(cfg) if isinstance(cfg, Mapping) else {})}
        pos_mode = str(merged_cfg.get("position") or "hold").strip().lower()
        explicit_weight = _safe_float(
            merged_cfg.get("weight_pct") or merged_cfg.get("nav_pct") or merged_cfg.get("allocation_pct"),
            0.0,
        )
        is_held = explicit_weight > 0.0 or pos_mode in {"hold", "held", "long", "owned", "active", "core"}
        res = (results or {}).get(sym)
        sector = str(getattr(res, "sector", "") or merged_cfg.get("sector") or "Other")

        if is_held:
            held_symbols.append(sym)
            est_weight = explicit_weight if explicit_weight > 0 else 10.0
            committed_nav_pct += est_weight
            sec_entry = sector_exposure.setdefault(
                sector,
                {"symbols": [], "count": 0, "committed_nav_pct": 0.0},
            )
            sec_entry["symbols"].append(sym)
            sec_entry["count"] += 1
            sec_entry["committed_nav_pct"] = round(float(sec_entry["committed_nav_pct"]) + est_weight, 1)
        else:
            watch_only_symbols.append(sym)

    committed_nav_pct = round(min(100.0, committed_nav_pct), 1)
    return {
        "memory_id": "MEMORY_1_PORTFOLIO",
        "total_tracked": len(held_symbols) + len(watch_only_symbols),
        "held_symbols": held_symbols,
        "watch_only_symbols": watch_only_symbols,
        "held_count": len(held_symbols),
        "committed_nav_pct": committed_nav_pct,
        "sector_exposure": sector_exposure,
    }


# ---------------------------------------------------------------------------
# Stage-2 Selective 1H Symbol Selector
# ---------------------------------------------------------------------------


def select_stage2_hourly_symbols(
    results: Mapping[str, Any],
     watch_items: Mapping[str, Any] | None = None,
    candidate_memory: Mapping[str, Any] | None = None,
    *,
    max_symbols: int | None = None,
) -> list[str]:
    """Choose the bounded set of symbols for Stage-2 1H OHLCV fetching.

    Priority order:
    1. Memory 1 (Portfolio & Notes)
    2. Memory 2 (Active Candidate Staging Pool, excluding evicted cooldown)
    3. Fresh daily (1D) high-potential Stream 2 & Deep-Discount Stream 3 candidates
    """
    limit = max_symbols if max_symbols is not None else int(os.getenv("STAGE2_HOURLY_MAX_SYMBOLS", str(DEFAULT_STAGE2_MAX_SYMBOLS)))
    limit = max(15, min(limit, 220))
    mem = candidate_memory if isinstance(candidate_memory, Mapping) else load_candidate_memory()
    active_mem = mem.get("active_candidates") if isinstance(mem.get("active_candidates"), Mapping) else {}
    evicted = mem.get("evicted_cooldown") if isinstance(mem.get("evicted_cooldown"), Mapping) else {}

    ordered: list[str] = []
    seen: set[str] = set()

    def _push(sym: str) -> None:
        s = str(sym or "").strip().upper()
        if not s or s == "VNINDEX" or s in seen or s not in results:
            return
        seen.add(s)
        ordered.append(s)

    # 1. Memory 1 always first
    for sym in sorted((watch_items or {}).keys()):
        _push(sym)

    # 2. Memory 2 active tracked candidates
    mem_ranked = sorted(
        active_mem.keys(),
        key=lambda k: _safe_int((active_mem.get(k) or {}).get("last_score"), 0),
        reverse=True,
    )
    for sym in mem_ranked:
        if sym not in evicted:
            _push(sym)
        if len(ordered) >= limit:
            return ordered[:limit]

    # 3. Fresh 1D candidates (Opportunity or Deep-Discount Base)
    fresh_candidates: list[tuple[float, str]] = []
    for sym, res in results.items():
        s = str(sym).upper()
        if s == "VNINDEX" or s in seen or s in evicted or getattr(res, "failed_break", False):
            continue
        win_sc = _safe_int(getattr(res, "win_score", 0))
        disc = _safe_float(getattr(res, "discount_pct", 0.0))
        target_disc = max(12.0, _safe_float(getattr(res, "target_discount_pct", 25.0), 25.0))
        m_state = str(getattr(res, "market_state", ""))
        b_state = str(getattr(res, "breakout_state", ""))
        if b_state in {"FAILED_BREAK_CONFIRMED", "FAILED_BREAK_WATCH"} or m_state == "DISTRIBUTION":
            continue
        is_l2_seed = win_sc >= 66 or m_state == "OPPORTUNITY"
        is_l3_seed = disc >= target_disc * 0.85 and win_sc >= 45
        if is_l2_seed or is_l3_seed:
            priority = float(win_sc) + (15.0 if disc >= target_disc else 0.0) + (8.0 if getattr(res, "near_break", False) else 0.0)
            fresh_candidates.append((priority, s))

    fresh_candidates.sort(reverse=True)
    for _, sym in fresh_candidates:
        _push(sym)
        if len(ordered) >= limit:
            break
    return ordered[:limit]


# ---------------------------------------------------------------------------
# Capital Budget & Per-Stock "% Vào Tiền" Engine (Memory 1 + Memory 2)
# ---------------------------------------------------------------------------


def compute_capital_budget(
    regime: Mapping[str, Any] | None,
    systemic: Mapping[str, Any] | None,
    portfolio_mem: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Determine total equity ceiling, remaining new-buy % NAV, and single-deal cap."""
    reg_name = str((regime or {}).get("regime") or "CHOPPY").upper()
    sys_state = str((systemic or {}).get("state") or "NEUTRAL").upper()
    hard_lock = bool((systemic or {}).get("hard_lock_new_accumulation"))

    ceiling_by_regime = {
        "BULL": (90.0, 14.0, 1.0),
        "RECOVERY": (70.0, 11.0, 0.80),
        "CHOPPY": (50.0, 8.0, 0.60),
        "UNKNOWN": (50.0, 8.0, 0.55),
        "BEAR": (25.0, 5.0, 0.35),
    }
    max_equity_nav, max_single_nav, reg_mult = ceiling_by_regime.get(reg_name, (50.0, 8.0, 0.60))

    if hard_lock or sys_state == "SYSTEMIC_RISK":
        max_equity_nav = min(max_equity_nav, 20.0)
        max_single_nav = 0.0
        reg_mult = 0.0
    elif sys_state == "HIGH_RISK":
        max_equity_nav = min(max_equity_nav, 45.0)
        max_single_nav = min(max_single_nav, 7.0)
        reg_mult *= 0.72
    elif sys_state == "FAVORABLE" and reg_name in {"BULL", "RECOVERY"}:
        max_single_nav = min(15.0, max_single_nav + 1.0)

    committed = _safe_float((portfolio_mem or {}).get("committed_nav_pct"), 0.0)
    available_new_nav = round(max(0.0, max_equity_nav - committed), 1)
    if hard_lock or sys_state == "SYSTEMIC_RISK":
        available_new_nav = 0.0

    return {
        "regime": reg_name,
        "systemic_state": sys_state,
        "hard_lock": hard_lock or sys_state == "SYSTEMIC_RISK",
        "max_total_equity_nav_pct": round(max_equity_nav, 1),
        "committed_portfolio_nav_pct": round(committed, 1),
        "available_new_buy_nav_pct": available_new_nav,
        "max_single_stock_nav_pct": round(max_single_nav, 1),
        "regime_multiplier": round(reg_mult, 2),
    }


def compute_stream_entry_sizing(
    symbol: str,
    *,
    stream: str,
    score: int,
    sector: str,
    mtf_confluence: Mapping[str, Any] | None,
    gate: Mapping[str, Any] | None,
    budget: Mapping[str, Any],
    portfolio_mem: Mapping[str, Any] | None,
    strict_conviction: bool = False,
    early_stage: str = "",
) -> dict[str, Any]:
    """Compute exact '% Vào Tiền' (both % of Target Position and % of Total NAV) for Stream 2 & Stream 3."""
    sym = str(symbol or "").strip().upper()
    held = set((portfolio_mem or {}).get("held_symbols") or [])
    sec_exp = ((portfolio_mem or {}).get("sector_exposure") or {}).get(sector or "Other") or {}
    sec_count = _safe_int(sec_exp.get("count"), 0)
    sec_nav = _safe_float(sec_exp.get("committed_nav_pct"), 0.0)

    if budget.get("hard_lock"):
        return {
            "position_fill_pct": 0,
            "position_fill_label": "0% (Khóa rủi ro hệ thống)",
            "recommended_nav_pct": 0.0,
            "execution_action": "ĐỨNG NGOÀI BẢO VỆ VỐN",
            "reason": "Thị trường đang ở trạng thái SYSTEMIC_RISK — tạm khóa giải ngân mới.",
        }

    if gate and gate.get("allowed") is False and stream == "opportunity":
        return {
            "position_fill_pct": 0,
            "position_fill_label": "0% (Chờ mở cổng TT/Ngành)",
            "recommended_nav_pct": 0.0,
            "execution_action": "THEO DÕI TRONG BỘ NHỚ 2",
            "reason": str(gate.get("reason") or "Chưa qua cổng Regime Gate"),
        }

    mtf = dict(mtf_confluence or {})
    h1_state = str(mtf.get("hourly_state") or "NO_1H_DATA")
    w1_ok = bool(mtf.get("weekly_supportive", True))
    aligned_count = _safe_int(mtf.get("timeframes_aligned"), 1)

    if h1_state == "1H_EXHAUSTION_SELL" and stream == "opportunity":
        return {
            "position_fill_pct": 0,
            "position_fill_label": "0% mua đuổi (Canh chốt ngắn hạn)",
            "recommended_nav_pct": 0.0,
            "execution_action": "CANH BÁN CHỐT LỜI / CHỜ 1H HẠ NHIỆT",
            "reason": "Khung 1H quá nóng / suy yếu tại kháng cự — không vào tiền mua đuổi.",
        }

    sector_mult = 1.0
    sector_note = ""
    if sym in held:
        sector_mult = 0.50
        sector_note = "Mã đã có trong Bộ nhớ 1"
    elif sec_count >= 2 or sec_nav >= 22.0:
        sector_mult = 0.65
        sector_note = f"Ngành {sector} đã có {sec_count} mã ở Bộ nhớ 1 -> hạ tỷ trọng tránh dồn ngành"

    max_single = _safe_float(budget.get("max_single_stock_nav_pct"), 10.0)
    avail_nav = _safe_float(budget.get("available_new_buy_nav_pct"), 50.0)

    if stream == "early":
        if score >= 80 or early_stage == "E-PRO":
            fill_pct = 35
            fill_label = "30%–40% vị thế (Gom nền chủ động)"
            raw_nav = max_single * 0.48 * sector_mult
            action = "GOM NỀN SỚM CHỦ ĐỘNG (ĐỒNG THUẬN 1H+1D+1W)"
        elif score >= 70 or early_stage in {"E-READY", "E3"}:
            fill_pct = 20
            fill_label = "15%–25% vị thế (Thăm dò nền chặt)"
            raw_nav = max_single * 0.30 * sector_mult
            action = "THĂM DÒ TẠI NỀN — GIA TĂNG KHI NỔ QUA TRIGGER"
        else:
            fill_pct = 0
            fill_label = "0% (Chờ hoàn thiện đủ 4 cổng)"
            raw_nav = 0.0
            action = "QUAN SÁT TRONG BỘ NHỚ 2"
    else:
        # Stream 2: Immediate Execution based on 1H - 1D - 1W Confluence
        if score >= 84 and aligned_count >= 3 and (strict_conviction or h1_state == "1H_BULL_TRIGGER"):
            fill_pct = 90
            fill_label = "80%–100% vị thế (Đánh chuẩn đủ lệnh)"
            raw_nav = max_single * 0.95 * sector_mult
            action = "MUA NGAY ĐỦ VỊ THẾ (ĐỒNG THUẬN 1H–1D–1W)"
        elif score >= 78 and w1_ok and h1_state in {"1H_BULL_TRIGGER", "1H_PULLBACK_READY", "NO_1H_DATA"}:
            fill_pct = 60
            fill_label = "50%–70% vị thế (Giải ngân chính)"
            raw_nav = max_single * 0.68 * sector_mult
            action = "MUA GIẢI NGÂN 50%–70% VỊ THẾ"
        elif score >= 71 and h1_state != "1H_WEAK_BELOW_EMA":
            fill_pct = 35
            fill_label = "30%–40% vị thế (Lót ổ chờ 1H bùng nổ)"
            raw_nav = max_single * 0.42 * sector_mult
            action = "VÀO TRƯỚC 30%–40% TẠI HỖ TRỢ 1H"
        else:
            fill_pct = 20
            fill_label = "20% vị thế nhỏ (1H chưa đồng pha)"
            raw_nav = max_single * 0.22 * sector_mult
            action = "THĂM DÒ NHỎ / CHỜ NẾN 1H CẮT LÊN"

    rec_nav = round(min(raw_nav, avail_nav, max_single), 1) if fill_pct > 0 else 0.0
    if rec_nav <= 0.4 and fill_pct > 0 and avail_nav <= 0.5:
        fill_pct = 0
        fill_label = "0% (Hết hạn mức sức mua theo Regime)"
        rec_nav = 0.0
        action = "TẠM NGƯNG MỞ MỚI — ƯU TIÊN CƠ CẤU BỘ NHỚ 1"

    reason_bits = [str(mtf.get("summary_vi") or "So khớp đa khung")]
    if sector_note:
        reason_bits.append(sector_note)

    return {
        "position_fill_pct": fill_pct,
        "position_fill_label": fill_label,
        "recommended_nav_pct": rec_nav,
        "execution_action": action,
        "reason": " · ".join(b for b in reason_bits if b),
    }


# ---------------------------------------------------------------------------
# Memory 2 Lifecycle Reconciliation (Stream 4 Ingest -> L2/L3 Promote -> Stream 5 Evict)
# ---------------------------------------------------------------------------


def _danger_reason_for_symbol(result: Any, metric: Mapping[str, Any]) -> str:
    st = metric.get("market_structure") if isinstance(metric.get("market_structure"), Mapping) else {}
    b_state = str((st.get("breakout") or {}).get("state") or getattr(result, "breakout_state", ""))
    overall = str(st.get("overall_state") or getattr(result, "market_state", ""))
    tech = metric.get("technical_watch") if isinstance(metric.get("technical_watch"), Mapping) else {}
    inst = metric.get("institutional_audit") if isinstance(metric.get("institutional_audit"), Mapping) else {}
    redist = metric.get("redistribution") if isinstance(metric.get("redistribution"), Mapping) else {}

    if getattr(result, "failed_break", False) or b_state in {"FAILED_BREAK_CONFIRMED", "FAILED_BREAK_WATCH"}:
        return f"Break xịt ({b_state or 'FAILED_BREAK'})"
    if redist.get("is_redistribution"):
        return str(redist.get("label") or "Tái phân phối / Gãy nền vol lớn")
    if overall == "DISTRIBUTION" or _safe_int(inst.get("distribution_days_25d"), 0) >= 5:
        return "Phân phối tổ chức (Distribution)"
    if inst.get("climax_exhaustion"):
        return "Cao trào quá mua / Kéo xả đỉnh"
    if tech.get("risk_watch") and tech.get("risk_dominant", True):
        return f"Phân kỳ đỉnh / Sắp suy yếu ({tech.get('risk_label', 'PRE-RISK-DIV-TOP')})"
    return "Cấu trúc suy yếu cần né"


def reconcile_candidate_memory(
    streams: Mapping[str, Iterable[Any]],
    metrics: Mapping[str, Mapping[str, Any]],
    results: Mapping[str, Any],
    *,
    watch_items: Mapping[str, Any] | None = None,
    trading_date: str | None = None,
    cooldown_sessions: int = DEFAULT_COOLDOWN_SESSIONS,
    max_stale_sessions: int = DEFAULT_MAX_STALE_SESSIONS,
    persist: bool = True,
    path: Path | None = None,
) -> dict[str, Any]:
    """Execute the complete Stream 4 -> Memory 2 -> Stream 2/3 -> Stream 5 Eviction state transition."""
    mem = load_candidate_memory(path)
    today = trading_date or _now_vn().strftime("%Y-%m-%d")
    is_new_day = mem.get("last_trading_date") != today

    active: dict[str, dict[str, Any]] = dict(mem.get("active_candidates") or {})
    evicted: dict[str, dict[str, Any]] = dict(mem.get("evicted_cooldown") or {})
    portfolio_syms = {str(s).strip().upper() for s in (watch_items or {}).keys()}

    # 1. Tick cooldowns on a new trading session
    if is_new_day:
        for sym in list(evicted.keys()):
            rem = _safe_int(evicted[sym].get("cooldown_remaining_sessions"), 1) - 1
            if rem <= 0:
                evicted.pop(sym, None)
            else:
                evicted[sym]["cooldown_remaining_sessions"] = rem
        for sym in list(active.keys()):
            active[sym]["sessions_tracked"] = _safe_int(active[sym].get("sessions_tracked"), 0) + 1

    # Remove any symbol moved by user into Memory 1 (Portfolio) so memories don't duplicate ownership
    for p_sym in portfolio_syms:
        active.pop(p_sym, None)

    newly_added_from_l4: list[str] = []
    promoted_to_l2_l3: list[str] = []
    evicted_by_l5: list[dict[str, Any]] = []
    expired_stale: list[str] = []

    l2_syms = {str(getattr(r, "symbol", "")).upper() for r in streams.get("opportunity", [])}
    l3_syms = {str(getattr(r, "symbol", "")).upper() for r in streams.get("early", [])}
    l4_syms = {str(getattr(r, "symbol", "")).upper() for r in streams.get("technical", [])}
    l5_rows = list(streams.get("structure", []))
    l5_syms = {str(getattr(r, "symbol", "")).upper() for r in l5_rows}

    # 2. Stream 5 EVICTION: Immediately purge any tracked symbol that enters Stream 5!
    for row in l5_rows:
        sym = str(getattr(row, "symbol", "")).upper()
        if not sym or sym in portfolio_syms:
            continue
        m = metrics.get(sym) or {}
        reason = _danger_reason_for_symbol(row, m)
        was_in_memory = sym in active
        prev_record = active.pop(sym, None)
        if was_in_memory or sym in evicted:
            prev_stream = str((prev_record or {}).get("current_stream") or (evicted.get(sym) or {}).get("previous_stream") or "technical")
            evict_entry = {
                "symbol": sym,
                "sector": str(getattr(row, "sector", "Other")),
                "evicted_at": today,
                "evict_reason": reason,
                "previous_stream": prev_stream,
                "cooldown_remaining_sessions": int(cooldown_sessions),
                "evicted_price": round(_safe_float(getattr(row, "close", 0.0)), 2),
                "was_active_in_memory": was_in_memory,
            }
            evicted[sym] = evict_entry
            if was_in_memory:
                evicted_by_l5.append(evict_entry)

    # 3. Stream 4 INGESTION: Feed early bottom & healthy reaccumulation tickers into Memory 2
    for row in streams.get("technical", []):
        sym = str(getattr(row, "symbol", "")).upper()
        if not sym or sym in portfolio_syms or sym in evicted or sym in l5_syms:
            continue
        m = metrics.get(sym) or {}
        st = (m.get("market_structure") or {}).get("breakout") or {}
        b_state = str(st.get("state") or getattr(row, "breakout_state", ""))
        is_reaccum = b_state in {"REACCUMULATION", "HEALTHY_RETEST", "RECLAIMED_BREAK", "BREAKOUT_UNCONFIRMED"}
        origin_tag = "L4_REACCUM" if is_reaccum else "L4_BOTTOM_DIV"
        note = "Đang tái tích lũy / Retest lành mạnh" if is_reaccum else "Phân kỳ / Tạo đáy sớm"
        sc = _safe_int((m.get("technical_watch") or {}).get("score") or m.get("advanced_score") or getattr(row, "win_score", 0))

        if sym not in active:
            active[sym] = {
                "symbol": sym,
                "sector": str(getattr(row, "sector", "Other")),
                "added_at": today,
                "last_seen_at": today,
                "sessions_tracked": 1,
                "origin_tag": origin_tag,
                "current_stream": "technical",
                "peak_score": sc,
                "last_score": sc,
                "entry_note": note,
            }
            newly_added_from_l4.append(sym)
        else:
            rec = active[sym]
            rec["last_seen_at"] = today
            rec["current_stream"] = "technical"
            rec["last_score"] = sc
            rec["peak_score"] = max(_safe_int(rec.get("peak_score"), 0), sc)
            rec["entry_note"] = note

    # 4. Stream 2 & Stream 3 PROMOTION / RETENTION in Memory 2
    for stream_name, sym_set, tag_default in (
        ("early", l3_syms, "L3_DEEP_BASE"),
        ("opportunity", l2_syms, "L2_OPPORTUNITY"),
    ):
        for sym in sorted(sym_set):
            if not sym or sym in portfolio_syms or sym in evicted or sym in l5_syms:
                continue
            row = results.get(sym)
            m = metrics.get(sym) or {}
            sc = _safe_int(
                (m.get("early_accumulation") or {}).get("score")
                if stream_name == "early"
                else m.get("advanced_score") or getattr(row, "win_score", 0)
            )
            if sym in active:
                prev_stream = str(active[sym].get("current_stream") or "")
                if prev_stream in {"technical", "memory_hold"}:
                    promoted_to_l2_l3.append(sym)
                active[sym]["last_seen_at"] = today
                active[sym]["current_stream"] = stream_name
                active[sym]["last_score"] = sc
                active[sym]["peak_score"] = max(_safe_int(active[sym].get("peak_score"), 0), sc)
            else:
                active[sym] = {
                    "symbol": sym,
                    "sector": str(getattr(row, "sector", "Other")) if row is not None else "Other",
                    "added_at": today,
                    "last_seen_at": today,
                    "sessions_tracked": 1,
                    "origin_tag": tag_default,
                    "current_stream": stream_name,
                    "peak_score": sc,
                    "last_score": sc,
                    "entry_note": "Gom nền CK sâu 4 cổng" if stream_name == "early" else "Cơ hội hành động đa khung",
                }

    # 5. Stale cleanup for symbols no longer in L2 / L3 / L4
    currently_visible = l2_syms | l3_syms | l4_syms
    for sym in list(active.keys()):
        if sym not in currently_visible:
            active[sym]["current_stream"] = "memory_hold"
            if _safe_int(active[sym].get("sessions_tracked"), 0) > max_stale_sessions:
                active.pop(sym, None)
                expired_stale.append(sym)

    updated = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _now_vn().isoformat(timespec="seconds"),
        "last_trading_date": today,
        "active_candidates": active,
        "evicted_cooldown": evicted,
        "last_run_delta": {
            "newly_added_from_l4": sorted(newly_added_from_l4),
            "promoted_to_l2_l3": sorted(set(promoted_to_l2_l3)),
            "evicted_by_l5": evicted_by_l5,
            "expired_stale": sorted(expired_stale),
        },
    }
    if persist:
        return save_candidate_memory(updated, path=path)
    return updated


def format_dual_memory_banner(
    portfolio_mem: Mapping[str, Any] | None,
    candidate_mem: Mapping[str, Any] | None,
    budget: Mapping[str, Any] | None,
) -> list[str]:
    """Render a concise Telegram status block for Memory 1, Memory 2, and Capital Allocation."""
    pm = portfolio_mem or {}
    cm = candidate_mem or {}
    bg = budget or {}
    active_cands = cm.get("active_candidates") if isinstance(cm.get("active_candidates"), Mapping) else {}
    evicted = cm.get("evicted_cooldown") if isinstance(cm.get("evicted_cooldown"), Mapping) else {}
    delta = cm.get("last_run_delta") if isinstance(cm.get("last_run_delta"), Mapping) else {}

    new_l4 = delta.get("newly_added_from_l4") or []
    promoted = delta.get("promoted_to_l2_l3") or []
    evicted_now = delta.get("evicted_by_l5") or []

    lines = [
        "*🧠 TRẠNG THÁI 2 BỘ NHỚ & NGÂN SÁCH PHÂN BỔ VỐN*",
        (
            f"▸ *Bộ nhớ 1 (Danh mục):* `{int(pm.get('total_tracked') or 0)}` mã "
            f"(Nắm giữ `{int(pm.get('held_count') or 0)}` · Vốn đã phân bổ `~{_safe_float(pm.get('committed_nav_pct')):.0f}% NAV`)"
        ),
        (
            f"▸ *Bộ nhớ 2 (Cổ lọc tạm):* `{len(active_cands)}` mã đang theo dõi sâu (1H–1D–1W) | "
            f"Mới nạp từ L4: `{len(new_l4)}` · Thăng hạng L2/L3: `{len(promoted)}` · "
            f"Đang khóa L5: `{len(evicted)}`"
        ),
        (
            f"▸ *Hạn mức vốn theo Regime `{bg.get('regime', 'N/A')}`:* Trần CP `{_safe_float(bg.get('max_total_equity_nav_pct')):.0f}% NAV` · "
            f"Dư địa mua mới `{_safe_float(bg.get('available_new_buy_nav_pct')):.0f}% NAV` · "
            f"Tối đa 1 mã `{_safe_float(bg.get('max_single_stock_nav_pct')):.0f}% NAV`"
        ),
    ]
    if evicted_now:
        ev_txt = ", ".join(f"`{x['symbol']}` ({x['evict_reason']})" for x in evicted_now[:6] if isinstance(x, Mapping))
        if ev_txt:
            lines.append(f"🗑️ *Vừa loại khỏi Bộ nhớ 2 (vào Luồng 5):* {ev_txt}")
    return lines
