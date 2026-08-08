"""
research_brain/similarity_engine.py
====================================
BRAIN 3 — Similarity Search Engine

Finds historically similar setups by comparing feature vectors — never by
price level alone (a price-only match is meaningless once you're comparing
across weeks, months or years of different market levels).

Search dimensions (whichever are present in both cases): trend, regime,
session, structure signals (sweep/inducement/polarity-flip), zone
confluence, LTF confirmation type, and confluence/win-probability bucket.

Weighting is ADAPTIVE (Research Layer 6 — see adaptive_weights.py):
which of these dimensions matters most depends on the current regime. A
liquidity sweep is far more diagnostic in a ranging market than a trending
one; trend alignment matters far more when trending than ranging. If no
weight_profile is supplied, the original fixed weight table is used, so
every existing caller keeps working exactly as before.

Returns a similarity score (0-100) and the closest matching resolved cases,
so memory_engine / pattern_engine / execution_engine can build statistics
from a relevant subset instead of the entire history.
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db
from . import memory_engine
from . import adaptive_weights


def _log(context: str, exc: Exception) -> None:
    print(f"[similarity_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


# Backward-compatible aliases — these are exactly adaptive_weights.DEFAULT_PROFILE's
# tables, kept as module-level names so any external code that imported
# these directly (unlikely, but this module predates adaptive_weights.py)
# still finds them.
_CATEGORICAL_WEIGHTS = adaptive_weights.DEFAULT_PROFILE["categorical"]
_BOOLEAN_WEIGHTS = adaptive_weights.DEFAULT_PROFILE["boolean"]
_NUMERIC_WEIGHTS = adaptive_weights.DEFAULT_PROFILE["numeric"]


def _numeric_closeness(a: Optional[float], b: Optional[float], tolerance: float) -> Optional[float]:
    if a is None or b is None:
        return None
    try:
        diff = abs(float(a) - float(b))
    except (TypeError, ValueError):
        return None
    if tolerance <= 0:
        return 100.0 if diff == 0 else 0.0
    closeness = max(0.0, 1.0 - (diff / tolerance))
    return closeness * 100.0


def score_similarity(
    vec_a: Dict[str, Any], vec_b: Dict[str, Any],
    weight_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compare two feature vectors. Returns {'score': 0-100, 'matched_on': [...],
    'unknown_fields': [...]} — fields missing from EITHER vector are excluded
    from the score entirely (never treated as a mismatch, never guessed).

    weight_profile, if given, should be a dict shaped like
    adaptive_weights.DEFAULT_PROFILE ({'categorical': {...}, 'boolean':
    {...}, 'numeric': {...}}) — see adaptive_weights.get_weight_profile
    for how the current regime picks one. Defaults to the original fixed
    weight table when not supplied, so old callers are unaffected.
    """
    profile = weight_profile or adaptive_weights.DEFAULT_PROFILE
    categorical_weights = profile.get("categorical", _CATEGORICAL_WEIGHTS)
    boolean_weights = profile.get("boolean", _BOOLEAN_WEIGHTS)
    numeric_weights = profile.get("numeric", _NUMERIC_WEIGHTS)

    total_weight = 0.0
    earned_weight = 0.0
    matched_on: List[str] = []
    unknown_fields: List[str] = []

    for field, weight in categorical_weights.items():
        a, b = vec_a.get(field), vec_b.get(field)
        if a is None or b is None:
            unknown_fields.append(field)
            continue
        total_weight += weight
        if a == b:
            earned_weight += weight
            matched_on.append(field)

    for field, weight in boolean_weights.items():
        a, b = vec_a.get(field), vec_b.get(field)
        if a is None or b is None:
            unknown_fields.append(field)
            continue
        total_weight += weight
        if bool(a) == bool(b):
            earned_weight += weight
            matched_on.append(field)

    for field, (tolerance, weight) in numeric_weights.items():
        a, b = vec_a.get(field), vec_b.get(field)
        closeness = _numeric_closeness(a, b, tolerance)
        if closeness is None:
            unknown_fields.append(field)
            continue
        total_weight += weight
        earned_weight += weight * (closeness / 100.0)
        if closeness >= 70:
            matched_on.append(field)

    if total_weight == 0:
        return {"score": 0.0, "matched_on": [], "unknown_fields": unknown_fields, "insufficient_basis": True}

    score = round((earned_weight / total_weight) * 100.0, 1)
    return {"score": score, "matched_on": matched_on, "unknown_fields": unknown_fields, "insufficient_basis": False}


def find_similar_cases(
    asset: str,
    feature_vector: Dict[str, Any],
    min_similarity: float = 60.0,
    top_n: int = 20,
    resolved_only: bool = True,
    weight_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Search this asset's resolved history for the most similar cases to
    the current feature vector. Returns a compact result — NEVER the raw
    case list beyond top_n — so downstream consumers (Qwen, statistics)
    never have to deal with unbounded data. weight_profile, if given,
    adapts which fields matter most (see adaptive_weights.py).
    """
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        status_clause = "AND rc.status='RESOLVED'" if resolved_only else ""
        c.execute(
            f"""SELECT rc.id, rc.outcome, rc.direction, rc.created_at, ms.feature_vector_json
                FROM research_cases rc
                JOIN market_snapshots ms ON ms.case_id = rc.id
                WHERE rc.asset=? {status_clause}
                ORDER BY rc.created_at DESC
                LIMIT 5000""",
            (asset,),
        )
        rows = c.fetchall()
        conn.close()

        total_cases = len(rows)
        scored = []
        import json as _json
        for row in rows:
            try:
                other_vec = _json.loads(row["feature_vector_json"] or "{}")
            except Exception:
                continue
            result = score_similarity(feature_vector, other_vec, weight_profile=weight_profile)
            if result["insufficient_basis"]:
                continue
            if result["score"] >= min_similarity:
                scored.append({
                    "case_id": row["id"],
                    "outcome": row["outcome"],
                    "direction": row["direction"],
                    "created_at": row["created_at"],
                    "similarity": result["score"],
                    "matched_on": result["matched_on"],
                })

        scored.sort(key=lambda x: x["similarity"], reverse=True)
        top = scored[:top_n]

        if not top:
            return {
                "status": "INSUFFICIENT_DATA" if total_cases < 10 else "NO_SIMILAR_CASES_FOUND",
                "total_historical_cases": total_cases,
                "similar_cases_found": 0,
                "top_cases": [],
                "average_similarity": None,
            }

        wins = sum(1 for t in top if (t["outcome"] or "").startswith("WIN"))
        losses = sum(1 for t in top if t["outcome"] == "LOSS")
        decided = wins + losses
        win_rate_pct = round((wins / decided) * 100.0, 1) if decided > 0 else None

        return {
            "status": "OK",
            "total_historical_cases": total_cases,
            "similar_cases_found": len(scored),
            "top_cases": top,
            "average_similarity": round(sum(t["similarity"] for t in top) / len(top), 1),
            "win_rate_pct_of_top_matches": win_rate_pct,
            "sample_size_for_win_rate": decided,
        }
    except Exception as e:
        _log(f"find_similar_cases(asset={asset})", e)
        return {
            "status": "ERROR",
            "total_historical_cases": 0,
            "similar_cases_found": 0,
            "top_cases": [],
            "average_similarity": None,
        }
