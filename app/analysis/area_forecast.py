"""Expected incidents per area for the coming week.

Where crime happens in Charlotte is very stable, so the best predictor found
in backtests is a recency-weighted average of each area's own weekly counts.
It beat both the earlier six-signal blend and "last month's busiest areas".
The same weekly history says which areas are running above their own normal.
"""
from datetime import timedelta

import numpy as np
from sqlalchemy import func

from app.clock import ref_now
from app.models.incident import Incident, SessionLocal

HISTORY_WEEKS = 52
# Weeks until a past week counts half as much; 13 scored best over 60 backtested weeks.
HALF_LIFE_WEEKS = 13
# "Normal" skips the last four weeks so a current run-up is not folded into it.
NORMAL_WEEKS = slice(-30, -4)
HOT_RATIO = 1.3
HOT_MIN_WEEKLY = 3
ELEVATED_RATIO = 1.2


def weekly_counts(nibrs_code=None):
    """Weekly incident counts per area for the 52 weeks ending at the reference time."""
    end = ref_now()
    start = end - timedelta(weeks=HISTORY_WEEKS)
    session = SessionLocal()
    try:
        q = session.query(
            Incident.npa, func.date(Incident.date_reported), func.count(),
        ).filter(Incident.date_reported >= start, Incident.date_reported < end, Incident.npa.isnot(None))
        if nibrs_code:
            q = q.filter(Incident.nibrs_code == nibrs_code)
        rows = q.group_by(Incident.npa, func.date(Incident.date_reported)).all()
    finally:
        session.close()

    end_day = end.date()
    weeks = {}
    for npa, day, n in rows:
        day = day if hasattr(day, "year") else type(end_day).fromisoformat(str(day))
        age = (end_day - day).days - 1
        if 0 <= age < HISTORY_WEEKS * 7:
            weeks.setdefault(str(npa), np.zeros(HISTORY_WEEKS))[HISTORY_WEEKS - 1 - age // 7] += n
    return weeks


def forecast_areas(nibrs_code=None):
    """Per area: expected incidents next week, its normal week, and whether it is running hot."""
    weights = 0.5 ** (np.arange(HISTORY_WEEKS)[::-1] / HALF_LIFE_WEEKS)
    weights /= weights.sum()
    out = {}
    for npa, counts in weekly_counts(nibrs_code).items():
        normal = float(counts[NORMAL_WEEKS].mean())
        recent = float(counts[-4:].mean())
        out[npa] = {
            "expected": round(float(counts @ weights), 1),
            "normal": round(normal, 1),
            "recent": round(recent, 1),
            "vs_normal_pct": round((recent / normal - 1) * 100) if normal >= 1 else None,
            # Needs a real baseline: "above normal" means nothing for an area that normally sees almost none.
            "running_hot": normal >= 1 and recent >= HOT_MIN_WEEKLY and recent > HOT_RATIO * normal,
        }
    return out


# Plain-language groups of NIBRS codes. Anything not listed is left out of the by-type forecast.
CRIME_GROUPS = {
    "Serious violence": ("09A", "09B", "100", "11A", "11B", "11C", "11D", "120", "13A"),
    "Assault and threats": ("13B", "13C"),
    "Break-ins": ("220",),
    "Vehicle crime": ("240", "23F", "23G"),
    "Theft": ("23A", "23B", "23C", "23D", "23E", "23H"),
    "Vandalism": ("290",),
}
_GROUP_OF = {code: group for group, codes in CRIME_GROUPS.items() for code in codes}


def weekly_counts_by_group():
    """{group: {area: 52 weekly counts}} in one pass over the last year."""
    end = ref_now()
    start = end - timedelta(weeks=HISTORY_WEEKS)
    session = SessionLocal()
    try:
        rows = (
            session.query(Incident.npa, func.date(Incident.date_reported), Incident.nibrs_code, func.count())
            .filter(
                Incident.date_reported >= start, Incident.date_reported < end,
                Incident.npa.isnot(None), Incident.nibrs_code.in_(list(_GROUP_OF)),
            )
            .group_by(Incident.npa, func.date(Incident.date_reported), Incident.nibrs_code)
            .all()
        )
    finally:
        session.close()

    end_day = end.date()
    out = {group: {} for group in CRIME_GROUPS}
    for npa, day, code, n in rows:
        day = day if hasattr(day, "year") else type(end_day).fromisoformat(str(day))
        age = (end_day - day).days - 1
        if 0 <= age < HISTORY_WEEKS * 7:
            series = out[_GROUP_OF[code]].setdefault(str(npa), np.zeros(HISTORY_WEEKS))
            series[HISTORY_WEEKS - 1 - age // 7] += n
    return out


def forecast_types():
    """Expected incidents next week per crime group: citywide and for each area.

    Backtests favoured different memories for the two questions: the citywide
    level follows the last four weeks, while an area's share of it is steadier
    and is better read from the long weighted history.
    """
    weights = 0.5 ** (np.arange(HISTORY_WEEKS)[::-1] / HALF_LIFE_WEEKS)
    weights /= weights.sum()
    out = {}
    for group, areas in weekly_counts_by_group().items():
        smoothed = {npa: float(counts @ weights) for npa, counts in areas.items()}
        citywide = sum(float(counts[-4:].mean()) for counts in areas.values())
        scale = citywide / sum(smoothed.values()) if smoothed and sum(smoothed.values()) else 0
        out[group] = {
            "total": round(citywide, 1),
            "last_week": float(sum(counts[-1] for counts in areas.values())),
            "last_4_weeks": {npa: float(counts[-4:].sum()) for npa, counts in areas.items()},
            "areas": {npa: round(v * scale, 2) for npa, v in smoothed.items()},
        }
    return out
