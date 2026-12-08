"""
Yahoo Finance bar loader.

Drop-in replacement for the tvDatafeed-backed fetch path in
``price_ticker_server``. Returns plain dicts in the same shape the ticker
server already persists and serves, so neither the on-disk cache format nor
the HTTP response contract changes.

Why this exists: tvDatafeed is an unofficial scraper of TradingView's private
WebSocket API. Polling it every 30s from a datacenter IP with a long-lived
session cookie got the account banned on 2026-12-08. Yahoo is a public
endpoint the rest of this codebase (and ict-dashboard) already uses.

Two places Yahoo is NOT equivalent to TradingView, both load-bearing:

1. No continuous-contract symbols. ``ES1!`` becomes ``ES=F``, which rolls on
   Yahoo's own schedule rather than TradingView's. Expect small discontinuities
   at contract boundaries that will not match historical TradingView bars.

2. No native 4-hour interval. Yahoo offers 1m/2m/5m/15m/30m/60m/90m/1h/1d/
   1wk/1mo only, so 4h is resampled from 1h here. Buckets land on 00:00/04:00/
   08:00... UTC, whereas TradingView aligns 4h to the CME session open
   (18:00 ET). The bars are genuinely different, not just offset — see
   ``_RESAMPLE_ORIGIN`` below for the mitigation and its limits.

Intraday history is also capped by Yahoo: 1m ~7d, 2m-90m ~60d, 1h ~730d. The
``period`` values below stay inside those limits for the configured n_bars.
"""
from __future__ import annotations

from typing import Any

import pandas as pd
import yfinance as yf

# Legacy bar format (and the session filter) is Eastern. See fetch_futures_bars.
_ET = "America/New_York"

# ── Symbol mapping ─────────────────────────────────────────────────────
# TradingView symbol/exchange -> Yahoo ticker.
YF_SYMBOLS: dict[str, str] = {
    "ES": "ES=F",
    "NQ": "NQ=F",
    "GC": "GC=F",
    "CL": "CL=F",
    "DXY": "DX-Y.NYB",
    "VIX": "^VIX",
    "SPY": "SPY",
    "RSP": "RSP",
}

# ── Interval mapping ───────────────────────────────────────────────────
# Our dataset interval -> (yahoo interval, yahoo period, resample rule or None)
#
# period is deliberately generous relative to n_bars: Yahoo returns calendar
# windows, not bar counts, so holidays and half-sessions would otherwise come
# back short. Callers trim to n_bars.
INTERVAL_SPECS: dict[str, tuple[str, str, str | None]] = {
    "daily": ("1d", "2y", None),
    "weekly": ("1wk", "5y", None),
    "4h": ("1h", "3mo", "4h"),
    "1h": ("1h", "1mo", None),
    "15m": ("15m", "5d", None),
    "1m": ("1m", "1d", None),
}

# Resampling 1h -> 4h from midnight UTC would split the CME overnight session
# across two buckets. CME equity futures open 18:00 ET = 22:00 UTC (23:00 during
# EST), so anchoring to 22:00 keeps a session intact inside the bucket grid.
# This still does not reproduce TradingView's 4h bars during DST transitions.
_RESAMPLE_ORIGIN = pd.Timestamp("2000-01-03 22:00:00", tz="UTC")

_AGG = {
    "open": "first",
    "high": "max",
    "low": "min",
    "close": "last",
    "volume": "sum",
}


