"""
SDB Strategy Orchestrator

Main entry point: run_session_sdb()

Scans bars for the SDB pattern:
  Swing High/Low → Displacement + FVG → BOS → Entry on FVG retrace (or breaker) → Fib targets

Supports 7 timeframes (3m, 5m, 10m, 15m, 1h, 4h, 12h), futures and equities.
"""
from __future__ import annotations

from datetime import time as dt_time

from strategies.ict.signals.bos import BOSEvent, check_bullish_bos, check_bearish_bos
from strategies.ict.signals.fvg import (
    FVGZone,
    detect_fvgs,
    update_fvg_mitigation,
)
from strategies.ict.signals.sweep import (
    SwingPoint,
    find_swing_highs,
    find_swing_lows,
)
from strategies.ict_sdb.signals.breaker_block import (
    BreakerBlock,
    detect_breaker_blocks,
    update_breaker_mitigation,
    check_breaker_rejection,
)
from strategies.ict_sdb.signals.displacement_adaptive import (
    compute_avg_body,
    detect_displacement_adaptive,
)
from strategies.ict_sdb.signals.fib_extension import calculate_fib_extensions
from strategies.ict_sdb.signals.rejection import check_fvg_rejection
from strategies.ict_sdb.sdb_state import SDBPhase, SDBSetup

from core.types import Bar


