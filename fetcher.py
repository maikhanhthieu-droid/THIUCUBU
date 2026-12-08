#!/usr/bin/env python3
"""Resilient OHLCV fetch adapter.

Keep vendor-specific import paths and direct HTTP fallbacks out of scanner logic.
"""

from __future__ import annotations

import atexit
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import httpx
import pandas as pd

import fiinquant_provider

logger = logging.getLogger("thieucutoo.fetcher")
VN_TZ = timezone(timedelta(hours=7))

_UNSET = object()
VnQuote: Any = _UNSET
Vietfin: Any = _UNSET


def _resolve_vnquote() -> Any:
    global VnQuote
    if VnQuote is not _UNSET:
        return VnQuote
    try:  # vnstock has moved public import paths across releases.
        from vnstock.api.quote import Quote as _Quote

        VnQuote = _Quote
    except ImportError:  # pragma: no cover - depends on installed vnstock build
        try:
            from vnstock import Quote as _Quote

            VnQuote = _Quote
        except ImportError:  # pragma: no cover
            VnQuote = None
    return VnQuote


def _resolve_vietfin() -> Any:
    global Vietfin
    if Vietfin is not _UNSET:
        return Vietfin
    try:
        from vietfin import vf as _Vietfin

        Vietfin = _Vietfin
    except ImportError:  # pragma: no cover - optional adapter
        Vietfin = None
    return Vietfin


SUPPORTED_SOURCES = {"FIINQUANT", "SSI", "VCI", "KBS", "DNSE", "TCBS"}
DEFAULT_SOURCES = ["FIINQUANT", "VCI", "KBS", "DNSE"]
HOURLY_CAPABLE_SOURCES = ("DNSE", "SSI", "VCI", "TCBS")
INDEX_CAPABLE_SOURCES = {"FIINQUANT", "SSI", "VCI", "KBS"}
INDEX_SYMBOLS = {"VNINDEX", "^VNINDEX", "VN-INDEX", "VN30", "HNX30", "HNXINDEX", "UPCOMINDEX", "VN100"}
SOURCE_ALIASES = {
    "FIIN": "FIINQUANT",
    "FIINQUANTX": "FIINQUANT",
    "FQ": "FIINQUANT",
    "SSI_IBOARD": "SSI",
    "IBOARD": "SSI",
    "VIETFIN": "DNSE",
    "VFIN": "DNSE",
    "TCINVEST": "TCBS",
}
HTTP_TIMEOUT = httpx.Timeout(16.0, connect=6.0, write=8.0, pool=8.0)
HTTP_LIMITS = httpx.Limits(max_connections=48, max_keepalive_connections=24, keepalive_expiry=45.0)
_HTTP_CLIENT_LOCK = threading.Lock()
_SHARED_HTTP_CLIENT: httpx.Client | None = None

HOURLY_CACHE_DIR = Path(os.getenv("HOURLY_CACHE_DIR", "data/cache/1h"))

TCBS_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "vi,en-US;q=0.9,en;q=0.8",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Origin": "https://tcinvest.tcbs.com.vn",
    "Referer": "https://tcinvest.tcbs.com.vn/",
}


