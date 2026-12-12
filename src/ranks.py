"""Rank tiers, RP math, level calculation, and 4-month cycle helpers."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

CLIMB_DAYS_PER_CYCLE = 105
OATHKEEPER_MIN_RP = 85_000


@dataclass(frozen=True)
class RankTier:
    name: str
    min_rp: int
    color_hex: str

    @property
    def color_int(self) -> int:
        return int(self.color_hex.lstrip("#"), 16)


@dataclass(frozen=True)
class CycleInfo:
    year: int
    cycle_number: int  # 1, 2, or 3
    month: int
    month_in_cycle: int  # 1, 2, 3, or 4
    day_in_cycle: int  # 1..~122
    total_days: int
    days_remaining: int
    phase: str  # "CLIMB" or "FINAL PUSH"
    cycle_key: str  # e.g. "2026-C1"
    label: str  # e.g. "Cycle 1 (Jan-Apr 2026)"


CYCLE_MONTH_RANGES = {
    1: "Jan-Apr",
    2: "May-Aug",
    3: "Sep-Dec",
}

CYCLE_RANKS: tuple[RankTier, ...] = (
    RankTier("Initiate 1", 0, "#9C6B43"),
    RankTier("Initiate 2", 2_000, "#AD7A4F"),
    RankTier("Initiate 3", 4_500, "#BE8A5C"),
    RankTier("Vanguard 1", 7_500, "#8E9AAF"),
    RankTier("Vanguard 2", 11_000, "#A4B0C4"),
    RankTier("Vanguard 3", 15_000, "#BCC7D8"),
    RankTier("Sentinel 1", 19_500, "#C99A2E"),
    RankTier("Sentinel 2", 24_000, "#D8AA38"),
    RankTier("Sentinel 3", 28_500, "#E7BC46"),
    RankTier("Sentinel 4", 33_000, "#F5CE57"),
    RankTier("Warden 1", 38_000, "#35A7B8"),
    RankTier("Warden 2", 43_000, "#3FC0D3"),
    RankTier("Warden 3", 48_000, "#54D5E8"),
    RankTier("Warden 4", 53_000, "#76E6F7"),
    RankTier("Ascendant 1", 58_500, "#4A7CF7"),
    RankTier("Ascendant 2", 63_500, "#5F8EFF"),
    RankTier("Ascendant 3", 68_500, "#7BA3FF"),
    RankTier("Ascendant 4", 73_500, "#9AB9FF"),
    RankTier("Sovereign 1", 77_500, "#9D4EDD"),
    RankTier("Sovereign 2", 80_500, "#B266F2"),
    RankTier("Sovereign 3", 83_000, "#C77DFF"),
    RankTier("Oathkeeper", 85_000, "#FF4D6D"),
)

YEAR_RANKS: tuple[RankTier, ...] = tuple(
    RankTier(tier.name, tier.min_rp * 3, tier.color_hex) for tier in CYCLE_RANKS
)


def _lookup_rank(rp: int, tiers: tuple[RankTier, ...]) -> RankTier:
    current = tiers[0]
    for tier in tiers:
        if rp >= tier.min_rp:
            current = tier
        else:
            break
    return current


def get_cycle_rank(cycle_rp: int) -> RankTier:
    """Return the cycle RankTier for a given 3-month climb RP."""
    return _lookup_rank(max(0, cycle_rp), CYCLE_RANKS)


def get_rank_by_name(name: str) -> RankTier:
    """Resolve a RankTier by its display name, defaulting to Bronze III."""
    for tier in CYCLE_RANKS:
        if tier.name.lower() == name.strip().lower():
            return tier
    return CYCLE_RANKS[0]


def get_next_cycle_rank(cycle_rp: int) -> tuple[RankTier | None, int]:
    """Return (next_tier, rp_needed) or (None, 0) if already Apex."""
    rp = max(0, cycle_rp)
    for tier in CYCLE_RANKS:
        if rp < tier.min_rp:
            return tier, tier.min_rp - rp
    return None, 0


def get_year_rank(year_rp: int) -> RankTier:
    """Return the full-year RankTier for cumulative annual RP."""
    return _lookup_rank(max(0, year_rp), YEAR_RANKS)


BASE_LEVEL_RP = 2_000
STEP_RP = 250
MAX_SCALING_LEVEL = 50
YEAR_OATHKEEPER_RP = 255_000


def rp_for_next_level(level: int) -> int:
    """RP required to advance from `level` to `level + 1` (capped at Level 50)."""
    lvl = max(1, level)
    if lvl < MAX_SCALING_LEVEL:
        return BASE_LEVEL_RP + (lvl - 1) * STEP_RP
    return BASE_LEVEL_RP + (MAX_SCALING_LEVEL - 1) * STEP_RP


def calculate_level_progress(level_rp: int) -> tuple[int, int, int]:
    """Return (level, rp_into_current_level, rp_needed_for_next_level)."""
    remaining = max(0, level_rp)
    level = 1
    while True:
        needed = rp_for_next_level(level)
        if remaining < needed:
            return level, remaining, needed
        remaining -= needed
        level += 1


def calculate_level(level_rp: int) -> int:
    """Calculate lifetime prestige level from cumulative level_rp."""
    level, _, _ = calculate_level_progress(level_rp)
    return level


def calculate_day_rp_breakdown(
    completed_count: int, total_tasks: int, is_free_day: bool = False
) -> tuple[float, int, int, int]:
    """Return (completed_pct, earned_rp, missed_penalty, net_rp) for a daily logout."""
    if total_tasks <= 0:
        return 0.0, 0, 0, 0
    completed_pct = round((completed_count / total_tasks) * 100, 1)
    missed_pct = round(100.0 - completed_pct, 1)
    earned_rp = int(round(completed_pct * 10))
    missed_penalty = 0 if is_free_day else int(round(missed_pct * 5))
    net_rp = earned_rp - missed_penalty
    return completed_pct, earned_rp, missed_penalty, net_rp


def calculate_day_rp(
    completed_count: int, total_tasks: int, is_free_day: bool = False
) -> tuple[float, int]:
    """Return (completed_pct, net_rp) for a daily logout."""
    completed_pct, _, _, net_rp = calculate_day_rp_breakdown(
        completed_count, total_tasks, is_free_day=is_free_day
    )
    return completed_pct, net_rp


def get_cycle_info(dt: datetime | None = None, tz: ZoneInfo | None = None) -> CycleInfo:
    """Compute the 4-month cycle (~105-day CLIMB + final ~15-day FINAL PUSH)."""
    if dt is None:
        dt = datetime.now(tz or ZoneInfo("Asia/Kolkata"))
    elif tz is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)

    cycle_number = ((dt.month - 1) // 4) + 1
    month_in_cycle = ((dt.month - 1) % 4) + 1

    start_month = (cycle_number - 1) * 4 + 1
    end_month = cycle_number * 4
    cycle_start = date(dt.year, start_month, 1)
    end_day = calendar.monthrange(dt.year, end_month)[1]
    cycle_end = date(dt.year, end_month, end_day)

    today = dt.date()
    day_in_cycle = (today - cycle_start).days + 1
    total_days = (cycle_end - cycle_start).days + 1
    days_remaining = max(0, (cycle_end - today).days)

    phase = "Active"
    cycle_key = f"{dt.year}-C{cycle_number}"
    months_label = CYCLE_MONTH_RANGES[cycle_number]
    label = f"Cycle {cycle_number} ({months_label} {dt.year})"
    return CycleInfo(
        year=dt.year,
        cycle_number=cycle_number,
        month=dt.month,
        month_in_cycle=month_in_cycle,
        day_in_cycle=day_in_cycle,
        total_days=total_days,
        days_remaining=days_remaining,
        phase=phase,
        cycle_key=cycle_key,
        label=label,
    )
