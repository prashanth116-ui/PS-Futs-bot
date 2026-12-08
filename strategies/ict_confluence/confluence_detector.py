"""
Confluence Detector — Real-Time State Machine

Tracks developing reversal setups bar-by-bar, looking for the
confluence of PO3 + Displacement + MSS at session reversal points.

State machine:
    SCANNING -> DISPLACEMENT_SEEN -> MSS_CONFIRMED -> ENTRY_READY

Combo filter (from 65-day backtest):
    MSS only:          86% WR  -> NORMAL confidence
    Disp + MSS:        81% WR  -> HIGH confidence
    PO3 + Disp + MSS: 100% WR  -> MAX confidence
    PO3 + MSS (no D):  40% WR  -> BLOCKED
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from core.types import Bar
from strategies.ict.signals.fvg import (
    FVGZone,
    detect_fvgs,
    get_active_fvgs,
)
from strategies.ict.signals.mss import MSSEvent, detect_mss
from strategies.ict.signals.sweep import (
    SwingPoint,
    find_swing_highs,
    find_swing_lows,
)
from strategies.ict_confluence.po3 import is_midday, is_po3_phase


@dataclass
class ConfluenceSetup:
    """A fully confirmed confluence entry signal."""

    direction: Literal["LONG", "SHORT"]
    swing_extreme: SwingPoint
    displacement_bar_index: int | None  # None if MSS-only
    displacement_body: float  # 0 if no displacement
    mss: MSSEvent
    po3_active: bool
    combo_label: str  # "MSS", "Disp+MSS", "PO3+Disp+MSS"
    entry_fvg: FVGZone | None
    entry_price: float
    stop_price: float
    risk_pts: float
    confidence: Literal["NORMAL", "HIGH", "MAX"]
    bar_index: int  # Bar index when signal generated
    timestamp: datetime


@dataclass
class _PendingExtreme:
    """Internal: a swing extreme we're watching for reversal signals."""

    swing: SwingPoint
    direction: Literal["LONG", "SHORT"]  # Direction of trade if reversal confirms
    po3_active: bool
    displacement_bar_index: int | None = None
    displacement_body: float = 0.0
    expired: bool = False