def run_session_sdb(
    bars: list[Bar],
    tick_size: float,
    tick_value: float,
    symbol: str,
    timeframe: str = "3m",
    swing_left_bars: int = 5,
    swing_right_bars: int = 5,
    displacement_body_ratio: float = 1.5,
    avg_body_lookback: int = 20,
    min_fvg_ticks: int = 2,
    stop_buffer_ticks: int = 2,
    be_buffer_ticks: int = 1,
    lots: int = 3,
    target_ratios: list[float] | None = None,
    enable_breaker_entry: bool = True,
    max_active_setups: int = 5,
    max_trades_per_session: int = 3,
    max_setup_age_bars: int = 100,
    # --- Filters ---
    min_risk_pts: float = 1.5,
    entry_start_time: dt_time | None = dt_time(7, 0),
    entry_end_time: dt_time | None = dt_time(15, 0),
    dedup_swing_bars: int = 3,
    dedup_swing_ticks: float = 8,
) -> list[dict]:
    """
    Run the SDB strategy on a list of bars.

    Algorithm:
      1. Pre-compute all swing points and FVGs
      2. Bar-by-bar scan:
         - Update FVG/breaker mitigations
         - Check for new confirmed swing points → create SDBSetup
         - Advance setups through phases: displacement → BOS → entry → trade mgmt
      3. Return list of completed trades

    Args:
        bars: List of Bar objects (chronological).
        tick_size: Instrument tick size.
        tick_value: Dollar value per tick per contract.
        symbol: Instrument symbol.
        timeframe: Timeframe string for display.
        swing_left_bars: Left bars for swing detection.
        swing_right_bars: Right bars for swing detection.
        displacement_body_ratio: Multiple of avg body for displacement.
        avg_body_lookback: Lookback for rolling avg body.
        min_fvg_ticks: Minimum FVG size in ticks.
        stop_buffer_ticks: Ticks beyond FVG/breaker edge for stop.
        be_buffer_ticks: Ticks buffer for breakeven stop.
        lots: Number of lots per trade.
        target_ratios: Fib extension ratios for targets.
        enable_breaker_entry: Allow breaker block entries.
        max_active_setups: Maximum concurrent active setups.
        max_trades_per_session: Maximum trades per session.
        max_setup_age_bars: Invalidate setups older than this.
        min_risk_pts: Minimum risk in points to enter (skip tiny stops).
        entry_start_time: Earliest time to enter trades (None = no filter).
        entry_end_time: Latest time to enter trades (None = no filter).
        dedup_swing_bars: Skip swing if another swing of same type is within N bars.
        dedup_swing_ticks: Skip swing if another swing of same type is within N ticks price.

    Returns:
        List of trade dicts compatible with V10 output format.
    """
    if target_ratios is None:
        target_ratios = [-2.25, -4.0, -6.0]

    if len(bars) < swing_left_bars + swing_right_bars + 3:
        return []

    # Pre-compute swing points
    swing_highs = find_swing_highs(bars, swing_left_bars, swing_right_bars)
    swing_lows = find_swing_lows(bars, swing_left_bars, swing_right_bars)
    all_swings = sorted(swing_highs + swing_lows, key=lambda s: s.bar_index)

    # Pre-compute FVGs
    fvg_config = {
        "min_fvg_ticks": min_fvg_ticks,
        "tick_size": tick_size,
        "invalidate_on_close_through": True,
    }
    all_fvgs = detect_fvgs(bars, fvg_config)

    # BOS config
    bos_config = {
        "tick_size": tick_size,
        "allow_wick_break": False,
        "min_displacement_ticks": 0,
    }

    # Breaker config
    breaker_config = {
        "tick_size": tick_size,
        "sdb_breaker_search_bars": 10,
    }

    # State
    setups: list[SDBSetup] = []
    completed_trades: list[dict] = []
    trade_count = 0

    # Track which swings have been used to avoid duplicates
    used_swing_indices: set[int] = set()
    # Track used swings for dedup (type -> list of (bar_index, price))
    used_swings_log: list[tuple[str, int, float]] = []

    def _is_duplicate_swing(swing: SwingPoint) -> bool:
        """Check if a swing is too close to an already-used swing."""
        price_tolerance = dedup_swing_ticks * tick_size
        for stype, sidx, sprice in used_swings_log:
            if stype != swing.swing_type:
                continue
            if abs(sidx - swing.bar_index) <= dedup_swing_bars:
                return True
            if abs(sprice - swing.price) <= price_tolerance:
                return True
        return False

    # Bar-by-bar scan
    for bar_idx in range(len(bars)):
        bar = bars[bar_idx]

        # --- Update FVG mitigations ---
        for fvg in all_fvgs:
            if not fvg.mitigated and fvg.created_bar_index < bar_idx:
                update_fvg_mitigation(fvg, bar, bar_idx, fvg_config)

        # --- Update breaker mitigations ---
        for setup in setups:
            if setup.breaker_block and not setup.breaker_block.mitigated:
                update_breaker_mitigation(setup.breaker_block, bar, bar_idx)

        # --- Invalidate stale setups ---
        for setup in setups:
            if setup.is_active and (bar_idx - setup.created_bar_index) > max_setup_age_bars:
                setup.invalidate("max_age_exceeded")

        # --- Create new setups from confirmed swing points ---
        if trade_count < max_trades_per_session:
            active_count = sum(1 for s in setups if s.is_active)
            if active_count < max_active_setups:
                for swing in all_swings:
                    # Swing is confirmed when right_bars have elapsed
                    confirm_idx = swing.bar_index + swing_right_bars
                    if confirm_idx != bar_idx:
                        continue
                    if swing.bar_index in used_swing_indices:
                        continue

                    # Dedup: skip if too close to an existing swing
                    if _is_duplicate_swing(swing):
                        used_swing_indices.add(swing.bar_index)
                        continue

                    used_swing_indices.add(swing.bar_index)
                    used_swings_log.append(
                        (swing.swing_type, swing.bar_index, swing.price)
                    )

                    if swing.swing_type == "HIGH":
                        setup = SDBSetup(
                            direction="BEARISH",
                            phase=SDBPhase.AWAITING_DISPLACEMENT,
                            point_a=swing,
                            created_bar_index=bar_idx,
                        )
                    else:
                        setup = SDBSetup(
                            direction="BULLISH",
                            phase=SDBPhase.AWAITING_DISPLACEMENT,
                            point_a=swing,
                            created_bar_index=bar_idx,
                        )
                    setups.append(setup)

        # --- Process setups through phases ---
        for setup in setups:
            if not setup.is_active:
                continue

            # PHASE: AWAITING_DISPLACEMENT
            if setup.phase == SDBPhase.AWAITING_DISPLACEMENT:
                _check_displacement(
                    setup, bars, bar_idx, all_fvgs,
                    avg_body_lookback, displacement_body_ratio,
                    fvg_config,
                )

            # PHASE: AWAITING_BOS
            elif setup.phase == SDBPhase.AWAITING_BOS:
                _check_bos(
                    setup, bars, bar_idx,
                    swing_highs, swing_lows,
                    bos_config, breaker_config,
                    target_ratios, enable_breaker_entry,
                )

            # PHASE: AWAITING_ENTRY
            elif setup.phase == SDBPhase.AWAITING_ENTRY:
                if trade_count >= max_trades_per_session:
                    continue

                # Session time filter
                bar_time = bar.timestamp.time()
                if entry_start_time and bar_time < entry_start_time:
                    continue
                if entry_end_time and bar_time > entry_end_time:
                    continue

                entered = _check_entry(
                    setup, bar, bar_idx,
                    tick_size, stop_buffer_ticks, lots,
                    enable_breaker_entry, min_risk_pts,
                )
                if entered:
                    trade_count += 1

            # PHASE: IN_TRADE
            elif setup.phase == SDBPhase.IN_TRADE:
                _manage_trade(
                    setup, bar, bar_idx,
                    tick_size, tick_value,
                    be_buffer_ticks,
                    fvg_config,
                )

                # If trade completed, build result
                if setup.phase == SDBPhase.COMPLETED:
                    trade = _build_trade_result(setup, symbol, timeframe, tick_value)
                    completed_trades.append(trade)

    # Close any still-open trades at last bar (EOD)
    if bars:
        last_bar = bars[-1]
        last_idx = len(bars) - 1
        for setup in setups:
            if setup.phase == SDBPhase.IN_TRADE and setup.lots_remaining > 0:
                _close_remaining(setup, last_bar, last_idx, tick_size, tick_value, "EOD")
                trade = _build_trade_result(setup, symbol, timeframe, tick_value)
                completed_trades.append(trade)

    return completed_trades


