"""
Bar indicators and session helpers.

Recovered verbatim from runners/run_today.py, which was deleted as collateral
in commit 92d41b5 ("Remove max_daily_trades cap"). That left run_yf_live.py
importing a module that no longer existed — it has been unrunnable since
2026-02-28.

run_today.py was 1531 lines and imported the TradingView loader, so it is not
restored wholesale; only the four helpers callers actually need live here, and
they depend on nothing but the stdlib.

is_in_killzone() reads timestamp.time() and compares against Eastern wall
clock, so it requires EASTERN-time bars. yahoo_bars.fetch_futures_bars()
returns naive Eastern for exactly this reason.
"""
from __future__ import annotations

from datetime import time as dt_time


def calculate_ema(bars, period):
    """Calculate EMA for the given bars."""
    if len(bars) < period:
        return None
    multiplier = 2 / (period + 1)
    ema = sum(b.close for b in bars[:period]) / period
    for bar in bars[period:]:
        ema = (bar.close - ema) * multiplier + ema
    return ema


def calculate_adx(bars, period=14):
    """Calculate ADX (Average Directional Index) and DI values for trend strength/direction.

    Returns: (adx, plus_di, minus_di) or (None, None, None) if not enough data

    ADX > 25 = strong trend
    ADX 17-25 = developing trend
    ADX < 17 = weak/no trend (choppy market)

    +DI > -DI = bullish trend direction
    -DI > +DI = bearish trend direction
    """
    if len(bars) < period * 2:
        return None, None, None

    # Calculate True Range, +DM, -DM
    tr_list = []
    plus_dm_list = []
    minus_dm_list = []

    for i in range(1, len(bars)):
        high = bars[i].high
        low = bars[i].low
        close_prev = bars[i-1].close
        high_prev = bars[i-1].high
        low_prev = bars[i-1].low

        # True Range
        tr = max(high - low, abs(high - close_prev), abs(low - close_prev))
        tr_list.append(tr)

        # Directional Movement
        up_move = high - high_prev
        down_move = low_prev - low

        plus_dm = up_move if up_move > down_move and up_move > 0 else 0
        minus_dm = down_move if down_move > up_move and down_move > 0 else 0

        plus_dm_list.append(plus_dm)
        minus_dm_list.append(minus_dm)

    if len(tr_list) < period:
        return None, None, None

    # Smoothed averages (Wilder's smoothing)
    def wilder_smooth(data, period):
        smoothed = [sum(data[:period])]
        for i in range(period, len(data)):
            smoothed.append(smoothed[-1] - (smoothed[-1] / period) + data[i])
        return smoothed

    atr = wilder_smooth(tr_list, period)
    plus_dm_smooth = wilder_smooth(plus_dm_list, period)
    minus_dm_smooth = wilder_smooth(minus_dm_list, period)

    # Calculate +DI and -DI
    dx_list = []
    plus_di = 0
    minus_di = 0
    for i in range(len(atr)):
        if atr[i] == 0:
            continue
        plus_di = 100 * plus_dm_smooth[i] / atr[i]
        minus_di = 100 * minus_dm_smooth[i] / atr[i]

        di_sum = plus_di + minus_di
        if di_sum == 0:
            continue
        dx = 100 * abs(plus_di - minus_di) / di_sum
        dx_list.append(dx)

    if len(dx_list) < period:
        return None, None, None

    # ADX is smoothed DX
    adx = sum(dx_list[-period:]) / period
    return adx, plus_di, minus_di


def is_displacement_candle(bar, avg_body_size, threshold=1.2):
    """Check if candle is a displacement candle (strong momentum)."""
    body_size = abs(bar.close - bar.open)
    return body_size > avg_body_size * threshold


def is_in_killzone(timestamp):
    """Check if time is in extended killzones."""
    t = timestamp.time()

    # London Open: 3:00 AM - 5:00 AM ET
    london = dt_time(3, 0) <= t <= dt_time(5, 0)

    # NY AM Session: 9:30 AM - 12:00 PM ET
    ny_am = dt_time(9, 30) <= t <= dt_time(12, 0)

    # NY PM Session: 1:30 PM - 3:30 PM ET
    ny_pm = dt_time(13, 30) <= t <= dt_time(15, 30)

    return london or ny_am or ny_pm
