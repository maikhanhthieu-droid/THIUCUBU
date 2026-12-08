#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import asdict
from datetime import datetime
from typing import Any

import broker_intel
import fetcher
import filter_feed
import macro_catalyst
import market_breadth
import market_intel as intel
import market_probe
import market_strategy
import memory_engine
import regime_gate
import report_streams
import run_journal
import scan
import scan_safe
import sector_rotation
import session_scan as sess
import source_router
import state_manager
import state_transition
import technical_features
import telegram_format as tf

logger = logging.getLogger("thieucutoo.session_plus")
_STATE: dict[str, Any] = {
    "started_at": time.time(),
    "results": {},
    "metrics": {},
    "regime": {},
    "breadth": {},
    "systemic": {},
    "sector_rotation": {},
    "rotation": [],
    "portfolio_risk": {},
    "strict_picks": [],
    "stage_timings": {},
}
_old_save_session_outputs = sess.save_session_outputs


scan_safe.fetch_ohlcv_safe = intel.fetch_ohlcv_safe
scan.fetch_ohlcv = intel.fetch_ohlcv_safe


def adv_score(result: scan.ScanResult, metrics: dict[str, dict[str, Any]]) -> int:
    return int(metrics.get(result.symbol, {}).get("advanced_score", result.win_score))


def unique_results(
    rows: list[scan.ScanResult], seen: set[str], limit: int
) -> list[scan.ScanResult]:
    selected: list[scan.ScanResult] = []
    for row in rows:
        if row.symbol in seen:
            continue
        selected.append(row)
        seen.add(row.symbol)
        if len(selected) >= limit:
            break
    return selected


def with_intel(card: str, metrics: dict[str, Any] | None) -> str:
    extra = intel.format_advanced_lines(metrics)
    if not extra:
        return card
    return card.rstrip() + "\n" + "\n".join(extra) + "\n"


def market_status(market: scan.ScanResult | None, regime: dict[str, Any] | None = None) -> str:
    if market is None:
        return tf.format_market_card(None, "")
    name = str((regime or {}).get("regime", ""))
    if name == "BEAR" or market.failed_break or market.win_score < 45:
        state = "RISK OFF"
    elif name == "BULL":
        state = "RISK ON / BULL"
    elif market.win_score >= 68 and market.obv_up and market.mfi >= 50:
        state = "RISK ON"
    elif market.win_score >= 55:
        state = "NEUTRAL / CHO XAC NHAN"
    else:
        state = "YEU / THAN TRONG"
    return tf.format_market_card(market, state)


def portfolio_lines(results: dict[str, scan.ScanResult], watch_items: dict[str, dict[str, Any]], metrics: dict[str, dict[str, Any]]) -> list[str]:
    if not watch_items:
        return ["Danh mục/Ghi chú: chưa có mã trong `data/portfolio.json` hoặc `data/notes.json`."]
    urgent_lines: list[str] = []
    add_lines: list[str] = []
    hold_lines: list[str] = []
    for symbol, item in watch_items.items():
        result = results.get(symbol)
        note = str(item.get("note", "")).strip()
        if result is None:
            hold_lines.append(f"`{symbol}` CHƯA CÓ DỮ LIỆU | {note}")
            continue
        buy_more = int(item.get("buy_more_score", 78))
        sell = int(item.get("sell_score", 45))
        score = adv_score(result, metrics)
        structure = metrics.get(symbol, {}).get("market_structure", {})
        break_state = structure.get("breakout", {}).get("state")
        market_state = structure.get("overall_state")
        if result.failed_break or break_state == "FAILED_BREAK_CONFIRMED" or market_state == "DISTRIBUTION" or result.win_score < sell:
            action = "🚨 CẮT LỖ / HẠ TỶ TRỌNG"
            bucket = urgent_lines
        elif break_state == "FAILED_BREAK_WATCH":
            action = "⚠️ BREAK XỊT / CHỜ XÁC NHẬN"
            bucket = urgent_lines
        elif break_state == "REACCUMULATION":
            action = "🔄 NGHI TÁI TÍCH LŨY / CHỜ RECLAIM"
            bucket = hold_lines
        elif score >= buy_more and result.near_break and not result.failed_break:
            action = "🟢 TÍN HIỆU ĐẸP / CANH MUA GIA TĂNG"
            bucket = add_lines
        elif score >= buy_more:
            action = "🟢 ĐIỂM TỐT / THEO DÕI GIA TĂNG"
            bucket = add_lines
        elif score >= 62 and result.obv_up:
            action = "🛡️ NẮM GIỮ TÍCH CỰC"
            bucket = hold_lines
        else:
            action = "🛡️ NẮM GIỮ / QUAN SÁT"
            bucket = hold_lines
        bucket.append(with_intel(tf.format_stock_card(result, action=action, note=note), metrics.get(symbol)))

    lines: list[str] = []
    if urgent_lines:
        lines.append("*▸ 1A. 🚨 CẢNH BÁO RỦI RO / CẦN HẠ TỶ TRỌNG:*")
        lines.extend(urgent_lines)
    if add_lines:
        lines.append("*▸ 1B. 🟢 ĐẠT CHUẨN CANH GIA TĂNG:*")
        lines.extend(add_lines)
    if hold_lines:
        lines.append("*▸ 1C. 🛡️ NẮM GIỮ & QUAN SÁT:*")
        lines.extend(hold_lines)
    return lines


