from __future__ import annotations

import asyncio
from types import SimpleNamespace

import numpy as np
import pandas as pd

import broker_intel
import fetcher
import mcp_market_server as mcp_srv
import regime_gate
import report_streams
import scan
import scoring
import technical_features
import universe


def _trend_df(n: int = 90, *, choppy: bool = False, heavy_dist: bool = False) -> pd.DataFrame:
    dates = pd.bdate_range("2026-06-01", periods=n)
    if choppy:
        close = pd.Series([25.0 + (1.2 if i % 2 == 0 else -1.15) for i in range(n)])
    else:
        close = pd.Series(np.linspace(20.0, 27.5, n))
    vol = np.full(n, 1_200_000.0)
    high = close + 0.25
    low = close - 0.20
    open_p = close - 0.10
    if heavy_dist:
        for offset in (-20, -16, -12, -8, -4, -2):
            close.iloc[offset] = close.iloc[offset - 1] * 0.975
            open_p.iloc[offset] = close.iloc[offset - 1]
            high.iloc[offset] = open_p.iloc[offset] * 1.004
            low.iloc[offset] = close.iloc[offset] * 0.998
            vol[offset] = 2_800_000.0
    return pd.DataFrame(
        {
            "time": dates,
            "open": open_p,
            "high": high,
            "low": low,
            "close": close,
            "volume": vol,
        }
    )


def test_http_client_pool_and_ssi_direct_ohlcv_scaling(monkeypatch) -> None:
    c1 = fetcher.get_http_client()
    c2 = fetcher.get_http_client()
    assert c1 is c2

    class FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "code": "SUCCESS",
                "data": {
                    "t": [1762128000, 1762214400],
                    "o": [46800, 47000],
                    "h": [47500, 47800],
                    "l": [46500, 46900],
                    "c": [47100, 47500],
                    "v": [9_000_000, 11_500_000],
                },
            }

    class FakePool:
        def get(self, url, **kwargs):
            assert "iboard-api.ssi.com.vn" in url
            return FakeResp()

    monkeypatch.setattr(fetcher, "get_http_client", lambda: FakePool())
    stock_df = fetcher.fetch_source_history("SSI", "FPT", "2026-11-01", "2026-12-07")
    assert stock_df["close"].iloc[-1] == 47.5
    assert stock_df.attrs["price_unit"] == "thousand_vnd"


