"""Deep Technical Study — Pure ICT Top-Down Cascade.

Fetches 3m/15m/1d data from TradingView, performs a top-down cascade analysis:
Daily sets bias -> 15m identifies institutional zones -> 3m finds precise entries.
No lagging indicators — pure ICT + price action only.

Usage:
    python -m runners.deep_study TSLA 5
    python -m runners.deep_study TSLA 5 --min-confluence=5 --top-entries=3
    python -m runners.deep_study ES 5
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, date, time, timedelta
from typing import Literal

from core.types import Bar
from runners.yahoo_bars import fetch_futures_bars, FUTURES_YF as SYMBOL_MAP
from runners.run_v10_dual_entry import calculate_atr, get_est_hour
from strategies.ict.signals.fvg import detect_fvgs, FVGZone
from strategies.ict.signals.displacement import detect_displacement, DisplacementEvent
from strategies.ict.signals.sweep import (
    find_swing_highs,
    find_swing_lows,
    detect_sweeps,
    SwingPoint,
)
from strategies.ict.signals.mss import detect_mss, MSSEvent
from strategies.ict.signals.bos import detect_bos, BOSEvent
from strategies.ict_ote.signals.impulse import detect_all_impulses, ImpulseLeg
from strategies.ict_ote.signals.fibonacci import calculate_ote_zone, OTEZone, is_price_in_ote
from strategies.ict.signals.elliott_wave import detect_elliott_waves
from strategies.ict_confluence.confluence_detector import ConfluenceDetector
from strategies.ict_confluence.po3 import is_po3_phase, get_po3_phase_label


# =============================================================================
# Dataclasses
# =============================================================================


@dataclass
class DailyContext:
    structure_bias: Literal["BULLISH", "BEARISH", "RANGING"]
    prior_ohlc: dict | None
    prior_range: float | None
    prior_candle: str | None
    pdh: float | None
    pdl: float | None
    gap: float | None
    gap_dir: str | None
    gap_pct_atr: float | None
    atr14: float | None
    two_day_high: float | None
    two_day_low: float | None
    weekly_high: float | None
    weekly_low: float | None
    daily_fvgs: list[dict] = field(default_factory=list)
    daily_impulses: list[dict] = field(default_factory=list)
    daily_displacements: list[dict] = field(default_factory=list)
    daily_elliott: list[dict] = field(default_factory=list)
    unmitigated_fvg_levels: list[dict] = field(default_factory=list)
    swing_highs: list[dict] = field(default_factory=list)
    swing_lows: list[dict] = field(default_factory=list)


@dataclass
class InstitutionalZone:
    zone_type: str       # "FVG", "OTE", "FVG+OTE"
    direction: str       # "BULLISH", "BEARISH"
    top: float
    bottom: float
    aligned_with_daily: bool
    confidence: str      # "HIGH", "MEDIUM", "LOW"


@dataclass
class MTFZones:
    fvgs_15m: list[dict] = field(default_factory=list)
    impulses_15m: list[dict] = field(default_factory=list)
    ote_zones_15m: list[dict] = field(default_factory=list)
    swing_highs_15m: list[dict] = field(default_factory=list)
    swing_lows_15m: list[dict] = field(default_factory=list)
    sweeps_15m: list[dict] = field(default_factory=list)
    mss_events_15m: list[dict] = field(default_factory=list)
    bos_events_15m: list[dict] = field(default_factory=list)
    displacements_15m: list[dict] = field(default_factory=list)
    institutional_zones: list[InstitutionalZone] = field(default_factory=list)


@dataclass
class LTFSignals:
    fvgs: list[FVGZone] = field(default_factory=list)
    displacements: list[DisplacementEvent] = field(default_factory=list)
    swing_highs: list[SwingPoint] = field(default_factory=list)
    swing_lows: list[SwingPoint] = field(default_factory=list)
    sweeps: list = field(default_factory=list)
    mss_events: list[MSSEvent] = field(default_factory=list)
    bos_events: list[BOSEvent] = field(default_factory=list)
    impulses: list[ImpulseLeg] = field(default_factory=list)
    ote_zones: list[OTEZone] = field(default_factory=list)
    elliott_patterns: int = 0
    elliott_details: list[dict] = field(default_factory=list)
    po3_phases: dict = field(default_factory=dict)
    confluence_setups: list = field(default_factory=list)


@dataclass
class FakeMoveResult:
    is_fake_sweep: bool
    is_low_volume_break: bool
    is_dead_zone: bool
    penalty: float
    reasons: list[str] = field(default_factory=list)


@dataclass
class CascadeEntry:
    bar_idx: int
    time: datetime
    price: float
    direction: str
    stop: float
    risk: float
    signals: list[str]
    confluence: int
    fake_move: FakeMoveResult
    adjusted_confluence: float
    mfe: float
    mae: float
    rr_achieved: float
    pnl_to_close: float
    composite: float
    date: date | None = None


# =============================================================================
# Symbol helpers
# =============================================================================

FUTURES = {"ES", "NQ", "MES", "MNQ", "YM", "RTY"}


def _tick_size(symbol: str) -> float:
    s = symbol.upper()
    if s in ("NQ", "MNQ"):
        return 0.25
    if s in ("ES", "MES"):
        return 0.25
    return 0.01


# =============================================================================
# RVOL (used purely as fake-move filter, not a lagging indicator)
# =============================================================================


def _calculate_rvol(bars: list[Bar], lookback: int = 20) -> list[float | None]:
    """Relative volume — current bar volume / avg of prior *lookback* bars."""
    n = len(bars)
    rvol: list[float | None] = [None] * n
    for i in range(lookback, n):
        avg_vol = sum(bars[j].volume for j in range(i - lookback, i)) / lookback
        if avg_vol > 0:
            rvol[i] = bars[i].volume / avg_vol
        else:
            rvol[i] = 0.0
    return rvol


# =============================================================================
# Candle classification
# =============================================================================


def _candle_type(bar: Bar) -> str:
    body = bar.body_size
    rng = bar.range
    if rng == 0:
        return "DOJI"
    ratio = body / rng
    if ratio < 0.1:
        return "DOJI"
    if ratio < 0.35:
        if bar.lower_wick > 2 * body and bar.upper_wick < body:
            return "HAMMER" if bar.is_bullish else "INVERTED_HAMMER"
        if bar.upper_wick > 2 * body and bar.lower_wick < body:
            return "SHOOTING_STAR"
        return "SPINNING_TOP"
    if ratio > 0.7:
        return "MARUBOZU"
    return "STANDARD"


# =============================================================================
# Bar splitting helpers
# =============================================================================


def _split_by_date(bars: list[Bar]) -> dict[date, list[Bar]]:
    by_date: dict[date, list[Bar]] = defaultdict(list)
    for b in bars:
        by_date[b.timestamp.date()].append(b)
    return dict(by_date)


def _get_rth_bars(day_bars: list[Bar]) -> list[Bar]:
    return [
        b for b in day_bars
        if time(9, 30) <= b.timestamp.time() < time(16, 0)
    ]


def _get_session_bars(day_bars: list[Bar], start: time, end: time) -> list[Bar]:
    return [b for b in day_bars if start <= b.timestamp.time() < end]


# =============================================================================
# 1. Daily Context (HTF — Daily bars)
# =============================================================================


def _detect_structure_bias(daily_bars: list[Bar]) -> str:
    """Structure bias from daily swing H/L pattern.
    HH+HL = BULLISH, LH+LL = BEARISH, else RANGING."""
    if len(daily_bars) < 10:
        return "RANGING"

    swing_highs = find_swing_highs(daily_bars, 2, 2)
    swing_lows = find_swing_lows(daily_bars, 2, 2)

    if len(swing_highs) < 2 or len(swing_lows) < 2:
        return "RANGING"

    sh = sorted(swing_highs, key=lambda s: s.bar_index)
    sl = sorted(swing_lows, key=lambda s: s.bar_index)

    hh = sh[-1].price > sh[-2].price
    hl = sl[-1].price > sl[-2].price
    lh = sh[-1].price < sh[-2].price
    ll = sl[-1].price < sl[-2].price

    if hh and hl:
        return "BULLISH"
    if lh and ll:
        return "BEARISH"
    return "RANGING"


def _daily_context_htf(
    today_daily: Bar | None,
    prior_daily: Bar | None,
    daily_bars: list[Bar],
    tick_size: float,
) -> DailyContext:
    """Build DailyContext from daily bars + ICT signals."""
    structure_bias = _detect_structure_bias(daily_bars)

    # Prior day OHLC
    prior_ohlc = None
    prior_range = None
    prior_candle = None
    pdh = None
    pdl = None
    if prior_daily:
        prior_ohlc = {
            "open": prior_daily.open, "high": prior_daily.high,
            "low": prior_daily.low, "close": prior_daily.close,
        }
        prior_range = prior_daily.range
        prior_candle = _candle_type(prior_daily)
        pdh = prior_daily.high
        pdl = prior_daily.low

    # Gap analysis
    gap = None
    gap_dir = None
    gap_pct_atr = None
    if today_daily and prior_daily:
        gap = today_daily.open - prior_daily.close
        atr_val = calculate_atr(daily_bars, 14) if len(daily_bars) >= 15 else None
        gap_pct_atr = (abs(gap) / atr_val * 100) if atr_val and atr_val > 0 else None
        gap_dir = "UP" if gap > 0 else "DOWN" if gap < 0 else "FLAT"

    atr14 = calculate_atr(daily_bars, 14)

    # 2-day high/low
    two_day_high = None
    two_day_low = None
    if len(daily_bars) >= 2:
        two_day_high = max(daily_bars[-1].high, daily_bars[-2].high)
        two_day_low = min(daily_bars[-1].low, daily_bars[-2].low)

    # Weekly high/low (last 5 daily bars)
    weekly_high = None
    weekly_low = None
    recent = daily_bars[-5:] if len(daily_bars) >= 5 else daily_bars
    if recent:
        weekly_high = max(b.high for b in recent)
        weekly_low = min(b.low for b in recent)

    # Daily swing points
    swing_highs_d = find_swing_highs(daily_bars, 2, 2)
    swing_lows_d = find_swing_lows(daily_bars, 2, 2)

    # Daily ICT: FVGs
    fvg_config = {
        "min_fvg_ticks": 3, "tick_size": tick_size,
        "max_fvg_age_bars": 50, "invalidate_on_close_through": True,
        "fvg_mode": "wick",
    }
    daily_fvgs_raw = detect_fvgs(daily_bars, fvg_config)
    daily_fvgs = [
        {"dir": f.direction, "low": f.low, "high": f.high, "mitigated": f.mitigated}
        for f in daily_fvgs_raw
    ]
    unmitigated_fvg_levels = [
        {"dir": f.direction, "low": f.low, "high": f.high}
        for f in daily_fvgs_raw if not f.mitigated
    ]

    # Daily ICT: Impulse legs
    avg_body = sum(b.body_size for b in daily_bars) / max(len(daily_bars), 1)
    daily_impulses_raw = detect_all_impulses(
        daily_bars, tick_size=tick_size, avg_body=avg_body,
        min_body_multiplier=1.5, min_leg_ticks=5, max_bars_back=len(daily_bars),
    )
    daily_impulses = [
        {"dir": imp.direction, "start": imp.start_price,
         "end": imp.end_price, "ticks": round(imp.size_ticks, 1)}
        for imp in daily_impulses_raw
    ]

    # Daily ICT: Displacement events
    disp_config = {"tick_size": tick_size, "min_body_ratio": 0.6, "avg_body": avg_body}
    daily_displacements = []
    for i, bar in enumerate(daily_bars):
        de = detect_displacement(bar, i, disp_config)
        if de:
            daily_displacements.append({
                "dir": de.direction, "body_ticks": de.body_size_ticks,
                "ratio": round(de.body_ratio, 2),
            })

    # Daily ICT: Elliott Wave
    daily_elliott = []
    try:
        ew = detect_elliott_waves(daily_bars, scales=[4, 8])
        daily_elliott = [
            {"dir": "BULL" if p.direction == 1 else "BEAR",
             "confidence": p.confidence, "extended": p.extended_wave}
            for p in ew.patterns
        ]
    except Exception:
        pass

    return DailyContext(
        structure_bias=structure_bias,
        prior_ohlc=prior_ohlc,
        prior_range=prior_range,
        prior_candle=prior_candle,
        pdh=pdh, pdl=pdl,
        gap=gap, gap_dir=gap_dir, gap_pct_atr=gap_pct_atr,
        atr14=atr14,
        two_day_high=two_day_high, two_day_low=two_day_low,
        weekly_high=weekly_high, weekly_low=weekly_low,
        daily_fvgs=daily_fvgs,
        daily_impulses=daily_impulses,
        daily_displacements=daily_displacements,
        daily_elliott=daily_elliott,
        unmitigated_fvg_levels=unmitigated_fvg_levels,
        swing_highs=[{"price": s.price, "idx": s.bar_index} for s in swing_highs_d[-4:]],
        swing_lows=[{"price": s.price, "idx": s.bar_index} for s in swing_lows_d[-4:]],
    )


# =============================================================================
# 2. Session Structure (kept as-is)
# =============================================================================


def _session_structure(day_bars: list[Bar]) -> dict:
    sessions = {}
    for name, start, end in [
        ("premarket", time(4, 0), time(9, 30)),
        ("am", time(9, 30), time(12, 0)),
        ("midday", time(12, 0), time(14, 0)),
        ("pm", time(14, 0), time(16, 0)),
    ]:
        bars = _get_session_bars(day_bars, start, end)
        if bars:
            sessions[name] = {
                "bars": len(bars),
                "high": max(b.high for b in bars),
                "low": min(b.low for b in bars),
                "range": max(b.high for b in bars) - min(b.low for b in bars),
                "dir": "UP" if bars[-1].close > bars[0].open else "DOWN",
                "volume": sum(b.volume for b in bars),
            }
    return sessions


# =============================================================================
# 3. Zone Identification (MTF — 15m bars)
# =============================================================================


def _merge_zones(zones: list[InstitutionalZone]) -> list[InstitutionalZone]:
    """Merge overlapping zones of same direction."""
    if not zones:
        return []
    by_dir: dict[str, list[InstitutionalZone]] = defaultdict(list)
    for z in zones:
        by_dir[z.direction].append(z)

    merged = []
    for direction, dir_zones in by_dir.items():
        dir_zones.sort(key=lambda z: z.bottom)
        current = dir_zones[0]
        for z in dir_zones[1:]:
            if z.bottom <= current.top:
                merged_type = (
                    f"{current.zone_type}+{z.zone_type}"
                    if current.zone_type != z.zone_type
                    else current.zone_type
                )
                current = InstitutionalZone(
                    zone_type=merged_type,
                    direction=direction,
                    top=max(current.top, z.top),
                    bottom=min(current.bottom, z.bottom),
                    aligned_with_daily=current.aligned_with_daily or z.aligned_with_daily,
                    confidence="HIGH" if (current.aligned_with_daily or z.aligned_with_daily) else current.confidence,
                )
            else:
                merged.append(current)
                current = z
        merged.append(current)

    return merged


def _zone_confidence(
    direction: str,
    daily_bias: str,
) -> tuple[bool, str]:
    """Determine zone confidence based on daily bias alignment."""
    aligned = (
        (direction == "BULLISH" and daily_bias == "BULLISH") or
        (direction == "BEARISH" and daily_bias == "BEARISH")
    )
    if daily_bias == "RANGING":
        return aligned, "MEDIUM"
    return aligned, "HIGH" if aligned else "LOW"


def _identify_zones_mtf(
    day_15m_bars: list[Bar],
    tick_size: float,
    daily_ctx: DailyContext,
) -> MTFZones:
    """Run all ICT modules on 15m bars and synthesize institutional zones."""
    if not day_15m_bars or len(day_15m_bars) < 5:
        return MTFZones()

    # 15m FVGs
    fvg_config = {
        "min_fvg_ticks": 3, "tick_size": tick_size,
        "max_fvg_age_bars": 100, "invalidate_on_close_through": True,
        "fvg_mode": "wick",
    }
    fvgs_15m = detect_fvgs(day_15m_bars, fvg_config)

    # 15m Swing structure
    swing_highs = find_swing_highs(day_15m_bars, 2, 2)
    swing_lows = find_swing_lows(day_15m_bars, 2, 2)

    # 15m Displacements
    avg_body = sum(b.body_size for b in day_15m_bars) / max(len(day_15m_bars), 1)
    disp_config = {"tick_size": tick_size, "min_body_ratio": 0.6, "avg_body": avg_body}
    displacements = []
    for i, bar in enumerate(day_15m_bars):
        de = detect_displacement(bar, i, disp_config)
        if de:
            displacements.append(de)

    # 15m Sweeps
    sweep_config = {
        "lookback_bars": 20, "min_sweep_ticks": 2, "tick_size": tick_size,
        "require_close_back_inside": True, "swing_left_bars": 2, "swing_right_bars": 2,
    }
    sweeps = detect_sweeps(day_15m_bars, sweep_config)

    # 15m MSS
    mss_config = {"tick_size": tick_size, "mss_lookback_bars": 15}
    mss_events = []
    for i in range(5, len(day_15m_bars)):
        mss = detect_mss(day_15m_bars[i], i, swing_highs, swing_lows, mss_config)
        if mss:
            mss_events.append(mss)

    # 15m BOS
    bos_config = {
        "lookback_bars": 15, "swing_left_bars": 2,
        "swing_right_bars": 1, "tick_size": tick_size,
    }
    bos_events = []
    for i in range(15, len(day_15m_bars)):
        bos = detect_bos(day_15m_bars[: i + 1], bos_config)
        if bos and bos.bar_index == i:
            bos_events.append(bos)

    # 15m Impulse legs + OTE zones
    impulses = detect_all_impulses(
        day_15m_bars, tick_size=tick_size, avg_body=avg_body,
        min_body_multiplier=1.5, min_leg_ticks=5, max_bars_back=len(day_15m_bars),
    )
    ote_zones = [calculate_ote_zone(imp) for imp in impulses]

    # --- Synthesize Institutional Zones ---
    zones: list[InstitutionalZone] = []

    for fvg in fvgs_15m:
        if fvg.mitigated:
            continue
        aligned, confidence = _zone_confidence(fvg.direction, daily_ctx.structure_bias)
        zones.append(InstitutionalZone(
            zone_type="FVG", direction=fvg.direction,
            top=fvg.high, bottom=fvg.low,
            aligned_with_daily=aligned, confidence=confidence,
        ))

    for ote in ote_zones:
        aligned, confidence = _zone_confidence(ote.direction, daily_ctx.structure_bias)
        zones.append(InstitutionalZone(
            zone_type="OTE", direction=ote.direction,
            top=ote.top, bottom=ote.bottom,
            aligned_with_daily=aligned, confidence=confidence,
        ))

    institutional_zones = _merge_zones(zones)

    return MTFZones(
        fvgs_15m=[{"dir": f.direction, "low": f.low, "high": f.high,
                    "mid": f.midpoint, "time": f.created_at, "mitigated": f.mitigated}
                   for f in fvgs_15m],
        impulses_15m=[{"dir": imp.direction, "start": imp.start_price,
                       "end": imp.end_price, "ticks": round(imp.size_ticks, 1)}
                      for imp in impulses],
        ote_zones_15m=[{"dir": o.direction, "top": o.top, "bottom": o.bottom,
                        "fib_62": o.fib_62, "fib_79": o.fib_79} for o in ote_zones],
        swing_highs_15m=[{"price": s.price, "time": s.timestamp} for s in swing_highs],
        swing_lows_15m=[{"price": s.price, "time": s.timestamp} for s in swing_lows],
        sweeps_15m=[{"dir": s.direction, "level": s.swept_level, "time": s.timestamp,
                     "strength": round(s.strength, 2)} for s in sweeps],
        mss_events_15m=[{"dir": m.direction, "level": m.broken_level,
                         "time": m.timestamp} for m in mss_events],
        bos_events_15m=[{"dir": b.direction, "level": b.broken_level,
                         "time": b.timestamp} for b in bos_events],
        displacements_15m=[{"dir": d.direction, "time": d.timestamp,
                            "body_ticks": d.body_size_ticks} for d in displacements],
        institutional_zones=institutional_zones,
    )


# =============================================================================
# 4. ICT Analysis (LTF — 3m bars)
# =============================================================================


def _ict_analysis_ltf(
    day_bars: list[Bar],
    tick_size: float,
) -> LTFSignals:
    """Run all ICT modules on 3m bars for one day."""
    if len(day_bars) < 5:
        return LTFSignals()

    # FVGs
    fvg_config = {
        "min_fvg_ticks": 3, "tick_size": tick_size,
        "max_fvg_age_bars": 200, "invalidate_on_close_through": True,
        "fvg_mode": "wick",
    }
    fvgs = detect_fvgs(day_bars, fvg_config)

    # Displacement events
    avg_body = sum(b.body_size for b in day_bars) / max(len(day_bars), 1)
    disp_config = {"tick_size": tick_size, "min_body_ratio": 0.6, "avg_body": avg_body}
    displacements = []
    for i, bar in enumerate(day_bars):
        de = detect_displacement(bar, i, disp_config)
        if de:
            displacements.append(de)

    # Swing points
    swing_highs = find_swing_highs(day_bars, 2, 2)
    swing_lows = find_swing_lows(day_bars, 2, 2)

    # Sweeps
    sweep_config = {
        "lookback_bars": 30, "min_sweep_ticks": 2, "tick_size": tick_size,
        "require_close_back_inside": True, "swing_left_bars": 2, "swing_right_bars": 2,
    }
    sweeps = detect_sweeps(day_bars, sweep_config)

    # MSS
    mss_config = {"tick_size": tick_size, "mss_lookback_bars": 20}
    mss_events = []
    for i in range(5, len(day_bars)):
        mss = detect_mss(day_bars[i], i, swing_highs, swing_lows, mss_config)
        if mss:
            mss_events.append(mss)

    # BOS
    bos_config = {
        "lookback_bars": 20, "swing_left_bars": 3,
        "swing_right_bars": 1, "tick_size": tick_size,
    }
    bos_events = []
    for i in range(20, len(day_bars)):
        bos = detect_bos(day_bars[: i + 1], bos_config)
        if bos and bos.bar_index == i:
            bos_events.append(bos)

    # Impulse legs + OTE zones
    impulses = detect_all_impulses(
        day_bars, tick_size=tick_size, avg_body=avg_body,
        min_body_multiplier=1.5, min_leg_ticks=5, max_bars_back=len(day_bars),
    )
    ote_zones = [calculate_ote_zone(imp) for imp in impulses]

    # Elliott Wave
    elliott_patterns = 0
    elliott_details: list[dict] = []
    try:
        ew = detect_elliott_waves(day_bars, scales=[4, 8])
        elliott_patterns = len(ew.patterns)
        elliott_details = [
            {"dir": "BULL" if p.direction == 1 else "BEAR",
             "confidence": p.confidence, "extended": p.extended_wave,
             "has_div": p.has_rsi_divergence}
            for p in ew.patterns
        ]
    except Exception:
        pass

    # PO3 phase distribution
    po3_phases: dict[str, int] = defaultdict(int)
    for b in day_bars:
        label = get_po3_phase_label(b.timestamp)
        po3_phases[label] += 1

    # Confluence detector
    confluence_setups = []
    try:
        cd = ConfluenceDetector(tick_size=tick_size)
        for i, bar in enumerate(day_bars):
            setups = cd.process_bar(bar, i, fvgs)
            confluence_setups.extend(setups)
    except Exception:
        pass

    return LTFSignals(
        fvgs=fvgs,
        displacements=displacements,
        swing_highs=swing_highs,
        swing_lows=swing_lows,
        sweeps=sweeps,
        mss_events=mss_events,
        bos_events=bos_events,
        impulses=impulses,
        ote_zones=ote_zones,
        elliott_patterns=elliott_patterns,
        elliott_details=elliott_details,
        po3_phases=dict(po3_phases),
        confluence_setups=confluence_setups,
    )


# =============================================================================
# 5. Fake Move Filter
# =============================================================================


def _is_fake_sweep(
    sweep_bar_idx: int,
    sweep_direction: str,
    day_bars: list[Bar],
    tick_size: float,
) -> bool:
    """Check if sweep lacked displacement follow-through within 3 bars.
    Returns True if fake (no follow-through)."""
    expected_disp = "BULLISH" if sweep_direction == "DOWN" else "BEARISH"
    avg_body = sum(b.body_size for b in day_bars) / max(len(day_bars), 1)
    disp_config = {"tick_size": tick_size, "min_body_ratio": 0.6, "avg_body": avg_body}

    for offset in range(1, min(4, len(day_bars) - sweep_bar_idx)):
        idx = sweep_bar_idx + offset
        de = detect_displacement(day_bars[idx], idx, disp_config, expected_direction=expected_disp)
        if de:
            return False
    return True


def _is_low_volume_breakout(
    entry_idx: int,
    ltf: LTFSignals,
    rvol_vals: list[float | None],
) -> bool:
    """Check if BOS/MSS bar near entry has RVOL < 1.0."""
    for mss in ltf.mss_events:
        if entry_idx - 5 <= mss.bar_index <= entry_idx:
            rv = rvol_vals[mss.bar_index] if mss.bar_index < len(rvol_vals) else None
            if rv is not None and rv < 1.0:
                return True
    for bos in ltf.bos_events:
        if entry_idx - 5 <= bos.bar_index <= entry_idx:
            rv = rvol_vals[bos.bar_index] if bos.bar_index < len(rvol_vals) else None
            if rv is not None and rv < 1.0:
                return True
    return False


def _is_dead_zone(timestamp: datetime) -> bool:
    """Entry during midday 12-14 ET or thin premarket 4:00-9:30."""
    h = get_est_hour(timestamp)
    m = timestamp.minute
    if 12 <= h < 14:
        return True
    if 4 <= h < 9:
        return True
    if h == 9 and m < 30:
        return True
    return False


def _evaluate_fake_move(
    entry_idx: int,
    entry_dir: str,
    day_bars: list[Bar],
    ltf: LTFSignals,
    rvol_vals: list[float | None],
    tick_size: float,
) -> FakeMoveResult:
    """Combine 3 fake-move checks into a single result with capped penalty."""
    penalty = 0.0
    reasons: list[str] = []

    # 1. Fake sweep (0.5 penalty)
    fake_sweep = False
    for sweep in ltf.sweeps:
        if not (entry_idx - 5 <= sweep.bar_index <= entry_idx):
            continue
        if entry_dir == "LONG" and sweep.direction != "DOWN":
            continue
        if entry_dir == "SHORT" and sweep.direction != "UP":
            continue
        if _is_fake_sweep(sweep.bar_index, sweep.direction, day_bars, tick_size):
            fake_sweep = True
            break
    if fake_sweep:
        penalty += 0.5
        reasons.append("sweep_no_followthrough")

    # 2. Low-volume breakout (0.3 penalty)
    low_vol = _is_low_volume_breakout(entry_idx, ltf, rvol_vals)
    if low_vol:
        penalty += 0.3
        reasons.append("low_rvol_at_break")

    # 3. Dead zone timing (0.2 penalty)
    dead = _is_dead_zone(day_bars[entry_idx].timestamp)
    if dead:
        penalty += 0.2
        reasons.append("dead_zone_timing")

    return FakeMoveResult(
        is_fake_sweep=fake_sweep,
        is_low_volume_break=low_vol,
        is_dead_zone=dead,
        penalty=min(penalty, 1.0),
        reasons=reasons,
    )


# =============================================================================
# 6. Cascade Scoring — 10 Pure ICT Signals
# =============================================================================


def _score_entry_cascade(
    bar_idx: int,
    day_bars: list[Bar],
    move_dir: str,
    tick_size: float,
    daily_ctx: DailyContext,
    mtf_zones: MTFZones,
    ltf: LTFSignals,
    rvol_vals: list[float | None],
) -> CascadeEntry | None:
    """Score a candidate entry bar on 10 pure ICT cascade signals."""
    bar = day_bars[bar_idx]
    entry_dir = "LONG" if move_dir == "UP" else "SHORT"
    signals_hit: list[str] = []

    # 1. DAILY_BIAS — entry direction matches daily structure
    if ((entry_dir == "LONG" and daily_ctx.structure_bias == "BULLISH") or
            (entry_dir == "SHORT" and daily_ctx.structure_bias == "BEARISH")):
        signals_hit.append("DAILY_BIAS")

    # 2. IN_15M_ZONE — price within aligned institutional zone
    for zone in mtf_zones.institutional_zones:
        if zone.bottom <= bar.close <= zone.top:
            if ((entry_dir == "LONG" and zone.direction == "BULLISH") or
                    (entry_dir == "SHORT" and zone.direction == "BEARISH")):
                signals_hit.append("IN_15M_ZONE")
                break

    # 3. SWEEP — genuine liquidity sweep within 5 bars (must pass fake filter)
    for sweep in ltf.sweeps:
        if not (bar_idx - 5 <= sweep.bar_index <= bar_idx):
            continue
        if entry_dir == "LONG" and sweep.direction != "DOWN":
            continue
        if entry_dir == "SHORT" and sweep.direction != "UP":
            continue
        if not _is_fake_sweep(sweep.bar_index, sweep.direction, day_bars, tick_size):
            signals_hit.append("SWEEP")
            break

    # 4. PO3_TIMING — entry during PO3 distribution window
    if entry_dir == "LONG" and is_po3_phase(bar.timestamp, "LOW"):
        signals_hit.append("PO3_TIMING")
    elif entry_dir == "SHORT" and is_po3_phase(bar.timestamp, "HIGH"):
        signals_hit.append("PO3_TIMING")

    # 5. FVG_ENTRY — price within active 3m FVG aligned with direction
    for fvg in ltf.fvgs:
        if fvg.mitigated or fvg.created_bar_index >= bar_idx:
            continue
        if entry_dir == "LONG" and fvg.direction == "BULLISH" and fvg.low <= bar.close <= fvg.high:
            signals_hit.append("FVG_ENTRY")
            break
        if entry_dir == "SHORT" and fvg.direction == "BEARISH" and fvg.low <= bar.close <= fvg.high:
            signals_hit.append("FVG_ENTRY")
            break

    # 6. DISPLACEMENT — displacement candle within 3 bars
    avg_body = sum(b.body_size for b in day_bars) / max(len(day_bars), 1)
    disp_config = {"tick_size": tick_size, "min_body_ratio": 0.6, "avg_body": avg_body}
    expected_disp = "BULLISH" if entry_dir == "LONG" else "BEARISH"
    for offset in range(0, min(3, bar_idx + 1)):
        de = detect_displacement(
            day_bars[bar_idx - offset], bar_idx - offset,
            disp_config, expected_direction=expected_disp,
        )
        if de:
            signals_hit.append("DISPLACEMENT")
            break

    # 7. BOS_MSS — BOS or MSS confirmed within 5 bars
    bos_mss_hit = False
    for mss in ltf.mss_events:
        if bar_idx - 5 <= mss.bar_index <= bar_idx:
            if ((entry_dir == "LONG" and mss.direction == "BULLISH") or
                    (entry_dir == "SHORT" and mss.direction == "BEARISH")):
                bos_mss_hit = True
                break
    if not bos_mss_hit:
        for bos in ltf.bos_events:
            if bar_idx - 5 <= bos.bar_index <= bar_idx:
                if ((entry_dir == "LONG" and bos.direction == "BULLISH") or
                        (entry_dir == "SHORT" and bos.direction == "BEARISH")):
                    bos_mss_hit = True
                    break
    if bos_mss_hit:
        signals_hit.append("BOS_MSS")

    # 8. OTE_ZONE — price within OTE zone from recent impulse
    for ote in ltf.ote_zones:
        if ote.impulse.end_index > bar_idx:
            continue
        if is_price_in_ote(ote, bar.close):
            if ((entry_dir == "LONG" and ote.direction == "BULLISH") or
                    (entry_dir == "SHORT" and ote.direction == "BEARISH")):
                signals_hit.append("OTE_ZONE")
                break

    # 9. NOT_DEAD_ZONE — NOT during midday or thin premarket
    if not _is_dead_zone(bar.timestamp):
        signals_hit.append("NOT_DEAD_ZONE")

    # 10. RVOL_CONFIRMS — RVOL > 1.5x on entry bar
    rv = rvol_vals[bar_idx] if bar_idx < len(rvol_vals) else None
    if rv is not None and rv > 1.5:
        signals_hit.append("RVOL_CONFIRMS")

    confluence = len(signals_hit)

    # Stop and risk
    if entry_dir == "LONG":
        stop = bar.low - 2 * tick_size
        risk = bar.close - stop
    else:
        stop = bar.high + 2 * tick_size
        risk = stop - bar.close

    if risk <= 0:
        return None

    # Fake move evaluation
    fake_move = _evaluate_fake_move(
        entry_idx, entry_dir, day_bars, ltf, rvol_vals, tick_size,
    )
    adjusted_confluence = confluence * (1 - fake_move.penalty)

    return CascadeEntry(
        bar_idx=bar_idx, time=bar.timestamp, price=bar.close,
        direction=entry_dir, stop=stop, risk=risk,
        signals=signals_hit, confluence=confluence,
        fake_move=fake_move, adjusted_confluence=round(adjusted_confluence, 2),
        mfe=0.0, mae=0.0, rr_achieved=0.0, pnl_to_close=0.0, composite=0.0,
    )


# =============================================================================
# MFE/MAE + significant moves (kept)
# =============================================================================


def _compute_mfe_mae(
    entry_idx: int,
    move_end_idx: int,
    day_bars: list[Bar],
    direction: str,
    entry_price: float,
    risk: float,
) -> dict:
    """Compute MFE, MAE, and R:R for an entry within the move."""
    mfe = 0.0
    mae = 0.0
    for i in range(entry_idx + 1, min(move_end_idx + 1, len(day_bars))):
        if direction == "LONG":
            excursion = day_bars[i].high - entry_price
            adverse = entry_price - day_bars[i].low
        else:
            excursion = entry_price - day_bars[i].low
            adverse = day_bars[i].high - entry_price
        mfe = max(mfe, excursion)
        mae = max(mae, adverse)

    close_price = day_bars[min(move_end_idx, len(day_bars) - 1)].close
    if direction == "LONG":
        pnl = close_price - entry_price
    else:
        pnl = entry_price - close_price

    rr = mfe / risk if risk > 0 else 0.0

    return {
        "mfe": round(mfe, 4),
        "mae": round(mae, 4),
        "rr_achieved": round(rr, 2),
        "pnl_to_close": round(pnl, 4),
    }


def _find_significant_moves(
    day_bars: list[Bar],
    atr: float | None,
) -> list[dict]:
    """Find swing-to-swing moves >= 2x ATR."""
    if not atr or atr <= 0 or len(day_bars) < 10:
        return []

    threshold = 2.0 * atr
    swing_highs = find_swing_highs(day_bars, 3, 3)
    swing_lows = find_swing_lows(day_bars, 3, 3)

    all_swings = [(s, "HIGH") for s in swing_highs] + [(s, "LOW") for s in swing_lows]
    all_swings.sort(key=lambda x: x[0].bar_index)

    moves = []
    for i in range(len(all_swings) - 1):
        s1, t1 = all_swings[i]
        s2, t2 = all_swings[i + 1]
        dist = abs(s2.price - s1.price)
        if dist >= threshold:
            direction = "UP" if s2.price > s1.price else "DOWN"
            moves.append({
                "start_idx": s1.bar_index,
                "end_idx": s2.bar_index,
                "start_price": s1.price,
                "end_price": s2.price,
                "size": dist,
                "direction": direction,
                "start_time": s1.timestamp,
                "end_time": s2.timestamp,
            })
    return moves


# =============================================================================
# 7. Optimal entries (cascade version)
# =============================================================================


def _optimal_entries_cascade(
    day_bars: list[Bar],
    tick_size: float,
    daily_ctx: DailyContext,
    mtf_zones: MTFZones,
    ltf: LTFSignals,
    min_confluence: int,
    top_n: int,
) -> list[CascadeEntry]:
    """Find and rank optimal entries for one day using cascade scoring."""
    if len(day_bars) < 20:
        return []

    atr = calculate_atr(day_bars, 14)
    moves = _find_significant_moves(day_bars, atr)
    if not moves:
        return []

    rvol_vals = _calculate_rvol(day_bars, 20)
    all_entries: list[CascadeEntry] = []

    for move in moves:
        scan_start = max(0, move["start_idx"])
        scan_end = move["start_idx"] + (move["end_idx"] - move["start_idx"]) // 2 + 1
        scan_end = min(scan_end, len(day_bars))

        for idx in range(scan_start, scan_end):
            entry = _score_entry_cascade(
                idx, day_bars, move["direction"], tick_size,
                daily_ctx, mtf_zones, ltf, rvol_vals,
            )
            if entry is None or entry.confluence < min_confluence:
                continue

            excursion = _compute_mfe_mae(
                idx, move["end_idx"], day_bars,
                entry.direction, entry.price, entry.risk,
            )
            entry.mfe = excursion["mfe"]
            entry.mae = excursion["mae"]
            entry.rr_achieved = excursion["rr_achieved"]
            entry.pnl_to_close = excursion["pnl_to_close"]
            entry.composite = round(entry.adjusted_confluence * entry.rr_achieved, 2)
            all_entries.append(entry)

    # Deduplicate: keep best per 5-bar window
    all_entries.sort(key=lambda e: e.composite, reverse=True)
    kept: list[CascadeEntry] = []
    used_windows: set[int] = set()
    for e in all_entries:
        window = e.bar_idx // 5
        if window in used_windows:
            continue
        used_windows.add(window)
        kept.append(e)
        if len(kept) >= top_n:
            break

    return kept


# =============================================================================
# Day classification + summary
# =============================================================================


def _classify_day(day_bars: list[Bar]) -> str:
    if not day_bars:
        return "NO_DATA"
    rth = _get_rth_bars(day_bars)
    if not rth:
        return "NO_RTH"
    o = rth[0].open
    c = rth[-1].close
    h = max(b.high for b in rth)
    l = min(b.low for b in rth)
    rng = h - l
    if rng == 0:
        return "RANGING"
    move_pct = abs(c - o) / rng
    if move_pct > 0.5:
        return "TRENDING_UP" if c > o else "TRENDING_DOWN"
    mid = len(rth) // 2
    first_half = rth[:mid]
    second_half = rth[mid:]
    if first_half and second_half:
        first_dir = first_half[-1].close - first_half[0].open
        second_dir = second_half[-1].close - second_half[0].open
        if first_dir * second_dir < 0 and abs(first_dir) > rng * 0.2 and abs(second_dir) > rng * 0.2:
            return "REVERSAL"
    return "RANGING"


def _day_takeaway(
    character: str,
    best_long: CascadeEntry | None,
    best_short: CascadeEntry | None,
) -> str:
    parts = []
    if character == "TRENDING_UP":
        parts.append("Bullish trending day — long bias was correct.")
    elif character == "TRENDING_DOWN":
        parts.append("Bearish trending day — short bias was correct.")
    elif character == "REVERSAL":
        parts.append("Reversal day — early direction faded, patience for confirmation was key.")
    else:
        parts.append("Range-bound day — mean-reversion entries at extremes worked best.")

    for label, entry in [("Best long", best_long), ("Best short", best_short)]:
        if entry:
            fake_tag = ""
            if entry.fake_move.penalty > 0:
                fake_tag = f" [FAKE: {', '.join(entry.fake_move.reasons)}]"
            parts.append(
                f"{label}: {entry.confluence}/10 confluence, "
                f"{entry.rr_achieved}R achieved.{fake_tag}"
            )
    return " ".join(parts)


# =============================================================================
# Printing
# =============================================================================


def _fmt_price(p: float | None, decimals: int = 2) -> str:
    if p is None:
        return "N/A"
    return f"{p:.{decimals}f}"


def _fmt_time(t: datetime | None) -> str:
    if t is None:
        return "N/A"
    return t.strftime("%H:%M")


def _print_header(text: str, char: str = "=") -> None:
    line = char * 70
    print(f"\n{line}")
    print(f"  {text}")
    print(line)


def _print_sub(text: str) -> None:
    print(f"\n--- {text} ---")


def _print_daily_context(ctx: DailyContext) -> None:
    _print_sub("A. Daily Context (HTF)")
    print(f"  Structure Bias: {ctx.structure_bias}")
    if ctx.prior_ohlc:
        p = ctx.prior_ohlc
        print(f"  Prior Day: O={_fmt_price(p['open'])} H={_fmt_price(p['high'])} "
              f"L={_fmt_price(p['low'])} C={_fmt_price(p['close'])}")
        print(f"  Prior Range: {_fmt_price(ctx.prior_range)}  Candle: {ctx.prior_candle or 'N/A'}")
    print(f"  PDH: {_fmt_price(ctx.pdh)}  PDL: {_fmt_price(ctx.pdl)}")
    if ctx.gap is not None:
        pct = f" ({ctx.gap_pct_atr:.0f}% ATR)" if ctx.gap_pct_atr else ""
        print(f"  Gap: {_fmt_price(ctx.gap)} {ctx.gap_dir or ''}{pct}")
    print(f"  ATR(14): {_fmt_price(ctx.atr14)}")
    print(f"  Weekly H/L: {_fmt_price(ctx.weekly_high)} / {_fmt_price(ctx.weekly_low)}")
    print(f"  2-Day H/L: {_fmt_price(ctx.two_day_high)} / {_fmt_price(ctx.two_day_low)}")

    # Daily swing points
    if ctx.swing_highs:
        prices = [f"{s['price']:.2f}" for s in ctx.swing_highs]
        print(f"  Daily Swing Highs: {', '.join(prices)}")
    if ctx.swing_lows:
        prices = [f"{s['price']:.2f}" for s in ctx.swing_lows]
        print(f"  Daily Swing Lows:  {', '.join(prices)}")

    # Daily ICT signals
    if ctx.unmitigated_fvg_levels:
        print(f"  Unmitigated Daily FVGs: {len(ctx.unmitigated_fvg_levels)}")
        for f in ctx.unmitigated_fvg_levels[:3]:
            print(f"    {f['dir']} {_fmt_price(f['low'])}-{_fmt_price(f['high'])}")
    if ctx.daily_impulses:
        print(f"  Daily Impulses: {len(ctx.daily_impulses)}")
        for imp in ctx.daily_impulses[:3]:
            print(f"    {imp['dir']} {_fmt_price(imp['start'])}->{_fmt_price(imp['end'])} "
                  f"({imp['ticks']} ticks)")
    if ctx.daily_displacements:
        print(f"  Daily Displacements: {len(ctx.daily_displacements)}")
    if ctx.daily_elliott:
        print(f"  Daily Elliott Patterns: {len(ctx.daily_elliott)}")
        for ew in ctx.daily_elliott[:2]:
            print(f"    {ew['dir']} conf={ew['confidence']} ext={ew['extended']}")


def _print_sessions(sessions: dict) -> None:
    _print_sub("B. Session Structure")
    labels = {
        "premarket": "Pre-Market (04:00-09:30)",
        "am": "AM (09:30-12:00)",
        "midday": "Midday (12:00-14:00)",
        "pm": "PM (14:00-16:00)",
    }
    for name in ["premarket", "am", "midday", "pm"]:
        s = sessions.get(name)
        if not s:
            continue
        print(f"  {labels[name]}: Range={_fmt_price(s['range'])} Dir={s['dir']} "
              f"Vol={s['volume']:,} Bars={s['bars']}")


def _print_15m_zones(mtf: MTFZones) -> None:
    _print_sub("C. 15m Institutional Zones (MTF)")

    active_fvgs = [f for f in mtf.fvgs_15m if not f["mitigated"]]
    print(f"  15m FVGs: {len(mtf.fvgs_15m)} total ({len(active_fvgs)} active)")
    for f in active_fvgs[:4]:
        print(f"    {f['dir']} {_fmt_price(f['low'])}-{_fmt_price(f['high'])} "
              f"mid={_fmt_price(f['mid'])} at {_fmt_time(f['time'])}")

    if mtf.impulses_15m:
        print(f"  15m Impulses: {len(mtf.impulses_15m)}")
        for imp in mtf.impulses_15m[:3]:
            print(f"    {imp['dir']} {_fmt_price(imp['start'])}->{_fmt_price(imp['end'])} "
                  f"({imp['ticks']} ticks)")

    if mtf.ote_zones_15m:
        print(f"  15m OTE Zones: {len(mtf.ote_zones_15m)}")
        for o in mtf.ote_zones_15m[:3]:
            print(f"    {o['dir']} 62%={_fmt_price(o['fib_62'])} 79%={_fmt_price(o['fib_79'])}")

    if mtf.sweeps_15m:
        print(f"  15m Sweeps: {len(mtf.sweeps_15m)}")
        for s in mtf.sweeps_15m[:3]:
            print(f"    {s['dir']} at {_fmt_price(s['level'])} str={s['strength']} "
                  f"{_fmt_time(s['time'])}")

    if mtf.mss_events_15m:
        print(f"  15m MSS: {len(mtf.mss_events_15m)}")
    if mtf.bos_events_15m:
        print(f"  15m BOS: {len(mtf.bos_events_15m)}")

    # Synthesized zones
    print(f"\n  Institutional Zones: {len(mtf.institutional_zones)}")
    for z in mtf.institutional_zones:
        print(f"    {z.direction} {z.zone_type} {_fmt_price(z.bottom)}-{_fmt_price(z.top)} "
              f"conf={z.confidence}"
              f"{' (aligned)' if z.aligned_with_daily else ''}")


def _print_ict_3m(ltf: LTFSignals) -> None:
    _print_sub("D. 3m ICT Signals (LTF)")

    active = [f for f in ltf.fvgs if not f.mitigated]
    mitigated = [f for f in ltf.fvgs if f.mitigated]
    print(f"  FVGs: {len(ltf.fvgs)} total ({len(active)} active, {len(mitigated)} mitigated)")
    for f in active[:5]:
        print(f"    {f.direction} {_fmt_price(f.low)}-{_fmt_price(f.high)} "
              f"mid={_fmt_price(f.midpoint)} at {_fmt_time(f.created_at)}")

    print(f"  Displacements: {len(ltf.displacements)}")
    for d in ltf.displacements[:4]:
        print(f"    {d.direction} at {_fmt_time(d.timestamp)} "
              f"({d.body_size_ticks:.0f} ticks, ratio={d.body_ratio:.2f})")

    print(f"  Sweeps: {len(ltf.sweeps)}")
    for s in ltf.sweeps[:4]:
        print(f"    {s.direction} sweep at {_fmt_price(s.swept_level)} "
              f"({s.sweep_type}) {_fmt_time(s.timestamp)} str={s.strength:.2f}")

    print(f"  MSS: {len(ltf.mss_events)}")
    for m in ltf.mss_events[:4]:
        print(f"    {m.direction} at {_fmt_price(m.broken_level)} "
              f"({m.break_size_ticks:.1f} ticks) {_fmt_time(m.timestamp)}")

    print(f"  BOS: {len(ltf.bos_events)}")
    for b in ltf.bos_events[:4]:
        print(f"    {b.direction} at {_fmt_price(b.broken_level)} "
              f"({b.break_size_ticks:.1f} ticks) {_fmt_time(b.timestamp)}")

    print(f"  Impulse Legs: {len(ltf.impulses)}")
    for imp in ltf.impulses[:3]:
        print(f"    {imp.direction} {_fmt_price(imp.start_price)}->{_fmt_price(imp.end_price)} "
              f"({imp.size_ticks:.1f} ticks)")

    print(f"  OTE Zones: {len(ltf.ote_zones)}")
    for o in ltf.ote_zones[:3]:
        print(f"    {o.direction} 62%={_fmt_price(o.fib_62)} 79%={_fmt_price(o.fib_79)}")

    print(f"  Elliott Wave Patterns: {ltf.elliott_patterns}")
    for ew in ltf.elliott_details[:2]:
        print(f"    {ew['dir']} conf={ew['confidence']} ext_wave={ew['extended']} "
              f"div={'Y' if ew.get('has_div') else 'N'}")

    if ltf.po3_phases:
        phases = ", ".join(f"{k}={v}" for k, v in ltf.po3_phases.items())
        print(f"  PO3 Phases: {phases}")

    print(f"  Confluence Setups: {len(ltf.confluence_setups)}")
    for c in ltf.confluence_setups[:3]:
        print(f"    {c.direction} {c.combo_label} ({c.confidence}) "
              f"entry={_fmt_price(c.entry_price)} stop={_fmt_price(c.stop_price)} "
              f"risk={c.risk_pts:.2f} at {_fmt_time(c.timestamp)}")


def _print_entries_cascade(entries: list[CascadeEntry]) -> None:
    _print_sub("E. Cascade Entries (ranked by adjusted_confluence * R:R)")
    if not entries:
        print("  No entries met the minimum confluence threshold.")
        return
    for i, e in enumerate(entries, 1):
        fake_tag = ""
        if e.fake_move.penalty > 0:
            fake_tag = f" [FAKE: {', '.join(e.fake_move.reasons)}]"
        print(f"\n  #{i}: {e.direction} at {_fmt_time(e.time)} "
              f"Price={_fmt_price(e.price)} Stop={_fmt_price(e.stop)} "
              f"Risk={_fmt_price(e.risk)}{fake_tag}")
        print(f"      Confluence: {e.confluence}/10 -> adj={e.adjusted_confluence:.1f} "
              f"— {', '.join(e.signals)}")
        print(f"      MFE={_fmt_price(e.mfe)} MAE={_fmt_price(e.mae)} "
              f"R:R={e.rr_achieved} P/L={_fmt_price(e.pnl_to_close)}")
        print(f"      Composite: {e.composite}")


def _print_day_summary(
    character: str,
    best_long: CascadeEntry | None,
    best_short: CascadeEntry | None,
) -> None:
    _print_sub("F. Day Summary")
    print(f"  Character: {character}")
    if best_long:
        print(f"  Best Long:  {_fmt_time(best_long.time)} {best_long.confluence}/10 "
              f"adj={best_long.adjusted_confluence:.1f} R:R={best_long.rr_achieved}")
    else:
        print("  Best Long:  None")
    if best_short:
        print(f"  Best Short: {_fmt_time(best_short.time)} {best_short.confluence}/10 "
              f"adj={best_short.adjusted_confluence:.1f} R:R={best_short.rr_achieved}")
    else:
        print("  Best Short: None")
    takeaway = _day_takeaway(character, best_long, best_short)
    print(f"  Takeaway: {takeaway}")


# =============================================================================
# Main analysis
# =============================================================================


def run_deep_study(
    symbol: str,
    num_days: int = 5,
    min_confluence: int = 3,
    top_entries: int = 5,
) -> None:
    sym = symbol.upper()
    tick = _tick_size(sym)
    is_futures = sym in FUTURES or sym in SYMBOL_MAP

    print(f"\nDeep Technical Study (Pure ICT Cascade): {sym}")
    print(f"Days: {num_days}  Min Confluence: {min_confluence}/10  "
          f"Top Entries/Day: {top_entries}")
    print(f"Tick Size: {tick}  Type: {'Futures' if is_futures else 'Equity'}")

    # Fetch data
    print("\nFetching 3m bars...", flush=True)
    bars_3m = fetch_futures_bars(sym, interval="3m", n_bars=5000)
    print(f"  Got {len(bars_3m)} 3m bars", flush=True)

    print("Fetching 15m bars...", flush=True)
    bars_15m = fetch_futures_bars(sym, interval="15m", n_bars=2000)
    print(f"  Got {len(bars_15m)} 15m bars", flush=True)

    print("Fetching daily bars...", flush=True)
    bars_1d = fetch_futures_bars(sym, interval="1d", n_bars=60)
    print(f"  Got {len(bars_1d)} daily bars", flush=True)

    if not bars_3m:
        print("\nERROR: No 3m data fetched. Check TradingView connection.")
        return

    # Split by date
    by_date_3m = _split_by_date(bars_3m)
    by_date_15m = _split_by_date(bars_15m)
    by_date_1d = _split_by_date(bars_1d)

    valid_dates = sorted(
        d for d, bars in by_date_3m.items()
        if len(_get_rth_bars(bars)) >= 20
    )

    if not valid_dates:
        print("\nERROR: No valid trading days found in the data.")
        return

    study_dates = valid_dates[-num_days:]
    print(f"\nAnalyzing {len(study_dates)} trading days: "
          f"{study_dates[0]} to {study_dates[-1]}")

    # Daily bars lookup
    daily_by_date: dict[date, Bar] = {}
    for d, dbars in by_date_1d.items():
        if dbars:
            daily_by_date[d] = dbars[-1]

    # Tracking for multi-day summary
    all_optimal_entries: list[CascadeEntry] = []
    signal_hit_counts: dict[str, int] = defaultdict(int)
    signal_win_counts: dict[str, int] = defaultdict(int)

    # Per-day analysis
    for day_date in study_dates:
        day_bars = by_date_3m[day_date]
        _print_header(f"Day: {day_date} ({day_date.strftime('%A')})")

        # A. Daily context (HTF)
        sorted_daily_dates = sorted(daily_by_date.keys())
        prior_date = None
        for dd in sorted_daily_dates:
            if dd < day_date:
                prior_date = dd
        today_daily = daily_by_date.get(day_date)
        prior_daily = daily_by_date.get(prior_date) if prior_date else None
        daily_up_to = [daily_by_date[d] for d in sorted_daily_dates if d <= day_date]

        daily_ctx = _daily_context_htf(today_daily, prior_daily, daily_up_to, tick)
        _print_daily_context(daily_ctx)

        # B. Session structure
        sessions = _session_structure(day_bars)
        _print_sessions(sessions)

        # C. 15m Institutional Zones (MTF)
        day_15m = by_date_15m.get(day_date, [])
        mtf_zones = _identify_zones_mtf(day_15m, tick, daily_ctx)
        _print_15m_zones(mtf_zones)

        # D. 3m ICT signals (LTF)
        ltf = _ict_analysis_ltf(day_bars, tick)
        _print_ict_3m(ltf)

        # E. Cascade entries
        entries = _optimal_entries_cascade(
            day_bars, tick, daily_ctx, mtf_zones, ltf, min_confluence, top_entries,
        )
        _print_entries_cascade(entries)

        # Track for multi-day summary
        for e in entries:
            e.date = day_date
            all_optimal_entries.append(e)
            for sig in e.signals:
                signal_hit_counts[sig] += 1
                if e.pnl_to_close > 0:
                    signal_win_counts[sig] += 1

        # F. Day summary
        character = _classify_day(day_bars)
        best_long = max(
            (e for e in entries if e.direction == "LONG"),
            key=lambda e: e.composite, default=None,
        )
        best_short = max(
            (e for e in entries if e.direction == "SHORT"),
            key=lambda e: e.composite, default=None,
        )
        _print_day_summary(character, best_long, best_short)

    # =========================================================================
    # Multi-day summary
    # =========================================================================
    _print_header("MULTI-DAY SUMMARY", "=")
    print(f"\n  Total cascade entries found: {len(all_optimal_entries)}")
    print(f"  Days analyzed: {len(study_dates)}")

    if all_optimal_entries:
        best_overall = max(all_optimal_entries, key=lambda e: e.composite)
        print(f"\n  Best Entry of Period:")
        print(f"    Date: {best_overall.date}  Time: {_fmt_time(best_overall.time)}")
        print(f"    {best_overall.direction} at {_fmt_price(best_overall.price)} "
              f"({best_overall.confluence}/10 confluence, "
              f"adj={best_overall.adjusted_confluence:.1f})")
        print(f"    R:R={best_overall.rr_achieved}  Composite={best_overall.composite}")
        print(f"    Signals: {', '.join(best_overall.signals)}")
        if best_overall.fake_move.penalty > 0:
            print(f"    Fake flags: {', '.join(best_overall.fake_move.reasons)}")

    # Signal reliability table
    if signal_hit_counts:
        print(f"\n  Signal Reliability:")
        print(f"  {'Signal':<18} {'Hits':>5} {'Wins':>5} {'Win%':>6}")
        print(f"  {'-' * 36}")
        for sig in sorted(signal_hit_counts.keys(),
                          key=lambda s: signal_hit_counts[s], reverse=True):
            hits = signal_hit_counts[sig]
            wins = signal_win_counts.get(sig, 0)
            pct = wins / hits * 100 if hits > 0 else 0
            print(f"  {sig:<18} {hits:>5} {wins:>5} {pct:>5.0f}%")

    # In-zone vs out-of-zone win rate
    in_zone = [e for e in all_optimal_entries if "IN_15M_ZONE" in e.signals]
    out_zone = [e for e in all_optimal_entries if "IN_15M_ZONE" not in e.signals]
    if in_zone or out_zone:
        print(f"\n  15m Zone Analysis:")
        if in_zone:
            iz_wins = sum(1 for e in in_zone if e.pnl_to_close > 0)
            print(f"    In 15m Zone:  {len(in_zone)} entries, "
                  f"{iz_wins} wins ({iz_wins / len(in_zone) * 100:.0f}%)")
        if out_zone:
            oz_wins = sum(1 for e in out_zone if e.pnl_to_close > 0)
            print(f"    Outside Zone: {len(out_zone)} entries, "
                  f"{oz_wins} wins ({oz_wins / len(out_zone) * 100:.0f}%)")

    # Clean vs fake-flagged win rate
    clean = [e for e in all_optimal_entries if e.fake_move.penalty == 0]
    flagged = [e for e in all_optimal_entries if e.fake_move.penalty > 0]
    if clean or flagged:
        print(f"\n  Fake Move Filter:")
        if clean:
            c_wins = sum(1 for e in clean if e.pnl_to_close > 0)
            print(f"    Clean:   {len(clean)} entries, "
                  f"{c_wins} wins ({c_wins / len(clean) * 100:.0f}%)")
        if flagged:
            f_wins = sum(1 for e in flagged if e.pnl_to_close > 0)
            print(f"    Flagged: {len(flagged)} entries, "
                  f"{f_wins} wins ({f_wins / len(flagged) * 100:.0f}%)")

    # Avg confluence of winning vs losing entries
    winners = [e for e in all_optimal_entries if e.pnl_to_close > 0]
    losers = [e for e in all_optimal_entries if e.pnl_to_close <= 0]
    if winners:
        avg_conf_w = sum(e.confluence for e in winners) / len(winners)
        avg_rr_w = sum(e.rr_achieved for e in winners) / len(winners)
        print(f"\n  Winners ({len(winners)}): Avg Confluence={avg_conf_w:.1f}/10 "
              f"Avg R:R={avg_rr_w:.1f}")
    if losers:
        avg_conf_l = sum(e.confluence for e in losers) / len(losers)
        print(f"  Losers  ({len(losers)}): Avg Confluence={avg_conf_l:.1f}/10")

    print()


# =============================================================================
# CLI
# =============================================================================


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Deep Technical Study — Pure ICT Top-Down Cascade",
    )
    parser.add_argument("symbol", help="Symbol to study (TSLA, ES, AAPL, ...)")
    parser.add_argument("days", type=int, nargs="?", default=5,
                        help="Number of trading days (default: 5)")
    parser.add_argument("--min-confluence", type=int, default=3,
                        help="Minimum confluence score out of 10 (default: 3)")
    parser.add_argument("--top-entries", type=int, default=5,
                        help="Top entries per day (default: 5)")

    args = parser.parse_args()
    run_deep_study(args.symbol, args.days, args.min_confluence, args.top_entries)


if __name__ == "__main__":
    main()