def projection_line(result: scan.ScanResult, mode: str, metrics: dict[str, dict[str, Any]]) -> str:
    score = adv_score(result, metrics)
    if result.failed_break:
        action = "NE FAILED BREAK"
    elif score >= 82 and result.near_break and result.obv_up:
        action = "CANH MUA NGAY NEU GIU NEN"
    elif score >= 74:
        action = "CANH MUA TUNG PHAN"
    elif result.near_break and score >= 62:
        action = "CANH BREAK"
    else:
        action = "WATCH"
    timing = "sau 14h uu tien du lieu moi" if sess.base_mode(mode) == "afternoon" else "cho xac nhan sau moc phien"
    return with_intel(tf.format_stock_card(result, action=action, timing=timing), metrics.get(result.symbol))


def opportunity_action(result: scan.ScanResult, metrics: dict[str, dict[str, Any]]) -> str:
    item = metrics.get(result.symbol, {})
    gate = item.get("gate", {})
    if gate and not gate.get("allowed", True):
        return f"CÓ CƠ HỘI NHƯNG CHƯA MUA / {tf.clean_text(gate.get('reason'))}"
    structure = item.get("market_structure", {})
    state = str(structure.get("overall_state") or result.market_state)
    if state == "OPPORTUNITY" and result.near_break:
        return "CƠ HỘI / CANH MUA TỪNG PHẦN"
    if state == "OPPORTUNITY":
        return "CƠ HỘI / CHỜ ĐIỂM MUA"
    return "TÍCH LŨY / ƯU TIÊN THEO DÕI"


def early_accumulation_card(result: scan.ScanResult, metrics: dict[str, dict[str, Any]]) -> str:
    m = metrics.get(result.symbol, {})
    early = m.get("early_accumulation", {})
    sizing = m.get("entry_sizing", {}) if isinstance(m.get("entry_sizing"), dict) else {}
    tier = str(early.get("elite_tier") if early.get("elite_eligible") else early.get("stage") or "E2")
    pre_label = str(early.get("pre_label") or "NONE")
    pre_text = f" | PRE: {pre_label}" if pre_label != "NONE" else ""
    score = int(early.get("elite_score") if early.get("elite_eligible") else early.get("score") or 0)
    confidence = int(early.get("confidence") or 0)
    kst_1d = early.get("kst_1d") if isinstance(early.get("kst_1d"), dict) else {}
    kst_txt = f" | KST {kst_1d.get('state', 'n/a')}" if kst_1d.get("available") else ""
    signals = "; ".join(tf.clean_text(item) for item in early.get("signals", [])[:5]) or "đang thu thập bằng chứng"
    fill_lbl = str(sizing.get("position_fill_label") or tf.clean_text(early.get("action")).upper())
    nav_pct = float(sizing.get("recommended_nav_pct") or 0.0)
    nav_txt = f" (~{nav_pct:.1f}% NAV)" if nav_pct > 0 else ""
    return "\n".join(
        [
            f"`{result.symbol}` *{tier} · {score}/97*  {tf.clean_text(early.get('label')).upper()}{pre_text}",
            f"Giá {tf.format_price(result.close)} | CK sâu {result.discount_pct:.1f}% | Vol5/20 {float(early.get('vol_5_20') or 0):.2f}x | RSI {result.rsi:.0f}{kst_txt} | Tin cậy {confidence}%",
            f"Đồng thuận 4 cổng: {signals}",
            f"💰 *Vào tiền:* {fill_lbl}{nav_txt} | Kích hoạt gia tăng {tf.format_price(early.get('trigger_price'))} | Vô hiệu {tf.format_price(early.get('invalidation_price'))}",
        ]
    )


def format_stream4_lightweight(
    rows: list[scan.ScanResult],
    sub: dict[str, list[scan.ScanResult]],
    metrics: dict[str, dict[str, Any]],
) -> list[str]:
    """Stream 4: Ultra-compact watchlist feeder (Reaccumulation + Early Bottom) without heavy cards."""
    if not rows:
        return ["Không có mã theo dõi sớm hay tái tích lũy mới."]
    lines: list[str] = [
        "_Chưa cần mua vội — Hệ thống chỉ ghi nhận gọn và tự động NẠP VÀO BỘ NHỚ 2 để phiên tới Luồng 2 & 3 soi sâu 1H–1D–1W._"
    ]
    reaccum_rows = sub.get("technical_reaccumulation") or []
    bottom_rows = sub.get("technical_bottom_watch") or []
    if reaccum_rows:
        bits = [
            f"`{r.symbol}` ({tf.format_price(r.close)})"
            for r in reaccum_rows[:18]
        ]
        extra = f" +{len(reaccum_rows) - 18} mã" if len(reaccum_rows) > 18 else ""
        lines.append("▸ 🔄 *Đang tái tích lũy / Retest lành mạnh:* " + ", ".join(bits) + extra)
    if bottom_rows:
        bits = []
        for r in bottom_rows[:18]:
            tw = metrics.get(r.symbol, {}).get("technical_watch") or {}
            lbl = str(tw.get("pre_label") or "ĐáySớm")
            if lbl == "NONE":
                lbl = "ĐáySớm"
            bits.append(f"`{r.symbol}` ({tf.format_price(r.close)} · {lbl})")
        extra = f" +{len(bottom_rows) - 18} mã" if len(bottom_rows) > 18 else ""
        lines.append("▸ 🟢 *Tín hiệu tạo đáy / Phân kỳ sớm:* " + ", ".join(bits) + extra)
    return lines