class ProviderHealthRegistry:
    """Thread-safe adaptive circuit breaker and latency tracker across all OHLCV channels."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stats: dict[str, dict[str, Any]] = {}

    def _entry(self, source: str) -> dict[str, Any]:
        norm = normalize_source(source)
        entry = self._stats.get(norm)
        if entry is None:
            entry = {
                "attempts": 0,
                "successes": 0,
                "failures": 0,
                "consecutive_failures": 0,
                "ema_latency_ms": 350.0,
                "circuit_open_until": 0.0,
                "last_error": "",
                "blocked_by_waf": False,
            }
            self._stats[norm] = entry
        return entry

    def is_circuit_open(self, source: str) -> bool:
        with self._lock:
            entry = self._entry(source)
            return time.monotonic() < float(entry["circuit_open_until"])

    def record_success(self, source: str, latency_ms: float) -> None:
        with self._lock:
            entry = self._entry(source)
            entry["attempts"] += 1
            entry["successes"] += 1
            entry["consecutive_failures"] = 0
            entry["circuit_open_until"] = 0.0
            entry["blocked_by_waf"] = False
            prev = float(entry["ema_latency_ms"])
            entry["ema_latency_ms"] = round(prev * 0.72 + max(5.0, float(latency_ms)) * 0.28, 1)

    def record_failure(
        self,
        source: str,
        error: BaseException | str,
        *,
        cooldown_sec: float | None = None,
        waf_blocked: bool = False,
    ) -> None:
        msg = str(error)[:220]
        lower = msg.lower()
        is_waf = waf_blocked or "just a moment" in lower or "cloudflare" in lower or "403 forbidden" in lower
        is_rl = "429" in lower or "rate limit" in lower or "too many requests" in lower
        with self._lock:
            entry = self._entry(source)
            entry["attempts"] += 1
            entry["failures"] += 1
            entry["consecutive_failures"] += 1
            entry["last_error"] = msg
            entry["ema_latency_ms"] = round(min(5000.0, float(entry["ema_latency_ms"]) * 1.25 + 150.0), 1)
            if is_waf:
                entry["blocked_by_waf"] = True
                wait = cooldown_sec if cooldown_sec is not None else 600.0
                entry["circuit_open_until"] = max(float(entry["circuit_open_until"]), time.monotonic() + wait)
            elif is_rl or int(entry["consecutive_failures"]) >= 3:
                wait = cooldown_sec if cooldown_sec is not None else (120.0 if is_rl else 75.0)
                entry["circuit_open_until"] = max(float(entry["circuit_open_until"]), time.monotonic() + wait)

    def has_telemetry(self) -> bool:
        with self._lock:
            return any(int(e.get("attempts") or 0) > 0 for e in self._stats.values())

    def rank_sources(self, sources: list[str], symbol: str = "") -> list[str]:
        """Order sources by health & latency while sharding healthy peers to prevent single-host bursts."""
        now = time.monotonic()
        healthy: list[tuple[float, str]] = []
        degraded: list[tuple[float, str]] = []
        sym_hash = sum(ord(c) for c in str(symbol or "")) % 7
        with self._lock:
            total_attempts = sum(int(self._entry(s).get("attempts") or 0) for s in sources)
            has_open_circuit = any(now < float(self._entry(s).get("circuit_open_until") or 0.0) for s in sources)
            if total_attempts == 0 and not has_open_circuit:
                return [normalize_source(s) for s in sources]
            for idx, src in enumerate(sources):
                norm = normalize_source(src)
                entry = self._entry(norm)
                if now < float(entry["circuit_open_until"]):
                    degraded.append((float(entry["circuit_open_until"]), norm))
                    continue
                # FIINQUANT keeps priority when explicitly placed first
                if norm == "FIINQUANT" and idx == 0:
                    healthy.append((-1000.0, norm))
                    continue
                lat = float(entry["ema_latency_ms"])
                fail_pen = int(entry["consecutive_failures"]) * 260.0
                shard_jitter = ((idx + sym_hash) % max(1, len(sources))) * 22.0
                healthy.append((lat + fail_pen + shard_jitter, norm))
        healthy.sort(key=lambda item: item[0])
        if healthy:
            return [src for _, src in healthy]
        # All circuits tripped: try least-recently-locked non-WAF source
        degraded.sort(key=lambda item: item[0])
        return [src for _, src in degraded[:2]] or list(sources[:1])

    def snapshot(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for src, entry in sorted(self._stats.items()):
                rem = max(0.0, float(entry["circuit_open_until"]) - now)
                attempts = int(entry["attempts"])
                succ = int(entry["successes"])
                out[src] = {
                    "attempts": attempts,
                    "successes": succ,
                    "failures": int(entry["failures"]),
                    "success_rate_pct": round(succ / attempts * 100.0, 1) if attempts > 0 else 100.0,
                    "consecutive_failures": int(entry["consecutive_failures"]),
                    "ema_latency_ms": float(entry["ema_latency_ms"]),
                    "circuit_open": rem > 0,
                    "circuit_remaining_sec": round(rem, 1),
                    "blocked_by_waf": bool(entry["blocked_by_waf"]),
                    "last_error": str(entry["last_error"]),
                }
            return out


PROVIDER_HEALTH = ProviderHealthRegistry()

SSI_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9,vi-VN;q=0.8,vi;q=0.7",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Referer": "https://iboard.ssi.com.vn/",
    "Origin": "https://iboard.ssi.com.vn",
}


def get_http_client() -> httpx.Client:
    """Return a shared thread-safe keep-alive HTTP client to eliminate per-symbol TLS handshakes."""
    global _SHARED_HTTP_CLIENT
    # If a unit test monkeypatched httpx.Client, instantiate the fake directly instead of reusing a real/stale client.
    if not getattr(httpx.Client, "__module__", "").startswith("httpx"):
        return httpx.Client(timeout=HTTP_TIMEOUT)
    if (
        _SHARED_HTTP_CLIENT is not None
        and hasattr(_SHARED_HTTP_CLIENT, "is_closed")
        and not bool(getattr(_SHARED_HTTP_CLIENT, "is_closed", False))
    ):
        return _SHARED_HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if (
            _SHARED_HTTP_CLIENT is None
            or not hasattr(_SHARED_HTTP_CLIENT, "is_closed")
            or bool(getattr(_SHARED_HTTP_CLIENT, "is_closed", False))
        ):
            _SHARED_HTTP_CLIENT = httpx.Client(timeout=HTTP_TIMEOUT, limits=HTTP_LIMITS)
    return _SHARED_HTTP_CLIENT


def _close_shared_http_client() -> None:
    global _SHARED_HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _SHARED_HTTP_CLIENT is not None and not bool(getattr(_SHARED_HTTP_CLIENT, "is_closed", False)):
            try:
                if hasattr(_SHARED_HTTP_CLIENT, "close"):
                    _SHARED_HTTP_CLIENT.close()
            except Exception:
                pass
        _SHARED_HTTP_CLIENT = None


atexit.register(_close_shared_http_client)

VCI_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9,vi-VN;q=0.8,vi;q=0.7",
    "Connection": "keep-alive",
    "Content-Type": "application/json",
    "Cache-Control": "no-cache",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
    "DNT": "1",
    "Pragma": "no-cache",
    "sec-ch-ua-platform": '"Windows"',
    "sec-ch-ua-mobile": "?0",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Referer": "https://trading.vietcap.com.vn/",
    "Origin": "https://trading.vietcap.com.vn/",
    "Device-Id": "f208a1226230bf66",
    "Cookie": "device_id=f208a1226230bf66",
}

KBS_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9,vi-VN;q=0.8,vi;q=0.7",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Referer": "https://kbbuddywts.kbsec.com.vn/",
}


def normalize_source(source: str) -> str:
    value = str(source or "").strip().upper()
    return SOURCE_ALIASES.get(value, value)


def source_is_available(source: str) -> bool:
    normalized = normalize_source(source)
    if normalized == "FIINQUANT":
        return fiinquant_provider.is_configured()
    if normalized == "TCBS":
        has_auth = bool(os.getenv("TCBS_API_TOKEN", "").strip() or os.getenv("TCBS_MCP_ENDPOINT", "").strip())
        return has_auth and not PROVIDER_HEALTH.is_circuit_open("TCBS")
    return True


def filter_sources(sources: list[str], include_index_sources_only: bool = False) -> list[str]:
    valid: list[str] = []
    ignored: list[str] = []
    allowed = INDEX_CAPABLE_SOURCES if include_index_sources_only else SUPPORTED_SOURCES
    for source in sources:
        normalized = normalize_source(source)
        if normalized in allowed and source_is_available(normalized):
            if normalized not in valid:
                valid.append(normalized)
        elif normalized and normalized not in allowed:
            ignored.append(source)
    if ignored:
        logger.warning("Ignoring unsupported OHLCV source(s): %s", ",".join(ignored))
    return valid or [
        source for source in DEFAULT_SOURCES if source in allowed and source_is_available(source)
    ]


def normalize_ohlcv(raw: Any) -> pd.DataFrame | None:
    if raw is None:
        return None
    if isinstance(raw, pd.DataFrame):
        df = raw.copy()
    elif isinstance(raw, (dict, list, tuple)):
        if not raw:
            return None
        try:
            df = pd.DataFrame(raw).copy()
        except (AttributeError, TypeError, ValueError):
            return None
    else:
        return None

    if df.empty:
        return None
    try:
        df.columns = [str(c).lower() for c in df.columns]
        col_map = {
            "date": "time",
            "datetime": "time",
            "timestamp": "time",
            "time": "time",
            "tradingdate": "time",
            "t": "time",
            "o": "open",
            "open": "open",
            "h": "high",
            "high": "high",
            "l": "low",
            "low": "low",
            "c": "close",
            "close": "close",
            "v": "volume",
            "volume": "volume",
        }
        df = df.rename(columns={c: col_map[c] for c in df.columns if c in col_map})
        required = {"time", "open", "high", "low", "close", "volume"}
        if not required.issubset(df.columns):
            return None
        df = df[["time", "open", "high", "low", "close", "volume"]].copy()
        time_as_text = df["time"].astype(str).str.strip()
        if pd.api.types.is_numeric_dtype(df["time"]) or time_as_text.str.fullmatch(r"\d{9,13}").all():
            numeric_time = pd.to_numeric(df["time"], errors="coerce")
            valid_time = numeric_time.dropna()
            if valid_time.empty:
                return None
            unit = "ms" if valid_time.median() > 10_000_000_000 else "s"
            df["time"] = pd.to_datetime(numeric_time, unit=unit, utc=True).dt.tz_convert(VN_TZ).dt.tz_localize(None)
        else:
            df["time"] = pd.to_datetime(df["time"], errors="coerce")
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["time", "close", "volume"]).sort_values("time").reset_index(drop=True)
    except (AttributeError, KeyError, TypeError, ValueError, pd.errors.ParserError):
        return None
    return df if not df.empty else None


def canonicalize_price_units(
    df: pd.DataFrame | None,
    symbol: str,
    source: str | None = None,
) -> pd.DataFrame | None:
    """Return stock OHLC in thousand-VND units, independent of provider.

    VCI/KBS quote endpoints usually expose thousand VND while DNSE exposes
    VND.  Keeping both representations made cross-run returns jump 1000x when
    the fallback source changed.  Index series remain in index points.
    """

    if df is None or df.empty:
        return df
    out = df.copy()
    normalized_symbol = str(symbol or "").upper()
    if normalized_symbol in INDEX_SYMBOLS:
        out.attrs.update({"price_unit": "index_points", "unit_scale_applied": 1.0})
        return out
    close = pd.to_numeric(out.get("close"), errors="coerce").dropna()
    if close.empty:
        return out
    median_close = float(close.tail(30).median())
    normalized_source = normalize_source(str(source or ""))
    # DNSE stock prices are VND. The generic >=1000 check also protects us if
    # another provider changes representation for a subset of symbols.
    should_scale = median_close >= 1000.0 or (normalized_source == "DNSE" and median_close >= 100.0)
    scale = 0.001 if should_scale else 1.0
    if should_scale:
        for column in ("open", "high", "low", "close"):
            out[column] = pd.to_numeric(out[column], errors="coerce") * scale
    out.attrs.update(
        {
            "price_unit": "thousand_vnd",
            "unit_scale_applied": scale,
            "raw_median_close": median_close,
        }
    )
    return out


def harmonize_with_reference(
    candidate: pd.DataFrame,
    reference: pd.DataFrame | None,
    symbol: str,
) -> tuple[pd.DataFrame, bool]:
    """Repair a residual 1000x mismatch using overlapping trading dates."""

    if reference is None or reference.empty or candidate.empty or str(symbol).upper() in INDEX_SYMBOLS:
        return candidate, False
    left = candidate[["time", "close"]].copy()
    right = reference[["time", "close"]].copy()
    left["time"] = pd.to_datetime(left["time"], errors="coerce")
    right["time"] = pd.to_datetime(right["time"], errors="coerce")
    overlap = pd.merge(left, right, on="time", suffixes=("_new", "_old")).dropna().tail(40)
    overlap = overlap[(overlap["close_new"] > 0) & (overlap["close_old"] > 0)]
    if len(overlap) < 3:
        return candidate, False
    ratio = float((overlap["close_new"] / overlap["close_old"]).median())
    factor = 0.001 if 500 <= ratio <= 2000 else 1000.0 if 0.0005 <= ratio <= 0.002 else 1.0
    if factor == 1.0:
        return candidate, False
    repaired = candidate.copy()
    for column in ("open", "high", "low", "close"):
        repaired[column] = pd.to_numeric(repaired[column], errors="coerce") * factor
    repaired.attrs.update(candidate.attrs)
    repaired.attrs["unit_scale_applied"] = float(candidate.attrs.get("unit_scale_applied", 1.0)) * factor
    repaired.attrs["unit_repaired_from_cache"] = True
    logger.warning("[%s] repaired cross-source price unit ratio %.1fx", symbol, ratio)
    return repaired, True


def _vn_ts(value: str, end_of_day: bool = False) -> int:
    base = datetime.fromisoformat(value).replace(tzinfo=VN_TZ)
    if end_of_day:
        base = base.replace(hour=23, minute=59, second=59)
    return int(base.timestamp())


def _from_dnse_payload(data: Any) -> pd.DataFrame | None:
    if not isinstance(data, dict):
        return normalize_ohlcv(data)
    if {"t", "o", "h", "l", "c", "v"}.issubset(data):
        return normalize_ohlcv(
            {
                "time": data["t"],
                "open": data["o"],
                "high": data["h"],
                "low": data["l"],
                "close": data["c"],
                "volume": data["v"],
            }
        )
    rows = data.get("data") or data.get("items") or data.get("values")
    return normalize_ohlcv(rows)


def fetch_dnse_direct(symbol: str, start: str, end: str, *, resolution: str = "1D") -> pd.DataFrame:
    res_norm = "1H" if str(resolution).upper() in {"1H", "60", "60M"} else "1D"
    params = {
        "from": _vn_ts(start),
        "to": _vn_ts(end, end_of_day=True),
        "symbol": symbol.upper(),
        "resolution": res_norm,
    }
    url = "https://services.entrade.com.vn/chart-api/v2/ohlcs/stock"
    response = get_http_client().get(url, params=params)
    response.raise_for_status()
    data = response.json()
    df = _from_dnse_payload(data)
    if df is None or df.empty:
        raise ValueError(f"DNSE direct returned no OHLCV ({res_norm}) for {symbol}")
    return df


def _ssi_symbol(symbol: str) -> str:
    upper = str(symbol or "").strip().upper()
    if upper in {"^VNINDEX", "VN-INDEX"}:
        return "VNINDEX"
    return upper


def fetch_ssi_direct(symbol: str, start: str, end: str, *, resolution: str = "1D") -> pd.DataFrame:
    """Fetch read-only daily or 1H OHLCV directly from SSI iBoard Charts API.

    Note: SSI Charts History already returns stock prices in thousand-VND units
    (e.g. 47.85), whereas SSI Exchange Board returns raw VND (47850). Deferring
    unit scaling to ``canonicalize_price_units`` prevents 1000x under-scaling.
    """
    res_norm = "1H" if str(resolution).upper() in {"1H", "60", "60M"} else "1D"
    params = {
        "resolution": res_norm,
        "symbol": _ssi_symbol(symbol),
        "from": str(_vn_ts(start)),
        "to": str(_vn_ts(end, end_of_day=True)),
    }
    url = "https://iboard-api.ssi.com.vn/statistics/charts/history"
    response = get_http_client().get(url, params=params, headers=SSI_HEADERS)
    response.raise_for_status()
    payload = response.json()
    inner = payload.get("data") if isinstance(payload, dict) else payload
    df = _from_dnse_payload(inner)
    if df is None or df.empty:
        raise ValueError(f"SSI direct returned no OHLCV ({res_norm}) for {symbol}")
    scaled = canonicalize_price_units(df, _ssi_symbol(symbol), "SSI")
    if scaled is None or scaled.empty:
        raise ValueError(f"SSI direct unit normalization failed for {symbol}")
    return scaled


def fetch_tcbs_direct(symbol: str, start: str, end: str, *, resolution: str = "1D") -> pd.DataFrame:
    """Fetch read-only OHLCV from TCBS OpenAPI / Stock Insight when accessible (trips circuit immediately on WAF 403)."""
    if PROVIDER_HEALTH.is_circuit_open("TCBS"):
        raise RuntimeError("TCBS public circuit open (WAF/403); using fast peer sources")
    is_hourly = str(resolution).upper() in {"1H", "60", "60M"}
    endpoint = "bars" if is_hourly else "bars-long-term"
    res_param = "60" if is_hourly else "D"
    headers = dict(TCBS_HEADERS)
    token = os.getenv("TCBS_API_TOKEN", os.getenv("TCBS_MCP_API_KEY", "")).strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    params = {
        "ticker": _ssi_symbol(symbol),
        "type": "index" if _ssi_symbol(symbol) in INDEX_SYMBOLS else "stock",
        "resolution": res_param,
        "from": str(_vn_ts(start)),
        "to": str(_vn_ts(end, end_of_day=True)),
    }
    url = f"https://apipubaws.tcbs.com.vn/stock-insight/v2/stock/{endpoint}"
    response = get_http_client().get(url, params=params, headers=headers)
    if response.status_code == 403 or "just a moment" in response.text[:250].lower():
        PROVIDER_HEALTH.record_failure("TCBS", "403 Cloudflare anti-bot challenge", waf_blocked=True)
        raise RuntimeError("TCBS public endpoint gated by Cloudflare 403")
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("data") if isinstance(payload, dict) else payload
    df = normalize_ohlcv(rows)
    if df is None or df.empty:
        raise ValueError(f"TCBS direct returned no OHLCV for {symbol}")
    scaled = canonicalize_price_units(df, _ssi_symbol(symbol), "TCBS")
    if scaled is None or scaled.empty:
        raise ValueError(f"TCBS unit normalization failed for {symbol}")
    return scaled


def fetch_fiinquant(symbol: str, start: str, end: str) -> pd.DataFrame:
    requested_start = start
    try:
        recent_days = int(os.getenv("FIINQUANT_RECENT_HISTORY_DAYS", "180"))
    except ValueError:
        recent_days = 180
    recent_days = max(30, min(recent_days, 365))
    try:
        start_dt = datetime.fromisoformat(start)
        end_dt = datetime.fromisoformat(end)
        recent_start = end_dt - timedelta(days=recent_days - 1)
        if recent_start > start_dt:
            start = recent_start.strftime("%Y-%m-%d")
    except ValueError:
        pass
    raw = fiinquant_provider.fetch_history(symbol, start, end)
    raw_attrs = dict(getattr(raw, "attrs", {}))
    df = normalize_ohlcv(raw)
    if df is None or df.empty:
        raise ValueError(f"FiinQuantX returned no OHLCV for {symbol}")
    df.attrs.update(raw_attrs)
    df.attrs.update(
        {
            "history_partial": start != requested_start,
            "history_requested_start": requested_start,
            "history_actual_start": start,
        }
    )
    return df


def fetch_vietfin_dnse(symbol: str, start: str, end: str) -> pd.DataFrame:
    vf_client = _resolve_vietfin()
    if vf_client is None:
        raise RuntimeError("vietfin is not installed")
    packet = vf_client.equity.price.historical(
        symbol=symbol.lower(),
        provider="dnse",
        start_date=start,
        end_date=end,
        interval="1d",
    )
    df = packet.to_df()
    if df is not None and "time" not in df.columns and "date" not in df.columns:
        df = df.reset_index()
    normalized = normalize_ohlcv(df)
    if normalized is None or normalized.empty:
        raise ValueError(f"vietfin DNSE returned no OHLCV for {symbol}")
    return normalized


def fetch_vnstock_quote(source: str, symbol: str, start: str, end: str) -> pd.DataFrame:
    quote_cls = _resolve_vnquote()
    if quote_cls is None:
        raise RuntimeError("vnstock Quote is not available")
    q = quote_cls(symbol=symbol, source=source.lower())
    df = normalize_ohlcv(q.history(start=start, end=end, interval="1D"))
    if df is None or df.empty:
        raise ValueError(f"vnstock {source} returned no OHLCV for {symbol}")
    return df


def _business_countback(start: str, end: str, minimum: int = 260) -> int:
    try:
        days = len(pd.bdate_range(pd.to_datetime(start), pd.to_datetime(end))) + 5
    except Exception:
        days = minimum
    return max(minimum, int(days))


def _from_vci_payload(data: Any) -> pd.DataFrame | None:
    if isinstance(data, dict) and "data" in data:
        data = data["data"]
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, dict) and {"t", "o", "h", "l", "c", "v"}.issubset(first):
            return normalize_ohlcv(
                {
                    "time": first["t"],
                    "open": first["o"],
                    "high": first["h"],
                    "low": first["l"],
                    "close": first["c"],
                    "volume": first["v"],
                }
            )
    return normalize_ohlcv(data)


def _scale_vnd_ohlc_to_quote_units(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    if symbol.upper() in INDEX_SYMBOLS:
        return df
    out = df.copy()
    for col in ["open", "high", "low", "close"]:
        out[col] = out[col] / 1000.0
    return out


def fetch_vci_direct(symbol: str, start: str, end: str, *, resolution: str = "1D", count_back: int | None = None) -> pd.DataFrame:
    is_hourly = str(resolution).upper() in {"1H", "60", "60M", "ONE_HOUR"}
    end_dt = datetime.fromisoformat(end) + timedelta(days=1)
    cb = count_back if count_back is not None else (180 if is_hourly else _business_countback(start, end))
    payload = {
        "timeFrame": "ONE_HOUR" if is_hourly else "ONE_DAY",
        "symbols": [_ssi_symbol(symbol)],
        "to": int(end_dt.timestamp()),
        "countBack": max(40, int(cb)),
    }
    url = "https://trading.vietcap.com.vn/api/chart/OHLCChart/gap-chart"
    response = get_http_client().post(url, headers=VCI_HEADERS, json=payload)
    response.raise_for_status()
    data = response.json()
    df = _from_vci_payload(data)
    if df is None or df.empty:
        raise ValueError(f"VCI direct returned no OHLCV for {symbol}")
    return _scale_vnd_ohlc_to_quote_units(df, _ssi_symbol(symbol))


def _kbs_date(value: str) -> str:
    return datetime.fromisoformat(value).strftime("%d-%m-%Y")


def fetch_kbs_direct(symbol: str, start: str, end: str) -> pd.DataFrame:
    clean_sym = _ssi_symbol(symbol)
    is_index = clean_sym in {"VNINDEX", "HNXINDEX", "UPCOMINDEX", "VN30", "HNX30", "VN100"}
    segment = "index" if is_index else "stocks"
    url = f"https://kbbuddywts.kbsec.com.vn/iis-server/investment/{segment}/{clean_sym}/data_day"
    params = {"sdate": _kbs_date(start), "edate": _kbs_date(end)}
    response = get_http_client().get(url, headers=KBS_HEADERS, params=params)
    response.raise_for_status()
    data = response.json()
    rows = data.get("data_day") if isinstance(data, dict) else data
    df = normalize_ohlcv(rows)
    if df is None or df.empty:
        raise ValueError(f"KBS direct returned no OHLCV for {symbol}")
    return _scale_vnd_ohlc_to_quote_units(df, clean_sym)


def _prefer_direct_http() -> bool:
    return os.getenv("FETCH_PREFER_DIRECT_HTTP", "1").strip().lower() not in {"0", "false", "no", "off"}


def fetch_source_history(source: str, symbol: str, start: str, end: str, *, resolution: str = "1D") -> pd.DataFrame:
    normalized = normalize_source(source)
    is_hourly = str(resolution).upper() in {"1H", "60", "60M", "ONE_HOUR"}
    prefer_direct = _prefer_direct_http()
    t0 = time.perf_counter()
    try:
        if is_hourly:
            if normalized == "DNSE":
                frame = fetch_dnse_direct(symbol, start, end, resolution="1H")
            elif normalized == "VCI":
                frame = fetch_vci_direct(symbol, start, end, resolution="1H")
            elif normalized == "SSI":
                frame = fetch_ssi_direct(symbol, start, end, resolution="1H")
            elif normalized == "TCBS":
                frame = fetch_tcbs_direct(symbol, start, end, resolution="1H")
            else:
                raise ValueError(f"Source {normalized} does not support 1H OHLCV")
        elif normalized == "FIINQUANT":
            frame = fetch_fiinquant(symbol, start, end)
        elif normalized == "SSI":
            frame = fetch_ssi_direct(symbol, start, end)
        elif normalized == "TCBS":
            frame = fetch_tcbs_direct(symbol, start, end)
        elif normalized == "DNSE":
            if prefer_direct:
                try:
                    frame = fetch_dnse_direct(symbol, start, end)
                except Exception as exc:
                    logger.warning("[DNSE] direct HTTP failed for %s, trying vietfin: %s", symbol, exc)
                    frame = fetch_vietfin_dnse(symbol, start, end)
            else:
                try:
                    frame = fetch_vietfin_dnse(symbol, start, end)
                except Exception as exc:
                    logger.warning("[DNSE] vietfin failed for %s, trying direct HTTP: %s", symbol, exc)
                    frame = fetch_dnse_direct(symbol, start, end)
        elif normalized == "VCI":
            if prefer_direct:
                try:
                    frame = fetch_vci_direct(symbol, start, end)
                except Exception as exc:
                    logger.warning("[VCI] direct HTTP failed for %s, trying vnstock: %s", symbol, exc)
                    frame = fetch_vnstock_quote(normalized, symbol, start, end)
            else:
                try:
                    frame = fetch_vnstock_quote(normalized, symbol, start, end)
                except Exception as exc:
                    logger.warning("[VCI] vnstock failed for %s, trying direct HTTP: %s", symbol, exc)
                    frame = fetch_vci_direct(symbol, start, end)
        elif normalized == "KBS":
            if prefer_direct:
                try:
                    frame = fetch_kbs_direct(symbol, start, end)
                except Exception as exc:
                    logger.warning("[KBS] direct HTTP failed for %s, trying vnstock: %s", symbol, exc)
                    frame = fetch_vnstock_quote(normalized, symbol, start, end)
            else:
                try:
                    frame = fetch_vnstock_quote(normalized, symbol, start, end)
                except Exception as exc:
                    logger.warning("[KBS] vnstock failed for %s, trying direct HTTP: %s", symbol, exc)
                    frame = fetch_kbs_direct(symbol, start, end)
        else:
            raise ValueError(f"Unsupported OHLCV source: {source}")
    except Exception as exc:
        PROVIDER_HEALTH.record_failure(normalized, exc)
        raise

    normalized_frame = canonicalize_price_units(frame, symbol, normalized)
    if normalized_frame is None or normalized_frame.empty:
        PROVIDER_HEALTH.record_failure(normalized, f"Empty normalized OHLCV for {symbol}")
        raise ValueError(f"{normalized} returned invalid OHLCV for {symbol}")
    PROVIDER_HEALTH.record_success(normalized, (time.perf_counter() - t0) * 1000.0)
    return normalized_frame


def fetch_ohlcv(symbol: str, bars: int = 260, sources: list[str] | None = None) -> pd.DataFrame | None:
    days_back = max(300, int(bars * 1.7))
    end = datetime.now(VN_TZ).strftime("%Y-%m-%d")
    start = (datetime.now(VN_TZ) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    is_index = symbol.upper() in {"VNINDEX", "^VNINDEX", "VN-INDEX", "VN30", "HNX30"}
    filtered = filter_sources(sources or DEFAULT_SOURCES, include_index_sources_only=is_index)
    ordered_sources = PROVIDER_HEALTH.rank_sources(filtered, symbol=symbol)
    for source in ordered_sources:
        try:
            df = fetch_source_history(source, symbol, start, end)
            if df is not None and len(df) >= 80:
                return df.tail(bars).reset_index(drop=True)
            logger.warning("[%s] %s returned insufficient OHLCV", source, symbol)
        except Exception as exc:
            logger.warning("[%s] %s failed: %s", source, symbol, exc)
            time.sleep(0.08)
    return None


def _hourly_cache_ttl_seconds() -> int:
    now_vn = datetime.now(VN_TZ)
    if now_vn.weekday() < 5 and 9 <= now_vn.hour <= 15:
        return int(os.getenv("HOURLY_CACHE_TTL_INTRADAY_SEC", "1500"))  # 25 minutes during live session
    return int(os.getenv("HOURLY_CACHE_TTL_OFFHOURS_SEC", "43200"))  # 12 hours off-session


def fetch_hourly_ohlcv(
    symbol: str,
    bars: int = 140,
    *,
    force_refresh: bool = False,
    sources: list[str] | None = None,
) -> pd.DataFrame | None:
    """Fetch 1H (60-minute) OHLCV with market-hours-aware Parquet cache and multi-provider failover."""
    sym = _ssi_symbol(symbol)
    if not sym:
        return None
    cache_file = HOURLY_CACHE_DIR / f"{sym}_1H.parquet"
    ttl = _hourly_cache_ttl_seconds()
    if not force_refresh and cache_file.exists():
        try:
            if (time.time() - cache_file.stat().st_mtime) <= ttl:
                cached = normalize_ohlcv(pd.read_parquet(cache_file))
                if cached is not None and len(cached) >= 24:
                    scaled = canonicalize_price_units(cached, sym)
                    if scaled is not None:
                        return scaled.tail(bars).reset_index(drop=True)
        except Exception:
            pass

    if os.getenv("PYTEST_CURRENT_TEST") and os.getenv("HOURLY_LIVE_FETCH_IN_TESTS", "").strip() not in {"1", "true"}:
        return None

    days_back = max(45, int(bars * 0.55))
    end = datetime.now(VN_TZ).strftime("%Y-%m-%d")
    start = (datetime.now(VN_TZ) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    raw_candidates = [normalize_source(s) for s in (sources or list(HOURLY_CAPABLE_SOURCES))]
    candidates = [s for s in raw_candidates if s in HOURLY_CAPABLE_SOURCES and source_is_available(s)]
    if sym in INDEX_SYMBOLS:
        candidates = [s for s in candidates if s in {"SSI", "VCI"}]
    ranked = PROVIDER_HEALTH.rank_sources(candidates, symbol=sym)

    for src in ranked:
        try:
            df = fetch_source_history(src, sym, start, end, resolution="1H")
            if df is not None and len(df) >= 20:
                trimmed = df.tail(max(bars, 160)).reset_index(drop=True)
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cache_file.with_name(f".{cache_file.stem}.{os.getpid()}.tmp.parquet")
                    trimmed.to_parquet(tmp, index=False)
                    tmp.replace(cache_file)
                except Exception:
                    pass
                return trimmed.tail(bars).reset_index(drop=True)
        except Exception as exc:
            logger.debug("[1H:%s] %s skipped: %s", src, sym, exc)
    return None


def fetch_hourly_batch(
    symbols: Iterable[str],
    *,
    bars: int = 140,
    max_workers: int = 8,
    force_refresh: bool = False,
) -> dict[str, pd.DataFrame]:
    """Selective Stage-2 concurrent 1H OHLCV fetcher for Portfolio + Candidate Memory 2."""
    unique_syms = sorted({str(s).strip().upper() for s in symbols if s and str(s).strip().upper() not in INDEX_SYMBOLS})
    if not unique_syms:
        return {}
    if os.getenv("PYTEST_CURRENT_TEST") and os.getenv("HOURLY_LIVE_FETCH_IN_TESTS", "").strip() not in {"1", "true"}:
        return {}

    results: dict[str, pd.DataFrame] = {}
    workers = max(1, min(int(max_workers), len(unique_syms), 12))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(fetch_hourly_ohlcv, sym, bars=bars, force_refresh=force_refresh): sym
            for sym in unique_syms
        }
        for fut in as_completed(future_map):
            sym = future_map[fut]
            try:
                df = fut.result()
                if df is not None and not df.empty:
                    results[sym] = df
            except Exception as exc:
                logger.debug("Batch 1H fetch failed for %s: %s", sym, exc)
    return results
