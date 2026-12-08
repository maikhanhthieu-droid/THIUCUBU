#!/usr/bin/env python3
from __future__ import annotations

import logging
import math
import os
import random
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

import fetcher
import market_phase
import scan
import scoring
import sector_rotation
import signal_tracker
import technical_features

logger = logging.getLogger("thieucutoo.intel")
DATA_DIR = scan.DATA_DIR
VN_TZ = scan.VN_TZ
TRACKER_PATH = DATA_DIR / "signal_tracker.json"
PORTFOLIO_STATE_PATH = DATA_DIR / "portfolio_threshold_state.json"
INDEX_ALIASES = {"VNINDEX": ["VNINDEX", "^VNINDEX", "VN-INDEX"]}


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        value = float(value)
        if math.isnan(value) or math.isinf(value):
            return default
        return value
    except Exception:
        return default


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def env_int(name: str, default: int, min_value: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(min_value, int(raw))
    except ValueError:
        return default


def is_cache_fresh_today(path: Path, ttl_minutes: int) -> bool:
    if not path.exists():
        return False
    mtime = path.stat().st_mtime
    file_date = datetime.fromtimestamp(mtime, tz=VN_TZ).date()
    if file_date < datetime.now(VN_TZ).date():
        return False
    return (time.time() - mtime) <= ttl_minutes * 60


_FRAME_CACHE: dict[tuple[int, int, str, float], pd.DataFrame] = {}


def validate_ohlcv(df: pd.DataFrame | None) -> pd.DataFrame | None:
    if df is None or df.empty:
        return None
    if df.attrs.get("_ohlcv_validated") is True and df.attrs.get("_ohlcv_len") == len(df):
        return df
    required = {"time", "open", "high", "low", "close", "volume"}
    if not required.issubset(df.columns):
        return None
    out = df.copy()
    if not pd.api.types.is_datetime64_any_dtype(out["time"]):
        out["time"] = pd.to_datetime(out["time"], errors="coerce")
    for col in ["open", "high", "low", "close", "volume"]:
        if not pd.api.types.is_numeric_dtype(out[col]):
            out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["time", "open", "high", "low", "close", "volume"])
    out = out[(out[["open", "high", "low", "close"]] > 0).all(axis=1)]
    out = out[out["volume"] > 0]
    out = out[out["high"] >= out[["open", "close", "low"]].max(axis=1)]
    out = out[out["low"] <= out[["open", "close", "high"]].min(axis=1)]
    out = out.sort_values("time").drop_duplicates("time", keep="last").reset_index(drop=True)
    if out.empty:
        return None
    daily_return = out["close"].pct_change().abs()
    out = out[daily_return.isna() | (daily_return < 0.50)].copy()
    if out.empty:
        return None
    out = out.reset_index(drop=True)
    out.attrs["_ohlcv_validated"] = True
    out.attrs["_ohlcv_len"] = len(out)
    return out


def assess_ohlcv_quality(df: pd.DataFrame | None, symbol: str = "") -> dict[str, Any]:
    """Evaluate subtle OHLCV data anomalies (gaps, flat streaks, zero-range bars, jump suspects)."""
    if df is None or df.empty:
        return {
            "bars": 0,
            "quality_score": 0,
            "max_gap_days": None,
            "flat_close_streak": 0,
            "zero_range_ratio": 1.0,
            "extreme_jump_count": 0,
            "anomalies": ["EMPTY_DATA"],
        }
    recent60 = df.tail(60).copy()
    recent20 = df.tail(20).copy()
    anomalies: list[str] = []
    penalty = 0

    times = pd.to_datetime(recent60["time"], errors="coerce").dropna()
    max_gap_days = 0
    if len(times) >= 2:
        gaps = times.diff().dt.days.dropna()
        if not gaps.empty:
            max_gap_days = int(gaps.max())
            if max_gap_days > 12:
                anomalies.append(f"GAP_{max_gap_days}D")
                penalty += 20 if max_gap_days > 20 else 10

    closes = pd.to_numeric(recent20["close"], errors="coerce").dropna().tolist()
    flat_streak = 0
    for idx in range(len(closes) - 1, 0, -1):
        if abs(closes[idx] - closes[idx - 1]) <= 1e-9:
            flat_streak += 1
        else:
            break
    if flat_streak >= 5:
        anomalies.append(f"FLAT_CLOSE_{flat_streak}D")
        penalty += 25

    zero_range_ratio = 0.0
    if not recent20.empty:
        zero_bars = int((recent20["high"] <= recent20["low"] + 1e-9).sum())
        zero_range_ratio = round(zero_bars / len(recent20), 3)
        if zero_range_ratio >= 0.35:
            anomalies.append("HIGH_ZERO_RANGE")
            penalty += 20

    is_index = symbol.upper() in {"VNINDEX", "^VNINDEX", "VN-INDEX", "VN30", "HNX30"}
    jumps = recent60["close"].pct_change().abs().dropna()
    jump_threshold = 0.06 if is_index else 0.155
    extreme_jump_count = int((jumps > jump_threshold).sum())
    if extreme_jump_count >= 1:
        anomalies.append(f"EXTREME_JUMP_{extreme_jump_count}")
        penalty += min(30, extreme_jump_count * 15)

    if len(df) < 120:
        anomalies.append("SHORT_HISTORY")
        penalty += 15

    score = int(clamp(100 - penalty, 0, 100))
    return {
        "bars": len(df),
        "quality_score": score,
        "max_gap_days": max_gap_days,
        "flat_close_streak": flat_streak,
        "zero_range_ratio": zero_range_ratio,
        "extreme_jump_count": extreme_jump_count,
        "anomalies": anomalies,
    }


def symbol_aliases(symbol: str) -> list[str]:
    return INDEX_ALIASES.get(symbol.upper(), [symbol])