def format_stream5_danger_and_eviction(
    rows: list[scan.ScanResult],
    sub: dict[str, list[scan.ScanResult]],
    metrics: dict[str, dict[str, Any]],
    candidate_mem: dict[str, Any] | None = None,
) -> list[str]:
    """Stream 5: Avoid list (Redistribution, Top Risk / Weakening, Failed Break) & Memory 2 eviction log."""
    evicted_now = ((candidate_mem or {}).get("last_run_delta") or {}).get("evicted_by_l5") or []
    if not rows and not evicted_now:
        return ["Không có cổ phiếu cảnh báo tái phân phối, suy yếu đỉnh hay break xịt."]

    lines: list[str] = []
    if evicted_now:
        lines.append("*▸ 🗑️ VỪA XÓA KHỎI BỘ NHỚ 2 (Từng ở Luồng 2/3/4 nay chuyển xấu — Khóa 5 phiên):*")
        for item in evicted_now[:10]:
            lines.append(
                f"🛑 `{item['symbol']}` (Giá {tf.format_price(item.get('evicted_price'))} · trước ở `{item.get('previous_stream')}`) "
                f"→ *{item.get('evict_reason')}*"
            )

    redist_rows = sub.get("structure_redistribution") or []
    top_rows = sub.get("structure_top_risk") or []
    fail_rows = sub.get("structure_failed_break") or []

    if redist_rows:
        bits = [
            f"`{r.symbol}` ({(metrics.get(r.symbol, {}).get('redistribution') or {}).get('label') or 'Tái phân phối'})"
            for r in redist_rows[:10]
        ]
        lines.append("*▸ 🔴 TÁI PHÂN PHỐI / GÃY NỀN CẦN NÉ:* " + ", ".join(bits))
    if top_rows:
        bits = [
            f"`{r.symbol}` ({(metrics.get(r.symbol, {}).get('technical_watch') or {}).get('risk_label') or 'Suy yếu vùng đỉnh'})"
            for r in top_rows[:10]
        ]
        lines.append("*▸ ⚠️ SẮP SUY YẾU / PHÂN KỲ ĐỈNH ÂM:* " + ", ".join(bits))
    if fail_rows:
        lines.append("*▸ 🛑 BREAK XỊT CẦN NÉ MUA MỚI:*")
        lines.extend(intel.format_breakout_watch(x, metrics.get(x.symbol)) for x in fail_rows[:10])
    return lines


def five_stream_summary(
    streams: dict[str, list[scan.ScanResult]],
    metrics: dict[str, dict[str, Any]],
    watch_items: dict[str, dict[str, Any]],
) -> list[str]:
    sub = report_streams.classify_substreams(streams, metrics, watch_items)
    labels = {
        report_streams.PORTFOLIO: "💼 1. DANH MỤC (BỘ NHỚ 1)",
        report_streams.OPPORTUNITY: "🎯 2. CANH MUA/BÁN NGAY (1H–1D–1W)",
        report_streams.EARLY: "🌱 3. GOM NỀN CK SÂU TINH HOA (4 CỔNG)",
        report_streams.TECHNICAL: "📡 4. THEO DÕI NHẸ & TÁI TL (NẠP BỘ NHỚ 2)",
        report_streams.STRUCTURE: "🛑 5. CẦN NÉ: TÁI PP · SUY YẾU · BREAK XỊT",
    }
    lines = ["*━━━ TÓM TẮT 5 LUỒNG & 2 BỘ NHỚ (THIUCUBU v4.0) ━━━*"]
    for stream in report_streams.DISPLAY_ORDER:
        extras = list(watch_items) if stream == report_streams.PORTFOLIO else None
        summary = report_streams.symbol_summary(stream, streams[stream], metrics, extra_symbols=extras)
        lines.append(f"*{labels[stream]}:* {summary}")
        if stream == report_streams.OPPORTUNITY and streams[stream]:
            s_brk = len(sub["opportunity_swing_breakout"])
            s_acc = len(sub["opportunity_accumulate_base"])
            s_tp = len(sub.get("opportunity_take_profit_watch") or [])
            s_blk = len(sub["opportunity_gate_watch"])
            lines.append(
                f"   ↳ _Tách nhánh:_ 🚀 Mua ngay `{s_brk}` · 💎 Gom nền `{s_acc}` · ⚠️ 1H nóng/Canh chốt `{s_tp}` · ⏳ Chờ cổng `{s_blk}`"
            )
        elif stream == report_streams.TECHNICAL and streams[stream]:
            s_re = len(sub.get("technical_reaccumulation") or [])
            s_bt = len(sub.get("technical_bottom_watch") or [])
            lines.append(f"   ↳ _Nạp Bộ nhớ 2:_ 🔄 Tái tích lũy `{s_re}` · 🟢 Tạo đáy sớm `{s_bt}`")
        elif stream == report_streams.STRUCTURE and streams[stream]:
            s_rd = len(sub.get("structure_redistribution") or [])
            s_tp = len(sub.get("structure_top_risk") or [])
            s_fl = len(sub.get("structure_failed_break") or [])
            lines.append(f"   ↳ _Loại khỏi Bộ nhớ 2:_ 🔴 Tái PP `{s_rd}` · ⚠️ Suy yếu đỉnh `{s_tp}` · 🛑 Break xịt `{s_fl}`")
    return lines


