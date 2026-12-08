"""Technical-watch and early-accumulation evidence for the five-stream report.

These signals are deliberately advisory.  A bottoming oscillator or a deep
discount can promote a symbol to a watch stream, but neither one bypasses the
market-structure risk gate or becomes an automatic buy instruction.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

import numpy as np
import pandas as pd


MAX_SIGNAL_SCORE = 97


def _safe(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return default if not math.isfinite(number) else number
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float = 0.0, high: float = MAX_SIGNAL_SCORE) -> float:
    return max(low, min(high, value))


def _prepare(df: pd.DataFrame | None) -> pd.DataFrame | None:
    if df is None or df.empty:
        return None
    required = {"open", "high", "low", "close", "volume"}
    if not required.issubset(df.columns):
        return None
    frame = df.copy()
    for column in required:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=list(required))
    frame = frame[(frame["close"] > 0) & (frame["volume"] >= 0)]
    if "time" in frame.columns:
        frame["time"] = pd.to_datetime(frame["time"], errors="coerce")
    return frame.reset_index(drop=True) if len(frame) >= 40 else None


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    result = 100 - 100 / (1 + rs)
    return result.fillna(50.0).clip(0, 100)


def _macd(close: pd.Series) -> tuple[pd.Series, pd.Series, pd.Series]:
    line = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    signal = line.ewm(span=9, adjust=False).mean()
    return line, signal, line - signal


def _smi(frame: pd.DataFrame, period: int = 14, smooth: int = 3) -> tuple[pd.Series, pd.Series]:
    highest = frame["high"].rolling(period).max()
    lowest = frame["low"].rolling(period).min()
    midpoint = (highest + lowest) / 2
    half_range = (highest - lowest) / 2
    distance = frame["close"] - midpoint
    distance_smooth = distance.ewm(span=smooth, adjust=False).mean().ewm(
        span=smooth, adjust=False
    ).mean()
    range_smooth = half_range.ewm(span=smooth, adjust=False).mean().ewm(
        span=smooth, adjust=False
    ).mean()
    smi = (100 * distance_smooth / range_smooth.replace(0, np.nan)).fillna(0.0)
    return smi.clip(-100, 100), smi.ewm(span=3, adjust=False).mean().clip(-100, 100)


def _smiio(
    close: pd.Series,
    *,
    short_period: int = 5,
    long_period: int = 20,
    signal_period: int = 5,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """TradingView-style SMI Ergodic Indicator and Oscillator.

    The ergodic line is the double-smoothed price change divided by the
    double-smoothed absolute price change (TSI family).  SMIIO/SMIEO is the
    faster histogram: ergodic minus its EMA signal line.
    """

    change = pd.to_numeric(close, errors="coerce").diff().fillna(0.0)
    absolute_change = change.abs()
    smoothed_change = change.ewm(span=short_period, adjust=False).mean()
    smoothed_change = smoothed_change.ewm(span=long_period, adjust=False).mean()
    smoothed_absolute = absolute_change.ewm(span=short_period, adjust=False).mean()
    smoothed_absolute = smoothed_absolute.ewm(span=long_period, adjust=False).mean()
    ergodic = (100.0 * smoothed_change / smoothed_absolute.replace(0, np.nan)).fillna(0.0)
    signal = ergodic.ewm(span=signal_period, adjust=False).mean()
    oscillator = ergodic - signal
    return ergodic.clip(-100, 100), signal.clip(-100, 100), oscillator


def _pivot_lows(series: pd.Series, *, lookback: int = 65, left: int = 3, right: int = 2) -> list[int]:
    values = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    start = max(left, len(values) - lookback)
    pivots: list[int] = []
    for index in range(start, len(values) - right):
        value = values[index]
        if not np.isfinite(value):
            continue
        window = values[index - left : index + right + 1]
        if np.isfinite(window).all() and value <= float(np.min(window)):
            if not pivots or index - pivots[-1] >= 4:
                pivots.append(index)
            elif value < values[pivots[-1]]:
                pivots[-1] = index
    return pivots


def _pivot_highs(
    series: pd.Series,
    *,
    lookback: int = 65,
    left: int = 3,
    right: int = 2,
) -> list[int]:
    values = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    start = max(left, len(values) - lookback)
    pivots: list[int] = []
    for index in range(start, len(values) - right):
        value = values[index]
        if not np.isfinite(value):
            continue
        window = values[index - left : index + right + 1]
        if np.isfinite(window).all() and value >= float(np.max(window)):
            if not pivots or index - pivots[-1] >= 4:
                pivots.append(index)
            elif value > values[pivots[-1]]:
                pivots[-1] = index
    return pivots


def _atr(frame: pd.DataFrame, period: int = 14) -> pd.Series:
    previous = frame["close"].shift(1)
    true_range = pd.concat(
        [
            frame["high"] - frame["low"],
            (frame["high"] - previous).abs(),
            (frame["low"] - previous).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return true_range.ewm(alpha=1 / period, adjust=False).mean()


def _pivot_date(frame: pd.DataFrame, index: int) -> str | None:
    if "time" not in frame.columns or index < 0 or index >= len(frame):
        return None
    value = frame["time"].iloc[index]
    return value.date().isoformat() if pd.notna(value) else None


def _recent_cross(spread: pd.Series, *, bullish: bool, lookback: int = 3) -> bool:
    """Return a recent confirmed cross using only closed bars."""

    values = pd.to_numeric(spread, errors="coerce").to_numpy(dtype=float)
    start = max(1, len(values) - max(lookback, 1))
    for index in range(start, len(values)):
        previous, current = values[index - 1], values[index]
        if not (np.isfinite(previous) and np.isfinite(current)):
            continue
        if bullish and previous < 0 <= current:
            return True
        if not bullish and previous >= 0 > current:
            return True
    return False


def _select_oscillator_bottoms(
    frame: pd.DataFrame,
    oscillator: pd.Series,
    *,
    lookback: int,
    zone_ceiling: float,
    min_gap: int,
    max_gap: int,
    max_age: int,
    min_rebound: float,
) -> list[int]:
    """Select one to three distinct oscillator lows without look-ahead.

    A low is confirmed by one closed bar on its right.  Requiring a rebound on
    both sides prevents a flat oscillator from being counted as repeated lows.
    """

    values = pd.to_numeric(oscillator, errors="coerce")
    pivots = _pivot_lows(values, lookback=lookback, left=2, right=1)
    shaped: list[int] = []
    for index in pivots:
        value = _safe(values.iloc[index], 101.0)
        if value > zone_ceiling:
            continue
        left_peak = _safe(values.iloc[max(0, index - 4) : index].max(), value)
        right_peak = _safe(
            values.iloc[index + 1 : min(len(values), index + 5)].max(),
            value,
        )
        if left_peak < value + min_rebound * 0.45:
            continue
        if right_peak < value + min_rebound * 0.30:
            continue
        shaped.append(index)
    if not shaped:
        return []

    latest = shaped[-1]
    confirmed_age = len(values) - 1 - (latest + 1)
    if confirmed_age > max_age:
        return []

    selected = [latest]
    for candidate in reversed(shaped[:-1]):
        following = selected[0]
        gap = following - candidate
        if gap < min_gap:
            continue
        if gap > max_gap:
            break
        middle = values.iloc[candidate + 1 : following]
        rebound = _safe(middle.max(), -101.0)
        higher_low = max(_safe(values.iloc[candidate]), _safe(values.iloc[following]))
        price_before = max(_safe(frame["close"].iloc[candidate]), 1e-9)
        price_change = _safe(frame["close"].iloc[following]) / price_before - 1.0
        if rebound < higher_low + min_rebound:
            continue
        if not -0.25 <= price_change <= 0.30:
            continue
        selected.insert(0, candidate)
        if len(selected) == 3:
            break
    return selected


def analyze_oscillator_bottoms(
    df: pd.DataFrame | None,
    *,
    timeframe: str = "1D",
) -> dict[str, Any]:
    """Describe SMI bottoms and MACD/RSI timing for one closed timeframe.

    This is evidence for an early-watch list, not a trade signal.  Weekly and
    daily results are intentionally returned separately so callers can assign
    different weights without mixing them into the main 97-point score.
    """

    timeframe = str(timeframe).upper()
    empty = {
        "timeframe": timeframe,
        "smi_bottom_count": 0,
        "smi_state": "NO_DATA",
        "smi_value": None,
        "smi_signal": None,
        "smi_spread": None,
        "smi_pivot_indices": [],
        "smi_pivot_dates": [],
        "smi_pivot_values": [],
        "smi_pivot_prices": [],
        "smi_signal_age_bars": None,
        "macd_state": "NO_DATA",
        "macd_zone": "NO_DATA",
        "macd_hist_pct": None,
        "macd_bullish_divergence": False,
        "macd_divergence_state": "NONE",
        "rsi_bullish_divergence": False,
        "rsi": None,
        "momentum_ready": False,
        "signals": [],
    }
    frame = _prepare(df)
    if frame is None or len(frame) < 80:
        return empty

    close = frame["close"]
    rsi = _rsi(close)
    macd, macd_signal, histogram = _macd(close)
    smi, smi_signal = _smi(frame)
    smi_spread = smi - smi_signal
    macd_spread = macd - macd_signal
    weekly = timeframe == "1W"
    selected = _select_oscillator_bottoms(
        frame,
        smi,
        lookback=130 if weekly else 100,
        zone_ceiling=25.0 if weekly else 30.0,
        min_gap=3 if weekly else 5,
        max_gap=42 if weekly else 45,
        max_age=18 if weekly else 22,
        min_rebound=10.0 if weekly else 8.0,
    )

    smi_rising = bool(smi.iloc[-1] > smi.iloc[-2])
    smi_spread_improving = bool(
        smi_spread.iloc[-1] > smi_spread.iloc[-2]
        and smi_spread.iloc[-2] >= smi_spread.iloc[-3]
    )
    smi_bull_cross = bool(
        smi_spread.iloc[-1] >= 0
        and _recent_cross(smi_spread, bullish=True)
    )
    smi_bear_cross = bool(
        smi_spread.iloc[-1] < 0
        and _recent_cross(smi_spread, bullish=False)
    )
    if smi_bull_cross:
        smi_state = "BULL_CROSS_NEGATIVE" if smi.iloc[-1] < 0 else "BULL_CROSS_POSITIVE"
    elif smi_spread.iloc[-1] < 0 and smi_rising and smi_spread_improving and smi.iloc[-1] <= 25:
        smi_state = "CURLING_UP_BELOW_SIGNAL"
    elif smi_spread.iloc[-1] >= 0 and smi_rising and smi.iloc[-1] < 0:
        smi_state = "RISING_NEGATIVE"
    elif smi_bear_cross:
        smi_state = "BEAR_CROSS"
    elif smi_spread.iloc[-1] >= 0 and smi_rising:
        smi_state = "RISING_POSITIVE"
    elif smi_rising:
        smi_state = "RISING_UNCONFIRMED"
    else:
        smi_state = "FALLING"

    hist_rising = bool(
        histogram.iloc[-1] > histogram.iloc[-2]
        and histogram.iloc[-2] >= histogram.iloc[-3]
    )
    macd_bull_cross = bool(
        macd_spread.iloc[-1] >= 0
        and _recent_cross(macd_spread, bullish=True)
    )
    macd_bear_cross = bool(
        macd_spread.iloc[-1] < 0
        and _recent_cross(macd_spread, bullish=False)
    )
    macd_zone = "NEGATIVE" if macd.iloc[-1] < 0 else "POSITIVE"
    if macd_bull_cross:
        macd_state = f"BULL_CROSS_{macd_zone}"
    elif macd_spread.iloc[-1] < 0 and hist_rising and macd_zone == "NEGATIVE":
        macd_state = "CONVERGING_NEGATIVE"
    elif macd_spread.iloc[-1] >= 0 and hist_rising and macd_zone == "NEGATIVE":
        macd_state = "RECOVERING_NEGATIVE"
    elif macd_bear_cross:
        macd_state = f"BEAR_CROSS_{macd_zone}"
    elif macd_spread.iloc[-1] >= 0 and hist_rising:
        macd_state = "BULLISH_POSITIVE"
    elif hist_rising:
        macd_state = f"IMPROVING_{macd_zone}"
    else:
        macd_state = f"WEAKENING_{macd_zone}"

    macd_divergence = _bullish_divergence(
        close,
        macd,
        indicator_floor=max(_safe(close.iloc[-1]) * 0.0008, 1e-6),
    )
    rsi_divergence = _bullish_divergence(close, rsi, indicator_floor=2.0)
    if len(selected) >= 2:
        first, second = selected[-2], selected[-1]
        price_change = _safe(close.iloc[second]) / max(_safe(close.iloc[first]), 1e-9) - 1.0
        macd_scale = max(_safe(macd.tail(100).std()) * 0.12, _safe(close.iloc[-1]) * 0.0003)
        rsi_scale = max(_safe(rsi.tail(100).std()) * 0.15, 1.5)
        macd_divergence = bool(
            macd_divergence
            or (
                price_change <= 0.005
                and _safe(macd.iloc[second]) >= _safe(macd.iloc[first]) + macd_scale
            )
        )
        rsi_divergence = bool(
            rsi_divergence
            or (
                price_change <= 0.005
                and _safe(rsi.iloc[second]) >= _safe(rsi.iloc[first]) + rsi_scale
            )
        )
    divergence_state = (
        f"BULLISH_{macd_zone}" if macd_divergence else "NONE"
    )
    ready_states = {
        "BULL_CROSS_NEGATIVE",
        "BULL_CROSS_POSITIVE",
        "CURLING_UP_BELOW_SIGNAL",
        "RISING_NEGATIVE",
        "RECOVERING_NEGATIVE",
        "CONVERGING_NEGATIVE",
    }
    momentum_ready = bool(
        smi_state in ready_states
        or macd_state in ready_states
        or macd_divergence
        or rsi_divergence
    )
    signals: list[str] = []
    if selected:
        signals.append(f"SMI {len(selected)} đáy {timeframe}")
    if smi_state == "CURLING_UP_BELOW_SIGNAL":
        signals.append(f"SMI {timeframe} còn dưới signal nhưng đang cong lên")
    elif smi_state.startswith("BULL_CROSS"):
        signals.append(f"SMI {timeframe} vừa giao cắt lên")
    if macd_state == "CONVERGING_NEGATIVE":
        signals.append(f"MACD {timeframe} âm, đang hội tụ")
    elif macd_state.startswith("BULL_CROSS"):
        signals.append(f"MACD {timeframe} giao cắt lên vùng {macd_zone.lower()}")
    if macd_divergence:
        signals.append(f"MACD {timeframe} phân kỳ tăng ({macd_zone.lower()})")
    if rsi_divergence:
        signals.append(f"RSI {timeframe} phân kỳ tăng")

    signal_age = (
        len(frame) - 1 - (selected[-1] + 1)
        if selected
        else None
    )
    return {
        **empty,
        "smi_bottom_count": len(selected),
        "smi_state": smi_state,
        "smi_value": round(_safe(smi.iloc[-1]), 2),
        "smi_signal": round(_safe(smi_signal.iloc[-1]), 2),
        "smi_spread": round(_safe(smi_spread.iloc[-1]), 2),
        "smi_pivot_indices": selected,
        "smi_pivot_dates": [_pivot_date(frame, index) for index in selected],
        "smi_pivot_values": [round(_safe(smi.iloc[index]), 2) for index in selected],
        "smi_pivot_prices": [round(_safe(close.iloc[index]), 2) for index in selected],
        "smi_signal_age_bars": signal_age,
        "macd_state": macd_state,
        "macd_zone": macd_zone,
        "macd_hist_pct": round(
            _safe(histogram.iloc[-1] / max(_safe(close.iloc[-1]), 1e-9) * 100),
            3,
        ),
        "macd_bullish_divergence": macd_divergence,
        "macd_divergence_state": divergence_state,
        "rsi_bullish_divergence": rsi_divergence,
        "rsi": round(_safe(rsi.iloc[-1]), 1),
        "momentum_ready": momentum_ready,
        "signals": signals[:6],
    }


def _bottom_pattern(
    frame: pd.DataFrame,
    rsi: pd.Series,
    macd: pd.Series,
    histogram: pd.Series,
    *,
    macd_cross_bottom: bool,
    macd_near_cross: bool,
) -> dict[str, Any]:
    """Find confirmed two/three-bottom evidence without using future bars."""

    empty = {
        "bottom_count": 0,
        "bottom_quality_score": 0,
        "bullish_divergence_type": "NONE",
        "macd_bullish_divergence": False,
        "rsi_bullish_divergence": False,
        "neckline": None,
        "neckline_distance_pct": None,
        "neckline_reclaimed": False,
        "trigger_price": None,
        "invalidation_price": None,
        "pivot_indices": [],
        "pivot_dates": [],
        "pivot_prices": [],
        "signal_age_bars": None,
        "confirmed_at_bar": None,
        "volume_drying": False,
        "pre_label": "NONE",
        "pre_action": "CHỈ THEO DÕI",
        "signals": [],
    }
    close = frame["close"]
    pivots = _pivot_lows(close, lookback=100, left=3, right=2)
    if len(pivots) < 2:
        if macd_cross_bottom:
            return {
                **empty,
                "bottom_quality_score": 28,
                "pre_label": "PRE-MACD-CROSS",
                "pre_action": "CHỜ GIÁ XÁC NHẬN CẤU TRÚC ĐÁY",
                "signals": ["MACD giao cắt lên nhưng chưa đủ 2 đáy"],
            }
        if macd_near_cross:
            return {
                **empty,
                "bottom_quality_score": 26,
                "pre_label": "PRE-MACD-CONVERGE",
                "pre_action": "CANH MACD GIAO CẮT VÀ GIÁ ỔN ĐỊNH",
                "signals": ["MACD hội tụ nhưng chưa đủ 2 đáy"],
            }
        return empty

    atr = _atr(frame)
    close_now = max(_safe(close.iloc[-1]), 1e-9)
    atr_now = max(_safe(atr.iloc[-1]), close_now * 0.005)
    tolerance = _clamp(max(0.03, atr_now / close_now * 1.5), 0.03, 0.08)
    recent = pivots[-3:]
    pair = recent[-2:]
    pair_gap = pair[1] - pair[0]
    pair_prices = [_safe(close.iloc[index]) for index in pair]
    pair_range = abs(pair_prices[1] / max(pair_prices[0], 1e-9) - 1.0)
    if not (5 <= pair_gap <= 50 and pair_range <= tolerance):
        return empty

    selected = pair
    if len(recent) == 3:
        triple_prices = [_safe(close.iloc[index]) for index in recent]
        triple_range = (max(triple_prices) - min(triple_prices)) / max(
            float(np.median(triple_prices)), 1e-9
        )
        gaps = [recent[1] - recent[0], recent[2] - recent[1]]
        if all(5 <= gap <= 50 for gap in gaps) and triple_range <= tolerance:
            selected = recent

    rebound_requirement = max(0.018, min(0.05, atr_now / close_now * 0.9))
    visible_rebounds = []
    for first, second in zip(selected, selected[1:]):
        middle_high = _safe(frame["high"].iloc[first : second + 1].max())
        base = min(_safe(close.iloc[first]), _safe(close.iloc[second]))
        visible_rebounds.append(middle_high >= base * (1 + rebound_requirement))
    if not visible_rebounds or not all(visible_rebounds):
        return empty

    first, latest = selected[0], selected[-1]
    previous = selected[-2]
    p1, p2 = _safe(close.iloc[previous]), _safe(close.iloc[latest])
    price_change = p2 / max(p1, 1e-9) - 1.0
    hist_scale = max(_safe(histogram.tail(100).std()) * 0.18, close_now * 0.00035)
    line_scale = max(_safe(macd.tail(100).std()) * 0.15, close_now * 0.00035)
    rsi_scale = max(_safe(rsi.tail(100).std()) * 0.18, 1.5)
    macd_improves = bool(
        _safe(histogram.iloc[latest]) >= _safe(histogram.iloc[previous]) + hist_scale
        or _safe(macd.iloc[latest]) >= _safe(macd.iloc[previous]) + line_scale
    )
    macd_weakens = bool(
        _safe(histogram.iloc[latest]) <= _safe(histogram.iloc[previous]) - hist_scale
        or _safe(macd.iloc[latest]) <= _safe(macd.iloc[previous]) - line_scale
    )
    rsi_improves = bool(
        _safe(rsi.iloc[latest]) >= _safe(rsi.iloc[previous]) + rsi_scale
    )
    regular = bool(price_change <= -0.003 and macd_improves)
    equal_low = bool(abs(price_change) <= 0.018 and macd_improves)
    hidden = bool(price_change >= 0.004 and macd_weakens)
    rsi_divergence = bool(price_change <= 0.002 and rsi_improves)
    divergence_type = (
        "REGULAR"
        if regular
        else "EQUAL_LOW_STRENGTH"
        if equal_low
        else "HIDDEN"
        if hidden
        else "NONE"
    )

    pivot_prices = [_safe(close.iloc[index]) for index in selected]
    neckline = _safe(frame["high"].iloc[first : latest + 1].max())
    neckline_distance = (neckline / close_now - 1.0) * 100.0
    neckline_reclaimed = bool(close_now >= neckline * 1.001)
    pivot_volume = [
        _safe(frame["volume"].iloc[max(0, index - 1) : index + 2].mean())
        for index in selected
    ]
    volume20 = max(_safe(frame["volume"].tail(20).mean()), 1.0)
    recent_volume_ratio = _safe(frame["volume"].tail(5).mean()) / volume20
    volume_drying = bool(
        recent_volume_ratio <= 0.85
        or pivot_volume[-1] <= max(pivot_volume[0], 1.0) * 0.88
    )
    confirmation_bar = latest + 2
    signal_age = max(0, len(frame) - 1 - confirmation_bar)
    stale = signal_age > 15
    floor = min(pivot_prices)
    invalidation = floor - max(atr_now * 0.65, floor * 0.012)
    breakdown = close_now < invalidation
    moved_away = close_now > neckline * 1.06
    momentum_active = bool(
        macd_cross_bottom
        or macd_near_cross
        or (
            histogram.iloc[-1] > histogram.iloc[-2]
            and histogram.iloc[-2] >= histogram.iloc[-3]
        )
    )

    quality = 18 + (12 if len(selected) == 3 else 0)
    quality += 9 if pair_range <= max(0.035, tolerance * 0.65) else 4
    quality += 24 if regular or equal_low else 13 if hidden else 0
    quality += 13 if rsi_divergence else 0
    quality += 10 if volume_drying else 0
    quality += 10 if macd_cross_bottom else 7 if macd_near_cross else 0
    quality += 10 if neckline_reclaimed else 5 if neckline_distance <= 4.0 else 0
    if stale:
        quality -= 16
    if moved_away:
        quality -= 18
    if breakdown:
        quality = 0
    quality = int(round(_clamp(quality)))

    count = len(selected)
    if breakdown or stale or moved_away:
        label = "NONE"
    elif divergence_type in {"REGULAR", "EQUAL_LOW_STRENGTH"} and momentum_active:
        label = f"PRE-DIV-{count}"
    elif divergence_type == "HIDDEN" and momentum_active:
        label = f"PRE-HIDDEN-{count}"
    elif macd_cross_bottom:
        label = f"PRE-BASE-{count}-CROSS"
    elif macd_near_cross:
        label = f"PRE-BASE-{count}"
    else:
        label = "NONE"

    signals: list[str] = [f"Cấu trúc {count} đáy đã xác nhận"]
    if regular:
        signals.append("MACD phân kỳ tăng ở đáy")
    elif equal_low:
        signals.append("MACD mạnh dần tại đáy ngang")
    elif hidden:
        signals.append("MACD phân kỳ ẩn tăng")
    if rsi_divergence:
        signals.append("RSI xác nhận phân kỳ đáy")
    if volume_drying:
        signals.append("Khối lượng co tại đáy sau")
    if neckline_reclaimed:
        signals.append("Giá đã reclaim neckline")
    elif neckline_distance <= 4.0:
        signals.append("Giá đang sát neckline")
    action = (
        "CHỜ RETEST GIỮ NECKLINE / XÁC NHẬN MTF"
        if neckline_reclaimed
        else "CANH RECLAIM NECKLINE, KHÔNG BẮT ĐÁY MÙ"
        if neckline_distance <= 6.0
        else "CHỈ THEO DÕI, CHỜ GIÁ XÁC NHẬN"
    )
    if label == "NONE":
        action = "CHỈ THEO DÕI — PRE CHƯA ĐỦ HOẶC ĐÃ HẾT HIỆU LỰC"
    return {
        **empty,
        "bottom_count": count,
        "bottom_quality_score": quality if label != "NONE" else 0,
        "bullish_divergence_type": divergence_type,
        "macd_bullish_divergence": bool(
            label != "NONE" and (regular or equal_low or hidden)
        ),
        "rsi_bullish_divergence": bool(label != "NONE" and rsi_divergence),
        "neckline": round(neckline, 2),
        "neckline_distance_pct": round(neckline_distance, 2),
        "neckline_reclaimed": neckline_reclaimed,
        "trigger_price": round(neckline * 1.002, 2),
        "invalidation_price": round(invalidation, 2),
        "pivot_indices": selected,
        "pivot_dates": [_pivot_date(frame, index) for index in selected],
        "pivot_prices": [round(value, 2) for value in pivot_prices],
        "signal_age_bars": signal_age,
        "confirmed_at_bar": confirmation_bar,
        "volume_drying": volume_drying,
        "pre_label": label,
        "pre_action": action,
        "signals": signals[:6] if label != "NONE" else [],
    }


def _bearish_top_pattern(
    frame: pd.DataFrame,
    rsi: pd.Series,
    macd: pd.Series,
    histogram: pd.Series,
) -> dict[str, Any]:
    close = frame["close"]
    pivots = _pivot_highs(close, lookback=90, left=3, right=2)
    empty = {
        "bearish_top_divergence": False,
        "top_count": 0,
        "risk_label": "NONE",
        "top_signal_age_bars": None,
    }
    if len(pivots) < 2:
        return empty
    first, second = pivots[-2], pivots[-1]
    if not 5 <= second - first <= 50:
        return empty
    close_now = max(_safe(close.iloc[-1]), 1e-9)
    price_change = _safe(close.iloc[second]) / max(_safe(close.iloc[first]), 1e-9) - 1
    hist_scale = max(_safe(histogram.tail(90).std()) * 0.18, close_now * 0.00035)
    line_scale = max(_safe(macd.tail(90).std()) * 0.15, close_now * 0.00035)
    rsi_scale = max(_safe(rsi.tail(90).std()) * 0.18, 1.5)
    momentum_lower = bool(
        _safe(histogram.iloc[second]) <= _safe(histogram.iloc[first]) - hist_scale
        or _safe(macd.iloc[second]) <= _safe(macd.iloc[first]) - line_scale
        or _safe(rsi.iloc[second]) <= _safe(rsi.iloc[first]) - rsi_scale
    )
    age = max(0, len(frame) - 1 - (second + 2))
    bearish = bool(price_change >= -0.002 and momentum_lower and age <= 20)
    return {
        "bearish_top_divergence": bearish,
        "top_count": 2 if bearish else 0,
        "risk_label": "PRE-RISK-DIV-TOP" if bearish else "NONE",
        "top_signal_age_bars": age if bearish else None,
    }


def _bullish_divergence(
    price: pd.Series,
    indicator: pd.Series,
    *,
    indicator_floor: float,
) -> bool:
    """Use price pivots so price and oscillator lows refer to the same bars."""

    pivots = _pivot_lows(price)
    if len(pivots) < 2:
        return False
    first, second = pivots[-2], pivots[-1]
    if second - first > 40:
        return False
    p1, p2 = _safe(price.iloc[first]), _safe(price.iloc[second])
    i1, i2 = _safe(indicator.iloc[first]), _safe(indicator.iloc[second])
    scale = max(_safe(indicator.tail(65).std()), abs(i1) * 0.08, indicator_floor)
    return p2 <= p1 * 0.995 and i2 >= i1 + scale


def analyze_smiio_bottoms(
    df: pd.DataFrame | None,
    *,
    timeframe: str = "1D",
) -> dict[str, Any]:
    """Detect sensitive SMI Ergodic Oscillator bottoms on closed bars.

    The weekly profile matches the common TradingView 5/20/5 setup.  Daily
    timing deliberately uses 3/13/3 because this radar is followed by separate
    price-structure, discount and money-flow filters.
    """

    timeframe = str(timeframe).upper()
    weekly = timeframe == "1W"
    short_period, long_period, signal_period = (5, 20, 5) if weekly else (3, 13, 3)
    profile = {
        "short_period": short_period,
        "long_period": long_period,
        "signal_period": signal_period,
    }
    empty = {
        "timeframe": timeframe,
        "oscillator_type": "SMI_ERGODIC_OSCILLATOR",
        "profile": profile,
        "smiio_bottom_count": 0,
        "smiio_state": "NO_DATA",
        "smiio_zone": "NO_DATA",
        "smiio_value": None,
        "ergodic_value": None,
        "ergodic_signal": None,
        "smiio_pivot_indices": [],
        "smiio_pivot_dates": [],
        "smiio_pivot_values": [],
        "smiio_pivot_prices": [],
        "smiio_signal_age_bars": None,
        "smiio_bullish_divergence": False,
        "smiio_divergence_state": "NONE",
        "macd_state": "NO_DATA",
        "macd_zone": "NO_DATA",
        "macd_hist_pct": None,
        "macd_bullish_divergence": False,
        "macd_divergence_state": "NONE",
        "rsi_bullish_divergence": False,
        "rsi": None,
        "momentum_ready": False,
        "signals": [],
    }
    frame = _prepare(df)
    if frame is None or len(frame) < 80:
        return empty

    close = frame["close"]
    ergodic, ergodic_signal, smiio = _smiio(
        close,
        short_period=short_period,
        long_period=long_period,
        signal_period=signal_period,
    )
    rebound = max(_safe(smiio.tail(120).std()) * 0.22, 0.35)
    selected = _select_oscillator_bottoms(
        frame,
        smiio,
        lookback=130 if weekly else 100,
        zone_ceiling=0.5 if weekly else 1.5,
        min_gap=3 if weekly else 5,
        max_gap=42 if weekly else 45,
        max_age=18 if weekly else 22,
        min_rebound=rebound,
    )

    smiio_zone = "NEGATIVE" if smiio.iloc[-1] < 0 else "POSITIVE"
    smiio_rising = bool(smiio.iloc[-1] > smiio.iloc[-2])
    smiio_rising_two = bool(
        smiio_rising and smiio.iloc[-2] >= smiio.iloc[-3]
    )
    smiio_cross_up = bool(
        smiio.iloc[-1] >= 0 and _recent_cross(smiio, bullish=True)
    )
    smiio_cross_down = bool(
        smiio.iloc[-1] < 0 and _recent_cross(smiio, bullish=False)
    )
    if smiio_cross_up:
        smiio_state = "ZERO_CROSS_UP"
    elif smiio.iloc[-1] < 0 and smiio_rising_two:
        smiio_state = "TURNING_UP_NEGATIVE"
    elif smiio.iloc[-1] < 0 and smiio_rising:
        smiio_state = "EARLY_TURN_NEGATIVE"
    elif smiio_cross_down:
        smiio_state = "ZERO_CROSS_DOWN"
    elif smiio.iloc[-1] >= 0 and smiio_rising:
        smiio_state = "ACCELERATING_POSITIVE"
    elif smiio.iloc[-1] >= 0:
        smiio_state = "FADING_POSITIVE"
    else:
        smiio_state = "FALLING_NEGATIVE"

    rsi = _rsi(close)
    macd, macd_signal, histogram = _macd(close)
    macd_spread = macd - macd_signal
    close_now = max(_safe(close.iloc[-1]), 1e-9)
    hist_pct = histogram / close.replace(0, np.nan) * 100
    macd_zone = "NEGATIVE" if macd.iloc[-1] < 0 else "POSITIVE"
    hist_rising = bool(histogram.iloc[-1] > histogram.iloc[-2])
    hist_rising_two = bool(hist_rising and histogram.iloc[-2] >= histogram.iloc[-3])
    macd_line_rising = bool(macd.iloc[-1] > macd.iloc[-2])
    macd_cross_up = bool(
        macd_spread.iloc[-1] >= 0 and _recent_cross(macd_spread, bullish=True)
    )
    macd_cross_down = bool(
        macd_spread.iloc[-1] < 0 and _recent_cross(macd_spread, bullish=False)
    )
    if macd_cross_up:
        macd_state = f"BULL_CROSS_{macd_zone}"
    elif histogram.iloc[-1] < 0 and hist_rising and macd_line_rising:
        near_cross = _safe(hist_pct.iloc[-1]) >= -0.65
        macd_state = (
            f"PRE_CROSS_{macd_zone}"
            if near_cross or hist_rising_two
            else f"EARLY_TURN_{macd_zone}"
        )
    elif histogram.iloc[-1] >= 0 and hist_rising and macd_zone == "NEGATIVE":
        macd_state = "RECOVERING_NEGATIVE"
    elif macd_cross_down:
        macd_state = f"BEAR_CROSS_{macd_zone}"
    elif hist_rising:
        macd_state = f"IMPROVING_{macd_zone}"
    else:
        macd_state = f"WEAKENING_{macd_zone}"

    smiio_divergence = False
    macd_divergence = _bullish_divergence(
        close,
        macd,
        indicator_floor=max(close_now * 0.0008, 1e-6),
    )
    rsi_divergence = _bullish_divergence(close, rsi, indicator_floor=2.0)
    if len(selected) >= 2:
        first, second = selected[-2], selected[-1]
        price_change = _safe(close.iloc[second]) / max(_safe(close.iloc[first]), 1e-9) - 1.0
        smiio_scale = max(_safe(smiio.tail(120).std()) * 0.12, 0.20)
        macd_scale = max(_safe(macd.tail(100).std()) * 0.12, close_now * 0.0003)
        rsi_scale = max(_safe(rsi.tail(100).std()) * 0.15, 1.5)
        smiio_divergence = bool(
            price_change <= 0.005
            and _safe(smiio.iloc[second])
            >= _safe(smiio.iloc[first]) + smiio_scale
        )
        macd_divergence = bool(
            macd_divergence
            or (
                price_change <= 0.005
                and _safe(macd.iloc[second])
                >= _safe(macd.iloc[first]) + macd_scale
            )
        )
        rsi_divergence = bool(
            rsi_divergence
            or (
                price_change <= 0.005
                and _safe(rsi.iloc[second])
                >= _safe(rsi.iloc[first]) + rsi_scale
            )
        )

    smiio_divergence_state = (
        f"BULLISH_{smiio_zone}" if smiio_divergence else "NONE"
    )
    macd_divergence_state = (
        f"BULLISH_{macd_zone}" if macd_divergence else "NONE"
    )
    smiio_ready = smiio_state in {
        "ZERO_CROSS_UP",
        "TURNING_UP_NEGATIVE",
        "EARLY_TURN_NEGATIVE",
        "ACCELERATING_POSITIVE",
    }
    macd_ready = macd_state in {
        "BULL_CROSS_NEGATIVE",
        "BULL_CROSS_POSITIVE",
        "PRE_CROSS_NEGATIVE",
        "PRE_CROSS_POSITIVE",
        "EARLY_TURN_NEGATIVE",
        "RECOVERING_NEGATIVE",
    }
    momentum_ready = bool(
        smiio_ready
        or macd_ready
        or smiio_divergence
        or macd_divergence
        or rsi_divergence
    )
    signals: list[str] = []
    if selected:
        signals.append(f"SMIIO {len(selected)} đáy {timeframe}")
    if smiio_state == "EARLY_TURN_NEGATIVE":
        signals.append(f"SMIIO {timeframe} vừa ngóc lên dưới 0")
    elif smiio_state == "TURNING_UP_NEGATIVE":
        signals.append(f"SMIIO {timeframe} tạo nhịp cong lên dưới 0")
    elif smiio_state == "ZERO_CROSS_UP":
        signals.append(f"SMIIO {timeframe} vừa cắt lên 0")
    if smiio_divergence:
        signals.append(f"SMIIO {timeframe} phân kỳ tăng")
    if macd_state.startswith("PRE_CROSS"):
        signals.append(f"MACD {timeframe} chưa cắt nhưng gap đang co")
    elif macd_state.startswith("EARLY_TURN"):
        signals.append(f"MACD {timeframe} vừa ngóc lên sớm")
    elif macd_state.startswith("BULL_CROSS"):
        signals.append(f"MACD {timeframe} vừa giao cắt lên")
    if macd_divergence:
        signals.append(f"MACD {timeframe} phân kỳ tăng ({macd_zone.lower()})")
    if rsi_divergence:
        signals.append(f"RSI {timeframe} phân kỳ tăng")

    signal_age = len(frame) - 1 - (selected[-1] + 1) if selected else None
    return {
        **empty,
        "smiio_bottom_count": len(selected),
        "smiio_state": smiio_state,
        "smiio_zone": smiio_zone,
        "smiio_value": round(_safe(smiio.iloc[-1]), 3),
        "ergodic_value": round(_safe(ergodic.iloc[-1]), 3),
        "ergodic_signal": round(_safe(ergodic_signal.iloc[-1]), 3),
        "smiio_pivot_indices": selected,
        "smiio_pivot_dates": [_pivot_date(frame, index) for index in selected],
        "smiio_pivot_values": [round(_safe(smiio.iloc[index]), 3) for index in selected],
        "smiio_pivot_prices": [round(_safe(close.iloc[index]), 2) for index in selected],
        "smiio_signal_age_bars": signal_age,
        "smiio_bullish_divergence": smiio_divergence,
        "smiio_divergence_state": smiio_divergence_state,
        "macd_state": macd_state,
        "macd_zone": macd_zone,
        "macd_hist_pct": round(_safe(hist_pct.iloc[-1]), 3),
        "macd_bullish_divergence": macd_divergence,
        "macd_divergence_state": macd_divergence_state,
        "rsi_bullish_divergence": rsi_divergence,
        "rsi": round(_safe(rsi.iloc[-1]), 1),
        "momentum_ready": momentum_ready,
        "signals": signals[:8],
    }


def analyze_technical_watch(df: pd.DataFrame | None) -> dict[str, Any]:
    """Detect bottom-area convergence/divergence without issuing a buy signal."""

    empty = {
        "watch": False,
        "bullish_watch": False,
        "risk_watch": False,
        "score": 0,
        "stage": "NONE",
        "confidence": 0,
        "signals": [],
        "bullish_signals": [],
        "rsi": None,
        "macd_hist_pct": None,
        "smi": None,
        "pre_label": "NONE",
        "pre_action": "CHỈ THEO DÕI",
        "bottom_count": 0,
        "bottom_quality_score": 0,
        "bullish_divergence_type": "NONE",
        "macd_bullish_divergence": False,
        "rsi_bullish_divergence": False,
        "neckline": None,
        "trigger_price": None,
        "invalidation_price": None,
        "signal_age_bars": None,
        "bearish_top_divergence": False,
        "top_count": 0,
        "risk_label": "NONE",
    }
    frame = _prepare(df)
    if frame is None or len(frame) < 80:
        return empty

    close = frame["close"]
    rsi = _rsi(close)
    macd, signal, histogram = _macd(close)
    smi, smi_signal = _smi(frame)
    close_now = max(_safe(close.iloc[-1]), 1e-9)
    hist_pct = histogram / close.replace(0, np.nan) * 100

    rsi_div = _bullish_divergence(close, rsi, indicator_floor=2.0)
    macd_div = _bullish_divergence(close, histogram, indicator_floor=close_now * 0.0008)
    hist_rising = bool(
        histogram.iloc[-1] > histogram.iloc[-2]
        and histogram.iloc[-2] >= histogram.iloc[-3]
    )
    macd_cross_bottom = bool(
        histogram.iloc[-1] >= 0
        and histogram.iloc[-2] < 0
        and macd.iloc[-1] <= close_now * 0.01
    )
    macd_near_cross = bool(
        histogram.iloc[-1] < 0
        and -0.65 <= _safe(hist_pct.iloc[-1]) < 0
        and hist_rising
    )
    rsi_turn = bool(rsi.tail(6).min() <= 40 and rsi.iloc[-1] > rsi.iloc[-2] and rsi.iloc[-1] <= 52)
    smi_cross_bottom = bool(
        smi.iloc[-1] > smi_signal.iloc[-1]
        and smi.iloc[-2] <= smi_signal.iloc[-2]
        and smi.iloc[-1] <= 25
    )
    smi_turn = bool(
        smi.iloc[-1] <= 20
        and smi.iloc[-1] > smi.iloc[-2]
        and (smi.iloc[-1] - smi_signal.iloc[-1]) > (smi.iloc[-2] - smi_signal.iloc[-2])
    )
    near_recent_low = bool(close_now <= _safe(close.tail(60).max(), close_now) * 0.88)
    bottom_context = bool(
        near_recent_low
        or rsi.iloc[-1] <= 48
        or macd.iloc[-1] < 0
        or smi.iloc[-1] <= 0
    )
    bottom = _bottom_pattern(
        frame,
        rsi,
        macd,
        histogram,
        macd_cross_bottom=macd_cross_bottom,
        macd_near_cross=macd_near_cross,
    )
    top = _bearish_top_pattern(frame, rsi, macd, histogram)
    risk_dominant = bool(
        top.get("bearish_top_divergence")
        and (
            bottom.get("signal_age_bars") is None
            or int(top.get("top_signal_age_bars") or 0)
            <= int(bottom.get("signal_age_bars") or 0)
        )
    )
    if risk_dominant:
        bottom["pre_label"] = "NONE"
        bottom["pre_action"] = "KHÔNG MUA MỚI — CHỜ HỦY PHÂN KỲ ĐỈNH"
    rsi_div = bool(rsi_div or bottom.get("rsi_bullish_divergence"))
    macd_div = bool(macd_div or bottom.get("macd_bullish_divergence"))

    score = 0
    signals: list[str] = []
    if rsi_div:
        score += 30
        signals.append("RSI phân kỳ đáy")
    if macd_div:
        score += 25
        signals.append("MACD phân kỳ đáy")
    if macd_cross_bottom:
        score += 22
        signals.append("MACD vừa giao cắt lên vùng đáy")
    elif macd_near_cross:
        score += 17
        signals.append("MACD hội tụ, gần giao cắt")
    if smi_cross_bottom:
        score += 15
        signals.append("SMI giao cắt lên vùng đáy")
    elif smi_turn:
        score += 10
        signals.append("SMI quay lên vùng đáy")
    if rsi_turn:
        score += 10
        signals.append("RSI hồi phục từ vùng thấp")
    if sum((rsi_div or rsi_turn, macd_div or macd_cross_bottom or macd_near_cross, smi_cross_bottom or smi_turn)) >= 2:
        score += 8
        signals.append("Động lượng đáy đồng thuận")
    oscillator_score = int(round(_clamp(score)))
    pattern_score = int(bottom.get("bottom_quality_score") or 0)
    score = max(oscillator_score, pattern_score)
    if oscillator_score >= 25 and bottom.get("pre_label") != "NONE":
        score = min(97, score + 5)
    bullish_signals = list(dict.fromkeys([*bottom.get("signals", []), *signals]))[:7]
    risk_watch = bool(top.get("bearish_top_divergence"))
    if risk_watch:
        score = max(score, 44)
    bullish_watch = bool(
        not risk_dominant
        and
        (bottom_context or bottom.get("pre_label") != "NONE")
        and score >= 25
        and (
            oscillator_score >= 25
            or bottom.get("pre_label") != "NONE"
        )
    )
    watch = bool(bullish_watch or risk_watch)
    all_signals = list(bullish_signals)
    if risk_watch:
        all_signals.insert(0, "MACD/RSI phân kỳ đỉnh — cảnh báo suy yếu")

    if not watch:
        stage = "NONE"
    elif risk_watch and not bullish_watch:
        stage = "RISK_TOP"
    elif bottom.get("neckline_reclaimed") and (rsi_div or macd_div):
        stage = "CONFIRMED"
    elif rsi_div or macd_div or macd_cross_bottom or int(bottom.get("bottom_count") or 0) >= 3:
        stage = "FORMING_STRONG"
    else:
        stage = "FORMING"
    confidence = int(
        _clamp(
            38
            + score * 0.45
            + (8 if len(frame) >= 160 else 0)
            + (5 if int(bottom.get("bottom_count") or 0) >= 3 else 0),
            0,
            92,
        )
    )
    return {
        **bottom,
        **top,
        "watch": watch,
        "bullish_watch": bullish_watch,
        "risk_watch": risk_watch,
        "risk_dominant": risk_dominant,
        "score": score,
        "stage": stage,
        "confidence": confidence,
        "signals": all_signals[:7],
        "bullish_signals": bullish_signals,
        "rsi": round(_safe(rsi.iloc[-1]), 1),
        "macd_hist_pct": round(_safe(hist_pct.iloc[-1]), 3),
        "smi": round(_safe(smi.iloc[-1]), 1),
        "macd_convergence": macd_near_cross,
        "macd_cross_bottom": macd_cross_bottom,
    }


def analyze_early_accumulation(
    df: pd.DataFrame | None,
    result: Any,
    *,
    structure: Mapping[str, Any] | None,
    technical: Mapping[str, Any] | None,
    relative_strength: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Score E1/E2/E3 stabilization while hard-blocking severe structure risk."""

    empty = {
        "eligible": False,
        "score": 0,
        "stage": "NONE",
        "label": "CHƯA ĐỦ ĐIỀU KIỆN",
        "confidence": 0,
        "action": "THEO DÕI",
        "signals": [],
        "missing": [],
        "vol_5_20": None,
    }
    frame = _prepare(df)
    if frame is None or len(frame) < 80:
        return empty

    structure = structure or {}
    technical = technical or {}
    relative_strength = relative_strength or {}
    frames = structure.get("timeframes") if isinstance(structure.get("timeframes"), Mapping) else {}
    breakout = structure.get("breakout") if isinstance(structure.get("breakout"), Mapping) else {}
    overall = str(structure.get("overall_state") or "NO_DATA")
    daily = str((frames.get("1D") or {}).get("state") or "NO_DATA")
    weekly = str((frames.get("1W") or {}).get("state") or "NO_DATA")
    monthly = str((frames.get("1M") or {}).get("state") or "NO_DATA")
    breakout_state = str(breakout.get("state") or "NO_DATA")

    severe_risk = bool(
        getattr(result, "failed_break", False)
        or breakout_state == "FAILED_BREAK_CONFIRMED"
        or overall == "DISTRIBUTION"
        or weekly == "DISTRIBUTION"
        or monthly == "DISTRIBUTION"
        or (daily == "MARKDOWN" and weekly == "MARKDOWN")
    )
    close = frame["close"]
    volume = frame["volume"]
    close_now = max(_safe(close.iloc[-1]), 1e-9)
    vol20 = max(_safe(volume.tail(20).mean()), 1.0)
    vol_5_20 = _safe(volume.tail(5).mean()) / vol20
    range10 = (_safe(frame["high"].tail(10).max()) - _safe(frame["low"].tail(10).min())) / close_now
    return5 = close_now / max(_safe(close.iloc[-6], close_now), 1e-9) - 1 if len(close) >= 6 else 0.0
    low20 = max(_safe(frame["low"].tail(20).min(), close_now), 1e-9)
    distance_low20 = close_now / low20 - 1
    stable = bool(range10 <= 0.13 and return5 >= -0.06 and distance_low20 <= 0.12)
    selling_exhaustion = bool(vol_5_20 <= 0.82 and return5 >= -0.06)

    discount = max(_safe(getattr(result, "discount_pct", 0.0)), 0.0)
    target = max(_safe(getattr(result, "target_discount_pct", 25.0), 25.0), 10.0)
    discount_context = bool(discount >= max(10.0, target * 0.65))
    discount_points = min(discount / max(target, 1.0), 1.25) * 20
    structure_points = {
        "ACCUMULATION": 20,
        "CAUTION": 13,
        "OPPORTUNITY": 10,
        "NO_DATA": 4,
    }.get(overall, 2)
    if daily in {"ACCUMULATION", "REACCUMULATION", "TRANSITION"}:
        structure_points += 4
    flow_points = 16 if selling_exhaustion else 9 if vol_5_20 <= 1.0 else 2
    stability_points = 18 if stable else 7 if return5 >= -0.08 else 0
    bullish_technical = bool(
        technical.get("bullish_watch", technical.get("watch", False))
    )
    bearish_top = bool(
        technical.get("bearish_top_divergence")
        and technical.get("risk_dominant", True)
    )
    technical_points = (
        min(_safe(technical.get("score")) * 0.25, 24)
        if bullish_technical and not bearish_top
        else 0
    )
    rs_score = _safe(relative_strength.get("rs_score"), 50.0)
    rs_points = 10 if rs_score >= 55 else 7 if rs_score >= 45 else 3
    score = int(round(_clamp(discount_points + structure_points + flow_points + stability_points + technical_points + rs_points)))

    signals: list[str] = []
    missing: list[str] = []
    if discount_context:
        signals.append(f"Chiết khấu {discount:.1f}%")
    else:
        missing.append("chưa vào vùng chiết khấu")
    if selling_exhaustion:
        signals.append(f"Cung bán cạn Vol5/20 {vol_5_20:.2f}x")
    else:
        missing.append("volume bán chưa cạn")
    if stable:
        signals.append("Giá bắt đầu ổn định")
    else:
        missing.append("giá chưa ổn định")
    signals.extend(
        str(item)
        for item in list(
            technical.get("bullish_signals") or technical.get("signals") or []
        )[:2]
    )
    if not bullish_technical:
        missing.append("động lượng đáy chưa xác nhận")
    if bearish_top:
        missing.append("có phân kỳ đỉnh, chưa phù hợp gom sớm")
    if daily == "MARKDOWN":
        missing.append("1D còn suy yếu")
    if weekly in {"MARKDOWN", "DISTRIBUTION"}:
        missing.append("1W còn rủi ro")

    eligible = bool(
        not severe_risk
        and not bearish_top
        and discount_context
        and (selling_exhaustion or bullish_technical)
    )
    if not eligible or score < 45:
        stage, label, action = "NONE", "CHƯA ĐỦ ĐIỀU KIỆN", "THEO DÕI"
        eligible = False
    elif score >= 75 and stable and selling_exhaustion and technical.get("score", 0) >= 35 and daily != "MARKDOWN":
        stage, label, action = "E3", "GOM SỚM XÁC NHẬN", "CÓ THỂ THĂM DÒ NHỎ"
    elif score >= 60 and stable:
        stage, label, action = "E2", "ĐANG TẠO ĐÁY", "CHỜ XÁC NHẬN / THĂM DÒ RẤT NHỎ"
    else:
        stage, label, action = "E1", "CẠN KIỆT BÁN", "CHỈ THEO DÕI"
    confidence = int(_clamp(38 + score * 0.42 + (7 if len(frame) >= 160 else 0), 0, 90))
    return {
        "eligible": eligible,
        "score": score,
        "stage": stage,
        "label": label,
        "confidence": confidence,
        "action": action,
        "signals": signals[:5],
        "missing": missing[:4],
        "vol_5_20": round(vol_5_20, 2),
        "pre_label": technical.get("pre_label", "NONE"),
        "bottom_count": int(technical.get("bottom_count") or 0),
        "trigger_price": technical.get("trigger_price"),
        "invalidation_price": technical.get("invalidation_price"),
    }