def fetch_ohlcv_safe(symbol: str, bars: int = 260, force_refresh: bool = False) -> pd.DataFrame | None:
    import scan_safe

    ttl = 480 if not force_refresh else 0
    path = scan.cache_path(symbol, bars)
    if not force_refresh and is_cache_fresh_today(path, ttl):
        cached = validate_ohlcv(scan.read_cache_frame(path))
        if cached is not None and len(cached) >= 80:
            return fetcher.canonicalize_price_units(cached.tail(bars).reset_index(drop=True), symbol)

    attempts = env_int("SCAN_FETCH_MAX_ATTEMPTS", 3, min_value=1)
    days_back = max(300, int(bars * 1.7))
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=days_back)).strftime("%Y-%m-%d")
    for attempt in range(attempts):
        for alias in symbol_aliases(symbol):
            for source in scan_safe.source_order_for_symbol(alias):
                limiter = scan_safe.API_LIMITERS[source]
                if limiter.disabled:
                    continue
                limiter.wait_turn(alias)
                try:
                    raw = scan_safe.fetch_source_history(source, alias, start, end)
                    raw_attrs = dict(getattr(raw, "attrs", {}))
                    df = validate_ohlcv(scan.normalize_ohlcv(raw))
                    if df is not None and len(df) >= 80:
                        df.attrs.update(raw_attrs)
                        df = fetcher.canonicalize_price_units(df, symbol, source)
                        if df is None:
                            continue
                        limiter.record_success()
                        df = df.tail(bars).reset_index(drop=True)
                        scan.write_cache_frame(path, df)
                        return df
                    logger.warning("[%s] %s/%s returned insufficient data", source, symbol, alias)
                except SystemExit as exc:
                    logger.warning("[%s] %s/%s stopped by data quota: %s", source, symbol, alias, str(exc).splitlines()[0])
                    if scan_safe.is_rate_limit_error(exc):
                        limiter.record_failure(
                            is_rate_limit=True,
                            retry_after_seconds=scan_safe.extract_retry_after_seconds(exc),
                        )
                    else:
                        limiter.disable(str(exc)[:180])
                except Exception as exc:
                    logger.warning("[%s] %s/%s failed: %s", source, symbol, alias, exc)
                    if scan_safe.is_unsupported_source_error(exc):
                        limiter.disable(str(exc)[:180])
                    elif scan_safe.is_invalid_symbol_error(exc):
                        logger.warning("[%s] %s/%s invalid symbol, skipping source penalty", source, symbol, alias)
                    else:
                        limiter.record_failure(
                            is_rate_limit=scan_safe.is_rate_limit_error(exc),
                            retry_after_seconds=scan_safe.extract_retry_after_seconds(exc),
                        )
        if attempt + 1 < attempts:
            wait = (2 ** attempt) + random.uniform(0, 1)
            logger.warning("[%s] retry %s/%s after %.1fs", symbol, attempt + 2, attempts, wait)
            time.sleep(wait)
    cached = scan.read_stale_cache(path)
    if cached is not None:
        return fetcher.canonicalize_price_units(cached.tail(bars).reset_index(drop=True), symbol)
    return None


def frame_from_history(history_store: dict[str, Any], symbol: str) -> pd.DataFrame | None:
    rows = history_store.get(symbol)
    if not rows:
        return None
    try:
        last_row = rows[-1] if isinstance(rows, list) else None
        cache_key = (
            id(rows),
            len(rows),
            str(last_row.get("time", "")) if isinstance(last_row, Mapping) else "",
            safe_float(last_row.get("close")) if isinstance(last_row, Mapping) else 0.0,
        )
        cached = _FRAME_CACHE.get(cache_key)
        if cached is not None:
            return cached
        validated = validate_ohlcv(pd.DataFrame(rows))
        if validated is not None:
            if len(_FRAME_CACHE) > 512:
                _FRAME_CACHE.clear()
            _FRAME_CACHE[cache_key] = validated
        return validated
    except Exception:
        return None


def weekly_trend(df: pd.DataFrame | None) -> dict[str, Any]:
    if df is None or len(df) < 80:
        return {"weekly_uptrend": False, "weekly_above_ema13": False, "weekly_ema13_slope": 0.0}
    if df.attrs.get("_ohlcv_validated") is True and pd.api.types.is_datetime64_any_dtype(df["time"]):
        data = df
    else:
        data = df.copy()
        data["time"] = pd.to_datetime(data["time"], errors="coerce")
        data = data.dropna(subset=["time"]).sort_values("time")
    weekly = data.resample("W-FRI", on="time").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    if len(weekly) < 30:
        return {"weekly_uptrend": False, "weekly_above_ema13": False, "weekly_ema13_slope": 0.0}
    ema13w = scan.ema(weekly["close"], 13)
    ema26w = scan.ema(weekly["close"], 26)
    base = safe_float(ema13w.iloc[-4], safe_float(ema13w.iloc[-1], 1.0))
    slope = (safe_float(ema13w.iloc[-1]) - base) / max(abs(base), 1e-9)
    return {
        "weekly_uptrend": bool(ema13w.iloc[-1] > ema26w.iloc[-1]),
        "weekly_above_ema13": bool(weekly["close"].iloc[-1] > ema13w.iloc[-1]),
        "weekly_ema13_slope": round(slope, 4),
    }


def volume_patterns(df: pd.DataFrame | None) -> dict[str, Any]:
    base = {"accumulation_ratio": 1.0, "vol_contraction": False, "vol_expansion_up": False, "churning": False}
    if df is None or len(df) < 25:
        return base
    vol = df["volume"]
    close = df["close"]
    vol_avg20 = vol.rolling(20).mean()
    recent = df.tail(15)
    up_vol = safe_float(recent[recent["close"] >= recent["open"]]["volume"].mean())
    dn_vol = safe_float(recent[recent["close"] < recent["open"]]["volume"].mean())
    ratio = 9.99 if dn_vol <= 0 and up_vol > 0 else (up_vol / max(dn_vol, 1.0))
    ratio = min(ratio, 9.99)
    prev_close = safe_float(close.iloc[-2], safe_float(close.iloc[-1], 1.0))
    return {
        "accumulation_ratio": round(ratio, 2),
        "vol_contraction": bool(vol.tail(5).mean() < safe_float(vol_avg20.iloc[-1]) * 0.70),
        "vol_expansion_up": bool(vol.iloc[-1] > safe_float(vol_avg20.iloc[-1]) * 1.50 and close.iloc[-1] > close.iloc[-2]),
        "churning": bool(vol.iloc[-1] > safe_float(vol_avg20.iloc[-1]) * 2.0 and abs(close.iloc[-1] - close.iloc[-2]) / max(prev_close, 1e-9) < 0.005),
    }


def find_key_levels(df: pd.DataFrame | None, n: int = 5) -> dict[str, Any]:
    if df is None or len(df) < n * 4:
        return {"resistance": None, "support": None, "risk_reward": None}
    highs = df["high"].rolling(n, center=True).max()
    lows = df["low"].rolling(n, center=True).min()
    pivot_highs = df["high"][df["high"] == highs].tail(10)
    pivot_lows = df["low"][df["low"] == lows].tail(10)
    close = safe_float(df["close"].iloc[-1])
    nearest_res = pivot_highs[pivot_highs > close].min()
    nearest_sup = pivot_lows[pivot_lows < close].max()
    has_res = pd.notna(nearest_res)
    has_sup = pd.notna(nearest_sup)
    rr = None
    if has_res and has_sup and close - float(nearest_sup) > 0:
        rr = (float(nearest_res) - close) / (close - float(nearest_sup))
    return {
        "resistance": round(float(nearest_res), 2) if has_res else None,
        "support": round(float(nearest_sup), 2) if has_sup else None,
        "risk_reward": round(float(rr), 2) if rr is not None else None,
    }


