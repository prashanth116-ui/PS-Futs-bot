"""
PO3 (Power of Three) Phase Detection

Time-based check for whether a swing extreme occurred during a
PO3 distribution window — the time of day when reversals are
most likely.

PO3 windows (ET):
  AM Manipulation:   09:30-10:30  (fake move, sweep lows)
  AM Distribution:   10:00-12:00  (reversal high/low of day)
  PM Distribution:   14:00-15:30  (reversal high/low of day)
  Midday:            12:00-14:00  (dead zone, no signals)

HIGH extremes reverse downward -> AM 10:00-12:00 or PM 14:00-15:30
LOW extremes reverse upward  -> AM 09:30-10:30  or PM 14:00-15:30
"""
from __future__ import annotations

from datetime import datetime, time
from typing import Literal

# PO3 windows as (start, end) tuples in ET
_AM_HIGH_WINDOW = (time(10, 0), time(12, 0))   # Session high often forms here
_AM_LOW_WINDOW = (time(9, 30), time(10, 30))    # Session low often forms here
_PM_WINDOW = (time(14, 0), time(15, 30))        # PM reversal window

# Midday dead zone — no new entries
MIDDAY_START = time(12, 0)
MIDDAY_END = time(14, 0)


def _in_window(t: time, start: time, end: time) -> bool:
    """Check if time t falls within [start, end)."""
    return start <= t < end


def is_po3_phase(timestamp: datetime, extreme_type: Literal["HIGH", "LOW"]) -> bool:
    """
    Check if timestamp falls in a PO3 distribution window for the
    given extreme type.

    Args:
        timestamp: When the swing extreme occurred (assumed ET).
        extreme_type: "HIGH" if the extreme is a swing high (reversal
                      down expected), "LOW" if swing low (reversal up).

    Returns:
        True if the extreme occurred during a PO3 distribution window.
    """
    t = timestamp.time() if isinstance(timestamp, datetime) else timestamp

    if extreme_type == "HIGH":
        # Session highs that reverse downward
        return _in_window(t, *_AM_HIGH_WINDOW) or _in_window(t, *_PM_WINDOW)
    else:
        # Session lows that reverse upward
        return _in_window(t, *_AM_LOW_WINDOW) or _in_window(t, *_PM_WINDOW)


def is_midday(timestamp: datetime) -> bool:
    """Check if timestamp falls in the midday dead zone (12:00-14:00 ET)."""
    t = timestamp.time() if isinstance(timestamp, datetime) else timestamp
    return _in_window(t, MIDDAY_START, MIDDAY_END)


def get_po3_phase_label(timestamp: datetime) -> str:
    """Return a human-readable label for the current PO3 phase."""
    t = timestamp.time() if isinstance(timestamp, datetime) else timestamp

    if _in_window(t, time(9, 30), time(10, 0)):
        return "AM_MANIPULATION"
    elif _in_window(t, time(10, 0), time(10, 30)):
        return "AM_MANIPULATION/DISTRIBUTION"
    elif _in_window(t, time(10, 30), time(12, 0)):
        return "AM_DISTRIBUTION"
    elif _in_window(t, MIDDAY_START, MIDDAY_END):
        return "MIDDAY"
    elif _in_window(t, *_PM_WINDOW):
        return "PM_DISTRIBUTION"
    elif _in_window(t, time(15, 30), time(16, 0)):
        return "PM_CLOSE"
    else:
        return "PRE_RTH"