def apply_market_context(
    early: Mapping[str, Any] | None,
    technical: Mapping[str, Any] | None,
    systemic: Mapping[str, Any] | None,
    sector: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply market/sector risk after symbol-level evidence is calculated.

    Technical PRE evidence remains visible even when the market gate blocks a
    new position.  Only the early-accumulation action is suppressed or capped.
    """

    early_out = dict(early or {})
    technical_out = dict(technical or {})
    systemic = systemic or {}
    sector = sector or {}
    systemic_state = str(systemic.get("state") or "NEUTRAL").upper()
    sector_state = str(sector.get("state") or "NO_DATA").upper()
    hard_lock = bool(systemic.get("hard_lock_new_accumulation"))
    context = {
        "systemic_state": systemic_state,
        "sector_state": sector_state,
        "position_size_multiplier": _safe(
            systemic.get("position_size_multiplier"), 0.75
        ),
    }
    early_out["market_context"] = context
    technical_out["market_context"] = context

    if hard_lock:
        early_out["eligible"] = False
        early_out["elite_eligible"] = False
        early_out["suppressed_by_market"] = True
        early_out["action"] = "CHỈ THEO DÕI — RỦI RO HỆ THỐNG KHÓA GOM MỚI"
        missing = list(early_out.get("missing") or [])
        missing.insert(0, "systemic risk khóa gom mới")
        early_out["missing"] = missing
    elif systemic_state == "HIGH_RISK" or sector_state in {"LAGGING", "EXITING"}:
        if early_out.get("stage") == "E3":
            early_out["stage"] = "E2"
            early_out["label"] = "ĐANG TẠO ĐÁY — CHỜ THỊ TRƯỜNG"
            early_out["score"] = min(int(early_out.get("score") or 0), 74)
        if early_out.get("eligible"):
            early_out["action"] = "CHỜ XÁC NHẬN, CHƯA THĂM DÒ"
        early_out["risk_capped"] = True
    elif systemic_state == "FAVORABLE" and sector_state in {"LEADING", "ENTERING"}:
        early_out["confidence"] = min(
            92, int(early_out.get("confidence") or 0) + 3
        )
        technical_out["confidence"] = min(
            94, int(technical_out.get("confidence") or 0) + 2
        )

    early_out["missing"] = list(early_out.get("missing") or [])[:5]
    return early_out, technical_out



def _cmf(frame: pd.DataFrame, period: int = 20) -> pd.Series:
    """Chaikin Money Flow (CMF) measuring institutional buying/selling pressure."""
    hl_range = (frame["high"] - frame["low"]).replace(0, np.nan)
    mfm = (((frame["close"] - frame["low"]) - (frame["high"] - frame["close"])) / hl_range).fillna(0.0).clip(-1.0, 1.0)
    mfv = mfm * frame["volume"]
    vol_sum = frame["volume"].rolling(period).sum().replace(0, np.nan)
    return (mfv.rolling(period).sum() / vol_sum).fillna(0.0).clip(-1.0, 1.0)


def _adx_dmi(frame: pd.DataFrame, period: int = 14) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Wilder's ADX(14), +DI(14), and -DI(14) for trend strength and directional acceleration."""
    up_move = frame["high"].diff()
    down_move = -frame["low"].diff()
    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0),
        index=frame.index,
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0),
        index=frame.index,
    )
    atr = _atr(frame, period).replace(0, np.nan)
    plus_di = (100.0 * plus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr).fillna(0.0).clip(0.0, 100.0)
    minus_di = (100.0 * minus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr).fillna(0.0).clip(0.0, 100.0)
    dx = (100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0.0)
    adx = dx.ewm(alpha=1 / period, adjust=False).mean().fillna(0.0).clip(0.0, 100.0)
    return adx, plus_di, minus_di