def vcp_quality(df: pd.DataFrame | None) -> dict[str, Any]:
    if df is None or len(df) < 35:
        return {"vcp_contracting": False, "contraction_degree": 0.0, "vcp_score": 0}
    ranges: list[float] = []
    for window in [30, 20, 10]:
        seg = df.tail(window).head(10)
        mean_close = safe_float(seg["close"].mean(), 1.0)
        ranges.append((safe_float(seg["high"].max()) - safe_float(seg["low"].min())) / max(mean_close, 1e-9))
    contracting = all(ranges[i] > ranges[i + 1] for i in range(len(ranges) - 1))
    degree = (ranges[0] - ranges[-1]) / max(ranges[0], 0.01)
    return {"vcp_contracting": bool(contracting), "contraction_degree": round(degree, 3), "vcp_score": int(clamp(degree * 40, 0, 40)) if contracting else 0}


def relative_strength(df: pd.DataFrame | None, df_index: pd.DataFrame | None, periods: tuple[int, ...] = (20, 60, 120)) -> dict[str, Any]:
    out: dict[str, Any] = {f"rs_{p}d": 0.0 for p in periods}
    out["rs_score"] = 50
    if df is None or df_index is None or df.empty or df_index.empty:
        return out
    values: list[float] = []
    for p in periods:
        if len(df) <= p or len(df_index) <= p:
            continue
        sb = safe_float(df["close"].iloc[-p])
        ib = safe_float(df_index["close"].iloc[-p])
        if sb <= 0 or ib <= 0:
            continue
        rs = round((safe_float(df["close"].iloc[-1]) / sb - safe_float(df_index["close"].iloc[-1]) / ib) * 100, 2)
        out[f"rs_{p}d"] = rs
        values.append(rs)
    if values:
        out["rs_score"] = int(clamp(sum(values) / len(values) * 2 + 50))
    return out


def market_regime(df_index: pd.DataFrame | None) -> dict[str, Any]:
    default = {"regime": "UNKNOWN", "risk_multiplier": 0.5, "above_ema50": False, "above_ema200": False, "ema50_slope_pct": 0.0, "days_above_50_of_20": 0}
    if df_index is None or len(df_index) < 210:
        return default
    close = df_index["close"]
    ema50 = scan.ema(close, 50)
    ema200 = scan.ema(close, 200)
    above50 = bool(close.iloc[-1] > ema50.iloc[-1])
    above200 = bool(close.iloc[-1] > ema200.iloc[-1])
    base = safe_float(ema50.iloc[-10], safe_float(ema50.iloc[-1], 1.0))
    slope = (safe_float(ema50.iloc[-1]) - base) / max(abs(base), 1e-9)
    days = int((close.tail(20) > ema50.tail(20)).sum())
    if above200 and above50 and days >= 14:
        regime, mult = "BULL", 1.0
    elif above200 and days >= 10:
        regime, mult = "RECOVERY", 0.7
    elif not above200:
        regime, mult = "BEAR", 0.3
    else:
        regime, mult = "CHOPPY", 0.5
    return {"regime": regime, "risk_multiplier": mult, "above_ema50": above50, "above_ema200": above200, "ema50_slope_pct": round(slope * 100, 2), "days_above_50_of_20": days}


def compute_atr(df: pd.DataFrame | None, length: int = 14) -> float | None:
    if df is None or len(df) < length + 1:
        return None
    high = pd.to_numeric(df["high"], errors="coerce")
    low = pd.to_numeric(df["low"], errors="coerce")
    close = pd.to_numeric(df["close"], errors="coerce")
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_val = safe_float(tr.rolling(length).mean().iloc[-1], 0.0)
    return round(atr_val, 4) if atr_val > 0 else None


def compute_trade_levels(
    result: scan.ScanResult,
    levels: dict[str, Any],
    df: pd.DataFrame | None = None,
    regime: str = "UNKNOWN",
) -> dict[str, Any]:
    close = safe_float(result.close)
    if close <= 0:
        return {"stop_loss": None, "take_profit": None, "risk_reward": None}
    stop_pct = {"G1": 0.07, "G2": 0.08, "G3": 0.09, "G4": 0.10, "G5": 0.12, "G6": 0.12, "G7": 0.15}
    target_pct = {"G1": 0.15, "G2": 0.18, "G3": 0.20, "G4": 0.22, "G5": 0.25, "G6": 0.22, "G7": 0.25}
    support = levels.get("support")
    resistance = levels.get("resistance")
    group = getattr(result, "discount_group", "G4")
    sl_default = close * (1 - stop_pct.get(group, 0.10))
    sl = max(float(support) * 0.99, sl_default) if support else sl_default
    tp_default = close * (1 + target_pct.get(group, 0.20))
    tp = float(resistance) if resistance and float(resistance) > close * 1.05 else tp_default
    rr = (tp - close) / (close - sl) if close - sl > 0 else None
    risk_pct = round((close - sl) / close * 100.0, 2) if close > sl else None

    atr_14 = compute_atr(df, 14)
    atr_pct = round(atr_14 / close * 100.0, 2) if atr_14 else None
    chandelier_stop: float | None = None
    ema20_val: float | None = None
    trailing_state = "SAFE"

    if df is not None and len(df) >= 22:
        high22 = safe_float(df["high"].tail(22).max(), close)
        if atr_14 is not None and atr_14 > 0:
            chandelier_stop = round(max(0.01, high22 - 2.5 * atr_14), 2)
        ema20_series = scan.ema(df["close"], 20)
        ema20_val = round(safe_float(ema20_series.iloc[-1], close), 2)
        below_chandelier = chandelier_stop is not None and close < chandelier_stop
        below_ema20 = ema20_val is not None and close < ema20_val
        if close <= sl or (below_chandelier and below_ema20):
            trailing_state = "BROKEN"
        elif below_chandelier or below_ema20:
            trailing_state = "TIGHTEN"

    regime_mult = {"BULL": 1.0, "RECOVERY": 0.75, "CHOPPY": 0.5, "UNKNOWN": 0.5, "BEAR": 0.0}.get(
        str(regime).upper(), 0.5
    )
    eff_risk_frac = max((risk_pct or 8.0) / 100.0, 0.03)
    raw_weight = min(15.0, (0.01 / eff_risk_frac) * 100.0) * regime_mult
    suggested_weight_pct = round(raw_weight, 1)

    return {
        "stop_loss": round(sl, 2),
        "take_profit": round(tp, 2),
        "risk_reward": round(float(rr), 2) if rr is not None else None,
        "risk_pct": risk_pct,
        "atr_14": round(atr_14, 2) if atr_14 is not None else None,
        "atr_pct": atr_pct,
        "chandelier_stop": chandelier_stop,
        "ema20": ema20_val,
        "trailing_state": trailing_state,
        "suggested_weight_pct": suggested_weight_pct,
    }