# =============================================================================
# Phase Handlers
# =============================================================================


def _check_displacement(
    setup: SDBSetup,
    bars: list[Bar],
    bar_idx: int,
    all_fvgs: list[FVGZone],
    avg_body_lookback: int,
    displacement_body_ratio: float,
    fvg_config: dict,
) -> None:
    """Check if current bar is displacement for this setup."""
    bar = bars[bar_idx]

    # Expected displacement direction matches setup direction
    # BULLISH setup (from swing low) → BULLISH displacement (price moving up)
    # BEARISH setup (from swing high) → BEARISH displacement (price moving down)
    expected_dir = setup.direction

    # Also check: displacement should move AWAY from Point A
    if expected_dir == "BULLISH" and bar.close <= setup.point_a.price:
        return
    if expected_dir == "BEARISH" and bar.close >= setup.point_a.price:
        return

    avg_body = compute_avg_body(bars[:bar_idx], avg_body_lookback)
    disp = detect_displacement_adaptive(
        bar, bar_idx, avg_body,
        min_body_ratio=displacement_body_ratio,
        expected_direction=expected_dir,
    )

    if disp is None:
        return

    # Find an FVG created at or near this displacement bar
    fvg = _find_fvg_near_bar(all_fvgs, bar_idx, expected_dir)

    if fvg is None:
        # Try to detect FVG inline (displacement might create one on next bar)
        # For now, check if the displacement bar itself created an FVG
        if bar_idx >= 2:
            from strategies.ict.signals.fvg import _detect_fvg_at_index
            fvg = _detect_fvg_at_index(bars, bar_idx, fvg_config)
            if fvg and fvg.direction != expected_dir:
                fvg = None

    if fvg is None:
        return

    setup.advance_to_displacement(disp, fvg)


def _find_fvg_near_bar(
    all_fvgs: list[FVGZone],
    bar_idx: int,
    direction: str,
) -> FVGZone | None:
    """Find an unmitigated FVG near a bar index matching direction."""
    # Check FVGs created at bar_idx-1, bar_idx, bar_idx+1
    for fvg in all_fvgs:
        if fvg.mitigated:
            continue
        if fvg.direction != direction:
            continue
        if abs(fvg.created_bar_index - bar_idx) <= 1:
            return fvg
    return None