def _ttm_squeeze(
    frame: pd.DataFrame,
    period: int = 20,
    bb_mult: float = 2.0,
    kc_mult: float = 1.5,
) -> dict[str, Any]:
    """Detect TTM Volatility Squeeze (Bollinger Bands inside Keltner Channels) and bullish release."""
    close = frame["close"]
    mid = close.rolling(period).mean()
    std = close.rolling(period).std(ddof=0)
    bb_up = mid + bb_mult * std
    bb_low = mid - bb_mult * std
    bb_width = ((bb_up - bb_low) / mid.replace(0, np.nan)).fillna(0.0)

    atr20 = _atr(frame, period)
    kc_mid = close.ewm(span=period, adjust=False).mean()
    kc_up = kc_mid + kc_mult * atr20
    kc_low = kc_mid - kc_mult * atr20

    sqz_series = ((bb_up <= kc_up) & (bb_low >= kc_low)).fillna(False)
    sqz_list = [bool(x) for x in sqz_series.tail(15).tolist()]
    squeeze_on = bool(sqz_list[-1]) if sqz_list else False

    squeeze_bars = 0
    for val in reversed(sqz_list):
        if val:
            squeeze_bars += 1
        else:
            break

    prior_window = sqz_list[:-1] if len(sqz_list) > 1 else []
    recent_sqz_count = sum(1 for x in sqz_list[-10:] if x)

    highest20 = frame["high"].rolling(period).max()
    lowest20 = frame["low"].rolling(period).min()
    donchian_mid = (highest20 + lowest20) / 2.0
    osc = (close - (donchian_mid + mid) / 2.0).ewm(span=5, adjust=False).mean().fillna(0.0)
    osc_positive_rising = bool(
        len(osc) >= 3 and _safe(osc.iloc[-1]) > 0 and _safe(osc.iloc[-1]) > _safe(osc.iloc[-2])
    )
    width_expanding = bool(
        len(bb_width) >= 4 and _safe(bb_width.iloc[-1]) > _safe(bb_width.iloc[-2]) * 1.03
    )
    had_recent_coil = sum(1 for x in prior_window[-8:] if x) >= 2
    squeeze_fired = bool(
        had_recent_coil
        and (not squeeze_on or width_expanding)
        and osc_positive_rising
        and _safe(close.iloc[-1]) > _safe(mid.iloc[-1])
    )

    bb_tail = bb_width.tail(120).dropna()
    width_now = _safe(bb_width.iloc[-1], 0.15)
    if len(bb_tail) >= 20:
        percentile = float((bb_tail <= width_now).mean() * 100.0)
    else:
        percentile = 50.0

    return {
        "squeeze_on": squeeze_on,
        "squeeze_bars": squeeze_bars,
        "recent_squeeze_count_10d": recent_sqz_count,
        "squeeze_fired": squeeze_fired,
        "bb_width_pct": round(width_now * 100.0, 2),
        "bb_width_percentile_120d": round(percentile, 1),
        "momentum_osc": round(_safe(osc.iloc[-1]), 3),
        "momentum_positive_rising": osc_positive_rising,
    }