def pulse_day_summary(limit: int = 20) -> str:
    events = sess.intraday_pulse_day_events(limit=limit)
    if not events:
        return "Không có mã Pulse vượt ngưỡng trong ngày."
    labels: list[str] = []
    for item in events:
        direction = str(item.get("direction") or "NEUTRAL").upper()
        arrow = "↑" if direction == "UP" else "↓" if direction == "DOWN" else "•"
        labels.append(f"`{item['symbol']}` {arrow}{int(item.get('score') or 0)}")
    return ", ".join(labels)


def build_session_report(
    mode: str,
    results: dict[str, scan.ScanResult],
    focus_symbols: list[str],
    watch_items: dict[str, dict[str, Any]],
    activity_probe: Any | None = None,
    market_day: Any | None = None,
    **_: Any,
) -> str:
    window = sess.SESSION_WINDOWS[mode]
    metrics = _STATE.get("metrics", {})
    regime = _STATE.get("regime", {})
    breadth = _STATE.get("breadth", {})
    systemic = _STATE.get("systemic", {})
    sector_states = _STATE.get("sector_rotation", {})
    rotation_alerts = _STATE.get("rotation", [])
    transitions = _STATE.get("transitions", [])
    portfolio_risk = _STATE.get("portfolio_risk", {})
    market = results.get("VNINDEX")
    stocks = [x for x in results.values() if x.symbol != "VNINDEX"]
    streams = _STATE.get("streams") or report_streams.classify_streams(results, metrics, watch_items)
    sectors = scan.summarize_sector(stocks)[:8]
    now = datetime.now(sess.VN_TZ).strftime("%d/%m %H:%M")
    mem_banner = memory_engine.format_dual_memory_banner(
        _STATE.get("portfolio_memory"),
        _STATE.get("candidate_memory"),
        _STATE.get("capital_budget"),
    )

    lines = [
        f"*📊 THIEUCUBU {window['title']}* `{now}`",
        f"_{window['description']} Hệ thống 2 Bộ Nhớ · Đa khung 1H–1D–1W (KST) · Quyết định % Vào Tiền._",
        "",
        market_status(market, regime),
        intel.format_regime(regime),
        market_breadth.format_breadth(breadth),
        market_breadth.format_systemic(systemic),
        "",
        *mem_banner,
        "",
        *five_stream_summary(streams, metrics, watch_items),
        "",
        *intel.format_strict_acceleration_section(results, metrics, limit=8),
    ]
    broker_summary = _STATE.get("broker_flow_summary")
    broker_lines = broker_intel.format_broker_flow_dashboard(broker_summary)
    if broker_lines:
        lines += ["", *broker_lines]
    lines += [
        "",
        *macro_catalyst.format_macro_catalyst_section(
            _STATE.get("macro_shocks"),
            include_quick_reference=(mode in {"eod", "test"}),
        ),
    ]
    if mode == "eod":
        lines += [
            "",
            "*RADAR 30P TRONG NGÀY*: " + pulse_day_summary(),
            *market_strategy.format_lines(market_strategy.horizon_strategy(market, regime)),
        ]
    lines += [
        "",
        "*BẢN ĐỒ TRẠNG THÁI 1D / 1W / 1M*",
        *intel.structure_map_lines(stocks, metrics),
    ]
    if market_day and getattr(market_day, "closed", False):
        lines += [
            "",
            f"*CALENDAR*: {getattr(market_day, 'reason', 'Market closed')} `{getattr(market_day, 'date', '')}` | van quet data moi nhat theo policy `{getattr(market_day, 'policy', '')}`.",
        ]
    probe_note = market_probe.report_note(activity_probe)
    if probe_note:
        lines += ["", probe_note]
    sub = report_streams.classify_substreams(streams, metrics, watch_items)
    lines += [
        "",
        "*━━━ LUỒNG 1 — PORTFOLIO / GHI CHÚ BẮT BUỘC ━━━*",
        "*MÃ:* " + report_streams.symbol_summary(
            report_streams.PORTFOLIO,
            streams[report_streams.PORTFOLIO],
            metrics,
            extra_symbols=list(watch_items),
        ),
    ]
    risk_summary_lines = intel.format_portfolio_risk_summary(portfolio_risk)
    if risk_summary_lines:
        lines += risk_summary_lines
    lines += portfolio_lines(results, watch_items, metrics)

    opportunity = streams[report_streams.OPPORTUNITY]
    lines += [
        "",
        "*━━━ LUỒNG 2 — CANH MUA / BÁN NGAY ĐA KHUNG (1H – 1D – 1W & % VÀO TIỀN) ━━━*",
        "*MÃ:* " + report_streams.symbol_summary(report_streams.OPPORTUNITY, opportunity, metrics),
    ]
    if not opportunity:
        lines.append("Không có mã đạt chuẩn hành động ngay.")
    else:
        swing_rows = sub["opportunity_swing_breakout"][:8]
        accum_rows = sub["opportunity_accumulate_base"][:8]
        tp_rows = (sub.get("opportunity_take_profit_watch") or [])[:5]
        gated_rows = sub["opportunity_gate_watch"][:6]
        if swing_rows:
            lines.append("*▸ 2A. 🚀 ĐỒNG THUẬN MUA NGAY / BREAKOUT BỨT TỐC (1H–1D–1W):*")
            lines.extend(
                with_intel(tf.format_stock_card(x, action="🚀 MUA NGAY / BỨT TỐC"), metrics.get(x.symbol))
                for x in swing_rows
            )
        if accum_rows:
            lines.append("*▸ 2B. 💎 GOM TẠI HỖ TRỢ / NỀN ĐẸP (CANH NHỊP 1H):*")
            lines.extend(
                with_intel(tf.format_stock_card(x, action=opportunity_action(x, metrics)), metrics.get(x.symbol))
                for x in accum_rows
            )
        if tp_rows:
            lines.append("*▸ 2T. ⚠️ KHUNG 1H QUÁ NÓNG / CANH CHỐT NGẮN (KHÔNG MUA ĐUỔI):*")
            lines.extend(
                with_intel(tf.format_stock_card(x, action="⚠️ CANH CHỐT / CHỜ 1H HẠ NHIỆT"), metrics.get(x.symbol))
                for x in tp_rows
            )
        if gated_rows:
            lines.append("*▸ 2C. ⏳ KỸ THUẬT TỐT NHƯNG CHỜ CỔNG THỊ TRƯỜNG / NGÀNH (0% VÀO TIỀN):*")
            lines.extend(
                with_intel(tf.format_stock_card(x, action=opportunity_action(x, metrics)), metrics.get(x.symbol))
                for x in gated_rows
            )

    early = streams[report_streams.EARLY]
    lines += [
        "",
        "*━━━ LUỒNG 3 — GOM SỚM TINH HOA (CK SÂU · ĐI NỀN · 1H/1D KST-MACD-RSI↑ · 1W SẮP ĐỔI PHA) ━━━*",
        "*MÃ:* " + report_streams.symbol_summary(report_streams.EARLY, early, metrics),
    ]
    lines += [early_accumulation_card(x, metrics) for x in early[:12]] or [
        "Không có mã vượt đủ 4 cổng gắt (CK sâu + Đi nền chặt + 1H/1D KST-MACD-RSI sắp tăng + 1W sắp đổi pha)."
    ]

    technical = streams[report_streams.TECHNICAL]
    lines += [
        "",
        "*━━━ LUỒNG 4 — RADAR THEO DÕI NHẸ & TÁI TÍCH LŨY (PHỄU NẠP BỘ NHỚ 2) ━━━*",
        "*MÃ:* " + report_streams.symbol_summary(report_streams.TECHNICAL, technical, metrics),
        *format_stream4_lightweight(technical, sub, metrics),
    ]

    structure_watch = streams[report_streams.STRUCTURE]
    lines += [
        "",
        "*━━━ LUỒNG 5 — BREAK XỊT · TÁI PHÂN PHỐI · SẮP SUY YẾU (CẦN NÉ & XÓA KHỎI BỘ NHỚ 2) ━━━*",
        "*MÃ:* " + report_streams.symbol_summary(report_streams.STRUCTURE, structure_watch, metrics),
        *format_stream5_danger_and_eviction(structure_watch, sub, metrics, _STATE.get("candidate_memory")),
    ]

    if transitions:
        lines += ["", "*━━━ CHUYỂN PHA / ĐIỂM MỚI ĐÁNG CHÚ Ý ━━━*"]
        lines += [state_transition.format_transition(item) for item in transitions[:10]]
    lines += ["", "*━━━ HEATMAP LUÂN CHUYỂN NGÀNH 1W / 1M / 3M ━━━*"]
    lines += sector_rotation.format_heatmap(sector_states)
    lines += ["", "*NGÀNH DẪN DẮT / RỦI RO — ĐIỂM SCANNER*"]
    lines += [tf.format_sector_line(x) for x in sectors] or ["Chưa đủ dữ liệu ngành."]
    if rotation_alerts:
        lines += ["", "*LUÂN CHUYỂN NGÀNH*"]
        lines += rotation_alerts[:8]
    if mode == "eod":
        lines += ["", intel.build_performance_report()]
    return "\n".join(lines)