def _check_bos(
    setup: SDBSetup,
    bars: list[Bar],
    bar_idx: int,
    swing_highs: list[SwingPoint],
    swing_lows: list[SwingPoint],
    bos_config: dict,
    breaker_config: dict,
    target_ratios: list[float],
    enable_breaker: bool,
) -> None:
    """Check if current bar creates BOS for this setup."""
    bar = bars[bar_idx]

    if setup.direction == "BULLISH":
        # Bullish: Point A is swing LOW, need to break ABOVE a prior swing HIGH (Point B)
        # Find nearest swing high before Point A
        candidates = [sh for sh in swing_highs if sh.bar_index < setup.point_a.bar_index]
        if not candidates:
            return

        point_b_swing = max(candidates, key=lambda s: s.bar_index)
        bos = check_bullish_bos(bar, bar_idx, point_b_swing, bos_config)

        if bos is None:
            return

        point_b_price = point_b_swing.price
        fib_levels = calculate_fib_extensions(
            setup.point_a.price, point_b_price, "BULLISH", target_ratios,
        )

    else:
        # Bearish: Point A is swing HIGH, need to break BELOW a prior swing LOW (Point B)
        candidates = [sl for sl in swing_lows if sl.bar_index < setup.point_a.bar_index]
        if not candidates:
            return

        point_b_swing = max(candidates, key=lambda s: s.bar_index)
        bos = check_bearish_bos(bar, bar_idx, point_b_swing, bos_config)

        if bos is None:
            return

        point_b_price = point_b_swing.price
        fib_levels = calculate_fib_extensions(
            setup.point_a.price, point_b_price, "BEARISH", target_ratios,
        )

    # Detect breaker block
    breaker = None
    if enable_breaker:
        all_swings_combined = sorted(
            [s for s in (swing_highs + swing_lows) if s.bar_index <= bar_idx],
            key=lambda s: s.bar_index,
        )
        breakers = detect_breaker_blocks(bars, bos, all_swings_combined, breaker_config)
        breaker = breakers[0] if breakers else None

    setup.advance_to_bos(bos, point_b_price, fib_levels, breaker)


def _check_entry(
    setup: SDBSetup,
    bar: Bar,
    bar_idx: int,
    tick_size: float,
    stop_buffer_ticks: int,
    lots: int,
    enable_breaker: bool,
    min_risk_pts: float = 0,
) -> bool:
    """Check if current bar triggers entry for this setup."""
    stop_buffer = stop_buffer_ticks * tick_size

    # Primary: FVG retrace + rejection
    if setup.fvg and not setup.fvg.mitigated:
        if check_fvg_rejection(bar, setup.fvg):
            if setup.direction == "BULLISH":
                entry_price = bar.close
                stop_price = setup.fvg.low - stop_buffer
            else:
                entry_price = bar.close
                stop_price = setup.fvg.high + stop_buffer

            risk = abs(entry_price - stop_price)
            if risk < min_risk_pts:
                return False

            setup.enter_trade("FVG_RETRACE", entry_price, stop_price, lots, bar_idx)
            return True

    # Secondary: Breaker block retrace + rejection
    if enable_breaker and setup.breaker_block and not setup.breaker_block.mitigated:
        if check_breaker_rejection(bar, setup.breaker_block):
            if setup.direction == "BULLISH":
                entry_price = bar.close
                stop_price = setup.breaker_block.low - stop_buffer
            else:
                entry_price = bar.close
                stop_price = setup.breaker_block.high + stop_buffer

            risk = abs(entry_price - stop_price)
            if risk < min_risk_pts:
                return False

            setup.enter_trade("BREAKER", entry_price, stop_price, lots, bar_idx)
            return True

    return False


