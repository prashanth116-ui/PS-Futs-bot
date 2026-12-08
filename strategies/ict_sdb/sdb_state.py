"""
SDB Pattern State Machine

Tracks the lifecycle of an SDB (Swing-Displacement-BOS) setup through phases:

  AWAITING_DISPLACEMENT → AWAITING_BOS → AWAITING_ENTRY → IN_TRADE → COMPLETED/INVALIDATED

Each SDBSetup represents one potential trade from swing detection through
entry and exit.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from strategies.ict.signals.bos import BOSEvent
from strategies.ict.signals.displacement import DisplacementEvent
from strategies.ict.signals.fvg import FVGZone
from strategies.ict.signals.sweep import SwingPoint
from strategies.ict_sdb.signals.breaker_block import BreakerBlock
from strategies.ict_sdb.signals.fib_extension import FibExtensionLevels


class SDBPhase(Enum):
    """Phases of an SDB setup lifecycle."""
    AWAITING_DISPLACEMENT = "AWAITING_DISPLACEMENT"
    AWAITING_BOS = "AWAITING_BOS"
    AWAITING_ENTRY = "AWAITING_ENTRY"
    IN_TRADE = "IN_TRADE"
    COMPLETED = "COMPLETED"
    INVALIDATED = "INVALIDATED"


@dataclass
class SDBSetup:
    """
    Tracks a single SDB pattern through its lifecycle.

    The pattern sequence:
      1. Swing High/Low detected (Point A)
      2. Displacement candle moves away from Point A, creating FVG
      3. BOS breaks through opposing swing (Point B)
      4. Price retraces to FVG or breaker block for entry
      5. Trade managed to fib extension targets
    """
    direction: Literal["BULLISH", "BEARISH"]
    phase: SDBPhase
    point_a: SwingPoint                     # Origin swing (fib 1.0)
    created_bar_index: int                  # Bar index when setup was created

    # Filled as setup progresses
    displacement: DisplacementEvent | None = None
    fvg: FVGZone | None = None
    bos: BOSEvent | None = None
    point_b_price: float | None = None      # Broken swing level (fib 0.0)
    fib_levels: FibExtensionLevels | None = None

    # Entry details
    entry_method: str | None = None         # "FVG_RETRACE" or "BREAKER"
    breaker_block: BreakerBlock | None = None
    entry_price: float | None = None
    entry_bar_index: int | None = None
    stop_price: float | None = None

    # Trade management
    lots_remaining: int = 0
    stop_moved_to_be: bool = False
    exits: list = field(default_factory=list)
    invalidation_reason: str | None = None

    @property
    def is_active(self) -> bool:
        """Setup is still progressing (not completed or invalidated)."""
        return self.phase not in (SDBPhase.COMPLETED, SDBPhase.INVALIDATED)

    @property
    def risk(self) -> float | None:
        """Risk in points (entry to stop distance)."""
        if self.entry_price is not None and self.stop_price is not None:
            return abs(self.entry_price - self.stop_price)
        return None

    def invalidate(self, reason: str) -> None:
        """Mark setup as invalidated."""
        self.phase = SDBPhase.INVALIDATED
        self.invalidation_reason = reason

    def advance_to_displacement(self, displacement: DisplacementEvent, fvg: FVGZone) -> None:
        """Advance from AWAITING_DISPLACEMENT to AWAITING_BOS."""
        self.displacement = displacement
        self.fvg = fvg
        self.phase = SDBPhase.AWAITING_BOS

    def advance_to_bos(
        self,
        bos: BOSEvent,
        point_b_price: float,
        fib_levels: FibExtensionLevels,
        breaker: BreakerBlock | None = None,
    ) -> None:
        """Advance from AWAITING_BOS to AWAITING_ENTRY."""
        self.bos = bos
        self.point_b_price = point_b_price
        self.fib_levels = fib_levels
        self.breaker_block = breaker
        self.phase = SDBPhase.AWAITING_ENTRY

    def enter_trade(
        self,
        method: str,
        entry_price: float,
        stop_price: float,
        lots: int,
        bar_index: int,
    ) -> None:
        """Enter trade, advance to IN_TRADE."""
        self.entry_method = method
        self.entry_price = entry_price
        self.stop_price = stop_price
        self.lots_remaining = lots
        self.entry_bar_index = bar_index
        self.phase = SDBPhase.IN_TRADE

    def record_exit(self, exit_type: str, price: float, time, cts: int, pnl: float) -> None:
        """Record a partial or full exit."""
        self.exits.append({
            "type": exit_type,
            "price": price,
            "time": time,
            "cts": cts,
            "pnl": pnl,
        })
        self.lots_remaining -= cts
        if self.lots_remaining <= 0:
            self.phase = SDBPhase.COMPLETED
