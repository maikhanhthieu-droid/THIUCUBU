from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

import fetcher
import mcp_market_server
import memory_engine
import report_streams
import technical_features


def _make_stock(
    symbol: str,
    *,
    score: int = 75,
    close: float = 32.5,
    discount_pct: float = 12.0,
    target_discount_pct: float = 25.0,
    sector: str = "Cong nghe",
    near_break: bool = False,
    failed_break: bool = False,
    market_state: str = "CAUTION",
    breakout_state: str = "NO_BREAKOUT",
):
    return SimpleNamespace(
        symbol=symbol,
        close=close,
        win_score=score,
        trade_score=score,
        position_score=score,
        discount_pct=discount_pct,
        target_discount_pct=target_discount_pct,
        sector=sector,
        near_break=near_break,
        failed_break=failed_break,
        market_state=market_state,
        breakout_state=breakout_state,
        rsi=54.0,
        obv_up=True,
    )


def test_provider_health_circuit_breaker_and_ssi_price_units() -> None:
    reg = fetcher.ProviderHealthRegistry()
    reg.record_success("DNSE", 140.0)
    reg.record_success("SSI", 190.0)
    reg.record_failure("TCBS", "403 Forbidden - Just a moment Cloudflare", waf_blocked=True)

    assert reg.is_circuit_open("TCBS") is True
    ranked = reg.rank_sources(["TCBS", "SSI", "DNSE"], symbol="FPT")
    assert "TCBS" not in ranked
    assert set(ranked) == {"SSI", "DNSE"}

    # SSI Charts History already returns thousand-VND prices (e.g. 47.85); must NOT divide by 1000 again.
    raw_ssi_chart = pd.DataFrame(
        {
            "time": pd.bdate_range("2026-10-01", periods=10),
            "open": [47.2] * 10,
            "high": [48.1] * 10,
            "low": [46.9] * 10,
            "close": [47.85] * 10,
            "volume": [5_000_000] * 10,
        }
    )
    normalized = fetcher.canonicalize_price_units(raw_ssi_chart, "FPT", "SSI")
    assert normalized is not None
    assert abs(float(normalized["close"].iloc[-1]) - 47.85) < 1e-6


def test_kst_indicator_and_hourly_mtf_confluence() -> None:
    # Build a 90-bar series that declines smoothly then curls & accelerates up
    down = np.linspace(30.0, 21.0, 62)
    base = np.array([21.0, 20.9, 21.05, 21.0, 21.15, 21.25, 21.4, 21.6, 21.85, 22.15, 22.55, 23.0, 23.5, 24.0])
    s = pd.Series(np.concatenate([down, base]))
    kst = technical_features.compute_kst(s)
    assert kst["available"] is True
    assert kst["rising"] is True
    assert kst["hist_expanding_up"] is True

    # Build a bullish 1H frame
    c_1h = pd.Series(np.concatenate([np.linspace(22.0, 22.6, 40), np.linspace(22.65, 23.6, 20)]))
    df_1h = pd.DataFrame(
        {
            "time": pd.date_range("2026-11-20", periods=len(c_1h), freq="h"),
            "open": c_1h - 0.05,
            "high": c_1h + 0.12,
            "low": c_1h - 0.10,
            "close": c_1h,
            "volume": [350_000.0] * 45 + [520_000.0] * 15,
        }
    )
    h_conf = technical_features.analyze_hourly_confluence(
        df_1h,
        broker_flow={"has_live_orderflow": True, "active_buy_pct": 61.0},
    )
    assert h_conf["available"] is True
    assert h_conf["hourly_state"] == "1H_BULL_TRIGGER"
    assert h_conf["bull_trigger_1h"] is True


