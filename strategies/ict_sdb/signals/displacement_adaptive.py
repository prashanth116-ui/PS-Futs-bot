"""
Adaptive Displacement Detection for SDB Strategy

Uses a rolling average body size (20-bar lookback) instead of a fixed tick
threshold. A bar qualifies as displacement when its body >= 1.5x the avg body.
"""
from __future__ import annotations

from typing import Literal

from core.types import Bar
from strategies.ict.signals.displacement import DisplacementEvent


def compute_avg_body(bars: list[Bar], lookback: int = 20) -> float:
    """
    Compute rolling average body size over the last `lookback` bars.

    Args:
        bars: List of bars (uses last `lookback` bars).
        lookback: Number of bars to average over.

    Returns:
        Average body size. Returns 0.0 if no bars.
    """
    if not bars:
        return 0.0

    window = bars[-lookback:] if len(bars) >= lookback else bars
    total = sum(b.body_size for b in window)
    return total / len(window) if window else 0.0


def detect_displacement_adaptive(
    bar: Bar,
    bar_index: int,
    avg_body: float,
    min_body_ratio: float = 1.5,
    expected_direction: Literal["BULLISH", "BEARISH"] | None = None,
) -> DisplacementEvent | None:
    """
    Check if a bar qualifies as adaptive displacement.

    A bar is displacement if its body >= min_body_ratio * avg_body.

    Args:
        bar: The bar to check.
        bar_index: Index of the bar in the bar list.
        avg_body: Pre-computed average body size.
        min_body_ratio: Minimum multiple of avg body (default 1.5x).
        expected_direction: If set, only return displacement matching this direction.

    Returns:
        DisplacementEvent if displacement detected, None otherwise.
    """
    if avg_body <= 0:
        return None

    body = bar.body_size
    if body < min_body_ratio * avg_body:
        return None

    direction: Literal["BULLISH", "BEARISH"] = "BULLISH" if bar.is_bullish else "BEARISH"

    if expected_direction and direction != expected_direction:
        return None

    body_ratio = body / bar.range if bar.range > 0 else 0.0

    return DisplacementEvent(
        direction=direction,
        bar=bar,
        bar_index=bar_index,
        body_size_ticks=0.0,  # Not used in adaptive mode
        body_ratio=body_ratio,
        timestamp=bar.timestamp,
        created_fvg=False,
        metadata={"avg_body": avg_body, "body_multiple": body / avg_body},
    )