def _normalize(df: pd.DataFrame, ticker: str) -> pd.DataFrame:
    """Flatten yfinance output to lowercase ohlcv columns with a tz-aware index."""
    if df is None or df.empty:
        return pd.DataFrame()

    # Multi-ticker downloads return a column MultiIndex, and which level holds
    # the ticker depends on group_by: level 0 with group_by="ticker", level -1
    # with the default "column". Search every level rather than assuming, since
    # guessing wrong silently yields duplicate 'close' columns and every
    # float() conversion downstream raises.
    if isinstance(df.columns, pd.MultiIndex):
        for lvl in range(df.columns.nlevels):
            if ticker in set(df.columns.get_level_values(lvl)):
                df = df.xs(ticker, axis=1, level=lvl)
                break
        else:
            # Single ticker returned with a redundant level — drop all but the
            # field names.
            df = df.droplevel(list(range(df.columns.nlevels - 1)), axis=1)

    df = df.rename(columns={c: str(c).lower().replace(" ", "_") for c in df.columns})

    keep = [c for c in ("open", "high", "low", "close", "volume") if c in df.columns]
    if not {"open", "high", "low", "close"}.issubset(set(keep)):
        return pd.DataFrame()
    df = df[keep].copy()

    if "volume" not in df.columns:
        df["volume"] = 0

    # Drop rows Yahoo pads with NaN (pre-listing, halted sessions).
    df = df.dropna(subset=["open", "high", "low", "close"])

    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")

    return df.sort_index()


def _resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.resample(rule, origin=_RESAMPLE_ORIGIN, label="left", closed="left").agg(_AGG)
    return out.dropna(subset=["open", "high", "low", "close"])


def to_bars(df: pd.DataFrame, intraday: bool, n_bars: int) -> list[dict[str, Any]]:
    """Convert a normalized frame to the bar dicts the ticker server serves."""
    bars: list[dict[str, Any]] = []
    for idx, row in df.iterrows():
        bar: dict[str, Any] = {
            "date": idx.strftime("%Y-%m-%d"),
            "ts": int(idx.timestamp()),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            # Yahoo reports NaN volume on indices (^VIX); 0 matches the old
            # tvDatafeed branch, which also coerced falsy volume to 0.
            "volume": int(row["volume"]) if pd.notna(row["volume"]) else 0,
        }
        if intraday:
            bar["datetime"] = idx.strftime("%Y-%m-%d %H:%M:%S")
        bars.append(bar)
    return bars[-n_bars:] if n_bars > 0 else bars


def fetch_bars(symbol: str, interval: str, n_bars: int) -> list[dict[str, Any]] | None:
    """
    Fetch bars for one symbol/interval.

    ``symbol`` is our internal id (ES, NQ, VIX, ...), ``interval`` a key of
    INTERVAL_SPECS. Returns None on any failure so callers can keep serving
    their disk cache, matching the previous behaviour.
    """
    ticker = YF_SYMBOLS.get(symbol.upper())
    spec = INTERVAL_SPECS.get(interval.lower())
    if not ticker or not spec:
        return None

    yf_interval, period, rule = spec
    try:
        raw = yf.download(
            tickers=ticker,
            interval=yf_interval,
            period=period,
            # Keep raw OHLC: TradingView shows unadjusted prices, and adjusting
            # SPY/RSP for dividends would silently shift every historical close.
            auto_adjust=False,
            progress=False,
            threads=False,
        )
    except Exception as e:  # noqa: BLE001 - caller treats None as "keep cache"
        print(f"[yahoo] {symbol}/{interval}: download error: {e}", flush=True)
        return None

    df = _normalize(raw, ticker)
    if df.empty:
        print(f"[yahoo] {symbol}/{interval}: no rows returned", flush=True)
        return None

    if rule:
        df = _resample(df, rule)
        if df.empty:
            print(f"[yahoo] {symbol}/{interval}: empty after resample", flush=True)
            return None

    intraday = yf_interval not in ("1d", "1wk")
    return to_bars(df, intraday=intraday, n_bars=n_bars)


# ── fetch_futures_bars shim ────────────────────────────────────────────
# Drop-in replacement for tradingview_loader.fetch_futures_bars so the live
# runners can switch provider with a one-line import change.
#
# Yahoo tickers for the symbols those runners actually request. Anything not
# listed falls through unchanged, which is correct for equities (SPY, QQQ,
# TSLA...) whose Yahoo ticker is the bare symbol.
FUTURES_YF: dict[str, str] = {
    "ES": "ES=F",
    "NQ": "NQ=F",
    "MES": "MES=F",
    "MNQ": "MNQ=F",
    "YM": "YM=F",
    "RTY": "RTY=F",
    "GC": "GC=F",
    "CL": "CL=F",
}

