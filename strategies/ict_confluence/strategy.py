"""
ICT Confluence Strategy Engine

Runs the confluence model (PO3 + Displacement + MSS) on a single
session's bars. Completely separate from V10 — own entry logic,
own state machine.

Exit structure reuses the V10 R-target framework for consistency:
  T1 at 3R (fixed, 1 contract)
  Trail activates at 4R (floor at 3R)
  T2 at 5R (fixed, 1 contract) — ES/MES
  Runner trails with 6-tick buffer
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time as dt_time
from typing import Literal

from core.types import Bar
from strategies.ict.signals.fvg import detect_fvgs, update_fvg_mitigation
from strategies.ict_confluence.confluence_detector import (
    ConfluenceDetector,
    ConfluenceSetup,
)
from strategies.ict_confluence.po3 import is_midday

# RTH window
RTH_START = dt_time(9, 30)
RTH_END = dt_time(16, 0)

# Confidence -> contract sizing
CONFIDENCE_CONTRACTS = {
    "NORMAL": 2,   # MSS only (86% WR)
    "HIGH": 2,     # Disp+MSS (81% WR)
    "MAX": 3,      # PO3+Disp+MSS (100% WR)
}


@dataclass
class _OpenTrade:
    """Internal representation of an open paper trade."""

    direction: Literal["LONG", "SHORT"]
    entry_price: float
    stop_price: float
    risk_pts: float
    contracts: int
    entry_bar: int
    entry_time: str
    combo_label: str
    confidence: str

    # T1 / T2 / Runner state
    t1_exited: bool = False
    t2_exited: bool = False
    runner_exited: bool = False
    trail_active: bool = False
    trail_floor: float = 0.0
    t1_trail_stop: float = 0.0  # Trail stop between T1 and 4R touch
    t2_trail_stop: float = 0.0
    runner_trail_stop: float = 0.0
    max_r: float = 0.0

    # Results
    exits: list = field(default_factory=list)
    closed: bool = False


@dataclass
class TradeResult:
    """Result of a completed trade for reporting."""

    direction: str
    entry_price: float
    stop_price: float
    risk_pts: float
    contracts: int
    entry_time: str
    combo_label: str
    confidence: str
    exits: list  # list of dicts with exit_type, price, pnl, contracts
    total_pnl: float
    max_r: float
    is_win: bool


def run_session_confluence(
    session_bars: list[Bar],
    all_bars: list[Bar],
    *,
    symbol: str = "ES",
    tick_size: float = 0.25,
    tick_value: float = 12.50,
    min_risk_pts: float = 1.5,
    max_risk_pts: float = 10.0,
    t1_r: float = 3.0,
    trail_r: float = 4.0,
    t2_fixed_r: float = 5.0,
    max_open_trades: int = 3,
    max_losses_per_direction: int = 3,
    swing_left: int = 3,
    swing_right: int = 1,
) -> list[TradeResult]:
    """
    Run the ICT Confluence strategy on a single session.

    Args:
        session_bars: Today's bars (04:00-16:00 ET).
        all_bars: Overnight + today for FVG context.
        symbol: Trading symbol.
        tick_size: Instrument tick size.
        tick_value: Dollar value per tick.
        min_risk_pts: Minimum risk in points to take a trade.
        max_risk_pts: Maximum risk in points.
        t1_r: R-multiple for T1 exit.
        trail_r: R-multiple to activate trailing stop.
        t2_fixed_r: R-multiple for T2 fixed exit (0 = trail).
        max_open_trades: Max concurrent trades.
        max_losses_per_direction: Max losses per direction per day.
        swing_left: Left bars for swing point detection.
        swing_right: Right bars for swing point detection.

    Returns:
        List of TradeResult for all completed trades.
    """
    # Split into RTH bars
    rth_bars = [b for b in session_bars if RTH_START <= b.timestamp.time() < RTH_END]
    if not rth_bars:
        return []

    # Detect FVGs across all bars for entry targeting
    fvg_config = {
        "tick_size": tick_size,
        "min_fvg_ticks": 3,
        "fvg_mode": "wick",
    }
    all_fvgs = detect_fvgs(all_bars, fvg_config)

    # Map RTH bar timestamps to indices in session_bars
    session_ts_map = {b.timestamp: i for i, b in enumerate(session_bars)}

    # Initialize detector
    detector = ConfluenceDetector(
        tick_size=tick_size,
        swing_left=swing_left,
        swing_right=swing_right,
        displacement_mult=2.0,
    )

    open_trades: list[_OpenTrade] = []
    results: list[TradeResult] = []
    losses_long = 0
    losses_short = 0

    # Print RTH key levels
    if rth_bars:
        rth_high = max(b.high for b in rth_bars)
        rth_low = min(b.low for b in rth_bars)
        rth_open = rth_bars[0].open
        print(f"RTH: Open={rth_open:.2f} High={rth_high:.2f} Low={rth_low:.2f}")

    for bar in rth_bars:
        bar_index = session_ts_map.get(bar.timestamp, 0)

        # Update FVG mitigations
        for fvg in all_fvgs:
            update_fvg_mitigation(fvg, bar, bar_index, fvg_config)

        # Manage open trades first
        prev_count = len(results)
        _manage_exits(
            open_trades, bar, bar_index, tick_size, tick_value,
            t1_r, trail_r, t2_fixed_r, results,
        )
        # Record losses from newly closed trades only
        for r in results[prev_count:]:
            if r.total_pnl < 0:
                if r.direction == "LONG":
                    losses_long += 1
                else:
                    losses_short += 1

        # Get signals from detector
        setups = detector.process_bar(bar, bar_index, all_fvgs)

        for setup in setups:
            # Skip midday
            if is_midday(bar.timestamp):
                continue

            # Risk validation
            if setup.risk_pts < min_risk_pts:
                continue
            if setup.risk_pts > max_risk_pts:
                continue

            # Max open trades
            active_count = sum(1 for t in open_trades if not t.closed)
            if active_count >= max_open_trades:
                continue

            # Direction loss limit
            if setup.direction == "LONG" and losses_long >= max_losses_per_direction:
                continue
            if setup.direction == "SHORT" and losses_short >= max_losses_per_direction:
                continue

            # Determine contracts from confidence
            contracts = CONFIDENCE_CONTRACTS.get(setup.confidence, 2)

            trade = _OpenTrade(
                direction=setup.direction,
                entry_price=setup.entry_price,
                stop_price=setup.stop_price,
                risk_pts=setup.risk_pts,
                contracts=contracts,
                entry_bar=bar_index,
                entry_time=bar.timestamp.strftime("%H:%M"),
                combo_label=setup.combo_label,
                confidence=setup.confidence,
            )
            open_trades.append(trade)

    # EOD: close remaining trades
    if rth_bars:
        last_bar = rth_bars[-1]
        last_idx = session_ts_map.get(last_bar.timestamp, len(session_bars) - 1)
        for trade in open_trades:
            if not trade.closed:
                _close_trade_eod(trade, last_bar, last_idx, tick_size, tick_value, results)

    return results


def _current_r(trade: _OpenTrade, price: float) -> float:
    """Calculate current R-multiple for a trade at the given price."""
    if trade.risk_pts <= 0:
        return 0.0
    if trade.direction == "LONG":
        return (price - trade.entry_price) / trade.risk_pts
    else:
        return (trade.entry_price - price) / trade.risk_pts


def _manage_exits(
    open_trades: list[_OpenTrade],
    bar: Bar,
    bar_index: int,
    tick_size: float,
    tick_value: float,
    t1_r: float,
    trail_r: float,
    t2_fixed_r: float,
    results: list[TradeResult],
) -> None:
    """Manage exits for all open trades on the current bar."""
    for trade in open_trades:
        if trade.closed:
            continue

        # Calculate R at bar extremes
        if trade.direction == "LONG":
            r_high = _current_r(trade, bar.high)
            r_low = _current_r(trade, bar.low)
            favorable_price = bar.high
            adverse_price = bar.low
        else:
            r_high = _current_r(trade, bar.low)   # Low is favorable for shorts
            r_low = _current_r(trade, bar.high)    # High is adverse for shorts
            favorable_price = bar.low
            adverse_price = bar.high

        trade.max_r = max(trade.max_r, r_high)

        # Determine remaining contracts
        remaining = trade.contracts
        if trade.t1_exited:
            remaining -= 1
        if trade.t2_exited:
            remaining -= 1
        if trade.runner_exited:
            remaining -= 1

        if remaining <= 0:
            trade.closed = True
            _finalize_trade(trade, results)
            continue

        # --- Check if stop hit on this bar ---
        hit_stop = False
        if trade.direction == "LONG" and bar.low <= trade.stop_price:
            hit_stop = True
        elif trade.direction == "SHORT" and bar.high >= trade.stop_price:
            hit_stop = True

        # --- T1 exit at t1_r ---
        # Process T1 BEFORE stop: if both hit on the same bar, assume
        # favorable move came first (standard backtesting assumption on
        # 3-minute bars).
        if not trade.t1_exited and r_high >= t1_r:
            t1_price = _r_price(trade, t1_r)
            pnl = _pnl(trade, t1_price, tick_size, tick_value)
            trade.exits.append({
                "exit_type": "T1",
                "price": t1_price,
                "pnl": pnl,
                "contracts": 1,
                "bar_index": bar_index,
            })
            trade.t1_exited = True
            trade.t1_trail_stop = trade.entry_price

        # --- Full stop (pre-T1 only) ---
        if hit_stop and not trade.t1_exited:
            pnl_per = _pnl(trade, trade.stop_price, tick_size, tick_value)
            trade.exits.append({
                "exit_type": "STOP",
                "price": trade.stop_price,
                "pnl": pnl_per * remaining,
                "contracts": remaining,
                "bar_index": bar_index,
            })
            trade.t1_exited = True
            trade.t2_exited = True
            trade.runner_exited = True
            trade.closed = True
            _finalize_trade(trade, results)
            continue

        # --- Trail activation at trail_r ---
        if trade.t1_exited and not trade.trail_active and r_high >= trail_r:
            trade.trail_active = True
            # Trail floor at (trail_r - 1)R = 3R when trail_r=4
            floor_r = trail_r - 1.0
            trade.trail_floor = _r_price(trade, floor_r)
            trade.t2_trail_stop = trade.trail_floor
            trade.runner_trail_stop = trade.trail_floor

        # --- Update trail stops ---
        if trade.trail_active:
            if trade.direction == "LONG":
                new_t2_stop = favorable_price - 4 * tick_size
                new_runner_stop = favorable_price - 6 * tick_size
                trade.t2_trail_stop = max(trade.t2_trail_stop, new_t2_stop)
                trade.runner_trail_stop = max(trade.runner_trail_stop, new_runner_stop)
            else:
                new_t2_stop = favorable_price + 4 * tick_size
                new_runner_stop = favorable_price + 6 * tick_size
                trade.t2_trail_stop = min(trade.t2_trail_stop, new_t2_stop)
                trade.runner_trail_stop = min(trade.runner_trail_stop, new_runner_stop)

        # --- T2 fixed exit at t2_fixed_r ---
        if (
            trade.t1_exited
            and not trade.t2_exited
            and t2_fixed_r > 0
            and r_high >= t2_fixed_r
        ):
            t2_price = _r_price(trade, t2_fixed_r)
            pnl = _pnl(trade, t2_price, tick_size, tick_value)
            trade.exits.append({
                "exit_type": "T2_FIXED",
                "price": t2_price,
                "pnl": pnl,
                "contracts": 1,
                "bar_index": bar_index,
            })
            trade.t2_exited = True

        # --- Trail stop checks (after T1) ---
        if trade.t1_exited and not trade.trail_active:
            # Between T1 and trail activation: use T1 trail (breakeven)
            if trade.direction == "LONG" and bar.low <= trade.t1_trail_stop:
                _trail_exit_remaining(trade, trade.t1_trail_stop, bar_index,
                                      tick_size, tick_value, "T1_TRAIL")
            elif trade.direction == "SHORT" and bar.high >= trade.t1_trail_stop:
                _trail_exit_remaining(trade, trade.t1_trail_stop, bar_index,
                                      tick_size, tick_value, "T1_TRAIL")

        if trade.trail_active:
            # T2 trail stop
            if not trade.t2_exited and t2_fixed_r <= 0:
                if trade.direction == "LONG" and bar.low <= trade.t2_trail_stop:
                    pnl = _pnl(trade, trade.t2_trail_stop, tick_size, tick_value)
                    trade.exits.append({
                        "exit_type": "T2_TRAIL",
                        "price": trade.t2_trail_stop,
                        "pnl": pnl,
                        "contracts": 1,
                        "bar_index": bar_index,
                    })
                    trade.t2_exited = True
                elif trade.direction == "SHORT" and bar.high >= trade.t2_trail_stop:
                    pnl = _pnl(trade, trade.t2_trail_stop, tick_size, tick_value)
                    trade.exits.append({
                        "exit_type": "T2_TRAIL",
                        "price": trade.t2_trail_stop,
                        "pnl": pnl,
                        "contracts": 1,
                        "bar_index": bar_index,
                    })
                    trade.t2_exited = True

            # Runner trail stop
            if not trade.runner_exited and trade.contracts >= 3:
                if trade.direction == "LONG" and bar.low <= trade.runner_trail_stop:
                    pnl = _pnl(trade, trade.runner_trail_stop, tick_size, tick_value)
                    trade.exits.append({
                        "exit_type": "RUNNER_TRAIL",
                        "price": trade.runner_trail_stop,
                        "pnl": pnl,
                        "contracts": 1,
                        "bar_index": bar_index,
                    })
                    trade.runner_exited = True
                elif trade.direction == "SHORT" and bar.high >= trade.runner_trail_stop:
                    pnl = _pnl(trade, trade.runner_trail_stop, tick_size, tick_value)
                    trade.exits.append({
                        "exit_type": "RUNNER_TRAIL",
                        "price": trade.runner_trail_stop,
                        "pnl": pnl,
                        "contracts": 1,
                        "bar_index": bar_index,
                    })
                    trade.runner_exited = True

        # Check if all contracts exited
        exited = sum(e["contracts"] for e in trade.exits)
        if exited >= trade.contracts:
            trade.closed = True
            _finalize_trade(trade, results)


def _trail_exit_remaining(
    trade: _OpenTrade,
    exit_price: float,
    bar_index: int,
    tick_size: float,
    tick_value: float,
    exit_type: str,
) -> None:
    """Exit all remaining contracts at the trail stop."""
    exited_so_far = sum(e["contracts"] for e in trade.exits)
    remaining = trade.contracts - exited_so_far
    if remaining <= 0:
        return
    pnl_per = _pnl(trade, exit_price, tick_size, tick_value)
    trade.exits.append({
        "exit_type": exit_type,
        "price": exit_price,
        "pnl": pnl_per * remaining,
        "contracts": remaining,
        "bar_index": bar_index,
    })
    trade.t2_exited = True
    trade.runner_exited = True
    trade.closed = True


def _close_trade_eod(
    trade: _OpenTrade,
    last_bar: Bar,
    bar_index: int,
    tick_size: float,
    tick_value: float,
    results: list[TradeResult],
) -> None:
    """Close remaining contracts at EOD."""
    exited_so_far = sum(e["contracts"] for e in trade.exits)
    remaining = trade.contracts - exited_so_far
    if remaining <= 0:
        trade.closed = True
        _finalize_trade(trade, results)
        return

    eod_price = last_bar.close
    pnl_per = _pnl(trade, eod_price, tick_size, tick_value)
    trade.exits.append({
        "exit_type": "EOD",
        "price": eod_price,
        "pnl": pnl_per * remaining,
        "contracts": remaining,
        "bar_index": bar_index,
    })
    trade.closed = True
    _finalize_trade(trade, results)


def _finalize_trade(trade: _OpenTrade, results: list[TradeResult]) -> None:
    """Convert closed trade to TradeResult and append."""
    total_pnl = sum(e["pnl"] for e in trade.exits)
    results.append(TradeResult(
        direction=trade.direction,
        entry_price=trade.entry_price,
        stop_price=trade.stop_price,
        risk_pts=trade.risk_pts,
        contracts=trade.contracts,
        entry_time=trade.entry_time,
        combo_label=trade.combo_label,
        confidence=trade.confidence,
        exits=trade.exits,
        total_pnl=total_pnl,
        max_r=trade.max_r,
        is_win=total_pnl > 0,
    ))


def _pnl(trade: _OpenTrade, exit_price: float, tick_size: float, tick_value: float) -> float:
    """Calculate P/L for 1 contract."""
    if trade.direction == "LONG":
        ticks = (exit_price - trade.entry_price) / tick_size
    else:
        ticks = (trade.entry_price - exit_price) / tick_size
    return ticks * tick_value


def _r_price(trade: _OpenTrade, r_mult: float) -> float:
    """Calculate price at a given R-multiple from entry."""
    if trade.direction == "LONG":
        return trade.entry_price + r_mult * trade.risk_pts
    else:
        return trade.entry_price - r_mult * trade.risk_pts
