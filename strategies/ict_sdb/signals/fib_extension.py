"""
Fibonacci Extension Calculator for SDB Strategy

Calculates fib extension levels from Point A (swing) to Point B (BOS level).
Convention: Point A = fib 1.0, Point B = fib 0.0.
Negative ratios project beyond Point B in the trade direction.

BULLISH: level = point_b + abs(ratio) * (point_b - point_a)
BEARISH: level = point_b - abs(ratio) * (point_a - point_b)
"""
from dataclasses import dataclass, field


@dataclass
class FibExtensionLevels:
    """Fib extension levels for an SDB trade."""
    point_a: float          # Swing point (fib 1.0)
    point_b: float          # BOS level (fib 0.0)
    direction: str          # "BULLISH" / "BEARISH"
    targets: dict = field(default_factory=dict)  # {ratio: price}
    leg_size: float = 0.0   # |A - B|

    def get_target(self, ratio: float) -> float | None:
        """Get price for a specific fib ratio."""
        return self.targets.get(ratio)


def calculate_fib_extensions(
    point_a: float,
    point_b: float,
    direction: str,
    ratios: list[float] | None = None,
) -> FibExtensionLevels:
    """
    Calculate fib extension levels from Point A to Point B.

    Args:
        point_a: Swing point price (fib 1.0 origin).
        point_b: BOS level price (fib 0.0).
        direction: "BULLISH" or "BEARISH".
        ratios: Extension ratios (default: [-2.25, -4.0, -6.0]).

    Returns:
        FibExtensionLevels with computed target prices.
    """
    if ratios is None:
        ratios = [-2.25, -4.0, -6.0]

    leg_size = abs(point_a - point_b)
    targets = {}

    for ratio in ratios:
        r = abs(ratio)
        if direction == "BULLISH":
            # Bullish: targets are ABOVE point_b
            targets[ratio] = point_b + r * leg_size
        else:
            # Bearish: targets are BELOW point_b
            targets[ratio] = point_b - r * leg_size

    return FibExtensionLevels(
        point_a=point_a,
        point_b=point_b,
        direction=direction,
        targets=targets,
        leg_size=leg_size,
    )
