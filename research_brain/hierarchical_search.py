"""
research_brain/hierarchical_search.py
========================================
HIERARCHICAL SEARCH

The single biggest improvement to similarity_engine: instead of scoring
every resolved case in an asset's history against the current market,
funnel down through a fixed hierarchy of exact-match categorical filters
FIRST, and only run per-field similarity scoring against whatever remains
in the narrowest non-empty rung:

    Asset -> Mode -> Session -> Regime -> Direction -> Pattern -> similarity score

Each rung is a plain SQL WHERE clause (all indexed columns — see
idx_cases_hierarchy in db.py), so this is cheap even at huge history
sizes, and it collapses the noise problem similarity_engine has on its
own: without funneling, a "72% similar" match found across every regime
and session ever recorded is much weaker evidence than the same score
found only among Gold/Scalping/London/Trending/Bullish cases.

Falls back gracefully: if the narrowest rung has too few cases (below
`min_leaf_size`), it widens back out one level at a time rather than
returning nothing or forcing a match on too small a sample.
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db
from . import similarity_engine
from . import adaptive_weights

# The funnel, from broadest to narrowest — mirrors the example in the
# spec: Gold -> Scalping -> London -> Trending -> Bullish -> Sweep -> OB.
# "asset" is always the outermost filter (a Gold case is never compared
# against a EURUSD case); everything after it narrows progressively.
HIERARCHY_LEVELS = ["mode", "session", "regime", "direction", "pattern_key"]


def _log(context: str, exc: Exception) -> None:
    print(f"[hierarchical_search] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _count_at_level(asset: str, filters: Dict[str, Optional[str]], resolved_only: bool) -> int:
    conn = db.get_conn(row_factory=True)
    c = conn.cursor()
    clauses = ["asset=?"]
    params: List[Any] = [asset]
    for k, v in filters.items():
        if v is not None:
            clauses.append(f"{k}=?")
            params.append(v)
    if resolved_only:
        clauses.append("status='RESOLVED'")
    c.execute(f"SELECT COUNT(*) as n FROM research_cases WHERE {' AND '.join(clauses)}", params)
    n = c.fetchone()["n"]
    conn.close()
    return n


def find_funnel_level(
    asset: str,
    mode: Optional[str],
    session: Optional[str],
    regime: Optional[str],
    direction: Optional[str],
    pattern_key: Optional[str],
    min_leaf_size: int = 15,
    resolved_only: bool = True,
) -> Dict[str, Any]:
    """Walk the hierarchy from narrowest to broadest, returning the first
    (narrowest) level that has at least `min_leaf_size` resolved cases.
    Returns the filters actually used, how many cases matched, and which
    levels were progressively dropped (for transparency in the evidence
    package — this is exactly the kind of thing that must never be hidden
    from Qwen/Gemini, per the "complete auditability" requirement).
    """
    candidate_values = {
        "mode": mode,
        "session": session,
        "regime": regime,
        "direction": direction,
        "pattern_key": pattern_key,
    }

    try:
        # Start with the full funnel (all available levels applied), then
        # progressively drop the NARROWEST remaining level until we clear
        # min_leaf_size or run out of levels to drop.
        active_levels = [lvl for lvl in HIERARCHY_LEVELS if candidate_values.get(lvl) is not None]
        dropped_levels: List[str] = []

        while True:
            filters = {lvl: candidate_values[lvl] for lvl in active_levels}
            n = _count_at_level(asset, filters, resolved_only)
            if n >= min_leaf_size or not active_levels:
                return {
                    "status": "OK" if n > 0 else "NO_CASES_AT_ANY_LEVEL",
                    "funnel_path": ["asset"] + active_levels,
                    "filters_applied": filters,
                    "levels_dropped_for_sample_size": dropped_levels,
                    "case_count_at_level": n,
                }
            # Drop the narrowest active level (last in HIERARCHY_LEVELS order
            # among those still active) and widen the search by one rung.
            for lvl in reversed(HIERARCHY_LEVELS):
                if lvl in active_levels:
                    active_levels.remove(lvl)
                    dropped_levels.append(lvl)
                    break
    except Exception as e:
        _log(f"find_funnel_level(asset={asset})", e)
        return {
            "status": "ERROR",
            "funnel_path": ["asset"],
            "filters_applied": {},
            "levels_dropped_for_sample_size": [],
            "case_count_at_level": 0,
        }


def hierarchical_find_similar_cases(
    asset: str,
    mode: Optional[str],
    fingerprint_flat: Dict[str, Any],
    min_leaf_size: int = 15,
    min_similarity: float = 60.0,
    top_n: int = 20,
    resolved_only: bool = True,
    weight_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The full pipeline: funnel down through the category hierarchy to a
    manageable, relevant subset, THEN run similarity_engine's per-field
    scoring only within that subset. This is what orchestrator.py should
    call instead of similarity_engine.find_similar_cases directly.

    weight_profile (Research Layer 6 — Adaptive Weight Engine): if not
    supplied, this function picks one automatically from the current
    fingerprint's regime/volatility via adaptive_weights.get_weight_profile,
    so callers get sensible adaptive weighting without having to know
    about regime profiles themselves.
    """
    session = fingerprint_flat.get("session")
    regime = fingerprint_flat.get("regime")
    direction = fingerprint_flat.get("direction")
    pattern_key = fingerprint_flat.get("pattern_key")

    if weight_profile is None:
        weight_profile = adaptive_weights.get_weight_profile(
            regime=regime, vol_percentile=fingerprint_flat.get("vol_percentile"),
        )

    funnel = find_funnel_level(
        asset=asset, mode=mode, session=session, regime=regime,
        direction=direction, pattern_key=pattern_key,
        min_leaf_size=min_leaf_size, resolved_only=resolved_only,
    )

    if funnel["case_count_at_level"] == 0:
        return {
            "status": "INSUFFICIENT_DATA",
            "funnel": funnel,
            "total_historical_cases": 0,
            "similar_cases_found": 0,
            "top_cases": [],
            "average_similarity": None,
        }

    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        clauses = ["asset=?"]
        params: List[Any] = [asset]
        for k, v in funnel["filters_applied"].items():
            clauses.append(f"{k}=?")
            params.append(v)
        if resolved_only:
            clauses.append("status='RESOLVED'")
        c.execute(
            f"""SELECT rc.id, rc.outcome, rc.direction, rc.created_at, ms.feature_vector_json
                FROM research_cases rc
                JOIN market_snapshots ms ON ms.case_id = rc.id
                WHERE {' AND '.join(clauses)}
                ORDER BY rc.created_at DESC LIMIT 5000""",
            params,
        )
        rows = c.fetchall()
        conn.close()

        import json as _json
        scored = []
        for row in rows:
            try:
                other_vec = _json.loads(row["feature_vector_json"] or "{}")
            except Exception:
                continue
            result = similarity_engine.score_similarity(fingerprint_flat, other_vec, weight_profile=weight_profile)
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
                "status": "NO_SIMILAR_CASES_FOUND",
                "funnel": funnel,
                "total_historical_cases": funnel["case_count_at_level"],
                "similar_cases_found": 0,
                "top_cases": [],
                "average_similarity": None,
                "weight_profile_used": adaptive_weights.profile_name(weight_profile),
            }

        wins = sum(1 for t in top if (t["outcome"] or "").startswith("WIN"))
        losses = sum(1 for t in top if t["outcome"] == "LOSS")
        decided = wins + losses
        win_rate_pct = round((wins / decided) * 100.0, 1) if decided > 0 else None

        return {
            "status": "OK",
            "funnel": funnel,
            "total_historical_cases": funnel["case_count_at_level"],
            "similar_cases_found": len(scored),
            "top_cases": top,
            "average_similarity": round(sum(t["similarity"] for t in top) / len(top), 1),
            "weight_profile_used": adaptive_weights.profile_name(weight_profile),
            "win_rate_pct_of_top_matches": win_rate_pct,
            "sample_size_for_win_rate": decided,
        }
    except Exception as e:
        _log(f"hierarchical_find_similar_cases(asset={asset})", e)
        return {
            "status": "ERROR",
            "funnel": funnel,
            "total_historical_cases": 0,
            "similar_cases_found": 0,
            "top_cases": [],
            "average_similarity": None,
        }
