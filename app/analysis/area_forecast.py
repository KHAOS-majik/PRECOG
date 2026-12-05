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
            "running_hot": recent >= HOT_MIN_WEEKLY and recent > HOT_RATIO * normal,
        }
    return out