def save_session_outputs(
    mode: str,
    results: dict[str, scan.ScanResult],
    history_store: dict[str, Any],
    peak_store: dict[str, Any],
    focus_symbols: list[str],
    watch_items: dict[str, dict[str, Any]],
    activity_probe: Any | None = None,
    market_day: Any | None = None,
    **_: Any,
) -> list[dict[str, Any]]:
    t_metrics_start = time.time()
    scan_sec = max(0.0, t_metrics_start - float(_STATE.get("started_at", t_metrics_start)))
    broker_flows = broker_intel.fetch_session_broker_flows(results.keys())
    broker_flow_summary = broker_intel.summarize_market_foreign_and_active_flow(broker_flows)

    # Dual-Memory Stage-2 Selective 1H Fetch (only Portfolio Memory 1 + Candidate Memory 2 + Top 1D seeds)
    prior_candidate_memory = memory_engine.load_candidate_memory(sess.DATA_DIR / "candidate_memory.json")
    portfolio_memory = memory_engine.inspect_portfolio_memory(watch_items, results, data_dir=sess.DATA_DIR)
    stage2_symbols = memory_engine.select_stage2_hourly_symbols(results, watch_items, prior_candidate_memory)
    hourly_store = fetcher.fetch_hourly_batch(stage2_symbols, bars=140)

    metrics, regime = intel.build_market_metrics(
        results,
        history_store,
        broker_flows=broker_flows,
        hourly_store=hourly_store,
    )
    stocks = [item for item in results.values() if item.symbol != "VNINDEX"]
    expected_symbols = {
        *scan.ALL_TICKERS,
        *focus_symbols,
        *watch_items.keys(),
        *(item.symbol for item in stocks),
    }
    breadth = market_breadth.calculate_snapshot(
        history_store,
        expected_universe_size=len(expected_symbols),
    )
    live_systemic = market_breadth.derive_systemic_regime(breadth, regime)
    if mode == "eod":
        _, systemic = market_breadth.persist_daily(breadth, live_systemic)
    elif mode == "test":
        systemic = live_systemic
    else:
        persisted_systemic = market_breadth.load_systemic_state()
        if int(persisted_systemic.get("confidence") or 0) > 0:
            systemic = dict(persisted_systemic)
            systemic["live_raw_state"] = live_systemic.get("raw_state")
            systemic["live_risk_score"] = live_systemic.get("risk_score")
        else:
            systemic = live_systemic

    if mode == "test":
        sector_states, rotation_alerts = sector_rotation.update_sector_rotation(
            stocks,
            history_store=history_store,
            index_frame=intel.frame_from_history(history_store, "VNINDEX"),
            persist=False,
            path=sess.DATA_DIR / ".sector_rotation_test.json",
        )
    else:
        sector_states, rotation_alerts = intel.update_sector_rotation(
            stocks,
            history_store=history_store,
            index_frame=intel.frame_from_history(history_store, "VNINDEX"),
            persist=mode == "eod",
        )
    for symbol, item in metrics.items():
        result = results.get(symbol)
        item["market_breadth_state"] = breadth.get("state")
        item["market_breadth_score"] = breadth.get("score")
        item["systemic_regime"] = systemic
        item["sector_rotation"] = (
            sector_states.get(str(result.sector or "Other"), {}) if result else {}
        )
        early, technical = technical_features.apply_market_context(
            item.get("early_accumulation"),
            item.get("technical_watch"),
            systemic,
            item.get("sector_rotation"),
        )
        item["early_accumulation"] = early
        item["technical_watch"] = technical
        if result is not None and symbol != "VNINDEX":
            item["gate"] = regime_gate.signal_gate(result, item)
    prior_tracked_syms = set((prior_candidate_memory.get("active_candidates") or {}).keys())
    streams = report_streams.classify_streams(
        results,
        metrics,
        watch_items,
        tracked_memory_symbols=prior_tracked_syms,
    )
    primary_streams = report_streams.primary_stream_map(streams)
    capital_budget = memory_engine.compute_capital_budget(regime, systemic, portfolio_memory)

    for symbol, item in metrics.items():
        p_stream = primary_streams.get(symbol, "unclassified")
        item["primary_stream"] = p_stream
        res_obj = results.get(symbol)
        if res_obj is not None and p_stream in {report_streams.OPPORTUNITY, report_streams.EARLY}:
            early_d = item.get("early_accumulation") or {}
            accel_d = item.get("breakout_acceleration") or {}
            sc_for_size = (
                int(early_d.get("elite_score") or early_d.get("score") or 0)
                if p_stream == report_streams.EARLY
                else int(item.get("advanced_score") or getattr(res_obj, "win_score", 0))
            )
            item["entry_sizing"] = memory_engine.compute_stream_entry_sizing(
                symbol,
                stream=p_stream,
                score=sc_for_size,
                sector=str(getattr(res_obj, "sector", "Other")),
                mtf_confluence=item.get("mtf_confluence"),
                gate=item.get("gate"),
                budget=capital_budget,
                portfolio_mem=portfolio_memory,
                strict_conviction=bool(accel_d.get("strict_conviction")),
                early_stage=str(early_d.get("elite_tier") or early_d.get("stage") or ""),
            )

    candidate_memory = memory_engine.reconcile_candidate_memory(
        streams,
        metrics,
        results,
        watch_items=watch_items,
        persist=(mode != "test"),
        path=sess.DATA_DIR / "candidate_memory.json",
    )
    stream_payload = report_streams.serialize_streams(
        streams,
        metrics,
        portfolio_symbols=list(watch_items),
        watch_items=watch_items,
    )
    portfolio_risk = intel.analyze_portfolio_risk(
        results,
        watch_items,
        metrics,
        history_store,
    )
    strict_picks = intel.select_strict_acceleration_picks(results, metrics, limit=12)
    macro_shocks = macro_catalyst.evaluate_all_major_shocks(
        results=results,
        metrics=metrics,
        regime=str(regime.get("regime", "SIDEWAYS")),
    )
    transitions = [] if mode == "test" else state_transition.update_transitions(
        path=sess.DATA_DIR / "market_state_history.json",
        results=results,
        metrics_by_symbol=metrics,
    )
    metrics_sec = max(0.0, time.time() - t_metrics_start)
    t_save_start = time.time()
    _STATE.update(
        {
            "mode": mode,
            "results": results,
            "metrics": metrics,
            "regime": regime,
            "breadth": breadth,
            "systemic": systemic,
            "sector_rotation": sector_states,
            "rotation": rotation_alerts,
            "transitions": transitions,
            "streams": streams,
            "portfolio_risk": portfolio_risk,
            "strict_picks": strict_picks,
            "macro_shocks": macro_shocks,
            "broker_flow_summary": broker_flow_summary,
            "portfolio_memory": portfolio_memory,
            "candidate_memory": candidate_memory,
            "capital_budget": capital_budget,
            "hourly_fetched_count": len(hourly_store),
        }
    )
    failed_breaks = _old_save_session_outputs(
        mode,
        results,
        history_store,
        peak_store,
        focus_symbols,
        watch_items,
        activity_probe=activity_probe,
        market_day=market_day,
    )
    new_signals = intel.update_signal_tracker(results, metrics, mode, history_store=history_store)
    if mode == "eod":
        intel.auto_update_portfolio_thresholds(results)
    memory_summary: dict[str, Any] = {}
    memory_state: dict[str, Any] = {}
    if mode == "test":
        memory_summary = state_manager.memory_summary()
    else:
        try:
            memory_state = state_manager.StateManager().update_from_results(results, mode, focus_symbols, watch_items, metrics)
            memory_summary = state_manager.memory_summary(memory_state)
        except Exception as exc:
            logger.warning("Cannot update memory_state.json: %s", exc)
        try:
            source_router.update_routing(
                results,
                metrics=metrics,
                memory_state=memory_state,
                watch_items=watch_items,
                transitions=transitions,
                universe=[*scan.ALL_TICKERS, *focus_symbols, *watch_items.keys()],
                mode=mode,
            )
        except Exception as exc:
            logger.warning("Cannot update source_routing.json: %s", exc)
    ordered = sorted(results.values(), key=lambda x: (adv_score(x, metrics), x.win_score, x.flow_score), reverse=True)
    scan.json_save(sess.DATA_DIR / "results_latest.json", [asdict(x) for x in ordered], pretty=False)
    latest = {
        "updated_at": datetime.now(sess.VN_TZ).isoformat(timespec="seconds"),
        "mode": mode,
        "focus_symbols": focus_symbols,
        "portfolio_symbols": list(watch_items.keys()),
        "portfolio_risk": portfolio_risk,
        "strict_acceleration_picks": strict_picks,
        "macro_shocks": macro_shocks,
        "broker_flow_summary": broker_flow_summary,
        "dual_memory": {
            "portfolio_memory": portfolio_memory,
            "candidate_memory_active_count": len(candidate_memory.get("active_candidates") or {}),
            "candidate_memory_evicted_count": len(candidate_memory.get("evicted_cooldown") or {}),
            "last_run_delta": candidate_memory.get("last_run_delta"),
            "capital_budget": capital_budget,
            "stage2_hourly_symbols_fetched": len(hourly_store),
        },
        "market": asdict(results["VNINDEX"]) if "VNINDEX" in results else None,
        "market_day": asdict(market_day) if market_day else None,
        "market_activity": asdict(activity_probe) if activity_probe else None,
        "market_regime": regime,
        "market_breadth": breadth,
        "systemic_regime": systemic,
        "sector_rotation": sector_states,
        "market_horizon_strategy": market_strategy.horizon_strategy(results.get("VNINDEX"), regime),
        "intraday_pulse_day": sess.intraday_pulse_day_events(limit=30),
        "five_streams": stream_payload,
        "new_signals": new_signals,
        "state_transitions": transitions,
        "memory": memory_summary,
        "market_structure_map": {
            x.symbol: metrics.get(x.symbol, {}).get("market_structure", {})
            for x in ordered
            if x.symbol != "VNINDEX"
        },
        "advanced_top": {x.symbol: metrics.get(x.symbol, {}) for x in ordered[:20]},
        "top": [asdict(x) for x in ordered[:20]],
    }
    scan.json_save(sess.DATA_DIR / "session_alerts_latest.json", latest, pretty=False)
    feed = filter_feed.build_filter_feed(
        mode=mode,
        updated_at=latest["updated_at"],
        results=results,
        metrics=metrics,
        regime=regime,
        source_health=scan_safe.source_health_payload(),
        market_activity=asdict(activity_probe) if activity_probe else None,
    )
    feed["five_streams"] = stream_payload
    feed["portfolio_risk"] = portfolio_risk
    feed["strict_acceleration_picks"] = strict_picks
    feed["macro_shocks"] = macro_shocks
    feed["broker_flow_summary"] = broker_flow_summary
    feed["market_breadth"] = breadth
    feed["systemic_regime"] = systemic
    feed["sector_rotation"] = sector_states
    feed["market_horizon_strategy"] = latest["market_horizon_strategy"]
    feed["intraday_pulse_day"] = latest["intraday_pulse_day"]
    for fact in feed.get("facts", []):
        symbol = str(fact.get("symbol") or "")
        fact.setdefault("classification", {})["primary_stream"] = primary_streams.get(
            symbol, "unclassified"
        )
    scan.json_save(sess.DATA_DIR / "filter_feed_latest.json", feed, pretty=False)
    scan.json_save(sess.DATA_DIR / "stock_features_latest.json", feed, pretty=False)
    save_sec = max(0.0, time.time() - t_save_start)
    _STATE["stage_timings"] = {
        "scan_sec": round(scan_sec, 2),
        "metrics_sec": round(metrics_sec, 2),
        "save_sec": round(save_sec, 2),
    }
    return failed_breaks


