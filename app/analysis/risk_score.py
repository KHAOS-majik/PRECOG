import time
import numpy as np
from datetime import datetime, timedelta
from collections import defaultdict
from sqlalchemy import func
from app.models.incident import Incident, SessionLocal
from app.analysis.model_cache import get_or_train
from app.clock import ref_now

_NPA_CENTERS = {"data": {}, "ts": 0}
_NPA_CENTERS_TTL = 3600


def _get_npa_centers():
    now = time.time()
    if _NPA_CENTERS["data"] and (now - _NPA_CENTERS["ts"]) < _NPA_CENTERS_TTL:
        return _NPA_CENTERS["data"]
    session = SessionLocal()
    try:
        rows = (
            session.query(
                Incident.npa,
                func.avg(Incident.latitude).label("lat"),
                func.avg(Incident.longitude).label("lon"),
                func.count().label("c"),
            )
            .filter(Incident.npa.isnot(None), Incident.latitude.isnot(None))
            .group_by(Incident.npa)
            .having(func.count() >= 10)
            .all()
        )
        data = {r.npa: (round(float(r.lat), 6), round(float(r.lon), 6)) for r in rows}
        _NPA_CENTERS["data"] = data
        _NPA_CENTERS["ts"] = now
        return data
    finally:
        session.close()


def _anomaly_scores(nibrs_code=None, days_back=7):
    from app.analysis.anomaly import detect_anomalies
    anomalies = detect_anomalies(days_back=days_back, threshold_sigma=1.5, nibrs_code=nibrs_code)
    npa_scores = {}
    for a in anomalies:
        npa = a["npa"]
        score = min(100, abs(a["z_score"]) * 25)
        if npa not in npa_scores or score > npa_scores[npa]:
            npa_scores[npa] = round(score, 1)
    return npa_scores