def position_size(rr: Any, score: int, regime: str) -> str:
    rr = safe_float(rr)
    if regime == "BEAR":
        return "KHONG MUA (thi truong downtrend)"
    if score < 60:
        return "NHO / THEO DOI (~2% danh muc)"
    if score >= 80 and rr >= 2.5 and regime == "BULL":
        return "FULL SIZE (~10% danh muc)"
    if score >= 70 and rr >= 2.0:
        return "3/4 SIZE (~8% danh muc)"
    if score >= 60 and rr >= 1.5:
        return "1/2 SIZE (pilot ~5% danh muc)"
    return "NHO / THEO DOI (~2% danh muc)"


def advanced_signal(
    symbol: str,
    df: pd.DataFrame | None,
    result: scan.ScanResult,
    df_index: pd.DataFrame | None,
    regime: dict[str, Any],
    *,
    broker_flow: Mapping[str, Any] | None = None,
    df_1h: pd.DataFrame | None = None,
) -> dict[str, Any]:
    name = str(regime.get("regime", "UNKNOWN"))
    weekly = weekly_trend(df)
    volume = volume_patterns(df)
    levels = find_key_levels(df)
    vcp = vcp_quality(df)
    rs = relative_strength(df, df_index)
    trade = compute_trade_levels(result, levels, df=df, regime=name)
    data_quality_detail = assess_ohlcv_quality(df, symbol)
    structure = market_phase.analyze_market_structure(df)
    technical_watch = technical_features.analyze_technical_watch(df)
    early_accumulation = technical_features.analyze_early_accumulation(
        df,
        result,
        structure=structure.to_dict(),
        technical=technical_watch,
        relative_strength=rs,
    )
    breakout_acceleration = technical_features.analyze_breakout_acceleration(
        df,
        result,
        df_index,
    )
    rr = trade.get("risk_reward")
    weekly_score = (
        (42 if weekly["weekly_uptrend"] else 12)
        + (30 if weekly["weekly_above_ema13"] else 8)
        + (18 if weekly["weekly_ema13_slope"] > 0 else 0)
        + min(int(vcp["vcp_score"]), 10)
    )
    volume_score = (
        (38 if volume["accumulation_ratio"] >= 1.30 else 22 if volume["accumulation_ratio"] >= 1.0 else 8)
        + (24 if volume["vol_contraction"] else 0)
        + (28 if volume["vol_expansion_up"] else 0)
        + (10 if result.obv_up else 0)
    )
    rr_value = safe_float(rr)
    rr_score = 90 if rr_value >= 2.5 else 72 if rr_value >= 1.8 else 55 if rr_value >= 1.2 else 25
    adv = scoring.enhanced_daily_score(
        base_score=int(result.win_score),
        weekly_score=clamp(weekly_score),
        volume_score=clamp(volume_score),
        rs_score=int(rs["rs_score"]),
        rr_score=rr_score,
        regime=name,
        churning=bool(volume["churning"]),
    )
    if breakout_acceleration.get("strict_conviction"):
        bonus = 3 if breakout_acceleration.get("tier") == "SQUEEZE_IGNITION" else 2
        adv = min(scoring.MAX_SCORE, adv + bonus)
    elif safe_float(breakout_acceleration.get("cmf_20"), 0.0) <= -0.12:
        adv = max(0, adv - 4)

    is_index = symbol.upper() in {"VNINDEX", "^VNINDEX", "VN-INDEX", "VN30", "HNX30"} or result.sector == "Index"
    structure_dict = structure.to_dict()
    institutional_audit = technical_features.analyze_institutional_strictness(
        df,
        result,
        accel=breakout_acceleration,
        weekly=weekly,
        rs=rs,
        trade=trade,
        broker_flow=broker_flow,
    )
    redistribution = technical_features.detect_redistribution(
        df,
        result,
        structure=structure_dict,
        inst_audit=institutional_audit,
        broker_flow=broker_flow,
    )
    mtf_confluence = technical_features.analyze_mtf_1h_1d_1w(
        df,
        df_1h,
        result,
        structure=structure_dict,
        broker_flow=broker_flow,
    )
    early_accumulation = technical_features.evaluate_elite_stream3(
        df,
        df_1h,
        result,
        structure=structure_dict,
        technical=technical_watch,
        early_base=early_accumulation,
        inst_audit=institutional_audit,
        broker_flow=broker_flow,
    )
    if not is_index and institutional_audit.get("evaluated"):
        strict_audit_outcome = scoring.audit_strict_score(
            adv,
            institutional_audit,
            strict_conviction=bool(breakout_acceleration.get("strict_conviction")),
            risk_reward=trade.get("risk_reward"),
            broker_flow=broker_flow,
        )
        adv = int(strict_audit_outcome["final_score"])
        institutional_audit["score_audit"] = strict_audit_outcome
    else:
        institutional_audit["score_audit"] = {
            "raw_score": adv,
            "final_score": adv,
            "net_adjustment": 0,
            "ceiling": scoring.MAX_SCORE,
            "cap_reason": None,
            "penalties": [],
            "bonuses": [],
            "verdict": "INDEX_OR_SHORT_HISTORY",
        }

    if not is_index:
        if mtf_confluence.get("hourly_state") == "1H_BULL_TRIGGER" and int(mtf_confluence.get("timeframes_aligned") or 0) == 3:
            adv = min(scoring.MAX_SCORE, adv + 2)
        elif mtf_confluence.get("hourly_state") == "1H_EXHAUSTION_SELL":
            adv = max(0, adv - 4)
        if redistribution.get("is_redistribution"):
            adv = min(adv, 46)

    if result.failed_break:
        adv = min(adv, 38)
    elif structure.breakout.state == "FAILED_BREAK_WATCH":
        adv = min(adv, 58)
    if structure.overall_state == "DISTRIBUTION":
        adv = min(adv, 48)
    elif structure.timeframes["1W"].state in market_phase.RISK_PHASES:
        adv = min(adv, 62)
    trade["position_size"] = position_size(trade.get("risk_reward"), adv, name)
    return {
        "symbol": symbol,
        "advanced_score": adv,
        "grade": scoring.grade(adv),
        "score_version": scoring.SCORE_VERSION,
        "weekly": weekly,
        "volume": volume,
        "levels": levels,
        "vcp": vcp,
        "rs": rs,
        "trade": trade,
        "regime": regime,
        "market_structure": structure_dict,
        "technical_watch": technical_watch,
        "early_accumulation": early_accumulation,
        "breakout_acceleration": breakout_acceleration,
        "institutional_audit": institutional_audit,
        "mtf_confluence": mtf_confluence,
        "redistribution": redistribution,
        "broker_flow": dict(broker_flow) if isinstance(broker_flow, Mapping) else {},
        "data_quality_detail": data_quality_detail,
    }