def test_elite_stream3_strict_four_gates_vs_demote_to_l4() -> None:
    # 130 daily bars: deep decline from 40 -> 24, followed by 22 tight low-volume base bars curling gently up
    decline = np.linspace(40.0, 24.2, 108)
    tight_base = np.array(
        [
            24.2, 24.0, 24.1, 23.95, 24.05, 24.0, 24.08, 24.12, 24.05, 24.15, 24.18,
            24.14, 24.22, 24.28, 24.25, 24.34, 24.40, 24.46, 24.52, 24.60, 24.68, 24.78,
        ]
    )
    close_1d = pd.Series(np.concatenate([decline, tight_base]))
    df_1d = pd.DataFrame(
        {
            "time": pd.bdate_range("2026-05-01", periods=len(close_1d)),
            "open": close_1d - 0.05,
            "high": close_1d + 0.14,
            "low": close_1d - 0.14,
            "close": close_1d,
            "volume": [1_400_000.0] * 112 + [620_000.0] * 18,
        }
    )
    c_1h = pd.Series(np.concatenate([np.linspace(24.1, 24.3, 35), np.linspace(24.32, 24.78, 15)]))
    df_1h = pd.DataFrame(
        {
            "time": pd.date_range("2026-11-25", periods=len(c_1h), freq="h"),
            "open": c_1h - 0.03,
            "high": c_1h + 0.08,
            "low": c_1h - 0.07,
            "close": c_1h,
            "volume": [180_000.0] * len(c_1h),
        }
    )
    st = {
        "overall_state": "ACCUMULATION",
        "timeframes": {
            "1D": {"state": "ACCUMULATION"},
            "1W": {"state": "ACCUMULATION"},
            "1M": {"state": "ACCUMULATION"},
        },
        "breakout": {"state": "NO_BREAKOUT"},
    }
    tech = {"watch": True, "bullish_watch": True, "score": 64, "macd_convergence": True, "smi": -12.0}
    deep_stock = _make_stock("DEEP", discount_pct=38.0, target_discount_pct=30.0)
    early_base = {"eligible": True, "score": 68, "stage": "E2", "vol_5_20": 0.62}

    elite = technical_features.evaluate_elite_stream3(
        df_1d,
        df_1h,
        deep_stock,
        structure=st,
        technical=tech,
        early_base=early_base,
        inst_audit={"vdu_bars_10d": 3, "distribution_days_25d": 1},
    )
    assert elite["elite_evaluated"] is True
    assert elite["elite_eligible"] is True
    assert elite["elite_gates_passed"] == 4
    assert elite["elite_score"] >= 70
    assert elite["elite_tier"] in {"E-PRO", "E-READY"}

    # Shallow discount stock must fail Gate 1 and get demoted to Stream 4 (DEMOTE_TO_L4)
    shallow_stock = _make_stock("SHLW", discount_pct=11.0, target_discount_pct=30.0)
    demoted = technical_features.evaluate_elite_stream3(
        df_1d,
        df_1h,
        shallow_stock,
        structure=st,
        technical=tech,
        early_base=early_base,
        inst_audit={"vdu_bars_10d": 3, "distribution_days_25d": 1},
    )
    assert demoted["elite_eligible"] is False
    assert demoted["elite_tier"] == "DEMOTE_TO_L4"


