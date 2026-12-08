"""
Breaker Block Detection for SDB Strategy

A breaker block is the body zone of the last opposing candle before/at the
broken swing. It acts as an alternative entry zone when price doesn't retrace
to the FVG.

Bullish BOS: breaker = body of last bearish candle near the broken swing high.
Bearish BOS: breaker = body of last bullish candle near the broken swing low.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from core.types import Bar
from strategies.ict.signals.bos import BOSEvent
from strategies.ict.signals.sweep import SwingPoint


@dataclass
class BreakerBlock:
    """A breaker block zone derived from an opposing candle near a broken swing."""
    direction: str          # Trade direction this breaker supports ("BULLISH"/"BEARISH")
    high: float
    low: float
    midpoint: float
    source_bar_index: int
    mitigated: bool = False
    mitigation_bar_index: int | None = None


def detect_breaker_blocks(
    bars: list[Bar],
    bos_event: BOSEvent,
    swing_points: list[SwingPoint],
    config: dict,
) -> list[BreakerBlock]:
    """
    Detect breaker blocks formed by a BOS event.

    For bullish BOS: find the last bearish candle body near the broken swing high.
    For bearish BOS: find the last bullish candle body near the broken swing low.

    Args:
        bars: Full bar list.
        bos_event: The BOS event that confirmed the break.
        swing_points: All swing points (highs and lows combined).
        config: Config dict with 'tick_size'.

    Returns:
        List of BreakerBlock objects (typically 0 or 1).
    """
    if bos_event.reference_swing is None:
        return []

    ref_swing = bos_event.reference_swing
    tick_size = config.get("tick_size", 0.25)
    search_range = config.get("sdb_breaker_search_bars", 10)

    # Search window: bars before and at the swing
    start_idx = max(0, ref_swing.bar_index - search_range)
    end_idx = min(len(bars), ref_swing.bar_index + 1)

    breakers = []

    if bos_event.direction == "BULLISH":
        # Bullish BOS broke above swing high
        # Breaker = last bearish candle body near that swing high
        for i in range(end_idx - 1, start_idx - 1, -1):
            bar = bars[i]
            if bar.is_bearish and bar.body_size > 0:
                # Check if this bar's body is near the swing high
                body_top = max(bar.open, bar.close)
                body_bottom = min(bar.open, bar.close)
                proximity = abs(body_top - ref_swing.price) / tick_size
                if proximity <= search_range * 2:
                    breakers.append(BreakerBlock(
                        direction="BULLISH",
                        high=body_top,
                        low=body_bottom,
                        midpoint=(body_top + body_bottom) / 2,
                        source_bar_index=i,
                    ))
                    break  # Take the most recent one

    else:  # BEARISH BOS
        # Bearish BOS broke below swing low
        # Breaker = last bullish candle body near that swing low
        for i in range(end_idx - 1, start_idx - 1, -1):
            bar = bars[i]
            if bar.is_bullish and bar.body_size > 0:
                body_top = max(bar.open, bar.close)
                body_bottom = min(bar.open, bar.close)
                proximity = abs(body_bottom - ref_swing.price) / tick_size
                if proximity <= search_range * 2:
                    breakers.append(BreakerBlock(
                        direction="BEARISH",
                        high=body_top,
                        low=body_bottom,
                        midpoint=(body_top + body_bottom) / 2,
                        source_bar_index=i,
                    ))
                    break

    return breakers


def update_breaker_mitigation(
    breaker: BreakerBlock,
    bar: Bar,
    bar_index: int,
) -> None:
    """Update breaker block mitigation (close through)."""
    if breaker.mitigated:
        return

    if breaker.direction == "BULLISH":
        # Bullish breaker mitigated if price closes below its low
        if bar.close < breaker.low:
            breaker.mitigated = True
            breaker.mitigation_bar_index = bar_index
    else:
        # Bearish breaker mitigated if price closes above its high
        if bar.close > breaker.high:
            breaker.mitigated = True
            breaker.mitigation_bar_index = bar_index


def check_breaker_rejection(bar: Bar, breaker: BreakerBlock) -> bool:
    """
    Check if a bar shows rejection at a breaker block (close-based).

    Bullish breaker: bar.low enters breaker AND bar.close > breaker.high
    Bearish breaker: bar.high enters breaker AND bar.close < breaker.low
    """
    if breaker.mitigated:
        return False

    if breaker.direction == "BULLISH":
        return bar.low <= breaker.high and bar.close > breaker.high
    else:
        return bar.high >= breaker.low and bar.close < breaker.low