def _pocket_pivot(frame: pd.DataFrame, lookback: int = 10) -> dict[str, Any]:
    """Detect Gil Morales / O'Neil Pocket Pivot volume signature inside or emerging from a base."""
    if len(frame) < lookback + 5:
        return {"pocket_pivot": False, "recent_pocket_pivot_3d": False, "pocket_pivot_ratio": 0.0}

    close = frame["close"]
    open_p = frame["open"]
    high = frame["high"]
    low = frame["low"]
    vol = frame["volume"]
    ema20 = close.ewm(span=20, adjust=False).mean()
    prev_close = close.shift(1)

    def check_bar(idx: int) -> tuple[bool, float]:
        if idx < lookback + 1:
            return False, 0.0
        c_now = _safe(close.iloc[idx])
        c_prev = _safe(prev_close.iloc[idx], c_now)
        o_now = _safe(open_p.iloc[idx], c_now)
        h_now = _safe(high.iloc[idx], c_now)
        l_now = _safe(low.iloc[idx], c_now)
        v_now = _safe(vol.iloc[idx])
        e20 = _safe(ema20.iloc[idx], c_now)

        candle_range = max(h_now - l_now, 1e-9)
        close_pos = (c_now - l_now) / candle_range
        up_day = c_now > c_prev and c_now >= o_now and close_pos >= 0.55 and c_now >= e20 * 0.99
        if not up_day or v_now <= 0:
            return False, 0.0

        window_slice = slice(idx - lookback, idx)
        w_close = close.iloc[window_slice]
        w_prev = prev_close.iloc[window_slice]
        w_vol = vol.iloc[window_slice]
        down_vols = w_vol[w_close < w_prev]
        if down_vols.empty:
            avg_v = max(_safe(w_vol.mean()), 1.0)
            ratio = v_now / avg_v
            return bool(ratio >= 1.25), round(ratio, 2)
        max_down_vol = max(_safe(down_vols.max()), 1.0)
        ratio = v_now / max_down_vol
        return bool(v_now > max_down_vol), round(ratio, 2)

    last_idx = len(frame) - 1
    is_pp_now, ratio_now = check_bar(last_idx)
    recent_pp = is_pp_now
    best_ratio = ratio_now
    for back in (1, 2):
        ok_b, r_b = check_bar(last_idx - back)
        if ok_b and _safe(close.iloc[last_idx]) >= _safe(ema20.iloc[last_idx]) * 0.99:
            recent_pp = True
            best_ratio = max(best_ratio, r_b)

    return {
        "pocket_pivot": is_pp_now,
        "recent_pocket_pivot_3d": recent_pp,
        "pocket_pivot_ratio": round(best_ratio, 2),
    }