class ConfluenceDetector:
    """
    Bar-by-bar state machine that detects confluence reversal setups.

    Feed bars sequentially via process_bar(). When a setup confirms,
    it's returned as a ConfluenceSetup.
    """

    def __init__(
        self,
        tick_size: float = 0.25,
        swing_left: int = 3,
        swing_right: int = 1,
        mss_lookback: int = 20,
        displacement_mult: float = 2.0,
        max_bars_after_extreme: int = 30,
    ):
        self.tick_size = tick_size
        self.swing_left = swing_left
        self.swing_right = swing_right
        self.mss_lookback = mss_lookback
        self.displacement_mult = displacement_mult
        self.max_bars_after_extreme = max_bars_after_extreme

        # Running state
        self._bars: list[Bar] = []
        self._body_sizes: list[float] = []
        self._session_high: float = 0.0
        self._session_low: float = float("inf")
        self._session_high_idx: int = 0
        self._session_low_idx: int = 0

        self._pending: list[_PendingExtreme] = []
        self._used_swing_keys: set[tuple] = set()  # Avoid duplicate signals
        self._used_mss_keys: set[tuple] = set()

    def reset(self) -> None:
        """Reset state for a new session."""
        self._bars.clear()
        self._body_sizes.clear()
        self._session_high = 0.0
        self._session_low = float("inf")
        self._session_high_idx = 0
        self._session_low_idx = 0
        self._pending.clear()
        self._used_swing_keys.clear()
        self._used_mss_keys.clear()

    @property
    def _avg_body(self) -> float:
        """Rolling average body size of session bars so far."""
        if not self._body_sizes:
            return 0.0
        return sum(self._body_sizes) / len(self._body_sizes)

    def process_bar(
        self, bar: Bar, bar_index: int, all_fvgs: list[FVGZone] | None = None
    ) -> list[ConfluenceSetup]:
        """
        Process a single bar and return any confirmed setups.

        Args:
            bar: The current bar.
            bar_index: Index of the bar within the session bar list.
            all_fvgs: Pre-computed FVGs for entry targeting.
                      If None, entry_fvg will be None.

        Returns:
            List of ConfluenceSetup signals (usually 0 or 1).
        """
        self._bars.append(bar)
        self._body_sizes.append(bar.body_size)

        # Track session high/low
        if bar.high > self._session_high:
            self._session_high = bar.high
            self._session_high_idx = bar_index
        if bar.low < self._session_low:
            self._session_low = bar.low
            self._session_low_idx = bar_index

        # Skip midday dead zone
        if is_midday(bar.timestamp):
            return []

        signals: list[ConfluenceSetup] = []

        # Step 1: Detect new swing points and create pending extremes
        self._detect_new_extremes(bar_index)

        # Step 2: Check pending extremes for displacement + MSS
        self._expire_old_pending(bar_index)

        for pending in self._pending:
            if pending.expired:
                continue

            # Check for displacement (body > 2x avg body, reversing direction)
            if pending.displacement_bar_index is None:
                self._check_displacement(bar, bar_index, pending)

            # Check for MSS confirmation
            setup = self._check_mss(bar, bar_index, pending, all_fvgs)
            if setup:
                signals.append(setup)
                pending.expired = True

        # Cleanup expired entries
        self._pending = [p for p in self._pending if not p.expired]

        return signals

    def _detect_new_extremes(self, current_idx: int) -> None:
        """Find newly confirmed swing points and create pending extremes."""
        n = len(self._bars)
        if n < self.swing_left + self.swing_right + 1:
            return

        # Check for swing high at position (n - 1 - swing_right)
        pivot_pos = n - 1 - self.swing_right
        if pivot_pos < self.swing_left:
            return

        pivot_bar = self._bars[pivot_pos]
        pivot_bar_index = current_idx - self.swing_right

        # Swing high check
        is_high = True
        for i in range(1, self.swing_left + 1):
            if self._bars[pivot_pos - i].high >= pivot_bar.high:
                is_high = False
                break
        if is_high:
            for i in range(1, self.swing_right + 1):
                if self._bars[pivot_pos + i].high >= pivot_bar.high:
                    is_high = False
                    break

        if is_high:
            key = ("HIGH", pivot_bar_index)
            if key not in self._used_swing_keys:
                self._used_swing_keys.add(key)
                sp = SwingPoint(
                    price=pivot_bar.high,
                    timestamp=pivot_bar.timestamp,
                    bar_index=pivot_bar_index,
                    swing_type="HIGH",
                )
                po3 = is_po3_phase(pivot_bar.timestamp, "HIGH")
                self._pending.append(
                    _PendingExtreme(swing=sp, direction="SHORT", po3_active=po3)
                )

        # Swing low check
        is_low = True
        for i in range(1, self.swing_left + 1):
            if self._bars[pivot_pos - i].low <= pivot_bar.low:
                is_low = False
                break
        if is_low:
            for i in range(1, self.swing_right + 1):
                if self._bars[pivot_pos + i].low <= pivot_bar.low:
                    is_low = False
                    break

        if is_low:
            key = ("LOW", pivot_bar_index)
            if key not in self._used_swing_keys:
                self._used_swing_keys.add(key)
                sp = SwingPoint(
                    price=pivot_bar.low,
                    timestamp=pivot_bar.timestamp,
                    bar_index=pivot_bar_index,
                    swing_type="LOW",
                )
                po3 = is_po3_phase(pivot_bar.timestamp, "LOW")
                self._pending.append(
                    _PendingExtreme(swing=sp, direction="LONG", po3_active=po3)
                )

    def _expire_old_pending(self, current_idx: int) -> None:
        """Expire pending extremes that are too old."""
        for p in self._pending:
            if current_idx - p.swing.bar_index > self.max_bars_after_extreme:
                p.expired = True

    def _check_displacement(
        self, bar: Bar, bar_index: int, pending: _PendingExtreme
    ) -> None:
        """Check if the current bar qualifies as displacement."""
        avg = self._avg_body
        if avg <= 0:
            return

        body = bar.body_size
        if body < self.displacement_mult * avg:
            return

        # Direction must reverse from the extreme
        if pending.direction == "LONG" and bar.is_bullish:
            # After a swing low, need bullish displacement
            pending.displacement_bar_index = bar_index
            pending.displacement_body = body
        elif pending.direction == "SHORT" and bar.is_bearish:
            # After a swing high, need bearish displacement
            pending.displacement_bar_index = bar_index
            pending.displacement_body = body

    def _check_mss(
        self,
        bar: Bar,
        bar_index: int,
        pending: _PendingExtreme,
        all_fvgs: list[FVGZone] | None,
    ) -> ConfluenceSetup | None:
        """Check for MSS confirmation on the current bar."""
        # Build swing lists from session bars for MSS detection
        lookback_start = max(0, len(self._bars) - self.mss_lookback)
        lookback_bars = self._bars[lookback_start:]

        swing_highs = find_swing_highs(lookback_bars, self.swing_left, self.swing_right)
        swing_lows = find_swing_lows(lookback_bars, self.swing_left, self.swing_right)

        # Map swing bar indices back to session indices
        offset = lookback_start
        for sh in swing_highs:
            sh.bar_index = sh.bar_index + offset + (bar_index - len(self._bars) + 1)
        for sl in swing_lows:
            sl.bar_index = sl.bar_index + offset + (bar_index - len(self._bars) + 1)

        expected = "BULLISH" if pending.direction == "LONG" else "BEARISH"
        config = {
            "tick_size": self.tick_size,
            "mss_lookback_bars": self.mss_lookback,
        }

        mss = detect_mss(
            bar=bar,
            bar_index=bar_index,
            swing_highs=swing_highs,
            swing_lows=swing_lows,
            config=config,
            expected_direction=expected,
        )

        if mss is None:
            return None

        # Deduplicate: don't fire the same MSS twice
        mss_key = (mss.direction, mss.broken_level, mss.bar_index)
        if mss_key in self._used_mss_keys:
            return None
        self._used_mss_keys.add(mss_key)

        # Apply combo filter
        has_disp = pending.displacement_bar_index is not None
        has_po3 = pending.po3_active

        # BLOCK: PO3 + MSS without displacement (40% WR)
        if has_po3 and not has_disp:
            return None

        # Determine combo label and confidence
        if has_po3 and has_disp:
            combo_label = "PO3+Disp+MSS"
            confidence = "MAX"
        elif has_disp:
            combo_label = "Disp+MSS"
            confidence = "HIGH"
        else:
            combo_label = "MSS"
            confidence = "NORMAL"

        # Calculate entry/stop
        # Stop goes beyond the swing extreme (protective side)
        if pending.direction == "LONG":
            stop_price = pending.swing.price - 2 * self.tick_size
            entry_price = bar.close
        else:
            stop_price = pending.swing.price + 2 * self.tick_size
            entry_price = bar.close

        # Try to find an FVG for entry targeting
        # For LONG: FVG below current price (retrace into gap)
        # For SHORT: FVG above current price (retrace into gap)
        entry_fvg = None
        if all_fvgs:
            fvg_direction = "BULLISH" if pending.direction == "LONG" else "BEARISH"
            active = get_active_fvgs(all_fvgs, bar_index)
            candidates = [f for f in active if f.direction == fvg_direction]
            if candidates:
                if pending.direction == "LONG":
                    below = [f for f in candidates if f.midpoint < bar.close]
                    if below:
                        entry_fvg = min(below, key=lambda f: bar.close - f.midpoint)
                else:
                    above = [f for f in candidates if f.midpoint > bar.close]
                    if above:
                        entry_fvg = min(above, key=lambda f: f.midpoint - bar.close)

            if entry_fvg:
                entry_price = entry_fvg.midpoint

        # Validate stop is on correct side of entry
        # SHORT: stop must be ABOVE entry; LONG: stop must be BELOW entry
        if pending.direction == "LONG" and stop_price >= entry_price:
            return None
        if pending.direction == "SHORT" and stop_price <= entry_price:
            return None

        risk_pts = abs(entry_price - stop_price)

        return ConfluenceSetup(
            direction=pending.direction,
            swing_extreme=pending.swing,
            displacement_bar_index=pending.displacement_bar_index,
            displacement_body=pending.displacement_body,
            mss=mss,
            po3_active=has_po3,
            combo_label=combo_label,
            entry_fvg=entry_fvg,
            entry_price=entry_price,
            stop_price=stop_price,
            risk_pts=risk_pts,
            confidence=confidence,
            bar_index=bar_index,
            timestamp=bar.timestamp,
        )