def build_market_metrics(
    results: dict[str, scan.ScanResult],
    history_store: dict[str, Any],
    *,
    broker_flows: Mapping[str, Mapping[str, Any]] | None = None,
    hourly_store: Mapping[str, pd.DataFrame] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    df_index = frame_from_history(history_store, "VNINDEX")
    regime = market_regime(df_index)
    metrics = {}
    flows = broker_flows or {}
    h_map = hourly_store or {}
    for symbol, result in results.items():
        sym_u = symbol.upper()
        metrics[symbol] = advanced_signal(
            symbol,
            frame_from_history(history_store, symbol),
            result,
            df_index,
            regime,
            broker_flow=flows.get(sym_u),
            df_1h=h_map.get(sym_u),
        )
    return metrics, regime


def select_strict_acceleration_picks(
    results: Mapping[str, Any],
    metrics_by_symbol: Mapping[str, Mapping[str, Any]],
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return top symbols passing the 6-gate strict conviction & breakout acceleration filter."""
    tier_priority = {
        "SQUEEZE_IGNITION": 3,
        "POCKET_PIVOT_CONVICTION": 2,
        "MOMENTUM_SURGE": 1,
    }
    picks: list[dict[str, Any]] = []
    for symbol, result in results.items():
        sym = str(symbol).upper()
        if sym == "VNINDEX" or getattr(result, "failed_break", False):
            continue
        metric = metrics_by_symbol.get(sym, {})
        raw_accel = metric.get("breakout_acceleration")
        if not isinstance(raw_accel, Mapping):
            adv_sub = metric.get("advanced") if isinstance(metric.get("advanced"), Mapping) else {}
            raw_accel = adv_sub.get("breakout_acceleration")
        accel = raw_accel if isinstance(raw_accel, Mapping) else {}
        if not accel or not accel.get("strict_conviction"):
            continue
        gate = metric.get("gate") if isinstance(metric.get("gate"), Mapping) else {}
        if gate and gate.get("allowed") is False:
            continue
        tier = str(accel.get("tier") or "NONE")
        adv_score = int(
            metric.get("advanced_score")
            or (metric.get("advanced") or {}).get("signal_score")
            or getattr(result, "win_score", 0)
            or 0
        )
        picks.append(
            {
                "symbol": sym,
                "sector": str(getattr(result, "sector", "") or scan.TICKER_TO_SECTOR.get(sym, "Other")),
                "close": safe_float(getattr(result, "close", 0.0)),
                "advanced_score": adv_score,
                "acceleration_score": int(accel.get("acceleration_score") or 0),
                "tier": tier,
                "tier_label": str(accel.get("tier_label") or tier),
                "strict_gates_passed": int(accel.get("strict_gates_passed") or 0),
                "strict_gates_total": int(accel.get("strict_gates_total") or 6),
                "adx_14": accel.get("adx_14"),
                "plus_di": accel.get("plus_di"),
                "minus_di": accel.get("minus_di"),
                "cmf_20": accel.get("cmf_20"),
                "ttm_squeeze_fired": bool(accel.get("ttm_squeeze_fired")),
                "ttm_squeeze_on": bool(accel.get("ttm_squeeze_on")),
                "pocket_pivot": bool(accel.get("pocket_pivot") or accel.get("recent_pocket_pivot_3d")),
                "rs_line_new_high_60d": bool(accel.get("rs_line_new_high_60d")),
                "signals": list(accel.get("signals") or []),
                "_sort_key": (
                    tier_priority.get(tier, 0),
                    int(accel.get("strict_gates_passed") or 0),
                    int(accel.get("acceleration_score") or 0),
                    adv_score,
                    sym,
                ),
            }
        )
    picks.sort(key=lambda item: item["_sort_key"], reverse=True)
    output: list[dict[str, Any]] = []
    for item in picks[: max(1, limit)]:
        cleaned = dict(item)
        cleaned.pop("_sort_key", None)
        output.append(cleaned)
    return output


def format_strict_acceleration_section(
    results: Any,
    metrics_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    limit: int = 8,
) -> list[str]:
    if metrics_by_symbol is None and isinstance(results, (list, tuple)):
        picks = list(results)[: max(1, limit)]
    else:
        picks = select_strict_acceleration_picks(results, metrics_by_symbol or {}, limit=limit)
    header = "*🔥 LỌC GẮT 6 CỔNG — CƠ HỘI NGON & PHA BỨT TỐC LỚN*"
    if not picks:
        return [
            header,
            "Chưa có mã vượt đủ 4–6 cổng lọc gắt (TTM Squeeze, Pocket Pivot, ADX/DMI, CMF20, RS 60P).",
        ]
    lines = [header]
    for item in picks:
        sig_text = "; ".join(str(s) for s in item.get("signals", [])[:4]) or "đồng thuận đa chỉ báo"
        cmf_val = safe_float(item.get("cmf_20"), 0.0)
        adx_val = safe_float(item.get("adx_14"), 0.0)
        lines.append(
            f"⚡ `{item['symbol']}` *{item['tier_label']}* · Accel *{item['acceleration_score']}/97* "
            f"(Intel {item['advanced_score']}/97 · {item['strict_gates_passed']}/{item['strict_gates_total']} cổng) | "
            f"Giá {fmt_price(item['close'])} | ADX {adx_val:.0f} | CMF {cmf_val:+.2f}\n"
            f"   ↳ {sig_text}"
        )
    return lines


def analyze_portfolio_risk(
    results: Mapping[str, Any],
    watch_items: Mapping[str, Any],
    metrics_by_symbol: Mapping[str, Mapping[str, Any]],
    history_store: Mapping[str, Any] | None = None,
    *,
    correlation_threshold: float = 0.80,
    sector_concentration_threshold: float = 0.40,
) -> dict[str, Any]:
    """Compute sector concentration, return correlation, and trailing-stop risk alerts."""
    symbols = [str(sym).upper() for sym in watch_items.keys() if str(sym).upper() != "VNINDEX"]
    sector_counts: dict[str, list[str]] = {}
    trailing_alerts: list[dict[str, Any]] = []

    for symbol in symbols:
        result = results.get(symbol)
        if result is None:
            continue
        sector = str(getattr(result, "sector", "") or scan.TICKER_TO_SECTOR.get(symbol, "Other"))
        sector_counts.setdefault(sector, []).append(symbol)
        metric = metrics_by_symbol.get(symbol, {})
        trade = metric.get("trade", {}) if isinstance(metric.get("trade"), Mapping) else {}
        t_state = str(trade.get("trailing_state") or "SAFE")
        if getattr(result, "failed_break", False) or t_state in {"BROKEN", "TIGHTEN"}:
            trailing_alerts.append(
                {
                    "symbol": symbol,
                    "trailing_state": "BROKEN" if getattr(result, "failed_break", False) else t_state,
                    "close": safe_float(getattr(result, "close", 0.0)),
                    "chandelier_stop": trade.get("chandelier_stop"),
                    "ema20": trade.get("ema20"),
                    "stop_loss": trade.get("stop_loss"),
                }
            )

    active_count = sum(len(items) for items in sector_counts.values())
    concentration_warnings: list[dict[str, Any]] = []
    if active_count >= 3:
        for sector, members in sorted(sector_counts.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            share = len(members) / active_count
            if share >= sector_concentration_threshold and len(members) >= 2:
                concentration_warnings.append(
                    {
                        "sector": sector,
                        "count": len(members),
                        "total": active_count,
                        "share_pct": round(share * 100.0, 1),
                        "symbols": members,
                    }
                )

    high_correlations: list[dict[str, Any]] = []
    if history_store and len(symbols) >= 2:
        return_series: dict[str, pd.Series] = {}
        for symbol in symbols:
            df = frame_from_history(dict(history_store), symbol)
            if df is not None and len(df) >= 25:
                s = df.set_index("time")["close"].pct_change().dropna().tail(60)
                if len(s) >= 20:
                    return_series[symbol] = s
        if len(return_series) >= 2:
            ret_df = pd.DataFrame(return_series).dropna(how="all")
            corr_matrix = ret_df.corr()
            ordered_syms = sorted(return_series.keys())
            for i, sym_a in enumerate(ordered_syms):
                for sym_b in ordered_syms[i + 1 :]:
                    val = corr_matrix.loc[sym_a, sym_b] if (sym_a in corr_matrix and sym_b in corr_matrix) else None
                    if val is not None and pd.notna(val) and float(val) >= correlation_threshold:
                        high_correlations.append(
                            {
                                "pair": f"{sym_a}-{sym_b}",
                                "symbols": [sym_a, sym_b],
                                "correlation": round(float(val), 2),
                            }
                        )
            high_correlations.sort(key=lambda item: -item["correlation"])

    return {
        "evaluated_symbols": symbols,
        "active_count": active_count,
        "sector_allocation": {
            sector: {
                "count": len(members),
                "share_pct": round(len(members) / max(active_count, 1) * 100.0, 1),
                "symbols": members,
            }
            for sector, members in sorted(sector_counts.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        },
        "concentration_warnings": concentration_warnings,
        "high_correlations": high_correlations[:8],
        "trailing_alerts": trailing_alerts,
    }


def format_portfolio_risk_summary(risk: Mapping[str, Any] | None) -> list[str]:
    if not risk or not int(risk.get("active_count") or 0):
        return []
    lines: list[str] = []
    conc = risk.get("concentration_warnings") or []
    if conc:
        bits = [f"{item['sector']} {item['count']}/{item['total']} ({item['share_pct']:.0f}%: {','.join(item['symbols'])})" for item in conc[:3]]
        lines.append("⚠️ *Tập trung ngành cao*: " + " | ".join(bits))
    corrs = risk.get("high_correlations") or []
    if corrs:
        bits = [f"`{item['pair']}` ({item['correlation']:.2f})" for item in corrs[:4]]
        lines.append("🔗 *Tương quan 60P cao (≥0.80)*: " + ", ".join(bits))
    trailing = risk.get("trailing_alerts") or []
    if trailing:
        broken = [f"`{item['symbol']}` (SL/Trail {fmt_price(item.get('chandelier_stop') or item.get('stop_loss'))})" for item in trailing if item.get("trailing_state") == "BROKEN"]
        tighten = [f"`{item['symbol']}` (EMA20 {fmt_price(item.get('ema20'))})" for item in trailing if item.get("trailing_state") == "TIGHTEN"]
        if broken:
            lines.append("🚨 *Cảnh báo gãy Trailing/SL*: " + ", ".join(broken[:6]))
        if tighten:
            lines.append("🛡️ *Thu hẹp rủi ro (dưới EMA20/Trail)*: " + ", ".join(tighten[:6]))
    return lines


def fmt_price(value: Any) -> str:
    if value is None:
        return "n/a"
    price = safe_float(value)
    if price == 0:
        return "n/a"
    if abs(price) >= 1000:
        return f"{price:,.0f}"
    return f"{price:.2f}"


def fmt_num(value: Any) -> str:
    return "n/a" if value is None else f"{safe_float(value):.2f}".rstrip("0").rstrip(".")


def format_regime(regime: dict[str, Any] | None) -> str:
    if not regime:
        return "*CHẾ ĐỘ THỊ TRƯỜNG*\nChưa có dữ liệu VNINDEX."
    reg_name = str(regime.get("regime", "UNKNOWN")).upper()
    reg_icon = {"BULL": "🟢", "RECOVERY": "🟡", "CHOPPY": "🟠", "BEAR": "🔴"}.get(reg_name, "⚪")
    return (
        f"{reg_icon} *MARKET REGIME* `{reg_name}` | Hệ số rủi ro x{safe_float(regime.get('risk_multiplier'), 0.5):.1f} | "
        f"EMA50 {'trên' if regime.get('above_ema50') else 'dưới'} | "
        f"EMA200 {'trên' if regime.get('above_ema200') else 'dưới'} | "
        f"{int(regime.get('days_above_50_of_20', 0))}/20 phiên giữ trên EMA50"
    )


def format_advanced_lines(metrics: dict[str, Any] | None) -> list[str]:
    if not metrics:
        return []
    rs = metrics.get("rs", {})
    trade = metrics.get("trade", {})
    levels = metrics.get("levels", {})
    weekly = metrics.get("weekly", {})
    volume = metrics.get("volume", {})
    vcp = metrics.get("vcp", {})
    regime = metrics.get("regime", {})
    gate = metrics.get("gate", {})
    structure = metrics.get("market_structure", {})
    technical_watch = metrics.get("technical_watch", {})
    early_accumulation = metrics.get("early_accumulation", {})
    accel = metrics.get("breakout_acceleration", {}) if isinstance(metrics.get("breakout_acceleration"), Mapping) else {}
    inst = metrics.get("institutional_audit", {}) if isinstance(metrics.get("institutional_audit"), Mapping) else {}
    bf = metrics.get("broker_flow", {}) if isinstance(metrics.get("broker_flow"), Mapping) else {}

    rr_text = f"{fmt_num(trade.get('risk_reward'))}x" if trade.get("risk_reward") is not None else "n/a"
    adv = int(metrics.get("advanced_score", 0))
    grade = str(metrics.get("grade") or scoring.grade(adv))
    line1 = (
        f"▸ *Intel {grade} · {adv}/97* | RS {int(rs.get('rs_score', 50))} | "
        f"Regime {regime.get('regime', 'UNKNOWN')} | SL {fmt_price(trade.get('stop_loss'))} | "
        f"TP {fmt_price(trade.get('take_profit'))} | R/R {rr_text}"
    )
    if trade.get("chandelier_stop") is not None:
        line1 += f" | Trail {fmt_price(trade.get('chandelier_stop'))}"
    flags: list[str] = []
    if weekly.get("weekly_uptrend"):
        flags.append("xu hướng tuần ↑")
    if volume.get("accumulation_ratio", 1.0) >= 1.3:
        flags.append(f"tích lũy {fmt_num(volume.get('accumulation_ratio'))}x")
    if volume.get("vol_contraction"):
        flags.append("vol kiệt")
    if volume.get("vol_expansion_up"):
        flags.append("vol bung tăng")
    if volume.get("churning"):
        flags.append("kéo xả churning")
    if vcp.get("vcp_contracting") and int(vcp.get("vcp_score", 0)) > 0:
        flags.append(f"VCP co {int(vcp.get('vcp_score', 0))}đ")
    size_text = trade.get("position_size", "THEO DÕI")
    if gate and not gate.get("allowed", True):
        size_text = f"CHƯA MUA ({gate.get('reason', 'lọc tín hiệu')})"
    line2 = f"▸ HT {fmt_price(levels.get('support'))} | KC {fmt_price(levels.get('resistance'))} | Tỷ trọng: {size_text}"
    if flags:
        line2 += " | " + ", ".join(flags[:4])
    phase_line = (
        f"▸ Đa khung {structure.get('label', 'N/A')} "
        f"{int(structure.get('score') or 0)}/100 (tin cậy {int(structure.get('confidence') or 0)}%)"
    )
    breakout = structure.get("breakout", {}) if isinstance(structure, dict) else {}
    break_label = breakout.get("label")
    if break_label:
        phase_line += f" | {break_label}"
        if breakout.get("event_age_bars") is not None:
            phase_line += f" ({int(breakout['event_age_bars'])} phiên)"
    lines = [line1, phase_line, line2]

    if inst and inst.get("evaluated"):
        pillars_p = int(inst.get("pillars_passed") or 0)
        pillars_t = int(inst.get("pillars_total") or 8)
        dist_d = int(inst.get("distribution_days_25d") or 0)
        ker_v = safe_float(inst.get("efficiency_ratio_14"), 0.0)
        vwap_d = safe_float(inst.get("vwap_20_dist_pct"), 0.0)
        score_aud = inst.get("score_audit") if isinstance(inst.get("score_audit"), Mapping) else {}
        adj = int(score_aud.get("net_adjustment") or 0)
        adj_txt = f" ({adj:+d}đ kiểm toán)" if adj != 0 else ""
        cap_txt = f" · trần {score_aud['ceiling']}" if score_aud.get("cap_reason") and int(score_aud.get("ceiling") or 97) < 97 else ""
        inst_notes = ", ".join((list(inst.get("warnings") or []) + list(inst.get("badges") or []))[:2])
        note_suffix = f" | {inst_notes}" if inst_notes else ""
        lines.append(
            f"▸ Kiểm toán gắt *{pillars_p}/{pillars_t} trụ*{adj_txt}{cap_txt}: "
            f"VWAP20 {vwap_d:+.1f}% · Phân phối {dist_d}/25P · KER {ker_v:.2f}{note_suffix}"
        )

    if bf and bf.get("has_live_orderflow"):
        lines.append(f"▸ 🏦 SSI/TCBS: {bf.get('summary_vi')} ({bf.get('flow_verdict_label', 'Cân bằng')})")

    mtf = metrics.get("mtf_confluence") if isinstance(metrics.get("mtf_confluence"), Mapping) else {}
    sizing = metrics.get("entry_sizing") if isinstance(metrics.get("entry_sizing"), Mapping) else {}
    if mtf or sizing:
        mtf_txt = str(mtf.get("summary_vi") or "")
        if sizing and sizing.get("position_fill_label"):
            nav_pct = safe_float(sizing.get("recommended_nav_pct"), 0.0)
            nav_suffix = f" (~{nav_pct:.1f}% NAV)" if nav_pct > 0 else ""
            lines.append(
                f"▸ 🎯 Đa khung: {mtf_txt} | *Vào tiền: {sizing.get('position_fill_label')}{nav_suffix}* → {sizing.get('execution_action')}"
            )
        elif mtf_txt:
            lines.append(f"▸ 🎯 Đa khung 1H–1D–1W: {mtf_txt}")

    if accel and accel.get("tier") not in {None, "NONE"}:
        accel_signals = ", ".join(str(s) for s in accel.get("signals", [])[:3])
        cmf_text = f"CMF {safe_float(accel.get('cmf_20')):+.2f}" if accel.get("cmf_20") is not None else ""
        adx_text = f"ADX {safe_float(accel.get('adx_14')):.0f}" if accel.get("adx_14") is not None else ""
        meta_bits = [b for b in (adx_text, cmf_text, accel_signals) if b]
        lines.append(
            f"▸ ⚡ Lọc gắt [{accel.get('tier')} {int(accel.get('acceleration_score') or 0)}/97 · "
            f"{int(accel.get('strict_gates_passed') or 0)}/{int(accel.get('strict_gates_total') or 6)} cổng]: "
            + " | ".join(meta_bits)
        )
    secondary_labels: list[str] = []
    if early_accumulation.get("eligible"):
        secondary_labels.append(
            f"Gom sớm {early_accumulation.get('stage', 'E1')} {int(early_accumulation.get('score') or 0)}/97"
        )
    if technical_watch.get("watch"):
        pre_label = str(technical_watch.get("pre_label") or "NONE")
        if pre_label == "NONE":
            pre_label = str(technical_watch.get("risk_label") or "NONE")
        watch_kind = "KT cảnh báo đỉnh" if technical_watch.get("risk_watch") and not technical_watch.get("bullish_watch") else "KT đáy"
        trigger_text = ""
        if technical_watch.get("trigger_price") is not None:
            trigger_text = (
                f" · kích hoạt {fmt_price(technical_watch.get('trigger_price'))}"
                f" · vô hiệu {fmt_price(technical_watch.get('invalidation_price'))}"
            )
        secondary_labels.append(
            f"{watch_kind} {int(technical_watch.get('score') or 0)}/97"
            f" [{pre_label}]{trigger_text}: "
            + ", ".join(str(item) for item in technical_watch.get("signals", [])[:2])
        )
    if secondary_labels:
        lines.append("▸ Nhãn phụ: " + " | ".join(secondary_labels))
    return lines


def structure_map_lines(
    results: list[scan.ScanResult],
    metrics_by_symbol: dict[str, dict[str, Any]],
    *,
    per_group: int = 6,
) -> list[str]:
    """Return a compact 1D/1W/1M map for the full scanned universe."""

    groups = {"OPPORTUNITY": [], "ACCUMULATION": [], "CAUTION": [], "DISTRIBUTION": []}
    for result in results:
        structure = metrics_by_symbol.get(result.symbol, {}).get("market_structure", {})
        state = str(structure.get("overall_state") or "CAUTION")
        if state not in groups:
            state = "CAUTION"
        groups[state].append((int(structure.get("score") or 0), result.symbol))
    labels = {
        "OPPORTUNITY": "CƠ HỘI",
        "ACCUMULATION": "TÍCH LŨY",
        "CAUTION": "CẨN THẬN",
        "DISTRIBUTION": "PHÂN PHỐI",
    }
    lines: list[str] = []
    for state in ("OPPORTUNITY", "ACCUMULATION", "CAUTION", "DISTRIBUTION"):
        ranked = sorted(groups[state], reverse=True)
        symbols = ", ".join(f"{symbol} {score}" for score, symbol in ranked[:per_group]) or "không có"
        lines.append(f"{labels[state]} {len(ranked)}: {symbols}")
    return lines


def format_breakout_watch(result: scan.ScanResult, metrics: dict[str, Any] | None) -> str:
    structure = (metrics or {}).get("market_structure", {})
    breakout = structure.get("breakout", {})
    frames = structure.get("timeframes", {})
    state = str(breakout.get("state") or getattr(result, "breakout_state", "NO_DATA"))
    level = breakout.get("breakout_level")
    age = breakout.get("event_age_bars")
    distance = breakout.get("distance_to_level_pct")
    invalidation = breakout.get("invalidation_price")
    level_text = fmt_price(level)
    age_text = "n/a" if age is None else f"{int(age)} phiên"
    distance_text = "n/a" if distance is None else f"{safe_float(distance):+.1f}%"
    return (
        f"`{result.symbol}` {market_phase.BREAKOUT_LABELS.get(state, state)} | "
        f"D {frames.get('1D', {}).get('label', 'N/A')} · "
        f"W {frames.get('1W', {}).get('label', 'N/A')} · "
        f"M {frames.get('1M', {}).get('label', 'N/A')} | "
        f"mốc {level_text} · {distance_text} · tuổi {age_text} · vô hiệu {fmt_price(invalidation)}"
    )


def update_signal_tracker(
    results: dict[str, scan.ScanResult],
    metrics_by_symbol: dict[str, dict[str, Any]],
    mode: str,
    min_score: int = 72,
    history_store: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    return signal_tracker.update_tracker(
        path=TRACKER_PATH,
        results=results,
        metrics_by_symbol=metrics_by_symbol,
        history_store=history_store or {},
        mode=mode,
        min_score=min_score,
    )


def build_performance_report() -> str:
    return signal_tracker.build_performance_report(TRACKER_PATH)


def sector_scores(results: list[scan.ScanResult]) -> dict[str, dict[str, Any]]:
    return sector_rotation.analyze_sectors(results)


def update_sector_rotation(
    results: list[scan.ScanResult],
    *,
    history_store: dict[str, Any] | None = None,
    index_frame: pd.DataFrame | None = None,
    persist: bool = True,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    return sector_rotation.update_sector_rotation(
        results,
        history_store=history_store,
        index_frame=index_frame,
        persist=persist,
    )


def auto_update_portfolio_thresholds(results: dict[str, scan.ScanResult]) -> bool:
    market = results.get("VNINDEX")
    if market is None:
        return False
    if market.win_score < 50:
        state, buy_adj, sell_adj = "weak", 5, 5
    elif market.win_score >= 70:
        state, buy_adj, sell_adj = "strong", -5, -5
    else:
        state, buy_adj, sell_adj = "neutral", 0, 0
    path = DATA_DIR / "portfolio.json"
    portfolio = scan.json_load(path, [])
    if not isinstance(portfolio, list) or not portfolio:
        return False
    changed = False
    for item in portfolio:
        if not isinstance(item, dict):
            continue
        base_buy = int(item.get("base_buy_more_score", item.get("buy_more_score", 78)))
        base_sell = int(item.get("base_sell_score", item.get("sell_score", 45)))
        item["base_buy_more_score"] = base_buy
        item["base_sell_score"] = base_sell
        new_buy = int(clamp(base_buy + buy_adj, 60, 90))
        new_sell = int(clamp(base_sell + sell_adj, 35, 55))
        if item.get("buy_more_score") != new_buy or item.get("sell_score") != new_sell:
            item["buy_more_score"] = new_buy
            item["sell_score"] = new_sell
            changed = True
    if changed:
        scan.json_save(path, portfolio)
    scan.json_save(PORTFOLIO_STATE_PATH, {"updated_at": datetime.now(VN_TZ).isoformat(timespec="seconds"), "market_state": state, "vnindex_score": market.win_score}, pretty=False)
    return changed


def build_scan_completion_summary(success_count: int, failed_symbols: list[str], elapsed_sec: float) -> str:
    failed = sorted(set(failed_symbols))
    text = f"Scan xong: {success_count} OK / {len(failed)} fail / {elapsed_sec:.0f}s"
    return text if not failed else text + "\nFailed: " + ",".join(failed[:15])


def warn_uncovered_groups() -> list[str]:
    uncovered = [t for t in scan.ALL_TICKERS if t not in scan.TICKER_GROUP]
    if uncovered:
        logger.warning("Tickers chua co group (dung G4): %s", ",".join(uncovered))
    return uncovered
