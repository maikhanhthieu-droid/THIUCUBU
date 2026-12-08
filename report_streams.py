"""Exclusive five-stream classification for THIUCUBU v4.0 Dual-Memory Pipeline.

Stream Architecture (v4.0):
- Stream 1 (PORTFOLIO): Untouched mandatory ownership & notes overlay (1A / 1B / 1C).
- Stream 2 (OPPORTUNITY): Immediate Buy/Sell execution across 1H–1D–1W with '% Vào Tiền' sizing.
- Stream 3 (EARLY): Strict 4-gate Deep-Discount + Tight Base + 1H/1D (KST/MACD/RSI) Pre-Turn + 1W Inflection.
- Stream 4 (TECHNICAL): Lightweight Watchlist Feeder (Early bottom divergence + Healthy Reaccumulation/Retest) -> Ingests into Memory 2.
- Stream 5 (STRUCTURE): Danger / Avoid & Eviction Stream (Failed Breaks + Redistribution + Top Divergence / Weakening) -> Evicts from Memory 2.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping


PORTFOLIO = "portfolio"
OPPORTUNITY = "opportunity"
EARLY = "early"
TECHNICAL = "technical"
STRUCTURE = "structure"

DISPLAY_ORDER = (PORTFOLIO, OPPORTUNITY, EARLY, TECHNICAL, STRUCTURE)

FAILED_BREAK_STATES = {
    "FAILED_BREAK_CONFIRMED",
    "FAILED_BREAK_WATCH",
}
REACCUMULATION_WATCH_STATES = {
    "REACCUMULATION",
    "HEALTHY_RETEST",
    "RECLAIMED_BREAK",
    "BREAKOUT_UNCONFIRMED",
}
STRUCTURE_ALERT_STATES = FAILED_BREAK_STATES | REACCUMULATION_WATCH_STATES


def _metric(metrics: Mapping[str, Mapping[str, Any]], symbol: str) -> Mapping[str, Any]:
    item = metrics.get(symbol, {})
    return item if isinstance(item, Mapping) else {}


def _advanced(result: Any, metrics: Mapping[str, Mapping[str, Any]]) -> int:
    return int(_metric(metrics, str(result.symbol)).get("advanced_score", getattr(result, "win_score", 0)) or 0)


def _structure(result: Any, metrics: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any]:
    item = _metric(metrics, str(result.symbol)).get("market_structure", {})
    return item if isinstance(item, Mapping) else {}


def stream_score(stream: str, result: Any, metrics: Mapping[str, Mapping[str, Any]]) -> int:
    item = _metric(metrics, str(result.symbol))
    if stream == EARLY:
        early = item.get("early_accumulation") or {}
        if early.get("elite_evaluated"):
            return int(early.get("elite_score", early.get("score", 0)) or 0)
        return int(early.get("score", 0) or 0)
    if stream == TECHNICAL:
        tech_sc = int((item.get("technical_watch") or {}).get("score", 0) or 0)
        return tech_sc if tech_sc > 0 else _advanced(result, metrics)
    if stream == OPPORTUNITY:
        return max(
            _advanced(result, metrics),
            int(getattr(result, "position_score", 0) or 0),
            int(getattr(result, "trade_score", 0) or 0),
        )
    return _advanced(result, metrics)


def _is_stream3_qualified(early: Mapping[str, Any]) -> bool:
    if early.get("elite_evaluated"):
        return bool(early.get("elite_eligible"))
    return bool(early.get("eligible"))


def classify_streams(
    results: Mapping[str, Any],
    metrics: Mapping[str, Mapping[str, Any]],
    watch_items: Mapping[str, Mapping[str, Any]],
    *,
    tracked_memory_symbols: Iterable[str] | None = None,
) -> dict[str, list[Any]]:
    """Assign every displayed stock to at most one primary report stream."""

    streams: dict[str, list[Any]] = {key: [] for key in DISPLAY_ORDER}
    portfolio_symbols = {str(symbol).upper() for symbol in watch_items}
    tracked_set = {str(s).upper() for s in (tracked_memory_symbols or [])}

    # Stream 1: Portfolio always wins (100% unchanged)
    for symbol in portfolio_symbols:
        result = results.get(symbol)
        if result is not None and symbol != "VNINDEX":
            streams[PORTFOLIO].append(result)

    for symbol, result in results.items():
        normalized = str(symbol).upper()
        if normalized == "VNINDEX" or normalized in portfolio_symbols:
            continue
        item = _metric(metrics, normalized)
        structure = _structure(result, metrics)
        breakout = structure.get("breakout") if isinstance(structure.get("breakout"), Mapping) else {}
        breakout_state = str(breakout.get("state") or getattr(result, "breakout_state", "NO_DATA"))
        overall = str(structure.get("overall_state") or getattr(result, "market_state", "NO_DATA"))
        early = item.get("early_accumulation") if isinstance(item.get("early_accumulation"), Mapping) else {}
        technical = item.get("technical_watch") if isinstance(item.get("technical_watch"), Mapping) else {}
        redist = item.get("redistribution") if isinstance(item.get("redistribution"), Mapping) else {}
        inst = item.get("institutional_audit") if isinstance(item.get("institutional_audit"), Mapping) else {}
        advanced = _advanced(result, metrics)
        position = int(getattr(result, "position_score", 0) or 0)

        is_failed_break = bool(getattr(result, "failed_break", False) or breakout_state in FAILED_BREAK_STATES)
        is_top_risk = bool(technical.get("risk_watch") and technical.get("risk_dominant", True))
        is_redistribution = bool(
            redist.get("is_redistribution")
            or (
                normalized in tracked_set
                and (overall == "DISTRIBUTION" or bool(inst.get("climax_exhaustion")))
            )
        )
        is_reaccum_watch = bool(breakout_state in REACCUMULATION_WATCH_STATES)

        # Stream 5: Danger / Avoid & Evict from Memory 2 (Failed break, Redistribution, Top divergence/weakening)
        if is_failed_break or is_redistribution or is_top_risk:
            streams[STRUCTURE].append(result)
        # Stream 4 (Part A): Healthy Reaccumulation / Retest goes into lightweight Watchlist Feeder
        elif is_reaccum_watch:
            streams[TECHNICAL].append(result)
        # Stream 2: Immediate Buy/Sell Opportunity across 1H–1D–1W
        elif (
            overall == "OPPORTUNITY"
            or (overall == "ACCUMULATION" and max(position, advanced) >= 55)
            or (advanced >= 72 and overall not in {"DISTRIBUTION", "NO_DATA"})
        ):
            streams[OPPORTUNITY].append(result)
        # Stream 3: Strict 4-Gate Deep-Discount + Base + 1H/1D Pre-Turn + 1W Inflection
        elif _is_stream3_qualified(early):
            streams[EARLY].append(result)
        # Stream 4 (Part B): Early bottom divergence or loose E1/E2 setups demoted for light tracking in Memory 2
        elif bool(technical.get("watch")) or early.get("elite_tier") == "DEMOTE_TO_L4":
            streams[TECHNICAL].append(result)

    for stream, rows in streams.items():
        rows.sort(
            key=lambda row: (
                stream_score(stream, row, metrics),
                int(getattr(row, "win_score", 0) or 0),
                str(getattr(row, "symbol", "")),
            ),
            reverse=True,
        )
    return streams


def symbol_summary(
    stream: str,
    rows: list[Any],
    metrics: Mapping[str, Mapping[str, Any]],
    *,
    extra_symbols: list[str] | None = None,
    limit: int = 30,
) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for row in rows:
        symbol = str(getattr(row, "symbol", "")).upper()
        seen.add(symbol)
        score = stream_score(stream, row, metrics)
        if stream == EARLY:
            early = _metric(metrics, symbol).get("early_accumulation") or {}
            tier = str(early.get("elite_tier") if early.get("elite_eligible") else early.get("stage", "E2"))
            sizing = _metric(metrics, symbol).get("entry_sizing") or {}
            fill = int(sizing.get("position_fill_pct") or 0)
            fill_txt = f"/{fill}%vốn" if fill > 0 else ""
            parts.append(f"`{symbol}` {tier}-{score}{fill_txt}")
        elif stream == OPPORTUNITY:
            sizing = _metric(metrics, symbol).get("entry_sizing") or {}
            fill = int(sizing.get("position_fill_pct") or 0)
            fill_txt = f" ({fill}%)" if fill > 0 else ""
            parts.append(f"`{symbol}` {score}{fill_txt}")
        elif stream == TECHNICAL:
            st = _structure(row, metrics)
            b_state = str((st.get("breakout") or {}).get("state") or getattr(row, "breakout_state", ""))
            if b_state in REACCUMULATION_WATCH_STATES:
                parts.append(f"`{symbol}` TáiTL")
            else:
                technical = _metric(metrics, symbol).get("technical_watch") or {}
                pre = str(technical.get("pre_label") or "ĐáySớm")
                if pre == "NONE":
                    pre = "ĐáySớm"
                parts.append(f"`{symbol}` {pre}")
        else:
            parts.append(f"`{symbol}` {score}")
    for symbol in extra_symbols or []:
        normalized = str(symbol).upper()
        if normalized not in seen:
            parts.append(f"`{normalized}` NO_DATA")
            seen.add(normalized)
    if not parts:
        return "không có"
    hidden = max(0, len(parts) - limit)
    text = ", ".join(parts[:limit])
    return f"{text}, +{hidden} mã" if hidden else text


def primary_stream_map(streams: Mapping[str, list[Any]]) -> dict[str, str]:
    return {
        str(getattr(row, "symbol", "")).upper(): stream
        for stream, rows in streams.items()
        for row in rows
    }


def classify_substreams(
    streams: Mapping[str, list[Any]],
    metrics: Mapping[str, Mapping[str, Any]],
    watch_items: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, list[Any]]:
    """Split the 5 top-level streams into clear action sub-lanes (preserving legacy keys for compatibility)."""
    watches = watch_items or {}
    sub: dict[str, list[Any]] = {
        "portfolio_sell_alert": [],
        "portfolio_buy_more": [],
        "portfolio_hold": [],
        "opportunity_swing_breakout": [],
        "opportunity_accumulate_base": [],
        "opportunity_gate_watch": [],
        "opportunity_take_profit_watch": [],
        "technical_reaccumulation": [],
        "technical_bottom_watch": [],
        "technical_top_risk": [],
        "structure_healthy_retest": [],
        "structure_failed_break": [],
        "structure_redistribution": [],
        "structure_top_risk": [],
    }

    # Stream 1 sub-lanes (100% unchanged)
    for row in streams.get(PORTFOLIO, []):
        sym = str(getattr(row, "symbol", "")).upper()
        w_cfg = watches.get(sym, {}) if isinstance(watches.get(sym), Mapping) else {}
        sell_th = int(w_cfg.get("sell_score", 45) or 45)
        buy_th = int(w_cfg.get("buy_more_score", 78) or 78)
        m = _metric(metrics, sym)
        adv = _advanced(row, metrics)
        st = _structure(row, metrics)
        b_state = str((st.get("breakout") or {}).get("state") or getattr(row, "breakout_state", ""))
        m_state = str(st.get("overall_state") or getattr(row, "market_state", ""))
        t_state = str((m.get("trade") or {}).get("trailing_state") or "SAFE")
        if (
            getattr(row, "failed_break", False)
            or b_state in FAILED_BREAK_STATES
            or m_state == "DISTRIBUTION"
            or int(getattr(row, "win_score", 0)) < sell_th
            or t_state == "BROKEN"
        ):
            sub["portfolio_sell_alert"].append(row)
        elif adv >= buy_th and not getattr(row, "failed_break", False):
            sub["portfolio_buy_more"].append(row)
        else:
            sub["portfolio_hold"].append(row)

    # Stream 2 sub-lanes
    for row in streams.get(OPPORTUNITY, []):
        sym = str(getattr(row, "symbol", "")).upper()
        m = _metric(metrics, sym)
        gate = m.get("gate") if isinstance(m.get("gate"), Mapping) else {}
        accel = m.get("breakout_acceleration") if isinstance(m.get("breakout_acceleration"), Mapping) else {}
        mtf = m.get("mtf_confluence") if isinstance(m.get("mtf_confluence"), Mapping) else {}
        gate_blocked = bool(gate and gate.get("allowed") is False)
        trade_sc = int(getattr(row, "trade_score", 0) or 0)
        pos_sc = int(getattr(row, "position_score", 0) or 0)
        is_swing = bool(
            accel.get("strict_conviction")
            or mtf.get("hourly_state") == "1H_BULL_TRIGGER"
            or (getattr(row, "near_break", False) and trade_sc >= pos_sc - 2 and trade_sc >= 75)
        )
        if gate_blocked:
            sub["opportunity_gate_watch"].append(row)
        elif mtf.get("hourly_state") == "1H_EXHAUSTION_SELL":
            sub["opportunity_take_profit_watch"].append(row)
        elif is_swing:
            sub["opportunity_swing_breakout"].append(row)
        else:
            sub["opportunity_accumulate_base"].append(row)

    # Stream 4 sub-lanes (Reaccumulation/Retest + Early Bottom Watch)
    for row in streams.get(TECHNICAL, []):
        sym = str(getattr(row, "symbol", "")).upper()
        st = _structure(row, metrics)
        b_state = str((st.get("breakout") or {}).get("state") or getattr(row, "breakout_state", ""))
        if b_state in REACCUMULATION_WATCH_STATES:
            sub["technical_reaccumulation"].append(row)
            sub["structure_healthy_retest"].append(row)  # Backward-compatible alias
        else:
            sub["technical_bottom_watch"].append(row)

    # Stream 5 sub-lanes (Failed Break + Redistribution + Top Risk / Weakening)
    for row in streams.get(STRUCTURE, []):
        sym = str(getattr(row, "symbol", "")).upper()
        m = _metric(metrics, sym)
        st = _structure(row, metrics)
        b_state = str((st.get("breakout") or {}).get("state") or getattr(row, "breakout_state", ""))
        redist = m.get("redistribution") if isinstance(m.get("redistribution"), Mapping) else {}
        tech = m.get("technical_watch") if isinstance(m.get("technical_watch"), Mapping) else {}
        if getattr(row, "failed_break", False) or b_state in FAILED_BREAK_STATES:
            sub["structure_failed_break"].append(row)
        elif redist.get("is_redistribution") or str(st.get("overall_state")) == "DISTRIBUTION":
            sub["structure_redistribution"].append(row)
        elif tech.get("risk_watch"):
            sub["structure_top_risk"].append(row)
            sub["technical_top_risk"].append(row)  # Backward-compatible alias
        else:
            sub["structure_redistribution"].append(row)

    return sub


def serialize_streams(
    streams: Mapping[str, list[Any]],
    metrics: Mapping[str, Mapping[str, Any]],
    *,
    portfolio_symbols: list[str] | None = None,
    watch_items: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a stable machine-readable view for downstream projects & MCP Server v4.0."""

    payload: dict[str, list[dict[str, Any]]] = {}
    for stream in DISPLAY_ORDER:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for result in streams.get(stream, []):
            symbol = str(getattr(result, "symbol", "")).upper()
            m = _metric(metrics, symbol)
            item: dict[str, Any] = {
                "symbol": symbol,
                "rank_score": stream_score(stream, result, metrics),
            }
            if stream in {OPPORTUNITY, EARLY}:
                sizing = m.get("entry_sizing") or {}
                mtf = m.get("mtf_confluence") or {}
                item["position_fill_pct"] = sizing.get("position_fill_pct")
                item["position_fill_label"] = sizing.get("position_fill_label")
                item["recommended_nav_pct"] = sizing.get("recommended_nav_pct")
                item["execution_action"] = sizing.get("execution_action")
                item["mtf_summary"] = mtf.get("summary_vi")
            if stream == EARLY:
                early = m.get("early_accumulation") or {}
                item["stage"] = early.get("elite_tier") if early.get("elite_eligible") else early.get("stage")
                item["pre_label"] = early.get("pre_label")
                item["trigger_price"] = early.get("trigger_price")
                item["invalidation_price"] = early.get("invalidation_price")
            elif stream == TECHNICAL:
                technical = m.get("technical_watch") or {}
                st = _structure(result, metrics)
                b_state = str((st.get("breakout") or {}).get("state") or getattr(result, "breakout_state", ""))
                item["watch_category"] = "REACCUMULATION" if b_state in REACCUMULATION_WATCH_STATES else "EARLY_BOTTOM"
                item["stage"] = technical.get("stage")
                item["pre_label"] = technical.get("pre_label")
                item["trigger_price"] = technical.get("trigger_price")
                item["invalidation_price"] = technical.get("invalidation_price")
            rows.append(item)
            seen.add(symbol)
        if stream == PORTFOLIO:
            for symbol in portfolio_symbols or []:
                normalized = str(symbol).upper()
                if normalized not in seen:
                    rows.append({"symbol": normalized, "rank_score": None, "data_status": "NO_DATA"})
        payload[stream] = rows
    sub = classify_substreams(streams, metrics, watch_items)
    serialized_sub = {
        lane: [str(getattr(r, "symbol", "")).upper() for r in lane_rows]
        for lane, lane_rows in sub.items()
    }
    return {
        "schema_version": "thieucubu.five_streams.v1",
        "stream_engine_version": "v4.0_dual_memory_mtf",
        "display_order": list(DISPLAY_ORDER),
        "streams": payload,
        "substreams": serialized_sub,
    }