sess.build_session_report = build_session_report
sess.save_session_outputs = save_session_outputs


def actual_mode(default: str) -> str:
    mode = str(_STATE.get("mode") or "").strip()
    if mode:
        return mode
    latest = scan.json_load(sess.DATA_DIR / "session_alerts_latest.json", {})
    if isinstance(latest, dict) and latest.get("mode"):
        return str(latest.get("mode"))
    return default


def build_fallback_report(mode: str, error: BaseException) -> str:
    latest = scan.json_load(sess.DATA_DIR / "session_alerts_latest.json", {})
    memory = state_manager.memory_summary()
    source_health = scan_safe.source_health_payload()
    latest_at = latest.get("updated_at") if isinstance(latest, dict) else None
    latest_mode = latest.get("mode") if isinstance(latest, dict) else None
    source_bits = []
    for source, item in (source_health.get("sources") or {}).items():
        source_bits.append(
            f"{source} score {item.get('health_score')} ok {item.get('successes')}/{item.get('attempts')} "
            f"rl {item.get('rate_limit_failures')} err {item.get('transient_failures')}"
        )
    focus = ", ".join(memory.get("session_focus", [])[:12]) if isinstance(memory, dict) else ""
    lines = [
        f"*THIEUCUBU FALLBACK* `{mode}`",
        "Scanner gap loi giua phien, da ghi journal/source health de run sau tu hoi phuc.",
        f"Loi: `{str(error)[:260]}`",
        f"Latest report: {latest_mode or 'n/a'} | {latest_at or 'n/a'}",
        f"Memory: strong {memory.get('strong_count', 0)} | watch {memory.get('watchlist_count', 0)}",
    ]
    if focus:
        lines.append("Focus gan nhat: " + focus)
    if source_bits:
        lines.append("Sources: " + " | ".join(source_bits))
    lines.append("Watchdog se tu dispatch lai neu chua co report moi dung phien.")
    return "\n".join(lines)