# interval -> (yahoo interval, TARGET bar minutes, resample rule or None)
# Yahoo offers no 3m and no 4h, so both are resampled. 2m IS native here,
# unlike the tvDatafeed version which aggregated it from 1m.
#
# The minutes column is the minutes of the interval being RETURNED, not of the
# Yahoo bar being fetched. For resampled rows they differ (3m is built from 1m),
# and sizing the request off the native bar under-fetches by the resample ratio:
# 500 3m bars need 1500 minutes of 1m data, not 500.
_BAR_INTERVALS: dict[str, tuple[str, int, str | None]] = {
    "1m": ("1m", 1, None),
    "2m": ("2m", 2, None),
    "3m": ("1m", 3, "3min"),
    "5m": ("5m", 5, None),
    "15m": ("15m", 15, None),
    "30m": ("30m", 30, None),
    "1h": ("1h", 60, None),
    "4h": ("1h", 240, "4h"),
    "1d": ("1d", 1440, None),
}

# Yahoo caps intraday history: 1m ~7d, 2m-30m ~60d, 1h ~730d. Keep the ladder
# inside those limits or the request returns empty rather than erroring.
_PERIOD_LADDER: dict[str, list[tuple[int, str]]] = {
    "1m": [(1, "1d"), (5, "5d"), (7, "7d")],
    "2m": [(5, "5d"), (30, "1mo"), (60, "2mo")],
    "5m": [(5, "5d"), (30, "1mo"), (60, "2mo")],
    "15m": [(5, "5d"), (30, "1mo"), (60, "2mo")],
    "30m": [(5, "5d"), (30, "1mo"), (60, "2mo")],
    "1h": [(5, "5d"), (30, "1mo"), (90, "3mo"), (365, "1y"), (730, "2y")],
    "1d": [(30, "1mo"), (180, "6mo"), (365, "1y"), (730, "2y"), (1825, "5y")],
}


def _pick_period(yf_interval: str, bar_minutes: int, n_bars: int) -> str:
    """
    Smallest Yahoo period covering n_bars, so n_bars=1 does not pull 5 days.

    The 2.2x slack covers nights, weekends and holidays — calendar span is much
    longer than trading span, and a short period silently returns fewer bars.
    """
    ladder = _PERIOD_LADDER.get(yf_interval, [(30, "1mo")])
    days_needed = (n_bars * bar_minutes * 2.2) / 1440.0
    for days, period in ladder:
        if days >= days_needed:
            return period
    return ladder[-1][1]