def test_dual_memory_lifecycle_l4_ingest_l2_sizing_and_l5_eviction(tmp_path: Path) -> None:
    mem_file = tmp_path / "candidate_memory.json"
    p_file = tmp_path / "portfolio.json"
    p_file.write_text(
        '[{"symbol": "VCB", "position": "hold", "weight_pct": 20.0, "sector": "Bank"}]',
        encoding="utf-8",
    )

    # Session 1: REA (Reaccumulation) & DIV (Early Bottom) enter Stream 4 -> ingested into Memory 2
    rows_d1 = {
        "VCB": _make_stock("VCB", score=80, sector="Bank"),
        "REA": _make_stock("REA", score=71, sector="Cong nghe", breakout_state="REACCUMULATION"),
        "DIV": _make_stock("DIV", score=58, sector="Thep"),
    }
    metrics_d1 = {
        "VCB": {"advanced_score": 80, "market_structure": {"overall_state": "OPPORTUNITY", "breakout": {"state": "NO_BREAKOUT"}}},
        "REA": {"advanced_score": 71, "market_structure": {"overall_state": "ACCUMULATION", "breakout": {"state": "REACCUMULATION"}}},
        "DIV": {
            "advanced_score": 58,
            "market_structure": {"overall_state": "CAUTION", "breakout": {"state": "NO_BREAKOUT"}},
            "technical_watch": {"watch": True, "bullish_watch": True, "score": 62, "pre_label": "PRE-DIV-2"},
        },
    }
    watch_items = {"VCB": {"position": "hold", "weight_pct": 20.0, "sector": "Bank"}}

    streams_d1 = report_streams.classify_streams(rows_d1, metrics_d1, watch_items)
    assert [r.symbol for r in streams_d1[report_streams.PORTFOLIO]] == ["VCB"]
    assert {r.symbol for r in streams_d1[report_streams.TECHNICAL]} == {"REA", "DIV"}

    mem_d1 = memory_engine.reconcile_candidate_memory(
        streams_d1,
        metrics_d1,
        rows_d1,
        watch_items=watch_items,
        trading_date="2026-12-07",
        path=mem_file,
    )
    assert set(mem_d1["active_candidates"].keys()) == {"REA", "DIV"}
    assert set(mem_d1["last_run_delta"]["newly_added_from_l4"]) == {"DIV", "REA"}

    # Session 2: REA promotes to Stream 2 (1H+1D+1W aligned), while DIV breaks down into Redistribution (Stream 5)!
    rows_d2 = {
        "VCB": _make_stock("VCB", score=81, sector="Bank"),
        "REA": _make_stock("REA", score=86, sector="Cong nghe", near_break=True, market_state="OPPORTUNITY"),
        "DIV": _make_stock("DIV", score=42, sector="Thep", market_state="DISTRIBUTION"),
    }
    metrics_d2 = {
        "VCB": {"advanced_score": 81, "market_structure": {"overall_state": "OPPORTUNITY", "breakout": {"state": "NO_BREAKOUT"}}},
        "REA": {
            "advanced_score": 86,
            "market_structure": {"overall_state": "OPPORTUNITY", "breakout": {"state": "NO_BREAKOUT"}},
            "mtf_confluence": {"timeframes_aligned": 3, "hourly_state": "1H_BULL_TRIGGER", "weekly_supportive": True, "summary_vi": "1H↑ | 1D↑ | 1W↑"},
            "breakout_acceleration": {"strict_conviction": True},
            "gate": {"allowed": True},
        },
        "DIV": {
            "advanced_score": 42,
            "market_structure": {"overall_state": "DISTRIBUTION", "breakout": {"state": "NO_BREAKOUT"}},
            "redistribution": {"is_redistribution": True, "label": "Tái phân phối gãy nền"},
        },
    }
    streams_d2 = report_streams.classify_streams(
        rows_d2,
        metrics_d2,
        watch_items,
        tracked_memory_symbols=set(mem_d1["active_candidates"].keys()),
    )
    assert [r.symbol for r in streams_d2[report_streams.OPPORTUNITY]] == ["REA"]
    assert [r.symbol for r in streams_d2[report_streams.STRUCTURE]] == ["DIV"]

    mem_d2 = memory_engine.reconcile_candidate_memory(
        streams_d2,
        metrics_d2,
        rows_d2,
        watch_items=watch_items,
        trading_date="2026-12-08",
        path=mem_file,
    )
    assert "DIV" not in mem_d2["active_candidates"]
    assert "DIV" in mem_d2["evicted_cooldown"]
    assert mem_d2["last_run_delta"]["evicted_by_l5"][0]["symbol"] == "DIV"
    assert "REA" in mem_d2["active_candidates"]
    assert mem_d2["last_run_delta"]["promoted_to_l2_l3"] == ["REA"]

    # Verify Capital Allocation & % Vào Tiền between Memory 1 and Memory 2
    p_mem = memory_engine.inspect_portfolio_memory(watch_items, rows_d2, data_dir=tmp_path)
    budget = memory_engine.compute_capital_budget({"regime": "BULL"}, {"state": "FAVORABLE"}, p_mem)
    assert budget["committed_portfolio_nav_pct"] == 20.0
    assert budget["available_new_buy_nav_pct"] == 70.0

    rea_sizing = memory_engine.compute_stream_entry_sizing(
        "REA",
        stream="opportunity",
        score=86,
        sector="Cong nghe",
        mtf_confluence=metrics_d2["REA"]["mtf_confluence"],
        gate={"allowed": True},
        budget=budget,
        portfolio_mem=p_mem,
        strict_conviction=True,
    )
    assert rea_sizing["position_fill_pct"] == 90
    assert rea_sizing["recommended_nav_pct"] >= 10.0


def test_mcp_server_v4_twelve_readonly_tools() -> None:
    init_resp = mcp_market_server.handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["version"] == "4.0.0"

    list_resp = mcp_market_server.handle_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert list_resp is not None
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert len(tool_names) == 12
    assert {"get_dual_memory_state", "analyze_mtf_1h_1d_1w", "benchmark_data_channels"}.issubset(tool_names)

    mem_call = mcp_market_server.handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_dual_memory_state", "arguments": {}},
        }
    )
    assert mem_call is not None
    assert mem_call["result"]["isError"] is False
    structured = mem_call["result"]["structuredContent"]
    assert structured["account_safety"]["safe"] is True
    assert "portfolio_memory_1" in structured
    assert "candidate_memory_2" in structured