async def main() -> None:
    _STATE["started_at"] = time.time()
    _STATE["stage_timings"] = {}
    mode_hint = os.getenv("SCAN_MODE", "auto")
    run_id = run_journal.start_run(mode_hint, os.getenv("SCAN_EVENT_NAME", ""))
    summary_sent = False
    try:
        intel.warn_uncovered_groups()
        await sess.main()
        results = _STATE.get("results", {})
        failed_symbols = sorted(getattr(sess, "SCAN_FAILED_SYMBOLS", set()))
        elapsed = time.time() - float(_STATE.get("started_at", time.time()))
        summary = intel.build_scan_completion_summary(len(results), failed_symbols, elapsed)
        try:
            summary_sent = bool(await scan.send_chunks("*THIEUCUBU SUMMARY*", summary)) and not scan.DRY_RUN
        except Exception as exc:
            logger.warning("Cannot send completion summary, main report may already be sent: %s", exc)
        health_payload = scan_safe.save_source_health()
        journal_data = run_journal.finish_run(
            run_id,
            actual_mode(mode_hint),
            "success",
            success_count=len(results),
            failed_symbols=failed_symbols,
            elapsed_sec=elapsed,
            telegram_sent=summary_sent,
            stage_timings=_STATE.get("stage_timings") or None,
        )
        runs = journal_data.get("runs", [])
        if runs:
            run_journal.write_github_step_summary(runs[-1], source_health=health_payload)
    except Exception as exc:
        logger.exception("Fatal enhanced session scan error")
        fallback_sent = False
        try:
            fallback_sent = bool(
                await scan.send_chunks("*THIEUCUBU FALLBACK*", build_fallback_report(mode_hint, exc))
            ) and not scan.DRY_RUN
        except Exception as fallback_exc:
            logger.warning("Cannot send fallback report: %s", fallback_exc)
            try:
                await scan.send_telegram(f"*THIEUCUBU ALERT* `{mode_hint}` FAILED\n`{str(exc)[:300]}`")
                fallback_sent = not scan.DRY_RUN
            except Exception:
                logger.exception("Cannot send fatal Telegram alert")
        health_payload = scan_safe.save_source_health()
        journal_data = run_journal.fail_run(
            run_id,
            actual_mode(mode_hint),
            exc,
            elapsed_sec=time.time() - float(_STATE.get("started_at", time.time())),
            fallback_sent=fallback_sent,
        )
        runs = journal_data.get("runs", [])
        if runs:
            run_journal.write_github_step_summary(runs[-1], source_health=health_payload)
        raise


if __name__ == "__main__":
    asyncio.run(main())