def _cluster_scores(nibrs_code=None, days_back=90):
    from app.analysis.clusters import find_emerging_clusters
    recent = min(max(days_back // 6, 7), 30)
    clusters = find_emerging_clusters(recent_days=recent, baseline_days=max(days_back, 60), nibrs_code=nibrs_code)
    centers = _get_npa_centers()
    npa_scores = {}
    for cl in clusters:
        cl_lat, cl_lon = cl["center_lat"], cl["center_lon"]
        best_npa, best_dist = None, float("inf")
        for npa, (lat, lon) in centers.items():
            dlat = (lat - cl_lat) * 111
            dlon = (lon - cl_lon) * 85
            dist = (dlat * dlat + dlon * dlon) ** 0.5
            if dist < best_dist:
                best_dist = dist
                best_npa = npa
        if best_npa and best_dist < 2.0:
            score = min(100, cl["incident_count"] * 5)
            if best_npa not in npa_scores or score > npa_scores[best_npa]:
                npa_scores[best_npa] = round(score, 1)
    return npa_scores


def _repeat_scores(days_back=90, nibrs_code=None):
    session = SessionLocal()
    try:
        cutoff = ref_now() - timedelta(days=days_back)
        q = session.query(
            Incident.npa,
            Incident.address,
            func.count().label("c"),
        ).filter(
            Incident.date_reported >= cutoff,
            Incident.npa.isnot(None),
            Incident.address.isnot(None),
        )
        if nibrs_code:
            q = q.filter(Incident.nibrs_code == nibrs_code)
        rows = q.group_by(Incident.npa, Incident.address).having(func.count() >= 3).all()
        npa_repeat_count = defaultdict(int)
        for r in rows:
            npa_repeat_count[r.npa] += 1
        max_repeats = max(npa_repeat_count.values()) if npa_repeat_count else 1
        return {npa: round(min(100, (c / max_repeats) * 100), 1) for npa, c in npa_repeat_count.items()}
    finally:
        session.close()


def _311_scores(days_back=90):
    from app.analysis.features import get_311_density_by_npa
    density = get_311_density_by_npa(days_back)
    if not density:
        return {}
    max_val = max(density.values())
    if max_val == 0:
        return {}
    return {npa: round(min(100, (c / max_val) * 100), 1) for npa, c in density.items()}


def _recency_scores(nibrs_code=None, days_back=90):
    session = SessionLocal()
    try:
        now = ref_now()
        cutoff = now - timedelta(days=max(days_back, 30))
        q = session.query(
            Incident.npa,
            func.max(Incident.date_reported).label("latest"),
        ).filter(Incident.npa.isnot(None), Incident.date_reported >= cutoff)
        if nibrs_code:
            q = q.filter(Incident.nibrs_code == nibrs_code)
        rows = q.group_by(Incident.npa).all()
        scores = {}
        for r in rows:
            if r.latest:
                days_ago = (now - r.latest).days
                scores[r.npa] = round(max(0, 100 - days_ago * 10), 1)
        return scores
    finally:
        session.close()


SIGNALS = ("anomaly", "cluster", "repeat", "disorder_311", "recency")


def compute_risk_scores(nibrs_code=None, days_back=90):
    """Areas ranked by expected incidents next week, each with the signals that explain it.

    The rank comes from the area forecast alone because that is what the
    accuracy record shows predicts where incidents land. The other signals
    describe what is going on in an area; they do not move its rank.
    """
    cache_key = f"risk_scores_expected_v2_{nibrs_code or 'all'}_{days_back}"

    def build():
        from app.analysis.area_forecast import forecast_areas, forecast_types
        forecast = forecast_areas(nibrs_code=nibrs_code)
        types = {} if nibrs_code else forecast_types()
        signals = {
            "anomaly": _anomaly_scores(nibrs_code=nibrs_code, days_back=min(days_back, 14)),
            "cluster": _cluster_scores(nibrs_code=nibrs_code, days_back=days_back),
            "repeat": _repeat_scores(days_back=days_back, nibrs_code=nibrs_code),
            "disorder_311": {} if nibrs_code else _311_scores(days_back=days_back),
            "recency": _recency_scores(nibrs_code=nibrs_code, days_back=days_back),
        }
        centers = {str(k): v for k, v in _get_npa_centers().items()}
        signals = {name: {str(k): v for k, v in scores.items()} for name, scores in signals.items()}
        # Uptown sees about three times the next area, so scale to the runner-up and
        # take a square root; otherwise one area is red and every other looks the same.
        ranked = sorted((f["expected"] for f in forecast.values()), reverse=True)
        cap = (ranked[1] if len(ranked) > 1 else ranked[0] if ranked else 0) or 1

        results = []
        for npa, f in forecast.items():
            center = centers.get(npa)
            if not center or f["expected"] < 0.5:
                continue
            components = {name: signals[name].get(npa, 0) for name in SIGNALS}
            top_factor = max(components, key=components.get)
            score = round(min(100.0, (f["expected"] / cap) ** 0.5 * 100), 1)
            results.append({
                "npa": npa,
                "risk_score": score,
                "expected_week": f["expected"],
                "normal_week": f["normal"],
                "vs_normal_pct": f["vs_normal_pct"],
                "running_hot": f["running_hot"],
                "by_type": {g: t["areas"][npa] for g, t in types.items() if t["areas"].get(npa, 0) >= 0.05},
                "components": components,
                "top_factor": top_factor,
                "latitude": center[0],
                "longitude": center[1],
                "narrative": _natural_language(f, components),
            })

        results.sort(key=lambda r: r["expected_week"], reverse=True)
        return results, {"results": results, "n_npas": len(results)}

    results, meta = get_or_train(cache_key, build, max_age_hours=1)
    return meta.get("results", results) if isinstance(results, list) else results


def _risk_level(score):
    if score >= 75:
        return "CRITICAL"
    if score >= 50:
        return "HIGH"
    if score >= 25:
        return "ELEVATED"
    return "LOW"


def _natural_language(forecast, components):
    expected = forecast["expected"]
    count = f"about {round(expected)}" if expected >= 1.5 else "about 1"
    text = f"Expect {count} incident{'s' if expected >= 1.5 else ''} next week"
    pct = forecast["vs_normal_pct"]
    if pct is None:
        text += "."
    elif pct >= 15:
        text += f"; the last four weeks ran {pct}% above this area's normal."
    elif pct <= -15:
        text += f"; the last four weeks ran {-pct}% below this area's normal."
    else:
        text += ", in line with this area's normal."

    phrases = {
        "anomaly": "an unusual one-day spike in the last two weeks",
        "cluster": "a new cluster of incidents nearby",
        "repeat": "addresses with repeated incidents",
        "disorder_311": "a high number of 311 disorder complaints",
    }
    active = [phrases[k] for k, v in sorted(components.items(), key=lambda kv: -kv[1]) if v >= 50 and k in phrases][:2]
    if active:
        text += " Also here: " + " and ".join(active) + "."
    return text


def explain_npa_risk(npa):
    scores = compute_risk_scores()
    for s in scores:
        if s["npa"] == npa:
            components = s["components"]
            explanations = []
            for k, v in sorted(components.items(), key=lambda x: -x[1]):
                if v > 10:
                    label = {
                                                "anomaly": "Statistical anomaly detected",
                        "cluster": "Emerging crime cluster nearby",
                        "repeat": "Repeat victimization hotspots",
                        "disorder_311": "High 311 disorder complaints",
                        "recency": "Very recent incidents",
                    }.get(k, k)
                    explanations.append({"factor": k, "label": label, "score": v})

            return {
                "npa": npa,
                "risk_score": s["risk_score"],
                "risk_level": _risk_level(s["risk_score"]),
                "top_factor": s["top_factor"],
                "latitude": s["latitude"],
                "longitude": s["longitude"],
                "explanations": explanations,
                "narrative": s.get("narrative"),
            }
    return {"npa": npa, "risk_score": 0, "risk_level": "LOW", "explanations": [], "narrative": "No data available for this NPA.", "error": "NPA not found"}