def test_universe_falls_back_to_ssi_when_kbs_and_vci_fail(monkeypatch) -> None:
    calls: list[str] = []
    ssi_rows = pd.DataFrame({"symbol": [f"A{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(320)]})

    def fake_listing(source: str):
        calls.append(source)
        if source in {"KBS", "VCI"}:
            raise ConnectionError(f"{source} broken")
        return ssi_rows

    monkeypatch.setattr(universe, "_listing_frame", fake_listing)
    discovered = universe.discover_symbols()
    assert calls == ["KBS", "VCI", "SSI"]
    assert len(discovered) == 320


def test_telegram_plain_text_fallback_on_400_and_card_chunking(monkeypatch) -> None:
    card_a = "`FPT` *A · 84/97*\nDòng 1\nDòng 2"
    card_b = "`HPG` *B+ · 78/97*\n" + ("Chi tiết nền giá chặt\n" * 180)
    chunks = scan._split_telegram_chunks(f"{card_a}\n\n{card_b}", max_len=3500)
    assert len(chunks) >= 2
    assert chunks[0] == card_a

    sent_payloads: list[dict] = []

    class FakeTgResp:
        def __init__(self, code: int):
            self.status_code = code
            self.text = "Bad Request: can't parse entities"

        def json(self) -> dict:
            return {"description": self.text}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            sent_payloads.append(dict(json or {}))
            if json and json.get("parse_mode") == "Markdown":
                return FakeTgResp(400)
            return FakeTgResp(200)

    monkeypatch.setattr(scan, "DRY_RUN", False)
    monkeypatch.setattr(scan, "TOKEN", "fake-token")
    monkeypatch.setattr(scan, "CHAT_ID", "12345")
    monkeypatch.setattr(scan.httpx, "AsyncClient", FakeAsyncClient)

    ok = asyncio.run(scan.send_telegram("Test *unmatched_markdown"))
    assert ok is True
    assert len(sent_payloads) == 2
    assert sent_payloads[0].get("parse_mode") == "Markdown"
    assert "parse_mode" not in sent_payloads[1]


def test_institutional_strictness_penalises_distribution_and_caps_inflated_grades() -> None:
    clean_df = _trend_df(90, choppy=False, heavy_dist=False)
    dist_df = _trend_df(90, choppy=True, heavy_dist=True)
    dummy_res = SimpleNamespace(symbol="AAA", sector="Thep")

    clean_audit = technical_features.analyze_institutional_strictness(
        clean_df,
        dummy_res,
        accel={"cmf_20": 0.14, "strict_gates_passed": 5},
        weekly={"weekly_uptrend": True},
        rs={"rs_score": 68},
    )
    dist_audit = technical_features.analyze_institutional_strictness(
        dist_df,
        dummy_res,
        accel={"cmf_20": -0.05, "strict_gates_passed": 1},
        weekly={"weekly_uptrend": False},
        rs={"rs_score": 45},
    )

    assert clean_audit["evaluated"] is True
    assert clean_audit["above_vwap_20"] is True
    assert clean_audit["supertrend_bull"] is True
    assert clean_audit["efficiency_ratio_14"] > 0.60
    assert clean_audit["pillars_passed"] >= 6

    assert dist_audit["distribution_days_25d"] >= 5
    audited = scoring.audit_strict_score(
        88,
        dist_audit,
        strict_conviction=False,
        risk_reward=1.8,
    )
    assert audited["final_score"] <= 66
    assert audited["cap_reason"] == "PHAN_PHOI_DAY_25P"

    # Without strict_conviction, even a good setup cannot inflate to A+ / S (>=88)
    non_strict = scoring.audit_strict_score(
        92,
        clean_audit,
        strict_conviction=False,
        risk_reward=2.2,
    )
    assert non_strict["final_score"] <= 87

    # Regime gate blocks 5+ distribution days
    base_res = scan.ScanResult(
        "AAA", "Thep", 26.0, 82, "VCP_BREAK", 20.0, 15.0, "G4",
        25, 20, 20, 17, 0, 58.0, 60.0, 1.2, True, True, False, "", "ok",
    )
    gate = regime_gate.signal_gate(
        base_res,
        {"regime": {"regime": "BULL"}, "institutional_audit": dist_audit},
    )
    assert gate["allowed"] is False
    assert gate["reason"] == "PHAN_PHOI_25P_CAO"


def test_substreams_separate_swing_breakout_from_base_accumulation_and_failed_break() -> None:
    swing = SimpleNamespace(
        symbol="SWG", win_score=85, trade_score=86, position_score=78,
        near_break=True, failed_break=False, market_state="OPPORTUNITY", breakout_state="NO_BREAKOUT",
    )
    accum = SimpleNamespace(
        symbol="ACC", win_score=79, trade_score=71, position_score=80,
        near_break=False, failed_break=False, market_state="ACCUMULATION", breakout_state="NO_BREAKOUT",
    )
    retest = SimpleNamespace(
        symbol="RET", win_score=74, trade_score=72, position_score=74,
        near_break=True, failed_break=False, market_state="OPPORTUNITY", breakout_state="HEALTHY_RETEST",
    )
    fail = SimpleNamespace(
        symbol="BRK", win_score=40, trade_score=38, position_score=40,
        near_break=False, failed_break=True, market_state="CAUTION", breakout_state="FAILED_BREAK_CONFIRMED",
    )
    rows = {r.symbol: r for r in (swing, accum, retest, fail)}
    metrics = {
        "SWG": {
            "advanced_score": 85,
            "market_structure": {"overall_state": "OPPORTUNITY", "breakout": {"state": "NO_BREAKOUT"}},
            "breakout_acceleration": {"strict_conviction": True},
            "gate": {"allowed": True},
        },
        "ACC": {
            "advanced_score": 79,
            "market_structure": {"overall_state": "ACCUMULATION", "breakout": {"state": "NO_BREAKOUT"}},
            "breakout_acceleration": {"strict_conviction": False},
            "gate": {"allowed": True},
        },
        "RET": {
            "advanced_score": 74,
            "market_structure": {"overall_state": "OPPORTUNITY", "breakout": {"state": "HEALTHY_RETEST"}},
        },
        "BRK": {
            "advanced_score": 38,
            "market_structure": {"overall_state": "CAUTION", "breakout": {"state": "FAILED_BREAK_CONFIRMED"}},
        },
    }
    streams = report_streams.classify_streams(rows, metrics, {})
    sub = report_streams.classify_substreams(streams, metrics, {})
    assert [x.symbol for x in sub["opportunity_swing_breakout"]] == ["SWG"]
    assert [x.symbol for x in sub["opportunity_accumulate_base"]] == ["ACC"]
    assert [x.symbol for x in sub["structure_healthy_retest"]] == ["RET"]
    assert [x.symbol for x in sub["structure_failed_break"]] == ["BRK"]


def test_broker_intel_ssi_orderflow_and_mcp_v3_tools(monkeypatch) -> None:
    raw_ssi = {
        "stockSymbol": "FPT",
        "exchange": "hose",
        "companyNameVi": "CTCP FPT",
        "adminStatus": "NRM",
        "matchedPrice": 47250,
        "refPrice": 46800,
        "ceiling": 50000,
        "floor": 43550,
        "avgPrice": 47050,
        "highest": 47700,
        "lowest": 46550,
        "priceChangePercent": 0.96,
        "stockBUVol": 7_200_000,
        "stockSDVol": 4_800_000,
        "nmTotalTradedQty": 12_000_000,
        "nmTotalTradedValue": 565_000_000_000,
        "ptTotalTradedValue": 12_000_000_000,
        "buyForeignQtty": 3_600_000,
        "sellForeignQtty": 2_100_000,
        "buyForeignValue": 170_000_000_000,
        "sellForeignValue": 100_000_000_000,
        "best1BidVol": 50_000,
        "best2BidVol": 40_000,
        "best3BidVol": 30_000,
        "best1OfferVol": 25_000,
        "best2OfferVol": 20_000,
        "best3OfferVol": 15_000,
    }
    parsed = broker_intel.normalize_ssi_stock_row(raw_ssi)
    assert parsed is not None
    assert parsed["price"] == 47.25
    assert parsed["active_buy_pct"] == 60.0
    assert parsed["foreign_net_bn"] == 70.0
    assert parsed["orderbook_imbalance"] == 2.0
    assert parsed["flow_verdict"] == "DONG_TIEN_LON_GOM"

    # Verify MCP Server v3.0 advertises all 9 read-only tools
    list_resp = mcp_srv.handle_jsonrpc_request({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    assert list_resp is not None
    names = {t["name"] for t in list_resp["result"]["tools"]}
    assert {
        "deep_analyze_ticker",
        "get_broker_orderflow_board",
        "get_ranked_streams",
        "screen_strict_candidates",
    }.issubset(names)

    monkeypatch.setattr(broker_intel, "fetch_ssi_bulk_orderflow", lambda syms=None: {"FPT": parsed})
    board_resp = mcp_srv.handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "get_broker_orderflow_board", "arguments": {"symbols": ["FPT"]}},
        }
    )
    assert board_resp is not None
    assert board_resp["result"]["isError"] is False
    sc = board_resp["result"]["structuredContent"]
    assert sc["tickers"]["FPT"]["foreign_net_bn"] == 70.0
    assert sc["market_summary"]["total_foreign_net_bn"] == 70.0

    monkeypatch.setattr(
        mcp_srv.macro_catalyst,
        "check_live_connections",
        lambda test_symbol="FPT": {"symbol": test_symbol, "ok": True},
    )
    conn_resp = mcp_srv.handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "check_live_connections", "arguments": {"symbol": "HPG"}},
        }
    )
    assert conn_resp is not None
    assert conn_resp["result"]["isError"] is False
    assert conn_resp["result"]["structuredContent"]["symbol"] == "HPG"
