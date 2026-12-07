"""Exclusive five-stream classification for the human-facing session report."""

from __future__ import annotations

from typing import Any, Mapping


PORTFOLIO = "portfolio"
OPPORTUNITY = "opportunity"
EARLY = "early"
TECHNICAL = "technical"
STRUCTURE = "structure"

DISPLAY_ORDER = (PORTFOLIO, OPPORTUNITY, EARLY, TECHNICAL, STRUCTURE)
STRUCTURE_ALERT_STATES = {
    "FAILED_BREAK_CONFIRMED",
    "FAILED_BREAK_WATCH",
    "REACCUMULATION",
    "HEALTHY_RETEST",
    "RECLAIMED_BREAK",
    "BREAKOUT_UNCONFIRMED",
}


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
        return int((item.get("early_accumulation") or {}).get("score", 0) or 0)
    if stream == TECHNICAL:
        return int((item.get("technical_watch") or {}).get("score", 0) or 0)
    if stream == OPPORTUNITY:
        return max(
            _advanced(result, metrics),
            int(getattr(result, "position_score", 0) or 0),
            int(getattr(result, "trade_score", 0) or 0),
        )
    return _advanced(result, metrics)


def classify_streams(
    results: Mapping[str, Any],
    metrics: Mapping[str, Mapping[str, Any]],
    watch_items: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[Any]]:
    """Assign every displayed stock to at most one primary report stream.

    Portfolio is an ownership overlay and always wins.  For remaining symbols,
    explicit break/retest diagnostics win over opportunity scoring so a failed
    structure cannot be presented as a fresh buy candidate.
    """

    streams: dict[str, list[Any]] = {key: [] for key in DISPLAY_ORDER}
    portfolio_symbols = {str(symbol).upper() for symbol in watch_items}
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
        advanced = _advanced(result, metrics)
        position = int(getattr(result, "position_score", 0) or 0)

        if getattr(result, "failed_break", False) or breakout_state in STRUCTURE_ALERT_STATES:
            streams[STRUCTURE].append(result)
        elif bool(technical.get("risk_watch")) and technical.get("risk_dominant", True):
            streams[TECHNICAL].append(result)
        elif (
            overall == "OPPORTUNITY"
            or (overall == "ACCUMULATION" and max(position, advanced) >= 55)
            or (advanced >= 72 and overall not in {"DISTRIBUTION", "NO_DATA"})
        ):
            streams[OPPORTUNITY].append(result)
        elif bool(early.get("eligible")):
            streams[EARLY].append(result)
        elif bool(technical.get("watch")):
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
            stage = str(early.get("stage", "E1"))
            pre = str(early.get("pre_label") or "NONE")
            suffix = f"/{pre}" if pre != "NONE" else ""
            parts.append(f"`{symbol}` {stage}-{score}{suffix}")
        elif stream == TECHNICAL:
            technical = _metric(metrics, symbol).get("technical_watch") or {}
            pre = str(technical.get("pre_label") or "NONE")
            if pre == "NONE":
                pre = str(technical.get("risk_label") or "NONE")
            suffix = f"/{pre}" if pre != "NONE" else ""
            parts.append(f"`{symbol}` T-{score}{suffix}")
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
    """Split the 5 top-level streams into unambiguous action sub-lanes.

    Separates Swing Breakouts (2A) from Base Accumulation (2B) and Gate-Blocked
    setups (2C), Portfolio Urgent Sells (1A) from Add-More (1B) and Hold (1C),
    and Healthy Retests (5A) from Confirmed/Watch Failed Breaks (5B).
    """
    watches = watch_items or {}
    sub: dict[str, list[Any]] = {
        "portfolio_sell_alert": [],
        "portfolio_buy_more": [],
        "portfolio_hold": [],
        "opportunity_swing_breakout": [],
        "opportunity_accumulate_base": [],
        "opportunity_gate_watch": [],
        "technical_bottom_watch": [],
        "technical_top_risk": [],
        "structure_healthy_retest": [],
        "structure_failed_break": [],
    }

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
            or b_state in {"FAILED_BREAK_CONFIRMED", "FAILED_BREAK_WATCH"}
            or m_state == "DISTRIBUTION"
            or int(getattr(row, "win_score", 0)) < sell_th
            or t_state == "BROKEN"
        ):
            sub["portfolio_sell_alert"].append(row)
        elif adv >= buy_th and not getattr(row, "failed_break", False):
            sub["portfolio_buy_more"].append(row)
        else:
            sub["portfolio_hold"].append(row)

    for row in streams.get(OPPORTUNITY, []):
        sym = str(getattr(row, "symbol", "")).upper()
        m = _metric(metrics, sym)
        gate = m.get("gate") if isinstance(m.get("gate"), Mapping) else {}
        accel = m.get("breakout_acceleration") if isinstance(m.get("breakout_acceleration"), Mapping) else {}
        gate_blocked = bool(gate and gate.get("allowed") is False)
        trade_sc = int(getattr(row, "trade_score", 0) or 0)
        pos_sc = int(getattr(row, "position_score", 0) or 0)
        is_swing = bool(
            accel.get("strict_conviction")
            or (getattr(row, "near_break", False) and trade_sc >= pos_sc - 2 and trade_sc >= 75)
        )
        if gate_blocked:
            sub["opportunity_gate_watch"].append(row)
        elif is_swing:
            sub["opportunity_swing_breakout"].append(row)
        else:
            sub["opportunity_accumulate_base"].append(row)

    for row in streams.get(TECHNICAL, []):
        sym = str(getattr(row, "symbol", "")).upper()
        tech = _metric(metrics, sym).get("technical_watch") or {}
        if tech.get("risk_watch") and tech.get("risk_dominant", True):
            sub["technical_top_risk"].append(row)
        else:
            sub["technical_bottom_watch"].append(row)

    for row in streams.get(STRUCTURE, []):
        sym = str(getattr(row, "symbol", "")).upper()
        st = _structure(row, metrics)
        b_state = str((st.get("breakout") or {}).get("state") or getattr(row, "breakout_state", ""))
        if getattr(row, "failed_break", False) or b_state in {"FAILED_BREAK_CONFIRMED", "FAILED_BREAK_WATCH"}:
            sub["structure_failed_break"].append(row)
        else:
            sub["structure_healthy_retest"].append(row)

    return sub


def serialize_streams(
    streams: Mapping[str, list[Any]],
    metrics: Mapping[str, Mapping[str, Any]],
    *,
    portfolio_symbols: list[str] | None = None,
    watch_items: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a stable machine-readable view for downstream projects."""

    payload: dict[str, list[dict[str, Any]]] = {}
    for stream in DISPLAY_ORDER:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for result in streams.get(stream, []):
            symbol = str(getattr(result, "symbol", "")).upper()
            item: dict[str, Any] = {
                "symbol": symbol,
                "rank_score": stream_score(stream, result, metrics),
            }
            if stream == EARLY:
                early = _metric(metrics, symbol).get("early_accumulation") or {}
                item["stage"] = early.get("stage")
                item["pre_label"] = early.get("pre_label")
                item["trigger_price"] = early.get("trigger_price")
                item["invalidation_price"] = early.get("invalidation_price")
            elif stream == TECHNICAL:
                technical = _metric(metrics, symbol).get("technical_watch") or {}
                item["stage"] = technical.get("stage")
                item["pre_label"] = technical.get("pre_label")
                item["risk_label"] = technical.get("risk_label")
                item["bottom_count"] = technical.get("bottom_count")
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
        "display_order": list(DISPLAY_ORDER),
        "streams": payload,
        "sub_streams": serialized_sub,
    }
