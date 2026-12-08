"""
FVG Rejection Detection for SDB Strategy

Close-based rejection: price enters the FVG zone but closes back outside,
indicating that the zone is holding and providing a valid entry.
"""
from core.types import Bar
from strategies.ict.signals.fvg import FVGZone


def check_fvg_rejection(bar: Bar, fvg: FVGZone) -> bool:
    """
    Check if a bar shows close-based rejection at an FVG.

    Bullish FVG: bar.low enters FVG (touches or penetrates) AND bar.close > fvg.high
    Bearish FVG: bar.high enters FVG (touches or penetrates) AND bar.close < fvg.low

    Args:
        bar: The current bar.
        fvg: The FVG zone to check rejection against.

    Returns:
        True if rejection detected.
    """
    if fvg.mitigated:
        return False

    if fvg.direction == "BULLISH":
        # Price dips into bullish FVG from above, closes back above
        return bar.low <= fvg.high and bar.close > fvg.high
    else:
        # Price rises into bearish FVG from below, closes back below
        return bar.high >= fvg.low and bar.close < fvg.low