def _manage_trade(
    setup: SDBSetup,
    bar: Bar,
    bar_idx: int,
    tick_size: float,
    tick_value: float,
    be_buffer_ticks: int,
    fvg_config: dict,
) -> None:
    """Manage an active trade: stops, targets, BE, FVG invalidation."""
    if setup.entry_price is None or setup.stop_price is None or setup.fib_levels is None:
        return

    risk = setup.risk
    if risk is None or risk == 0:
        return

    be_buffer = be_buffer_ticks * tick_size
    targets = setup.fib_levels.targets
    sorted_ratios = sorted(targets.keys())  # [-6.0, -4.0, -2.25]

    # Map lots to targets: lot 1 → -2.25, lot 2 → -4.0, lot 3 → -6.0
    # sorted_ratios ascending: [-6.0, -4.0, -2.25]
    # We want: first exit at -2.25, second at -4.0, third at -6.0
    target_order = sorted(sorted_ratios, key=lambda r: abs(r))  # [-2.25, -4.0, -6.0]

    # --- Check stop hit ---
    if setup.direction == "BULLISH":
        if bar.low <= setup.stop_price:
            _close_remaining(setup, bar, bar_idx, tick_size, tick_value, "STOP",
                             price_override=setup.stop_price)
            return
    else:
        if bar.high >= setup.stop_price:
            _close_remaining(setup, bar, bar_idx, tick_size, tick_value, "STOP",
                             price_override=setup.stop_price)
            return

    # --- Check fib targets ---
    lots_exited_this_bar = 0
    for i, ratio in enumerate(target_order):
        if i >= len(target_order):
            break
        # How many lots should have exited at or before this target
        lots_exited_so_far = len(setup.exits) + lots_exited_this_bar
        if lots_exited_so_far > i:
            continue  # Already exited this tier
        if setup.lots_remaining <= 0:
            break

        target_price = targets[ratio]

        hit = False
        if setup.direction == "BULLISH":
            hit = bar.high >= target_price
        else:
            hit = bar.low <= target_price

        if hit:
            pnl_pts = abs(target_price - setup.entry_price)
            if setup.direction == "BEARISH":
                pnl_pts = setup.entry_price - target_price
            else:
                pnl_pts = target_price - setup.entry_price

            pnl_ticks = pnl_pts / tick_size
            pnl_dollars = pnl_ticks * tick_value

            exit_type = f"TARGET_{ratio}"
            setup.record_exit(exit_type, target_price, bar.timestamp, 1, pnl_dollars)
            lots_exited_this_bar += 1

            # After first lot exits, move stop to breakeven + buffer
            if len(setup.exits) == 1 and not setup.stop_moved_to_be:
                if setup.direction == "BULLISH":
                    setup.stop_price = setup.entry_price + be_buffer
                else:
                    setup.stop_price = setup.entry_price - be_buffer
                setup.stop_moved_to_be = True

    # --- Check FVG mitigation after entry → close all remaining ---
    if setup.fvg and setup.lots_remaining > 0:
        fvg_was_mitigated = setup.fvg.mitigated
        if not fvg_was_mitigated:
            update_fvg_mitigation(setup.fvg, bar, bar_idx, fvg_config)
            if setup.fvg.mitigated:
                _close_remaining(setup, bar, bar_idx, tick_size, tick_value, "FVG_MITIGATED")


def _close_remaining(
    setup: SDBSetup,
    bar: Bar,
    bar_idx: int,
    tick_size: float,
    tick_value: float,
    reason: str,
    price_override: float | None = None,
) -> None:
    """Close all remaining lots."""
    if setup.lots_remaining <= 0 or setup.entry_price is None:
        return

    close_price = price_override if price_override is not None else bar.close

    if setup.direction == "BULLISH":
        pnl_pts = close_price - setup.entry_price
    else:
        pnl_pts = setup.entry_price - close_price

    pnl_ticks = pnl_pts / tick_size
    pnl_dollars = pnl_ticks * tick_value * setup.lots_remaining

    setup.record_exit(reason, close_price, bar.timestamp, setup.lots_remaining, pnl_dollars)


def _build_trade_result(
    setup: SDBSetup,
    symbol: str,
    timeframe: str,
    tick_value: float,
) -> dict:
    """Build a trade result dict compatible with V10 output format."""
    total_pnl = sum(e["pnl"] for e in setup.exits)
    total_cts = sum(e["cts"] for e in setup.exits)

    direction = "LONG" if setup.direction == "BULLISH" else "SHORT"
    entry_type = f"SDB_{setup.entry_method}" if setup.entry_method else "SDB"

    fib_targets = {}
    if setup.fib_levels:
        fib_targets = dict(setup.fib_levels.targets)

    return {
        "direction": direction,
        "entry_type": entry_type,
        "entry_time": setup.exits[0]["time"] if setup.exits else None,
        "entry_price": setup.entry_price,
        "stop_price": setup.stop_price,
        "risk": setup.risk,
        "contracts": total_cts,
        "total_pnl": round(total_pnl, 2),
        "total_dollars": round(total_pnl, 2),
        "exits": setup.exits,
        # SDB-specific
        "point_a": setup.point_a.price,
        "point_b": setup.point_b_price,
        "fib_targets": fib_targets,
        "timeframe": timeframe,
        "symbol": symbol,
    }