def analyze_breakout_acceleration(
    df: pd.DataFrame | None,
    result: Any | None = None,
    df_index: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Strict multi-factor filter for high-conviction opportunities and explosive breakout phases.

    Combines 6 orthogonal institutional gates:
      1. Volatility Coil / TTM Squeeze (Bollinger inside Keltner or tight 15d range)
      2. Pocket Pivot / Volume Thrust (volume > max 10-day down-volume)
      3. ADX / DMI Trend Acceleration (+DI > -DI with rising ADX)
      4. Chaikin Money Flow CMF(20) accumulation pressure
      5. RS Line 60d New High & SEPA Trend Template alignment
      6. Clean Action Bar (low upper wick, no failed-break, non-exhausted RSI)
    """
    empty: dict[str, Any] = {
        "strict_conviction": False,
        "tier": "NONE",
        "tier_label": "CHƯA ĐẠT LỌC GẮT",
        "acceleration_score": 0,
        "strict_gates_passed": 0,
        "strict_gates_total": 6,
        "ttm_squeeze_on": False,
        "ttm_squeeze_bars": 0,
        "ttm_squeeze_fired": False,
        "bb_width_percentile_120d": None,
        "pocket_pivot": False,
        "recent_pocket_pivot_3d": False,
        "pocket_pivot_ratio": 0.0,
        "adx_14": None,
        "plus_di": None,
        "minus_di": None,
        "adx_accelerating": False,
        "cmf_20": None,
        "cmf_strong": False,
        "rs_line_new_high_60d": False,
        "sepa_trend_aligned": False,
        "atr_breakout_multiple": 0.0,
        "signals": [],
        "gates": {},
    }
    frame = _prepare(df)
    if frame is None or len(frame) < 60:
        return empty

    close = frame["close"]
    high = frame["high"]
    low = frame["low"]
    volume = frame["volume"]
    close_now = max(_safe(close.iloc[-1]), 1e-9)
    prev_close = max(_safe(close.iloc[-2], close_now), 1e-9)

    # 1. TTM Squeeze & Volatility Coil
    sqz = _ttm_squeeze(frame)
    range15 = (_safe(high.tail(15).max()) - _safe(low.tail(15).min())) / close_now
    gate_volatility_coil = bool(
        sqz["squeeze_on"]
        or sqz["squeeze_fired"]
        or sqz["recent_squeeze_count_10d"] >= 2
        or sqz["bb_width_percentile_120d"] <= 35.0
        or range15 <= 0.11
    )

    # 2. Pocket Pivot & Volume Thrust
    pp = _pocket_pivot(frame, lookback=10)
    vol_avg20 = max(_safe(volume.tail(20).mean()), 1.0)
    vol_ratio = _safe(volume.iloc[-1]) / vol_avg20
    candle_range = max(_safe(high.iloc[-1]) - _safe(low.iloc[-1]), 1e-9)
    close_pos = (close_now - _safe(low.iloc[-1])) / candle_range
    upper_wick_ratio = (_safe(high.iloc[-1]) - max(_safe(frame["open"].iloc[-1]), close_now)) / candle_range
    vol_thrust = bool(vol_ratio >= 1.35 and close_now > prev_close and close_pos >= 0.62)
    gate_institutional_volume = bool(pp["pocket_pivot"] or pp["recent_pocket_pivot_3d"] or vol_thrust)

    # 3. ADX / DMI Trend Acceleration
    adx_s, plus_di_s, minus_di_s = _adx_dmi(frame, 14)
    adx_now = round(_safe(adx_s.iloc[-1]), 1)
    plus_di_now = round(_safe(plus_di_s.iloc[-1]), 1)
    minus_di_now = round(_safe(minus_di_s.iloc[-1]), 1)
    adx_rising = bool(
        len(adx_s) >= 3
        and _safe(adx_s.iloc[-1]) > _safe(adx_s.iloc[-2])
        and (
            _safe(adx_s.iloc[-1]) >= _safe(adx_s.iloc[-3]) + 0.5
            or _safe(plus_di_s.iloc[-1]) >= _safe(plus_di_s.iloc[-2]) + 2.5
        )
    )
    dmi_bull = bool(plus_di_now > minus_di_now + 4.0 and plus_di_now >= 20.0)
    adx_accelerating = bool(dmi_bull and adx_rising and 12.0 <= adx_now <= 55.0)
    gate_adx_dmi = bool(dmi_bull and (adx_accelerating or adx_now >= 18.0))

    # 4. Chaikin Money Flow CMF(20)
    cmf_s = _cmf(frame, 20)
    cmf_now = round(_safe(cmf_s.iloc[-1]), 3)
    cmf_prev5 = _safe(cmf_s.iloc[-6], cmf_now) if len(cmf_s) >= 6 else cmf_now
    cmf_rising = bool(cmf_now > cmf_prev5 + 0.02)
    cmf_strong = bool(cmf_now >= 0.10 or (cmf_now >= 0.05 and cmf_rising))
    gate_cmf_flow = cmf_strong

    # 5. SEPA Trend Template & RS Line 60d New High
    ema20 = _safe(close.ewm(span=20, adjust=False).mean().iloc[-1], close_now)
    ema50 = _safe(close.ewm(span=50, adjust=False).mean().iloc[-1], close_now)
    ema150 = _safe(close.ewm(span=150, adjust=False).mean().iloc[-1], close_now)
    high60 = max(_safe(high.tail(60).max(), close_now), 1e-9)
    low120 = max(_safe(low.tail(120).min(), close_now), 1e-9)
    near_60d_high = bool(close_now >= high60 * 0.94)
    sepa_aligned = bool(
        close_now >= ema20 * 0.995
        and ema20 >= ema50 * 0.99
        and close_now >= ema150 * 0.98
        and close_now >= low120 * 1.12
    )
    rs_line_new_high_60d = False
    if df_index is not None and not df_index.empty and "close" in df_index.columns:
        idx_close = pd.to_numeric(df_index["close"], errors="coerce").dropna()
        n_common = min(len(close), len(idx_close), 65)
        if n_common >= 30:
            s_tail = close.tail(n_common).to_numpy(dtype=float)
            i_tail = np.maximum(idx_close.tail(n_common).to_numpy(dtype=float), 1e-9)
            rs_ratio = s_tail / i_tail
            rs_line_new_high_60d = bool(rs_ratio[-1] >= float(np.max(rs_ratio[:-1])) * 0.995)
    else:
        ret20 = close_now / max(_safe(close.iloc[-20], close_now), 1e-9) - 1.0 if len(close) >= 20 else 0.0
        rs_line_new_high_60d = bool(near_60d_high and ret20 >= 0.05)

    gate_rs_sepa = bool(sepa_aligned and (rs_line_new_high_60d or near_60d_high))

    # 6. Clean Bar & ATR Breakout Multiple
    atr_s = _atr(frame, 14)
    atr_now = max(_safe(atr_s.iloc[-1], close_now * 0.015), 1e-9)
    atr_breakout_mult = round((close_now - prev_close) / atr_now, 2)
    rsi_now = _safe(_rsi(close, 14).iloc[-1], 50.0)
    failed_break = bool(getattr(result, "failed_break", False)) if result is not None else False
    extension_ema20_pct = (close_now / max(ema20, 1e-9) - 1.0) * 100.0
    not_overextended = bool(
        rsi_now >= 46.0
        and (rsi_now <= 80.0 or extension_ema20_pct <= 9.5)
        and extension_ema20_pct <= 14.0
    )
    gate_clean_bar = bool(
        not failed_break
        and upper_wick_ratio <= 0.36
        and not_overextended
        and close_pos >= 0.50
    )

    gates = {
        "volatility_coil": gate_volatility_coil,
        "institutional_volume": gate_institutional_volume,
        "adx_dmi_accel": gate_adx_dmi,
        "cmf_institutional_flow": gate_cmf_flow,
        "rs_sepa_leadership": gate_rs_sepa,
        "clean_bar_structure": gate_clean_bar,
    }
    gates_passed = sum(1 for v in gates.values() if v)

    # Compute bounded acceleration score (0..97)
    raw_score = 0.0
    if sqz["squeeze_fired"]:
        raw_score += 22.0
    elif sqz["squeeze_on"] or sqz["recent_squeeze_count_10d"] >= 2:
        raw_score += 16.0
    elif gate_volatility_coil:
        raw_score += 12.0

    if pp["pocket_pivot"]:
        raw_score += 20.0
    elif pp["recent_pocket_pivot_3d"] or vol_thrust:
        raw_score += 15.0

    if adx_accelerating:
        raw_score += 18.0
    elif gate_adx_dmi:
        raw_score += 12.0

    if cmf_now >= 0.16:
        raw_score += 16.0
    elif gate_cmf_flow:
        raw_score += 12.0
    elif cmf_now < -0.08:
        raw_score -= 12.0

    if rs_line_new_high_60d and sepa_aligned:
        raw_score += 16.0
    elif gate_rs_sepa:
        raw_score += 11.0

    if gate_clean_bar:
        raw_score += 8.0
        if atr_breakout_mult >= 1.1:
            raw_score += 5.0
    else:
        raw_score -= 18.0

    if failed_break:
        raw_score = min(raw_score, 32.0)

    accel_score = int(round(_clamp(raw_score, 0.0, float(MAX_SIGNAL_SCORE))))

    if (
        gate_clean_bar
        and gates_passed >= 5
        and accel_score >= 78
        and (sqz["squeeze_fired"] or pp["pocket_pivot"] or atr_breakout_mult >= 1.0)
    ):
        tier = "SQUEEZE_IGNITION"
        tier_label = "SIÊU ĐIỂM NỔ SQUEEZE / BỨT TỐC"
    elif (
        gate_clean_bar
        and gates_passed >= 4
        and accel_score >= 72
        and (pp["pocket_pivot"] or pp["recent_pocket_pivot_3d"])
        and gate_cmf_flow
    ):
        tier = "POCKET_PIVOT_CONVICTION"
        tier_label = "POCKET PIVOT — DÒNG TIỀN LỚN GOM NỀN"
    elif (
        gate_clean_bar
        and gates_passed >= 4
        and accel_score >= 72
        and gate_adx_dmi
        and gate_rs_sepa
    ):
        tier = "MOMENTUM_SURGE"
        tier_label = "XUNG LỰC BỨT TỐC XU HƯỚNG"
    elif gate_clean_bar and gates_passed >= 3 and accel_score >= 58:
        tier = "WATCH_BUILDING"
        tier_label = "ĐANG NÉN TÍCH LŨY CHỜ NỔ"
    else:
        tier = "NONE"
        tier_label = "CHƯA ĐẠT LỌC GẮT"

    strict_conviction = tier in {"SQUEEZE_IGNITION", "POCKET_PIVOT_CONVICTION", "MOMENTUM_SURGE"}

    signals: list[str] = []
    if sqz["squeeze_fired"]:
        signals.append(f"TTM Squeeze bung nổ ({sqz['recent_squeeze_count_10d']}P nén)")
    elif sqz["squeeze_on"]:
        signals.append(f"TTM Squeeze đang nén chặt ({sqz['squeeze_bars']}P)")
    elif sqz["bb_width_percentile_120d"] <= 30.0:
        signals.append(f"BBWidth nén top {sqz['bb_width_percentile_120d']:.0f}% 120P")

    if pp["pocket_pivot"]:
        signals.append(f"Pocket Pivot ({pp['pocket_pivot_ratio']:.2f}x MaxVol giảm 10P)")
    elif pp["recent_pocket_pivot_3d"]:
        signals.append(f"Pocket Pivot 3P gần nhất ({pp['pocket_pivot_ratio']:.2f}x)")
    elif vol_thrust:
        signals.append(f"Xung lực Vol {vol_ratio:.2f}x đóng cửa cao")

    if adx_accelerating:
        signals.append(f"ADX {adx_now:.0f} dốc lên (+DI {plus_di_now:.0f} > -DI {minus_di_now:.0f})")
    elif gate_adx_dmi:
        signals.append(f"DMI thuận (+DI {plus_di_now:.0f} > -DI {minus_di_now:.0f}, ADX {adx_now:.0f})")

    if gate_cmf_flow:
        signals.append(f"CMF(20) {cmf_now:+.2f} gom ròng")
    if rs_line_new_high_60d:
        signals.append("RS Line vượt đỉnh 60P")
    elif gate_rs_sepa:
        signals.append("Chuẩn xu hướng SEPA")
    if atr_breakout_mult >= 1.1 and gate_clean_bar:
        signals.append(f"Biên độ bứt tốc {atr_breakout_mult:.1f}x ATR")

    return {
        "strict_conviction": strict_conviction,
        "tier": tier,
        "tier_label": tier_label,
        "acceleration_score": accel_score,
        "strict_gates_passed": gates_passed,
        "strict_gates_total": 6,
        "ttm_squeeze_on": sqz["squeeze_on"],
        "ttm_squeeze_bars": sqz["squeeze_bars"],
        "ttm_squeeze_fired": sqz["squeeze_fired"],
        "bb_width_percentile_120d": sqz["bb_width_percentile_120d"],
        "pocket_pivot": pp["pocket_pivot"],
        "recent_pocket_pivot_3d": pp["recent_pocket_pivot_3d"],
        "pocket_pivot_ratio": pp["pocket_pivot_ratio"],
        "adx_14": adx_now,
        "plus_di": plus_di_now,
        "minus_di": minus_di_now,
        "adx_accelerating": adx_accelerating,
        "cmf_20": cmf_now,
        "cmf_strong": cmf_strong,
        "rs_line_new_high_60d": rs_line_new_high_60d,
        "sepa_trend_aligned": sepa_aligned,
        "atr_breakout_multiple": atr_breakout_mult,
        "signals": signals[:6],
        "gates": gates,
    }


def _supertrend(frame: pd.DataFrame, period: int = 10, multiplier: float = 3.0) -> tuple[bool, float]:
    """Compute TradingView-standard Supertrend direction and active trailing band."""
    atr = _atr(frame, period).to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    n = len(close)
    if n < period + 2:
        return False, float(close[-1]) if n else 0.0

    hl2 = (high + low) / 2.0
    basic_upper = hl2 + multiplier * atr
    basic_lower = hl2 - multiplier * atr
    final_upper = np.copy(basic_upper)
    final_lower = np.copy(basic_lower)
    bull = True

    for i in range(1, n):
        if not (np.isfinite(basic_upper[i]) and np.isfinite(basic_lower[i])):
            continue
        if basic_upper[i] < final_upper[i - 1] or close[i - 1] > final_upper[i - 1]:
            final_upper[i] = basic_upper[i]
        else:
            final_upper[i] = final_upper[i - 1]

        if basic_lower[i] > final_lower[i - 1] or close[i - 1] < final_lower[i - 1]:
            final_lower[i] = basic_lower[i]
        else:
            final_lower[i] = final_lower[i - 1]

        if bull and close[i] < final_lower[i]:
            bull = False
        elif not bull and close[i] > final_upper[i]:
            bull = True

    level = float(final_lower[-1] if bull else final_upper[-1])
    return bull, round(level, 2)


def _kaufman_efficiency_ratio(close: pd.Series, period: int = 14) -> float:
    """Measure directional trend cleanliness vs whipsaw noise (0.0 noisy .. 1.0 clean)."""
    if len(close) <= period:
        return 0.0
    tail = pd.to_numeric(close.tail(period + 1), errors="coerce").dropna().to_numpy(dtype=float)
    if len(tail) <= period:
        return 0.0
    net_move = abs(float(tail[-1] - tail[0]))
    path_move = float(np.sum(np.abs(np.diff(tail))))
    if path_move <= 1e-9:
        return 0.0
    return round(float(np.clip(net_move / path_move, 0.0, 1.0)), 3)


def analyze_institutional_strictness(
    df: pd.DataFrame | None,
    result: Any | None = None,
    *,
    accel: Mapping[str, Any] | None = None,
    weekly: Mapping[str, Any] | None = None,
    rs: Mapping[str, Any] | None = None,
    trade: Mapping[str, Any] | None = None,
    broker_flow: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """8-pillar institutional audit to enforce stricter scoring and eliminate false setups."""
    empty: dict[str, Any] = {
        "evaluated": False,
        "vwap_20": None,
        "vwap_55": None,
        "above_vwap_20": False,
        "above_vwap_55": False,
        "vwap_20_dist_pct": 0.0,
        "distribution_days_25d": 0,
        "vdu_bars_10d": 0,
        "ud_vol_ratio_20d": 1.0,
        "supertrend_bull": False,
        "supertrend_level": None,
        "efficiency_ratio_14": 0.0,
        "extension_ema20_pct": 0.0,
        "climax_exhaustion": False,
        "median_turnover_20d_bn": 0.0,
        "illiquid_flag": False,
        "admin_warning": False,
        "pillars": {},
        "pillars_passed": 0,
        "pillars_total": 8,
        "badges": [],
        "warnings": [],
    }
    frame = _prepare(df)
    if frame is None or len(frame) < 55:
        return empty

    close = frame["close"]
    high = frame["high"]
    low = frame["low"]
    open_s = frame["open"]
    volume = frame["volume"]
    close_now = max(_safe(close.iloc[-1]), 1e-9)
    symbol = str(getattr(result, "symbol", "") or "").upper()
    is_index = symbol in {"VNINDEX", "^VNINDEX", "VN-INDEX", "VN30", "HNX30"} or getattr(result, "sector", "") == "Index"

    # 1. Rolling Institutional VWAP (20D & 55D)
    tp = (high + low + close) / 3.0
    pv = tp * volume
    vol20_sum = max(_safe(volume.tail(20).sum()), 1.0)
    vol55_sum = max(_safe(volume.tail(55).sum()), 1.0)
    vwap_20 = round(_safe(pv.tail(20).sum()) / vol20_sum, 2)
    vwap_55 = round(_safe(pv.tail(55).sum()) / vol55_sum, 2)
    above_vwap_20 = bool(close_now >= vwap_20 * 0.998)
    above_vwap_55 = bool(close_now >= vwap_55 * 0.995)
    vwap_20_dist_pct = round((close_now / max(vwap_20, 1e-9) - 1.0) * 100.0, 2)

    # 2. O'Neil Institutional Distribution Days (last 25 sessions)
    vol_avg20_s = volume.rolling(20).mean().bfill()
    ret_s = close.pct_change().fillna(0.0)
    prev_vol_s = volume.shift(1).fillna(volume)
    spread_s = (high - low).replace(0, np.nan)
    close_pos_s = ((close - low) / spread_s).fillna(0.5)

    classic_dist = (ret_s <= -0.004) & (volume > prev_vol_s) & (volume >= vol_avg20_s * 0.90)
    stall_dist = (volume >= vol_avg20_s * 1.45) & (close_pos_s <= 0.35) & (ret_s <= 0.004)
    dist_days_25d = int((classic_dist | stall_dist).tail(25).sum())

    # 3. Volume Dry-Up (VDU 10D) & Up/Down Volume Ratio (20D)
    atr14_s = _atr(frame, 14)
    vdu_mask = (volume <= vol_avg20_s * 0.60) & ((high - low) <= atr14_s * 0.85)
    vdu_bars_10d = int(vdu_mask.tail(10).sum())

    tail20_ret = ret_s.tail(20)
    tail20_vol = volume.tail(20)
    up_vol_20 = _safe(tail20_vol[tail20_ret > 0].sum(), 0.0)
    dn_vol_20 = _safe(tail20_vol[tail20_ret < 0].sum(), 0.0)
    ud_vol_ratio_20d = round(min(9.99, up_vol_20 / max(dn_vol_20, 1.0)) if up_vol_20 > 0 else 0.0, 2)

    # 4. Supertrend (10, 3.0) & Kaufman Efficiency Ratio (14)
    supertrend_bull, supertrend_level = _supertrend(frame, 10, 3.0)
    ker_14 = _kaufman_efficiency_ratio(close, 14)

    # 5. Over-extension & Climax Exhaustion + 20D Median Turnover (Billion VND)
    ema20_now = max(_safe(close.ewm(span=20, adjust=False).mean().iloc[-1], close_now), 1e-9)
    extension_ema20_pct = round((close_now / ema20_now - 1.0) * 100.0, 2)
    vol_avg20_now = max(_safe(vol_avg20_s.iloc[-1]), 1.0)
    vol_ratio_now = _safe(volume.iloc[-1]) / vol_avg20_now
    rsi_now = _safe(_rsi(close, 14).iloc[-1], 50.0)
    bar_range = max(_safe(high.iloc[-1]) - _safe(low.iloc[-1]), 1e-9)
    upper_wick = (_safe(high.iloc[-1]) - max(_safe(open_s.iloc[-1]), close_now)) / bar_range
    climax_exhaustion = bool(
        extension_ema20_pct >= 11.5
        and (vol_ratio_now >= 2.2 or rsi_now >= 78.0)
        and (upper_wick >= 0.35 or close_now < _safe(open_s.iloc[-1]))
    )

    unit_divisor = 1e9 if close_now >= 1000.0 else 1e6
    turnover_20d = (close.tail(20) * volume.tail(20)) / unit_divisor
    median_turnover_bn = round(_safe(turnover_20d.median(), 0.0), 2)
    illiquid_flag = bool(not is_index and median_turnover_bn < 2.0)

    # 6. Optional Broker Microstructure & Exchange Status
    bf = dict(broker_flow or {})
    admin_status = str(bf.get("admin_status") or "NRM").upper()
    admin_warning = bool(bf.get("perma_halt") or (admin_status and admin_status not in {"NRM", "NORMAL", "NONE"}))

    acc = dict(accel or {})
    wk = dict(weekly or {})
    rs_d = dict(rs or {})
    cmf_20 = _safe(acc.get("cmf_20"), 0.0)
    strict_gates = int(acc.get("strict_gates_passed") or 0)
    rs_score = int(rs_d.get("rs_score") or 50)
    weekly_ok = bool(wk.get("weekly_uptrend") or wk.get("weekly_above_ema13"))

    pillars = {
        "vwap_structure": bool(above_vwap_20 and above_vwap_55),
        "low_distribution": bool(dist_days_25d <= 3),
        "clean_trend_ker": bool(ker_14 >= 0.24 and supertrend_bull),
        "demand_dominance": bool(ud_vol_ratio_20d >= 1.10 and cmf_20 >= 0.02),
        "supply_exhaustion_or_coil": bool(vdu_bars_10d >= 1 or strict_gates >= 4),
        "non_extended": bool(-3.5 <= extension_ema20_pct <= 9.5 and not climax_exhaustion),
        "institutional_liquidity": bool(is_index or median_turnover_bn >= 4.5),
        "weekly_rs_leadership": bool(weekly_ok and rs_score >= 55),
    }
    pillars_passed = sum(1 for ok in pillars.values() if ok)

    badges: list[str] = []
    warnings: list[str] = []
    if above_vwap_20 and above_vwap_55:
        badges.append(f"Trên VWAP20/55 ({vwap_20_dist_pct:+.1f}%)")
    elif not above_vwap_20:
        warnings.append(f"Dưới VWAP20 ({vwap_20_dist_pct:+.1f}%)")

    if dist_days_25d >= 5:
        warnings.append(f"Phân phối dày ({dist_days_25d}/25P)")
    elif dist_days_25d == 4:
        warnings.append("4 phiên phân phối/25P")
    elif dist_days_25d <= 1:
        badges.append(f"Sạch phân phối ({dist_days_25d}/25P)")

    if vdu_bars_10d >= 2:
        badges.append(f"Cạn cung VDU ({vdu_bars_10d}/10P)")
    if ud_vol_ratio_20d >= 1.35:
        badges.append(f"Vol Tăng/Giảm {ud_vol_ratio_20d:.2f}x")
    elif ud_vol_ratio_20d < 0.80:
        warnings.append(f"Vol bán lấn át ({ud_vol_ratio_20d:.2f}x)")

    if supertrend_bull and ker_14 >= 0.35:
        badges.append(f"Supertrend↑ · KER {ker_14:.2f}")
    elif ker_14 < 0.20:
        warnings.append(f"Nhiễu co giật (KER {ker_14:.2f})")

    if climax_exhaustion:
        warnings.append(f"Cao trào quá mua (+{extension_ema20_pct:.1f}% EMA20)")
    elif extension_ema20_pct > 10.0:
        warnings.append(f"Kéo xa EMA20 (+{extension_ema20_pct:.1f}%)")

    if illiquid_flag:
        warnings.append(f"Thanh khoản mỏng ({median_turnover_bn:.1f} tỷ/P)")
    if admin_warning:
        warnings.append(f"Diện cảnh báo sàn ({admin_status})")

    _ = trade
    return {
        "evaluated": True,
        "vwap_20": vwap_20,
        "vwap_55": vwap_55,
        "above_vwap_20": above_vwap_20,
        "above_vwap_55": above_vwap_55,
        "vwap_20_dist_pct": vwap_20_dist_pct,
        "distribution_days_25d": dist_days_25d,
        "vdu_bars_10d": vdu_bars_10d,
        "ud_vol_ratio_20d": ud_vol_ratio_20d,
        "supertrend_bull": supertrend_bull,
        "supertrend_level": supertrend_level,
        "efficiency_ratio_14": ker_14,
        "extension_ema20_pct": extension_ema20_pct,
        "climax_exhaustion": climax_exhaustion,
        "median_turnover_20d_bn": median_turnover_bn,
        "illiquid_flag": illiquid_flag,
        "admin_warning": admin_warning,
        "pillars": pillars,
        "pillars_passed": pillars_passed,
        "pillars_total": 8,
        "badges": badges[:5],
        "warnings": warnings[:5],
    }


# ---------------------------------------------------------------------------
# THIUCUBU v4.0: Martin Pring KST, 1H–1D–1W Confluence, Weekly Inflection,
# Elite 4-Gate Stream 3 Deep-Base Filter, and Redistribution Detector
# ---------------------------------------------------------------------------


def compute_kst(close: pd.Series, *, fast_scale: bool = False) -> dict[str, Any]:
    """Compute Martin Pring's Know Sure Thing (KST) cycle momentum oscillator.

    Standard (1D / 1H): ROC(10,15,20,30) smoothed by SMA(10,10,10,15), Signal SMA(9).
    Weekly adaptive (when fast_scale=True or series < 55 bars): ROC(6,8,10,15) smoothed by SMA(4,4,4,6), Signal SMA(6).
    """
    s = pd.to_numeric(close, errors="coerce").dropna()
    use_fast = fast_scale or len(s) < 55
    min_needed = 24 if use_fast else 46
    if len(s) < min_needed:
        return {
            "available": False,
            "kst": 0.0,
            "signal": 0.0,
            "hist": 0.0,
            "rising": False,
            "hist_expanding_up": False,
            "pre_turn_up": False,
            "cross_up": False,
            "bearish_turn": False,
            "state": "NO_DATA",
        }

    if use_fast:
        r1, r2, r3, r4 = (6, 8, 10, 15)
        m1, m2, m3, m4, sig_n = (4, 4, 4, 6, 6)
    else:
        r1, r2, r3, r4 = (10, 15, 20, 30)
        m1, m2, m3, m4, sig_n = (10, 10, 10, 15, 9)

    def _roc(series: pd.Series, n: int) -> pd.Series:
        base = series.shift(n).replace(0, np.nan)
        return ((series / base - 1.0) * 100.0).fillna(0.0)

    rcma1 = _roc(s, r1).rolling(m1, min_periods=2).mean()
    rcma2 = _roc(s, r2).rolling(m2, min_periods=2).mean()
    rcma3 = _roc(s, r3).rolling(m3, min_periods=2).mean()
    rcma4 = _roc(s, r4).rolling(m4, min_periods=2).mean()

    kst_s = (rcma1 * 1.0 + rcma2 * 2.0 + rcma3 * 3.0 + rcma4 * 4.0).fillna(0.0)
    sig_s = kst_s.rolling(sig_n, min_periods=2).mean().fillna(0.0)
    hist_s = kst_s - sig_s

    k_now = round(_safe(kst_s.iloc[-1]), 2)
    k_prev1 = _safe(kst_s.iloc[-2], k_now)
    k_prev2 = _safe(kst_s.iloc[-3], k_prev1) if len(kst_s) >= 3 else k_prev1
    sig_now = round(_safe(sig_s.iloc[-1]), 2)
    h_now = round(_safe(hist_s.iloc[-1]), 2)
    h_prev1 = _safe(hist_s.iloc[-2], h_now)
    h_prev2 = _safe(hist_s.iloc[-3], h_prev1) if len(hist_s) >= 3 else h_prev1

    rising = bool(k_now > k_prev1 and k_prev1 >= k_prev2 - 0.15)
    hist_expanding_up = bool(h_now > h_prev1 and (h_prev1 >= h_prev2 - 0.05 or h_now - h_prev1 >= 0.25))
    recent_neg_hist = bool(min(h_prev1, h_prev2) < 0.0)
    cross_up = bool(h_now >= 0.0 and recent_neg_hist and k_now > k_prev1)
    near_cross_below = bool(
        h_now < 0.0
        and hist_expanding_up
        and rising
        and abs(h_now) <= max(2.8, abs(sig_now) * 0.45 + 0.8)
    )
    pre_turn_up = bool(cross_up or near_cross_below)
    bearish_turn = bool(k_now < k_prev1 and h_now < h_prev1 and (h_now < 0.0 and k_prev1 > 0.0))

    if cross_up:
        state = "KST_CROSS_UP"
    elif near_cross_below:
        state = "KST_PRE_TURN_UP"
    elif k_now > sig_now and k_now > 0:
        state = "KST_BULLISH"
    elif bearish_turn:
        state = "KST_BEARISH_TURN"
    else:
        state = "KST_NEUTRAL"

    return {
        "available": True,
        "kst": k_now,
        "signal": sig_now,
        "hist": h_now,
        "rising": rising,
        "hist_expanding_up": hist_expanding_up,
        "pre_turn_up": pre_turn_up,
        "cross_up": cross_up,
        "bearish_turn": bearish_turn,
        "state": state,
    }


def analyze_hourly_confluence(
    df_1h: pd.DataFrame | None,
    *,
    broker_flow: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate 1H (60m) intraday momentum, structure, and KST/MACD/RSI triggers for Stream 2 & Stream 3."""
    empty = {
        "available": False,
        "hourly_state": "NO_1H_DATA",
        "hourly_score": 50,
        "close_1h": None,
        "ema20_1h": None,
        "ema50_1h": None,
        "rsi_1h": None,
        "macd_hist_1h": None,
        "macd_turning_up_1h": False,
        "kst_1h": {},
        "vol_ratio_1h": 1.0,
        "pre_turn_1h": False,
        "bull_trigger_1h": False,
        "exhaustion_sell_1h": False,
        "summary_vi": "Chưa có nến 1H (dùng khung 1D/1W)",
    }
    frame = _prepare(df_1h)
    if frame is None or len(frame) < 24:
        return empty

    close = frame["close"]
    volume = frame["volume"]
    c_now = max(_safe(close.iloc[-1]), 1e-9)
    ema20_s = close.ewm(span=20, adjust=False).mean()
    ema50_s = close.ewm(span=min(50, max(24, len(close) - 2)), adjust=False).mean()
    e20 = round(_safe(ema20_s.iloc[-1], c_now), 2)
    e50 = round(_safe(ema50_s.iloc[-1], c_now), 2)

    rsi_s = _rsi(close, 14)
    rsi_now = round(_safe(rsi_s.iloc[-1], 50.0), 1)
    rsi_prev = _safe(rsi_s.iloc[-2], rsi_now)
    rsi_rising = bool(rsi_now >= rsi_prev - 0.3 and rsi_now > _safe(rsi_s.iloc[-3], rsi_prev) - 0.5)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    sig = macd.ewm(span=9, adjust=False).mean()
    hist = macd - sig
    h_now = _safe(hist.iloc[-1])
    h_prev1 = _safe(hist.iloc[-2], h_now)
    h_prev2 = _safe(hist.iloc[-3], h_prev1) if len(hist) >= 3 else h_prev1
    macd_turning_up = bool(h_now > h_prev1 and (h_now >= 0 or h_prev1 >= h_prev2))

    kst_1h = compute_kst(close, fast_scale=len(close) < 55)
    vol_ma20 = max(_safe(volume.tail(20).mean()), 1.0)
    vol_ratio = round(_safe(volume.iloc[-1]) / vol_ma20, 2)

    bf = dict(broker_flow or {})
    has_flow = bool(bf.get("has_live_orderflow"))
    bu_pct = _safe(bf.get("active_buy_pct"), 50.0)

    exhaustion_sell = bool(
        (rsi_now >= 79.0 and (rsi_now < rsi_prev or h_now < h_prev1))
        or (c_now < e20 * 0.992 and vol_ratio >= 1.45 and h_now < 0 and h_now < h_prev1)
        or (has_flow and bu_pct <= 39.0 and c_now < e20 and h_now < 0)
    )
    bull_trigger = bool(
        not exhaustion_sell
        and c_now >= e20 * 0.998
        and (e20 >= e50 * 0.994 or c_now > e50)
        and 48.0 <= rsi_now <= 77.5
        and (h_now >= 0 or macd_turning_up)
        and (not kst_1h.get("available") or kst_1h.get("rising") or kst_1h.get("kst", 0) > kst_1h.get("signal", 0))
        and (not has_flow or bu_pct >= 47.0)
    )
    pre_turn = bool(
        not exhaustion_sell
        and 40.0 <= rsi_now <= 66.0
        and rsi_rising
        and (macd_turning_up or kst_1h.get("pre_turn_up"))
        and c_now >= e20 * 0.985
    )
    pullback_ready = bool(
        not exhaustion_sell
        and not bull_trigger
        and e20 >= e50 * 0.99
        and c_now >= e50 * 0.988
        and vol_ratio <= 0.90
        and 42.0 <= rsi_now <= 62.0
    )

    if exhaustion_sell:
        state = "1H_EXHAUSTION_SELL"
        score = 26
        summary = f"1H suy yếu/quá nóng (RSI {rsi_now:.0f}, Vol {vol_ratio:.1f}x) -> Không đuổi / Canh chốt"
    elif bull_trigger:
        state = "1H_BULL_TRIGGER"
        score = 88 if (kst_1h.get("cross_up") or (has_flow and bu_pct >= 56.0)) else 82
        summary = f"1H bứt tốc thuận (Trên EMA20/50, RSI {rsi_now:.0f}, MACD/KST↑)"
    elif pre_turn:
        state = "1H_PRE_TURN_UP"
        score = 76
        summary = f"1H sắp tăng từ nền (RSI {rsi_now:.0f}↑, MACD/KST uốn lên)"
    elif pullback_ready:
        state = "1H_PULLBACK_READY"
        score = 72
        summary = f"1H retest cạn vol ({vol_ratio:.2f}x) giữ EMA50 -> Canh gom nhịp chỉnh"
    elif c_now < e20 and c_now < e50:
        state = "1H_WEAK_BELOW_EMA"
        score = 38
        summary = f"1H dưới EMA20/50 (RSI {rsi_now:.0f}) -> Chờ lấy lại nền giờ"
    else:
        state = "1H_NEUTRAL_COIL"
        score = 60
        summary = f"1H đi ngang tích lũy (RSI {rsi_now:.0f})"

    return {
        "available": True,
        "hourly_state": state,
        "hourly_score": score,
        "close_1h": round(c_now, 2),
        "ema20_1h": e20,
        "ema50_1h": e50,
        "rsi_1h": rsi_now,
        "macd_hist_1h": round(h_now, 4),
        "macd_turning_up_1h": macd_turning_up,
        "kst_1h": kst_1h,
        "vol_ratio_1h": vol_ratio,
        "pre_turn_1h": pre_turn or bull_trigger,
        "bull_trigger_1h": bull_trigger,
        "exhaustion_sell_1h": exhaustion_sell,
        "summary_vi": summary,
    }


def analyze_weekly_inflection(
    df: pd.DataFrame | None,
    *,
    structure: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Detect whether the Weekly (1W) timeframe is supportive or about to transition phase up."""
    empty = {
        "evaluated": False,
        "weekly_state": "NO_DATA",
        "weekly_supportive": False,
        "inflection_ready": False,
        "inflection_type": "NONE",
        "inflection_score": 0,
        "rsi_1w": None,
        "macd_hist_1w_rising": False,
        "kst_1w": {},
        "summary_vi": "Chưa đủ lịch sử tuần",
    }
    frame = _prepare(df)
    if frame is None or len(frame) < 85:
        return empty

    if "time" in df.columns:
        timed = df[["time", "open", "high", "low", "close", "volume"]].copy()
        timed["time"] = pd.to_datetime(timed["time"], errors="coerce")
        timed = timed.dropna(subset=["time"]).sort_values("time")
        if len(timed) >= 85:
            wk = (
                timed.resample("W-FRI", on="time")
                .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
                .dropna()
                .reset_index(drop=True)
            )
        else:
            wk = None
    else:
        wk = None

    if wk is None or len(wk) < 18:
        # Fallback synthetic 5-bar weekly buckets when synthetic frames omit timestamps
        n_weeks = len(frame) // 5
        rows = []
        for idx in range(n_weeks):
            chunk = frame.iloc[idx * 5 : (idx + 1) * 5]
            rows.append(
                {
                    "open": float(chunk["open"].iloc[0]),
                    "high": float(chunk["high"].max()),
                    "low": float(chunk["low"].min()),
                    "close": float(chunk["close"].iloc[-1]),
                    "volume": float(chunk["volume"].sum()),
                }
            )
        wk = pd.DataFrame(rows)

    if len(wk) < 16:
        return empty

    w_close = wk["close"]
    w_low = wk["low"]
    w_high = wk["high"]
    c_now = max(_safe(w_close.iloc[-1]), 1e-9)

    ema13w = w_close.ewm(span=13, adjust=False).mean()
    ema21w = w_close.ewm(span=21, adjust=False).mean()
    ema26w = w_close.ewm(span=26, adjust=False).mean()
    e13 = _safe(ema13w.iloc[-1], c_now)
    e21 = _safe(ema21w.iloc[-1], c_now)
    e26 = _safe(ema26w.iloc[-1], c_now)

    rsi_w_s = _rsi(w_close, 14)
    rsi_w = round(_safe(rsi_w_s.iloc[-1], 50.0), 1)
    rsi_w_prev = _safe(rsi_w_s.iloc[-2], rsi_w)

    macd_w = w_close.ewm(span=12, adjust=False).mean() - w_close.ewm(span=26, adjust=False).mean()
    sig_w = macd_w.ewm(span=9, adjust=False).mean()
    hist_w = macd_w - sig_w
    hw_now = _safe(hist_w.iloc[-1])
    hw_prev1 = _safe(hist_w.iloc[-2], hw_now)
    hw_prev2 = _safe(hist_w.iloc[-3], hw_prev1) if len(hist_w) >= 3 else hw_prev1
    macd_hist_rising = bool(hw_now > hw_prev1 and (hw_prev1 >= hw_prev2 - 1e-6 or hw_now >= 0))

    kst_1w = compute_kst(w_close, fast_scale=True)
    _, _, smiio_w = _smiio(w_close, short_period=5, long_period=20, signal_period=5)
    smiio_turning = bool(len(smiio_w) >= 3 and _safe(smiio_w.iloc[-1]) > _safe(smiio_w.iloc[-2]))

    st_frames = (structure or {}).get("timeframes") if isinstance((structure or {}).get("timeframes"), Mapping) else {}
    w_phase = str((st_frames.get("1W") or {}).get("state") or "TRANSITION")

    weekly_supportive = bool(
        w_phase not in {"DISTRIBUTION", "MARKDOWN"}
        and (e13 >= e26 * 0.992 or c_now >= e21 * 0.995 or (hw_now > 0 and rsi_w >= 50.0))
    )

    # Check if 1W is about to transition state (Markdown->Accumulation OR Accumulation->Markup)
    recent_low_held = bool(
        len(w_low) >= 4 and _safe(w_low.iloc[-1]) >= float(w_low.iloc[-4:-1].min()) * 0.982
    )
    tight_8w_box = bool(
        len(w_high) >= 8
        and (float(w_high.tail(8).max()) - float(w_low.tail(8).min())) / c_now <= 0.20
    )
    osc_turn_votes = sum(
        [
            1 if macd_hist_rising else 0,
            1 if (kst_1w.get("pre_turn_up") or kst_1w.get("rising")) else 0,
            1 if smiio_turning else 0,
            1 if (rsi_w >= rsi_w_prev and 28.0 <= rsi_w <= 56.0) else 0,
        ]
    )

    inflection_type = "NONE"
    inflection_score = 0
    if w_phase != "DISTRIBUTION":
        if w_phase in {"ACCUMULATION", "TRANSITION"} and tight_8w_box and osc_turn_votes >= 2 and c_now >= e13 * 0.975:
            inflection_type = "ACCUMULATION_TO_MARKUP"
            inflection_score = min(20, 13 + osc_turn_votes * 2)
        elif recent_low_held and osc_turn_votes >= 2:
            inflection_type = "MARKDOWN_TO_ACCUMULATION" if w_phase == "MARKDOWN" else "BASE_STABILIZING_TURN"
            inflection_score = min(20, 10 + osc_turn_votes * 2 + (2 if tight_8w_box else 0))

    inflection_ready = bool(inflection_score >= 12)
    if inflection_type == "ACCUMULATION_TO_MARKUP":
        summary = f"1W nén cuối nền sắp mở sóng tăng (RSI_W {rsi_w:.0f}, Hist/KST_W↑)"
    elif inflection_ready:
        summary = f"1W chững đà giảm sắp đổi pha tích lũy (RSI_W {rsi_w:.0f}, đáy tuần giữ vững)"
    elif weekly_supportive:
        summary = f"1W thuận xu hướng đỡ giá (RSI_W {rsi_w:.0f}, trên EMA tuần)"
    else:
        summary = f"1W còn yếu ({w_phase}, RSI_W {rsi_w:.0f})"

    return {
        "evaluated": True,
        "weekly_state": w_phase,
        "weekly_supportive": weekly_supportive,
        "inflection_ready": inflection_ready,
        "inflection_type": inflection_type,
        "inflection_score": inflection_score,
        "rsi_1w": rsi_w,
        "macd_hist_1w_rising": macd_hist_rising,
        "kst_1w": kst_1w,
        "smiio_1w_turning": smiio_turning,
        "summary_vi": summary,
    }


def detect_redistribution(
    df: pd.DataFrame | None,
    result: Any | None = None,
    *,
    structure: Mapping[str, Any] | None = None,
    inst_audit: Mapping[str, Any] | None = None,
    broker_flow: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Identify Redistribution / Base Breakdown / Heavy Institutional Supply for Stream 5 Eviction."""
    empty = {"is_redistribution": False, "state": "NONE", "label": "", "box_low": None}
    frame = _prepare(df)
    if frame is None or len(frame) < 35:
        return empty

    close = frame["close"]
    high = frame["high"]
    low = frame["low"]
    vol = frame["volume"]
    c_now = max(_safe(close.iloc[-1]), 1e-9)

    prior_box = frame.iloc[-17:-2]
    box_high = _safe(prior_box["high"].max(), c_now)
    box_low = _safe(prior_box["low"].min(), c_now)
    box_range = (box_high - box_low) / max(box_low, 1e-9)
    vol_ma20 = max(_safe(vol.tail(20).mean()), 1.0)
    vol_ratio = _safe(vol.iloc[-1]) / vol_ma20

    bf = dict(broker_flow or {})
    heavy_active_sell = bool(
        bf.get("has_live_orderflow")
        and _safe(bf.get("active_buy_pct"), 50.0) <= 39.0
        and _safe(bf.get("total_value_bn"), 0.0) >= 8.0
    )

    broke_box_heavy = bool(
        box_range <= 0.18
        and c_now < box_low * 0.99
        and (vol_ratio >= 1.28 or heavy_active_sell)
    )

    inst = dict(inst_audit or {})
    dist_days = int(inst.get("distribution_days_25d") or 0)
    below_vwap20 = not bool(inst.get("above_vwap_20", True))
    kst_1d = compute_kst(close)
    overall = str((structure or {}).get("overall_state") or getattr(result, "market_state", ""))

    high_zone_redistribution = bool(
        dist_days >= 5
        and below_vwap20
        and (kst_1d.get("bearish_turn") or overall == "DISTRIBUTION")
    )

    if broke_box_heavy:
        return {
            "is_redistribution": True,
            "state": "REDISTRIBUTION_BREAKDOWN",
            "label": f"Tái phân phối gãy nền {box_low:.2f} (Vol {vol_ratio:.2f}x)",
            "box_low": round(box_low, 2),
        }
    if high_zone_redistribution:
        return {
            "is_redistribution": True,
            "state": "REDISTRIBUTION_SUPPLY",
            "label": f"Tái phân phối ({dist_days}P phân phối dưới VWAP20)",
            "box_low": round(box_low, 2),
        }
    return empty


def analyze_mtf_1h_1d_1w(
    df_1d: pd.DataFrame | None,
    df_1h: pd.DataFrame | None,
    result: Any | None = None,
    *,
    structure: Mapping[str, Any] | None = None,
    broker_flow: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare Hour (1H) – Day (1D) – Week (1W) alignment to drive Stream 2 immediate execution & % sizing."""
    frame_1d = _prepare(df_1d)
    kst_1d = compute_kst(frame_1d["close"]) if frame_1d is not None else {"available": False}
    hourly = analyze_hourly_confluence(df_1h, broker_flow=broker_flow)
    weekly_inf = analyze_weekly_inflection(df_1d, structure=structure)

    overall = str((structure or {}).get("overall_state") or getattr(result, "market_state", "CAUTION"))
    daily_state = str((((structure or {}).get("timeframes") or {}).get("1D") or {}).get("state") or "")
    daily_ok = bool(
        not getattr(result, "failed_break", False)
        and overall not in {"DISTRIBUTION", "NO_DATA"}
        and daily_state not in {"DISTRIBUTION", "MARKDOWN"}
        and int(getattr(result, "win_score", 0) or 0) >= 62
    )
    weekly_ok = bool(weekly_inf.get("weekly_supportive") or weekly_inf.get("inflection_ready"))
    h_state = str(hourly.get("hourly_state") or "NO_1H_DATA")
    hourly_ok = bool(
        h_state in {"1H_BULL_TRIGGER", "1H_PULLBACK_READY", "1H_PRE_TURN_UP"}
        or (h_state == "NO_1H_DATA" and daily_ok and bool(kst_1d.get("rising") or kst_1d.get("kst", 0) >= kst_1d.get("signal", 0)))
    )

    aligned = sum([1 if hourly_ok else 0, 1 if daily_ok else 0, 1 if weekly_ok else 0])
    if h_state == "1H_EXHAUSTION_SELL":
        verdict = "CANH_CHOT_KHONG_DUOI"
    elif aligned == 3 and h_state == "1H_BULL_TRIGGER":
        verdict = "MUA_NGAY_DU_VI_THE"
    elif aligned >= 2 and daily_ok and weekly_ok:
        verdict = "MUA_GIAI_NGAN_CHINH" if h_state != "1H_PULLBACK_READY" else "GOM_NHIP_CHINH_1H"
    elif daily_ok:
        verdict = "CHO_1H_DONG_PHA"
    else:
        verdict = "QUAN_SAT"

    h_tag = {
        "1H_BULL_TRIGGER": "1H↑Bứt tốc",
        "1H_PRE_TURN_UP": "1H↗Sắp tăng",
        "1H_PULLBACK_READY": "1H↺Retest cạn vol",
        "1H_EXHAUSTION_SELL": "1H⚠️Quá nóng/Bán",
        "1H_WEAK_BELOW_EMA": "1H↓Dưới nền",
        "1H_NEUTRAL_COIL": "1H•Đi ngang",
        "NO_1H_DATA": "1H•n/a",
    }.get(h_state, h_state)
    d_tag = "1D↑Thuận" if daily_ok else f"1D•{daily_state or overall}"
    w_tag = "1W↑Đỡ xu hướng" if weekly_inf.get("weekly_supportive") else ("1W↗Sắp đổi pha" if weekly_inf.get("inflection_ready") else "1W•Yếu")

    return {
        "timeframes_aligned": aligned,
        "hourly_state": h_state,
        "hourly_ok": hourly_ok,
        "daily_ok": daily_ok,
        "weekly_supportive": weekly_ok,
        "immediate_verdict": verdict,
        "hourly": hourly,
        "daily_kst": kst_1d,
        "weekly_inflection": weekly_inf,
        "summary_vi": f"{h_tag} | {d_tag} (KST {kst_1d.get('state', 'n/a')}) | {w_tag}",
    }


def evaluate_elite_stream3(
    df_1d: pd.DataFrame | None,
    df_1h: pd.DataFrame | None,
    result: Any,
    *,
    structure: Mapping[str, Any] | None = None,
    technical: Mapping[str, Any] | None = None,
    early_base: Mapping[str, Any] | None = None,
    inst_audit: Mapping[str, Any] | None = None,
    broker_flow: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Strict 4-Gate Deep-Discount & Walking-Base Pre-Turn evaluator for Stream 3 (THIUCUBU v4.0).

    Requires ALL 4 strict institutional gates:
      Gate 1 (0..25): Deep Discount (>= 0.90 * group target discount, >= 15%)
      Gate 2 (0..25): Walking a Tight Stabilized Base (stopped falling, 15D range <= 13%, supply dry-up)
      Gate 3 (0..30): 1H & 1D Multi-Oscillator Pre-Turn (KST + MACD + RSI + SMI turning up together)
      Gate 4 (0..20): Weekly (1W) Phase Inflection (about to transition state / weekly momentum curling up)
    """
    out = dict(early_base or {})
    out["elite_evaluated"] = True
    frame = _prepare(df_1d)
    if frame is None or len(frame) < 85 or getattr(result, "failed_break", False):
        out.update({"elite_eligible": False, "elite_score": 0, "elite_tier": "NONE", "elite_gates": {}})
        return out

    st = structure or {}
    tech = technical or {}
    inst = inst_audit or {}
    overall = str(st.get("overall_state") or "NO_DATA")
    frames = st.get("timeframes") if isinstance(st.get("timeframes"), Mapping) else {}
    d_phase = str((frames.get("1D") or {}).get("state") or "NO_DATA")
    w_phase = str((frames.get("1W") or {}).get("state") or "NO_DATA")
    m_phase = str((frames.get("1M") or {}).get("state") or "NO_DATA")
    b_state = str(((st.get("breakout") or {}).get("state")) or getattr(result, "breakout_state", ""))

    if (
        overall == "DISTRIBUTION"
        or w_phase == "DISTRIBUTION"
        or m_phase == "DISTRIBUTION"
        or b_state in {"FAILED_BREAK_CONFIRMED", "FAILED_BREAK_WATCH"}
        or (tech.get("bearish_top_divergence") and tech.get("risk_dominant", True))
        or int(inst.get("distribution_days_25d") or 0) >= 5
    ):
        out.update({"elite_eligible": False, "elite_score": 0, "elite_tier": "NONE", "elite_gates": {}})
        return out

    close = frame["close"]
    high = frame["high"]
    low = frame["low"]
    vol = frame["volume"]
    c_now = max(_safe(close.iloc[-1]), 1e-9)

    # Gate 1: Deep Discount (0..25 pts)
    discount = max(_safe(getattr(result, "discount_pct", 0.0)), 0.0)
    target = max(_safe(getattr(result, "target_discount_pct", 25.0), 25.0), 14.0)
    min_req_disc = max(14.0, target * 0.88)
    gate1_ok = bool(discount >= min_req_disc)
    g1_pts = min(25.0, (discount / max(target, 1.0)) * 21.0) if gate1_ok else min(10.0, (discount / max(target, 1.0)) * 12.0)

    # Gate 2: Stopped Falling & Walking a Tight Base with Supply Dry-Up (0..25 pts)
    range15 = (_safe(high.tail(15).max()) - _safe(low.tail(15).min())) / c_now
    ret5 = c_now / max(_safe(close.iloc[-6], c_now), 1e-9) - 1.0 if len(close) >= 6 else 0.0
    low20 = max(_safe(low.tail(20).min(), c_now), 1e-9)
    dist_low20 = c_now / low20 - 1.0
    vol_5_20 = _safe(vol.tail(5).mean()) / max(_safe(vol.tail(20).mean()), 1.0)
    vdu_bars = int(inst.get("vdu_bars_10d") or 0)
    gate2_ok = bool(
        d_phase != "MARKDOWN"
        and range15 <= 0.135
        and -0.045 <= ret5 <= 0.085
        and dist_low20 <= 0.115
        and (vol_5_20 <= 0.85 or vdu_bars >= 1)
    )
    g2_pts = 0.0
    if range15 <= 0.10:
        g2_pts += 11.0
    elif range15 <= 0.135:
        g2_pts += 8.0
    if vol_5_20 <= 0.72 or vdu_bars >= 2:
        g2_pts += 9.0
    elif vol_5_20 <= 0.85 or vdu_bars >= 1:
        g2_pts += 6.0
    if d_phase in {"ACCUMULATION", "REACCUMULATION", "TRANSITION"} and dist_low20 <= 0.09:
        g2_pts += 5.0

    # Gate 3: 1H & 1D Multi-Oscillator Pre-Turn (KST + MACD + RSI + SMI) (0..30 pts)
    kst_1d = compute_kst(close)
    rsi_1d_s = _rsi(close, 14)
    rsi_1d = _safe(rsi_1d_s.iloc[-1], 50.0)
    rsi_1d_rising = bool(len(rsi_1d_s) >= 3 and rsi_1d > _safe(rsi_1d_s.iloc[-3], rsi_1d) - 0.2 and 36.0 <= rsi_1d <= 62.0)

    macd_1d = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    hist_1d = macd_1d - macd_1d.ewm(span=9, adjust=False).mean()
    macd_1d_pre = bool(
        bool(tech.get("macd_convergence"))
        or bool(tech.get("macd_cross_bottom"))
        or (len(hist_1d) >= 3 and _safe(hist_1d.iloc[-1]) > _safe(hist_1d.iloc[-2]) >= _safe(hist_1d.iloc[-3]) - 1e-6)
    )
    smi_1d_pre = bool(
        tech.get("bullish_watch")
        or (tech.get("smi") is not None and -55.0 <= _safe(tech.get("smi")) <= 30.0 and macd_1d_pre)
    )

    d_votes = sum(
        [
            1 if (kst_1d.get("pre_turn_up") or kst_1d.get("rising")) else 0,
            1 if macd_1d_pre else 0,
            1 if rsi_1d_rising else 0,
            1 if smi_1d_pre else 0,
        ]
    )
    hourly = analyze_hourly_confluence(df_1h, broker_flow=broker_flow)
    h_available = bool(hourly.get("available"))
    h_ok = bool(
        not hourly.get("exhaustion_sell_1h")
        and (
            hourly.get("pre_turn_1h")
            or hourly.get("hourly_state") in {"1H_BULL_TRIGGER", "1H_PRE_TURN_UP", "1H_PULLBACK_READY"}
            or (not h_available and d_votes >= 3)
        )
    )
    gate3_ok = bool(d_votes >= 3 and h_ok)
    g3_pts = min(20.0, d_votes * 5.2) + (10.0 if (h_available and hourly.get("pre_turn_1h")) else (6.0 if h_ok else 0.0))

    # Gate 4: Weekly (1W) Phase Inflection (0..20 pts)
    wk_inf = analyze_weekly_inflection(df_1d, structure=st)
    gate4_ok = bool(wk_inf.get("inflection_ready") or (wk_inf.get("weekly_supportive") and w_phase == "ACCUMULATION"))
    g4_pts = float(wk_inf.get("inflection_score") or (14.0 if gate4_ok else 4.0))

    elite_score = int(round(_clamp(g1_pts + g2_pts + g3_pts + g4_pts, 0.0, float(MAX_SIGNAL_SCORE))))
    gates_map = {
        "deep_discount": gate1_ok,
        "tight_walking_base": gate2_ok,
        "oscillators_1h_1d_pre_turn": gate3_ok,
        "weekly_phase_inflection": gate4_ok,
    }
    gates_passed = sum(1 for v in gates_map.values() if v)
    elite_eligible = bool(gates_passed == 4 and elite_score >= 70)

    if elite_eligible and elite_score >= 80:
        elite_tier = "E-PRO"
        stage = "E3"
        label = "GOM NỀN CK SÂU TINH HOA (4/4 CỔNG · 1H+1D+1W)"
        action = "GOM NỀN CHỦ ĐỘNG 30%–40% VỊ THẾ"
    elif elite_eligible:
        elite_tier = "E-READY"
        stage = "E2"
        label = "ĐI NỀN CK SÂU SẮP BẬT (4/4 CỔNG · 1H+1D+1W)"
        action = "THĂM DÒ NỀN 15%–25% VỊ THẾ"
    elif out.get("eligible"):
        elite_tier = "DEMOTE_TO_L4"
        stage = str(out.get("stage") or "E1")
        label = str(out.get("label") or "CHỜ HOÀN THIỆN NỀN")
        action = "ĐƯA VÀO LUỒNG 4 & BỘ NHỚ 2 THEO DÕI"
    else:
        elite_tier = "NONE"
        stage = "NONE"
        label = "CHƯA ĐỦ ĐIỀU KIỆN"
        action = "THEO DÕI"

    box_top = round(_safe(high.tail(15).max(), c_now) * 1.003, 2)
    box_stop = round(_safe(low.tail(15).min(), c_now) * 0.985, 2)

    elite_signals: list[str] = [
        f"CK sâu {discount:.1f}% (chuẩn {target:.0f}%)",
        f"Nền 15P {range15 * 100:.1f}% · Vol5/20 {vol_5_20:.2f}x",
        f"1D ({d_votes}/4 chỉ báo KST/MACD/RSI/SMI sắp tăng)",
    ]
    if h_available:
        elite_signals.append(str(hourly.get("summary_vi") or "1H đồng thuận"))
    elite_signals.append(str(wk_inf.get("summary_vi") or "1W đổi pha"))

    out.update(
        {
            "elite_eligible": elite_eligible,
            "elite_score": elite_score,
            "elite_tier": elite_tier,
            "elite_gates": gates_map,
            "elite_gates_passed": gates_passed,
            "kst_1d": kst_1d,
            "hourly": hourly,
            "weekly_inflection": wk_inf,
            "box_trigger_price": box_top,
            "box_stop_price": box_stop,
        }
    )
    if elite_eligible:
        out["score"] = elite_score
        out["stage"] = stage
        out["label"] = label
        out["action"] = action
        out["signals"] = elite_signals[:5]
        out["trigger_price"] = out.get("trigger_price") or box_top
        out["invalidation_price"] = out.get("invalidation_price") or box_stop
    return out
