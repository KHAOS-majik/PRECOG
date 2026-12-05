"""Holidays and how they have moved incident counts.

Only dates that can be computed exactly are included. Game days, festivals and
school breaks were removed because their dates were estimates; they return
when real schedules are ingested.
"""
from datetime import date, datetime, timedelta

import numpy as np
from sqlalchemy import func

from app.analysis.holidays import holidays_for
from app.clock import ref_now
from app.models.incident import Incident, SessionLocal


def get_event_impact(days_back=730):
    """Average incidents on each holiday (and the day after) against the same days two weeks earlier."""
    session = SessionLocal()
    try:
        cutoff = ref_now() - timedelta(days=days_back)
        today = ref_now().date()
        by_name = {}
        for year in range(cutoff.year, today.year + 1):
            for day, name in holidays_for(year).items():
                if cutoff.date() <= day < today:
                    by_name.setdefault(name, []).append(day)

        def two_day_count(start_day):
            start = datetime(start_day.year, start_day.month, start_day.day)
            return session.query(func.count(Incident.id)).filter(
                Incident.date_reported >= start, Incident.date_reported < start + timedelta(days=2),
            ).scalar() or 0

        results = []
        for name, days in by_name.items():
            on_holiday = np.mean([two_day_count(d) for d in days])
            baseline = np.mean([two_day_count(d - timedelta(days=14)) for d in days])
            results.append({
                "event": name,
                "type": "holiday",
                "avg_incidents": round(float(on_holiday)),
                "avg_baseline": round(float(baseline)),
                "impact_pct": round((on_holiday - baseline) / max(baseline, 1) * 100, 1),
                "occurrences": len(days),
            })
        results.sort(key=lambda r: abs(r["impact_pct"]), reverse=True)
        return results
    finally:
        session.close()


def get_upcoming_events(days_ahead=14):
    """Holidays in the next `days_ahead` days, soonest first."""
    today = date.today()
    calendar = {**holidays_for(today.year), **holidays_for(today.year + 1)}
    upcoming = [
        {"name": name, "type": "holiday", "event_date": str(day), "days_from_now": (day - today).days}
        for day, name in calendar.items()
        if 0 <= (day - today).days < days_ahead
    ]
    return sorted(upcoming, key=lambda e: e["days_from_now"])