def fetch_futures_bars(
    symbol: str,
    interval: str = "3m",
    n_bars: int = 500,
    exchange: str | None = None,  # noqa: ARG001 - kept for signature parity
    timeout: int = 30,  # noqa: ARG001 - yfinance manages its own timeouts
) -> list:
    """
    Fetch historical bars from Yahoo as core.types.Bar objects.

    Signature-compatible with tradingview_loader.fetch_futures_bars, including
    the unused ``exchange`` and ``timeout`` arguments, so call sites need no
    change beyond the import. Returns [] on failure, as the original did.
    """
    # Imported here rather than at module top so the bar/price helpers above
    # stay importable without core.types on the path.
    from core.types import Bar

    spec = _BAR_INTERVALS.get(interval.lower())
    if not spec:
        print(f"[yahoo] unsupported interval {interval!r}", flush=True)
        return []
    yf_interval, bar_minutes, rule = spec

    clean = symbol.upper().replace("1!", "").replace("=F", "")
    ticker = FUTURES_YF.get(clean, clean)
    period = _pick_period(yf_interval, bar_minutes, n_bars)

    try:
        raw = yf.download(
            tickers=ticker, interval=yf_interval, period=period,
            auto_adjust=False, progress=False, threads=False,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[yahoo] {clean}/{interval}: download error: {e}", flush=True)
        return []

    df = _normalize(raw, ticker)
    if df.empty:
        print(f"[yahoo] {clean}/{interval}: no rows returned", flush=True)
        return []

    if rule:
        df = _resample(df, rule)
        if df.empty:
            print(f"[yahoo] {clean}/{interval}: empty after resample", flush=True)
            return []

    available = len(df)
    df = df.iloc[-n_bars:] if n_bars > 0 else df

    # Yahoo caps intraday history (1m ~7d), so a large n_bars can silently come
    # back short rather than erroring — deep_study.py asks for 5000 3m bars,
    # about 11 trading days, and can only ever receive ~3200. Say so, because a
    # study run on 60% of its intended window should not look like a full one.
    if n_bars > 0 and available < n_bars:
        print(
            f"[yahoo] {clean}/{interval}: requested {n_bars} bars, "
            f"Yahoo supplied {available} (history limit for {yf_interval})",
            flush=True,
        )

    # Emit tz-NAIVE EASTERN timestamps, matching what tvDatafeed produced.
    #
    # This is not cosmetic. Three things depend on it:
    #   1. bar_storage.load_bars_with_history() sorts stored CSV bars together
    #      with freshly fetched ones. The 193 stored CSVs carry naive stamps
    #      (e.g. "2026-02-01T18:00:00"), and sorting naive against tz-aware
    #      raises TypeError — a hard crash in run_live.py.
    #   2. Its dedup is keyed on timestamp equality, and a naive datetime never
    #      equals an aware one, so every overlapping bar would double up.
    #   3. session.ensure_eastern_time() assumes ET for naive input. The stored
    #      bars are ET (ES Sunday 18:00 is the Globex open in New York), so
    #      Eastern is the format to match — naive UTC here would shift every
    #      killzone by 4-5 hours.
    # The /bars HTTP path is unaffected: to_bars() above keeps UTC, which is
    # what ict-dashboard already consumes.
    df = df.tz_convert(_ET)
    return [
        Bar(
            timestamp=idx.tz_localize(None).to_pydatetime(),
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=int(row["volume"]) if pd.notna(row["volume"]) else 0,
            symbol=clean,
            timeframe=interval.lower(),
        )
        for idx, row in df.iterrows()
    ]


def _batch_download(symbols: list[str], interval: str, period: str):
    """
    One download covering every symbol, plus the reverse ticker->id map.

    Batching is the point. The tvDatafeed version issued one request per symbol
    per cycle — 5 symbols every 30s is ~14,400 requests/day, which is what drew
    the ban. Yahoo accepts all of them in a single download, so a cycle costs
    one request regardless of symbol count.
    """
    rev = {YF_SYMBOLS[s.upper()]: s for s in symbols if s.upper() in YF_SYMBOLS}
    if not rev:
        return None, {}
    try:
        raw = yf.download(
            tickers=list(rev), interval=interval, period=period,
            auto_adjust=False, progress=False, threads=False, group_by="ticker",
        )
    except Exception as e:  # noqa: BLE001 - callers treat empty as "keep cache"
        print(f"[yahoo] batch {interval}/{period} error: {e}", flush=True)
        return None, {}
    return raw, rev


def fetch_last_prices(symbols: list[str]) -> dict[str, float]:
    """Latest traded price per symbol, in one request. Absent on failure."""
    raw, rev = _batch_download(symbols, interval="1m", period="1d")
    if raw is None:
        return {}

    out: dict[str, float] = {}
    for ticker, sym in rev.items():
        try:
            df = _normalize(raw, ticker)
            if not df.empty:
                out[sym] = float(df["close"].iloc[-1])
        except Exception as e:  # noqa: BLE001
            print(f"[yahoo] {sym}: price parse error: {e}", flush=True)
    return out


def fetch_prev_closes(symbols: list[str]) -> dict[str, float]:
    """
    Previous settled daily close per symbol, in one request.

    iloc[-2] is the prior session; iloc[-1] is today, still forming. The
    tvDatafeed version used the same offset against a 5-bar daily fetch.
    """
    raw, rev = _batch_download(symbols, interval="1d", period="5d")
    if raw is None:
        return {}

    out: dict[str, float] = {}
    for ticker, sym in rev.items():
        try:
            df = _normalize(raw, ticker)
            if len(df) >= 2:
                out[sym] = float(df["close"].iloc[-2])
        except Exception as e:  # noqa: BLE001
            print(f"[yahoo] {sym}: prev-close parse error: {e}", flush=True)
    return out
