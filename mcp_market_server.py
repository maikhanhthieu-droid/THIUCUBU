#!/usr/bin/env python3
"""Read-Only MCP Server for THIUCUBU (SSI + TCBS + Gemini AI Studio + Macro Shock Playbook).

Security Architecture:
- 100% READ-ONLY: This MCP server never connects to SSI/TCBS order-execution endpoints
  and actively blocks live trading credentials (SSI_PRIVATE_KEY, SSI_TRADING_PIN, etc.).
- Safe to commit & push to GitHub: Contains only code and public/read-only adapters.
  API keys (such as GEMINI_API_KEY) are read from environment variables at runtime.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Mapping

import broker_intel
import fetcher
import macro_catalyst
import memory_engine
import report_streams
import scan


def _redirect_logs_to_stderr() -> None:
    """MCP stdio requires stdout to carry pure JSON-RPC only; route all logs to stderr."""
    root = logging.getLogger()
    for handler in root.handlers:
        if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) is sys.stdout:
            handler.setStream(sys.stderr)


_redirect_logs_to_stderr()


MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "check_account_security",
        "description": (
            "Kiểm tra an toàn tài khoản giao dịch SSI/TCBS. Đảm bảo hệ thống chỉ chạy ở chế độ "
            "Read-Only (chỉ đọc dữ liệu thị trường), tuyệt đối không ảnh hưởng tài khoản giao dịch thật."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "check_live_connections",
        "description": (
            "Kiểm tra trạng thái kết nối thực tế (Live Connection Status) tới SSI iBoard Public API, "
            "TCBS/MCP, Dữ liệu Hàng hóa/Vĩ mô Quốc tế (Heo, Dầu, Vàng, FED/DXY, Sắt thép), và Google AI Studio (Gemini)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "default": "FPT"},
            },
        },
    },
    {
        "name": "get_ssi_tcbs_quote",
        "description": "Lấy dữ liệu báo giá và dòng tiền khối ngoại Read-Only từ SSI / TCBS cho một mã cổ phiếu.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Mã cổ phiếu Việt Nam (VD: FPT, HPG, DBC, VCB)"},
                "prefer": {"type": "string", "enum": ["SSI", "TCBS"], "default": "SSI"},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "scan_major_macro_shocks",
        "description": (
            "Quét các biến động vĩ mô & hàng hóa quốc tế (Thịt heo, Dầu, Vàng, FED/DXY, Sắt thép, Phân bón, Cước biển). "
            "Tự động lọc bỏ biến động nhỏ nhiễu, chỉ giữ các cú sốc lớn kèm danh sách cổ phiếu canh mua và % NAV."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "observations": {
                    "type": "array",
                    "description": "Danh sách biến động đầu vào [{factor, weekly_change_pct, monthly_change_pct}]",
                    "items": {"type": "object"},
                },
                "regime": {"type": "string", "default": "SIDEWAYS"},
            },
        },
    },
    {
        "name": "analyze_scenario_impact",
        "description": (
            "Phân tích kịch bản biến động bằng Tiếng Việt (VD: 'giá thịt heo tăng', 'giá dầu vàng fed biến động', "
            "'giá sắt thép tăng mạnh chú ý gì') -> Trả về cổ phiếu mua gì, % NAV bao nhiêu, và lưu ý rủi ro."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Câu hỏi kịch bản biến động hàng hóa / vĩ mô"},
                "regime": {"type": "string", "default": "SIDEWAYS"},
                "use_gemini": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
    },
    {
        "name": "deep_analyze_ticker",
        "description": (
            "Phân tích chuyên sâu toàn diện 1 mã cổ phiếu: Điểm kiểm toán gắt 8 trụ cột tổ chức (VWAP20/55, "
            "Phân phối O'Neil 25P, VDU, Supertrend, KER), Lọc gắt 6 cổng bứt tốc, Cấu trúc đa khung 1D/1W/1M, "
            "kết hợp dữ liệu trực tiếp SSI/TCBS (Mua/bán chủ động BU/SD, Khối ngoại mua/bán ròng tỷ VND, Sổ lệnh 3 mức, "
            "VWAP khớp lệnh phiên) và Kế hoạch hành động (Vùng hỗ trợ/kháng cự, SL, Trailing, TP, R/R, % NAV)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Mã cổ phiếu (VD: FPT, HPG, SSI, TCB, DBC)"},
                "prefer_broker": {"type": "string", "enum": ["SSI", "TCBS"], "default": "SSI"},
                "live_fetch": {"type": "boolean", "default": True},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "get_broker_orderflow_board",
        "description": (
            "Lấy bảng dòng tiền vi cấu trúc trực tiếp Read-Only từ SSI / TCBS MCP cho danh sách mã: "
            "Tỷ lệ Mua chủ động (%), Khối ngoại ròng (tỷ VND), Áp lực kê lệnh Bid/Ask 3 mức, VWAP phiên và Thỏa thuận."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Danh sách mã cần kiểm tra (bỏ trống để xem tổng hợp toàn thị trường)",
                },
            },
        },
    },
    {
        "name": "get_ranked_streams",
        "description": (
            "Truy xuất toàn bộ kết quả phân luồng rõ ràng của phiên quét gần nhất (Luồng 1 Danh mục, "
            "Luồng 2A Mua Lướt Breakout, Luồng 2B Gom Tích Lũy Nền, Luồng 3 Gom Sớm E1-E3, Luồng 4 Kỹ Thuật Đáy/Đỉnh, "
            "Luồng 5A Retest Lành Mạnh, Luồng 5B Break Xịt Cần Né)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "stream": {
                    "type": "string",
                    "description": "Lọc theo luồng cụ thể (all, portfolio, opportunity, early, technical, structure)",
                    "default": "all",
                },
            },
        },
    },
    {
        "name": "screen_strict_candidates",
        "description": (
            "Lọc danh sách ứng viên cổ phiếu đạt chuẩn điểm số gắt (8 trụ cột tổ chức + 6 cổng bứt tốc) "
            "kèm bộ lọc ngành, điểm tối thiểu, dòng tiền khối ngoại và mua chủ động SSI/TCBS."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_score": {"type": "integer", "default": 78},
                "sector": {"type": "string", "description": "Tên ngành tùy chọn (VD: Bank, Chung khoan, Thep, Dau khi)"},
                "require_strict_conviction": {"type": "boolean", "default": False},
                "require_positive_foreign": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 12},
            },
        },
    },
    {
        "name": "get_dual_memory_state",
        "description": (
            "Xem toàn bộ trạng thái Hệ Thống 2 Bộ Nhớ (THIUCUBU v4.0): Bộ nhớ 1 (Danh mục nắm giữ & ngành), "
            "Bộ nhớ 2 (Cổ lọc tạm từ Luồng 4 để Luồng 2 & 3 soi sâu 1H–1D–1W), danh sách mã vừa bị Luồng 5 xóa/khóa, "
            "và Hạn mức ngân sách % NAV mua mới khả dụng."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "analyze_mtf_1h_1d_1w",
        "description": (
            "Phân tích so sánh đồng thuận 3 khung thời gian Giờ (1H) – Ngày (1D) – Tuần (1W) kèm chỉ báo KST, MACD, RSI, "
            "4 cổng gom sớm chiết khấu sâu và quyết định chính xác % Vào Tiền (% vị thế & % NAV) cho 1 hoặc danh sách mã."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Danh sách mã cổ phiếu (VD: ['FPT', 'HPG', 'SSI'])",
                },
                "live_fetch": {"type": "boolean", "default": True},
            },
            "required": ["symbols"],
        },
    },
    {
        "name": "benchmark_data_channels",
        "description": (
            "Đo tốc độ phản hồi thực tế (ms) và kiểm tra trạng thái Circuit Breaker của toàn bộ kênh dữ liệu Read-Only: "
            "SSI (1D, 1H & Bảng điện 3 sàn), DNSE (1D & 1H), VCI (1D & 1H), KBS (1D), FiinQuant, TCBS và Vĩ mô Quốc tế."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "default": "FPT"},
            },
        },
    },
]


def _load_latest_scanner_context() -> tuple[dict[str, Any], dict[str, Any], str]:
    """Load latest local scanner results and metrics if available to enrich macro picks."""
    alerts = scan.json_load(Path("data/session_alerts_latest.json"), {})
    regime_name = "SIDEWAYS"
    if isinstance(alerts, Mapping):
        reg = alerts.get("market_regime")
        if isinstance(reg, Mapping) and reg.get("regime"):
            regime_name = str(reg["regime"])

    raw_results = scan.json_load(Path("data/results_latest.json"), [])
    results_map: dict[str, Any] = {}
    if isinstance(raw_results, list):
        for item in raw_results:
            if isinstance(item, Mapping) and item.get("symbol"):
                sym = str(item["symbol"]).upper()
                try:
                    results_map[sym] = scan.ScanResult(**item)
                except TypeError:
                    pass

    metrics_map: dict[str, Any] = {}
    if isinstance(alerts, Mapping) and isinstance(alerts.get("advanced_top"), Mapping):
        metrics_map = dict(alerts["advanced_top"])
    return results_map, metrics_map, regime_name


def handle_tool_call(name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Execute one MCP tool call safely in Read-Only mode."""
    args = dict(arguments or {})
    if name == "check_account_security":
        return macro_catalyst.verify_account_safety()

    if name == "check_live_connections":
        symbol = str(args.get("symbol") or "FPT").strip().upper()
        return macro_catalyst.check_live_connections(test_symbol=symbol)

    if name == "get_ssi_tcbs_quote":
        symbol = str(args.get("symbol") or "VNINDEX").strip().upper()
        prefer = str(args.get("prefer") or "SSI").strip().upper()
        return macro_catalyst.fetch_ssi_tcbs_snapshot(symbol, prefer=prefer)

    results_map, metrics_map, detected_regime = _load_latest_scanner_context()
    regime = str(args.get("regime") or detected_regime or "SIDEWAYS").upper()

    if name == "scan_major_macro_shocks":
        obs = args.get("observations") if isinstance(args.get("observations"), list) else None
        return macro_catalyst.evaluate_all_major_shocks(
            obs,
            results=results_map,
            metrics=metrics_map,
            regime=regime,
        )

    if name == "analyze_scenario_impact":
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("Missing required argument: query")
        use_gemini = bool(args.get("use_gemini", True))
        if use_gemini:
            return macro_catalyst.ask_gemini_macro_advisor(
                query,
                results=results_map,
                metrics=metrics_map,
                regime=regime,
            )
        return macro_catalyst.parse_natural_scenario(
            query,
            results=results_map,
            metrics=metrics_map,
            regime=regime,
        )

    if name == "deep_analyze_ticker":
        sym = str(args.get("symbol") or "").strip().upper()
        if not sym:
            raise ValueError("Missing required argument: symbol")
        prefer = str(args.get("prefer_broker") or "SSI").strip().upper()
        live_fetch = bool(args.get("live_fetch", True))
        return broker_intel.deep_analyze_symbol(
            sym,
            results=results_map,
            metrics=metrics_map,
            prefer_broker=prefer,
            live_fetch=live_fetch,
        )

    if name == "get_broker_orderflow_board":
        raw_syms = args.get("symbols")
        syms = [str(s).strip().upper() for s in raw_syms if str(s).strip()] if isinstance(raw_syms, list) else []
        board = broker_intel.fetch_ssi_bulk_orderflow(syms or None)
        summary = broker_intel.summarize_market_foreign_and_active_flow(board)
        return {
            "account_safety": macro_catalyst.verify_account_safety(),
            "requested_symbols": syms,
            "market_summary": summary,
            "tickers": {k: board[k] for k in syms if k in board} if syms else dict(list(board.items())[:25]),
        }

    if name == "get_ranked_streams":
        alerts = scan.json_load(Path("data/session_alerts_latest.json"), {})
        five = alerts.get("five_streams") if isinstance(alerts, Mapping) else None
        if not isinstance(five, Mapping):
            streams = report_streams.classify_streams(results_map, metrics_map, {})
            five = report_streams.serialize_streams(streams, metrics_map)
        target = str(args.get("stream") or "all").strip().lower()
        if target != "all" and isinstance(five.get("streams"), Mapping) and target in five["streams"]:
            return {
                "regime": regime,
                "stream": target,
                "items": five["streams"][target],
                "sub_streams": (five.get("sub_streams") or {}),
            }
        return {"regime": regime, **dict(five)}

    if name == "screen_strict_candidates":
        min_score = int(args.get("min_score") or 78)
        sector_filter = str(args.get("sector") or "").strip().lower()
        req_strict = bool(args.get("require_strict_conviction", False))
        req_foreign = bool(args.get("require_positive_foreign", False))
        limit = max(1, min(int(args.get("limit") or 12), 50))
        board = broker_intel.fetch_ssi_bulk_orderflow(list(results_map.keys())) if req_foreign else {}

        candidates: list[dict[str, Any]] = []
        for sym, res in results_map.items():
            if sym == "VNINDEX" or getattr(res, "failed_break", False):
                continue
            if sector_filter and sector_filter not in str(getattr(res, "sector", "")).lower():
                continue
            m = metrics_map.get(sym, {})
            adv = int(m.get("advanced_score") or getattr(res, "win_score", 0))
            if adv < min_score:
                continue
            accel = m.get("breakout_acceleration") or {}
            if req_strict and not accel.get("strict_conviction"):
                continue
            bf = board.get(sym) or m.get("broker_flow") or {}
            if req_foreign and float(bf.get("foreign_net_bn") or 0.0) <= 0.0:
                continue
            candidates.append(
                {
                    "symbol": sym,
                    "sector": getattr(res, "sector", "Other"),
                    "close": getattr(res, "close", None),
                    "strict_score": adv,
                    "grade": m.get("grade") or getattr(res, "grade", ""),
                    "strict_conviction": bool(accel.get("strict_conviction")),
                    "acceleration_tier": accel.get("tier"),
                    "pillars_passed": (m.get("institutional_audit") or {}).get("pillars_passed"),
                    "foreign_net_bn": bf.get("foreign_net_bn"),
                    "active_buy_pct": bf.get("active_buy_pct"),
                }
            )
        candidates.sort(key=lambda x: (int(x["strict_score"]), float(x.get("foreign_net_bn") or 0.0)), reverse=True)
        return {
            "regime": regime,
            "count": len(candidates[:limit]),
            "candidates": candidates[:limit],
        }

    if name == "get_dual_memory_state":
        alerts = scan.json_load(Path("data/session_alerts_latest.json"), {})
        reg_obj = alerts.get("market_regime") if isinstance(alerts, Mapping) else {"regime": regime}
        sys_obj = alerts.get("systemic_regime") if isinstance(alerts, Mapping) else {}
        p_mem = memory_engine.inspect_portfolio_memory(None, results_map)
        c_mem = memory_engine.load_candidate_memory()
        budget = memory_engine.compute_capital_budget(reg_obj, sys_obj, p_mem)
        return {
            "account_safety": macro_catalyst.verify_account_safety(),
            "portfolio_memory_1": p_mem,
            "candidate_memory_2": c_mem,
            "capital_allocation_budget": budget,
        }

    if name == "analyze_mtf_1h_1d_1w":
        raw_syms = args.get("symbols") or []
        syms = [str(s).strip().upper() for s in raw_syms if str(s).strip()][:12]
        if not syms:
            raise ValueError("Missing required argument: symbols")
        live_fetch = bool(args.get("live_fetch", True))
        analyses = []
        for sym in syms:
            deep = broker_intel.deep_analyze_symbol(
                sym,
                results=results_map,
                metrics=metrics_map,
                live_fetch=live_fetch,
            )
            analyses.append(
                {
                    "symbol": sym,
                    "close": deep.get("close"),
                    "scores": deep.get("scores"),
                    "mtf_1h_1d_1w": deep.get("mtf_1h_1d_1w_confluence"),
                    "elite_stream3_4gate": deep.get("elite_stream3_4gate"),
                    "entry_capital_sizing": deep.get("entry_capital_sizing"),
                    "broker_orderflow_summary": (deep.get("broker_orderflow_ssi_tcbs") or {}).get("summary_vi"),
                }
            )
        return {
            "regime": regime,
            "count": len(analyses),
            "analyses": analyses,
        }

    if name == "benchmark_data_channels":
        sym = str(args.get("symbol") or "FPT").strip().upper()
        benchmarks: dict[str, Any] = {}
        for src in ("DNSE", "SSI", "VCI", "KBS"):
            t0 = time.perf_counter()
            try:
                df_1d = fetcher.fetch_source_history(src, sym, "2026-08-01", "2026-12-08", resolution="1D")
                benchmarks[f"{src}_1D"] = {
                    "ok": True,
                    "bars": len(df_1d),
                    "last_close": float(df_1d["close"].iloc[-1]),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }
            except Exception as exc:
                benchmarks[f"{src}_1D"] = {
                    "ok": False,
                    "error": str(exc)[:160],
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }
        for src in ("DNSE", "SSI", "VCI"):
            t0 = time.perf_counter()
            try:
                df_1h = fetcher.fetch_source_history(src, sym, "2026-10-25", "2026-12-08", resolution="1H")
                benchmarks[f"{src}_1H"] = {
                    "ok": True,
                    "bars": len(df_1h),
                    "last_close": float(df_1h["close"].iloc[-1]),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }
            except Exception as exc:
                benchmarks[f"{src}_1H"] = {
                    "ok": False,
                    "error": str(exc)[:160],
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }
        t0 = time.perf_counter()
        board = broker_intel.fetch_ssi_bulk_orderflow([sym], force_refresh=True)
        benchmarks["SSI_BULK_3_EXCHANGES"] = {
            "ok": sym in board,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
        return {
            "symbol": sym,
            "account_safety": macro_catalyst.verify_account_safety(),
            "benchmarks": benchmarks,
            "provider_health_registry": fetcher.PROVIDER_HEALTH.snapshot(),
        }

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_jsonrpc_request(request: Mapping[str, Any]) -> dict[str, Any] | None:
    """Process a single MCP JSON-RPC 2.0 request message."""
    method = str(request.get("method") or "")
    req_id = request.get("id")

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "thiucubu-readonly-market-mcp",
                    "version": "4.0.0",
                },
            },
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": MCP_TOOLS},
        }

    if method == "tools/call":
        params = request.get("params") if isinstance(request.get("params"), Mapping) else {}
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), Mapping) else {}
        try:
            output = handle_tool_call(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(output, ensure_ascii=False),
                        }
                    ],
                    "structuredContent": output,
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> None:
    """Run MCP server over stdin/stdout (JSON-RPC 2.0 line-delimited)."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(req, Mapping):
            continue
        resp = handle_jsonrpc_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="THIUCUBU Read-Only Market & Macro Catalyst MCP Server")
    parser.add_argument("--query", help="Phân tích nhanh kịch bản vĩ mô/hàng hóa bằng Tiếng Việt")
    parser.add_argument("--deep", help="Phân tích chuyên sâu toàn diện 1 mã cổ phiếu (VD: --deep FPT)")
    parser.add_argument("--check-security", action="store_true", help="Kiểm tra an toàn tài khoản giao dịch SSI/TCBS")
    parser.add_argument(
        "--check-connections",
        action="store_true",
        help="Kiểm tra trạng thái kết nối trực tiếp SSI, TCBS, Vĩ mô Quốc tế và Google AI Studio",
    )
    args = parser.parse_args()

    if args.check_security:
        print(json.dumps(macro_catalyst.verify_account_safety(), ensure_ascii=False, indent=2))
        return
    if args.check_connections:
        print(json.dumps(macro_catalyst.check_live_connections(), ensure_ascii=False, indent=2))
        return
    if args.deep:
        res = handle_tool_call("deep_analyze_ticker", {"symbol": args.deep})
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if args.query:
        res = handle_tool_call("analyze_scenario_impact", {"query": args.query})
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    serve_stdio()


if __name__ == "__main__":
    main()
