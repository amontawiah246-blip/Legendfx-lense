"""
research_brain/quality_engine.py
==================================
RESEARCH QUALITY SCORE

Not every historical case is equally trustworthy evidence. Two cases with
identical fingerprints shouldn't count equally in a report if one has a
complete recorded candle path, verified exit, and clean execution, while
the other has gaps or anomalies. This module scores each RESOLVED case on
data quality (0-100) so report_generator / hierarchical_search can down-
weight noisy cases rather than treat all history as equally reliable.

This module never judges TRADE quality (was it a good trade?) — that's
reflection_engine's job. It only judges RESEARCH-DATA quality (can this
case be trusted as evidence?).

Scoring factors (each contributes independently, summed and capped 0-100):
  - completeness_pct        : what fraction of the fingerprint's ~129
                               tracked fields were actually populated
                               (not None) at capture time
  - has_clean_execution     : no anomaly flags raised (see below)
  - has_verified_outcome    : outcome is WIN/LOSS/BREAKEVEN, not still
                               OPEN or an ambiguous status
  - has_candle_path         : a real observed candle_path was recorded at
                               resolution (needed for counterfactual /
                               replay research — cases without it are
                               weaker evidence for execution-timing
                               questions specifically)

Anomaly flags (each present flag subtracts from the score rather than
zeroing it out — one issue shouldn't discard an otherwise-good case):
  - MISSING_MFE_MAE         : mfe_r/mae_r not recorded on a resolved case
  - ZERO_HOLDING_TIME       : holding_minutes is 0 or missing on a
                               resolved case (likely a logging gap, not
                               an instant trade)
  - SPREAD_ANOMALY          : entry_price recorded outside the
                               [entry_low, entry_high] thesis band, which
                               usually means execution slippage wasn't
                               reconciled with the original zone
"""

import json
import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db

# Weight given to each factor out of 100 total.
_COMPLETENESS_WEIGHT = 40.0
_CLEAN_EXECUTION_WEIGHT = 20.0
_VERIFIED_OUTCOME_WEIGHT = 25.0
_CANDLE_PATH_WEIGHT = 15.0

_ANOMALY_PENALTY = 8.0  # per flag, subtracted after the base score


def _log(context: str, exc: Exception) -> None:
    print(f"[quality_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _compute_completeness_pct(feature_vector: Dict[str, Any]) -> float:
    if not feature_vector:
        return 0.0
    populated = sum(1 for v in feature_vector.values() if v is not None)
    total = len(feature_vector)
    if total == 0:
        return 0.0
    return round((populated / total) * 100.0, 1)


def _detect_anomalies(case: Dict[str, Any], observation: Optional[Dict[str, Any]]) -> List[str]:
    flags: List[str] = []
    resolved = case.get("status") == "RESOLVED"

    if resolved:
        if observation is None or observation.get("mfe_r") is None or observation.get("mae_r") is None:
            flags.append("MISSING_MFE_MAE")

        holding = (observation or {}).get("holding_minutes")
        if not holding:
            flags.append("ZERO_HOLDING_TIME")

        entry_price = (observation or {}).get("entry_price")
        entry_low, entry_high = case.get("entry_low"), case.get("entry_high")
        if entry_price is not None and entry_low is not None and entry_high is not None:
            try:
                ep, lo, hi = float(entry_price), float(entry_low), float(entry_high)
                lo, hi = min(lo, hi), max(lo, hi)
                if ep < lo or ep > hi:
                    flags.append("SPREAD_ANOMALY")
            except (TypeError, ValueError):
                pass

    return flags


def score_case(case_id: int) -> Dict[str, Any]:
    """Compute and persist the quality score for one case. Call this once
    a case reaches RESOLVED (from orchestrator.resolve_and_learn) — an
    OPEN case's quality can't be fully assessed yet (no observation data
    exists), so this returns a partial, non-persisted completeness-only
    estimate for OPEN cases rather than writing a misleading final score.
    """
    conn = None
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()

        c.execute("SELECT * FROM research_cases WHERE id=?", (case_id,))
        case_row = c.fetchone()
        if not case_row:
            conn.close()
            return {"status": "CASE_NOT_FOUND", "case_id": case_id}
        case = dict(case_row)

        c.execute("SELECT feature_vector_json FROM market_snapshots WHERE case_id=?", (case_id,))
        snap_row = c.fetchone()
        try:
            feature_vector = json.loads(snap_row["feature_vector_json"]) if snap_row and snap_row["feature_vector_json"] else {}
        except Exception:
            feature_vector = {}

        c.execute("SELECT * FROM market_observations WHERE case_id=?", (case_id,))
        obs_row = c.fetchone()
        observation = dict(obs_row) if obs_row else None

        completeness_pct = _compute_completeness_pct(feature_vector)
        has_verified_outcome = case.get("status") == "RESOLVED" and case.get("outcome") in ("WIN", "LOSS", "BREAKEVEN")
        has_candle_path = bool(observation and observation.get("candle_path_json") and observation["candle_path_json"] not in ("null", "[]"))
        anomalies = _detect_anomalies(case, observation)
        has_clean_execution = len(anomalies) == 0

        score = (
            (completeness_pct / 100.0) * _COMPLETENESS_WEIGHT
            + (_CLEAN_EXECUTION_WEIGHT if has_clean_execution else 0.0)
            + (_VERIFIED_OUTCOME_WEIGHT if has_verified_outcome else 0.0)
            + (_CANDLE_PATH_WEIGHT if has_candle_path else 0.0)
        )
        score -= _ANOMALY_PENALTY * len(anomalies)
        score = max(0.0, min(100.0, round(score, 1)))

        result = {
            "status": "OK",
            "case_id": case_id,
            "quality_score": score,
            "completeness_pct": completeness_pct,
            "has_clean_execution": has_clean_execution,
            "has_verified_outcome": has_verified_outcome,
            "has_candle_path": has_candle_path,
            "missing_fields_count": sum(1 for v in feature_vector.values() if v is None) if feature_vector else None,
            "anomaly_flags": anomalies,
        }

        # Only persist once the case is actually resolved — an OPEN case's
        # score is inherently provisional and shouldn't be written as if final.
        if case.get("status") == "RESOLVED":
            ts = db.now_iso()
            c.execute(
                """INSERT INTO case_quality
                   (case_id, updated_at, quality_score, completeness_pct, has_clean_execution,
                    has_verified_outcome, has_candle_path, missing_fields_count, anomaly_flags_json)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(case_id) DO UPDATE SET
                     updated_at=excluded.updated_at, quality_score=excluded.quality_score,
                     completeness_pct=excluded.completeness_pct, has_clean_execution=excluded.has_clean_execution,
                     has_verified_outcome=excluded.has_verified_outcome, has_candle_path=excluded.has_candle_path,
                     missing_fields_count=excluded.missing_fields_count, anomaly_flags_json=excluded.anomaly_flags_json""",
                (
                    case_id, ts, score, completeness_pct, int(has_clean_execution),
                    int(has_verified_outcome), int(has_candle_path),
                    result["missing_fields_count"], json.dumps(anomalies),
                ),
            )
            conn.commit()

        conn.close()
        return result
    except Exception as e:
        _log(f"score_case(case_id={case_id})", e)
        try:
            if conn:
                conn.close()
        except Exception:
            pass
        return {"status": "ERROR", "case_id": case_id, "error": str(e)}


def get_quality(case_id: int) -> Optional[Dict[str, Any]]:
    """Read the persisted quality score for a resolved case, without
    recomputing it."""
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM case_quality WHERE case_id=?", (case_id,))
        row = c.fetchone()
        conn.close()
        if not row:
            return None
        d = dict(row)
        try:
            d["anomaly_flags"] = json.loads(d.pop("anomaly_flags_json") or "[]")
        except Exception:
            d["anomaly_flags"] = []
        return d
    except Exception as e:
        _log(f"get_quality(case_id={case_id})", e)
        return None


def get_quality_map(case_ids: List[int]) -> Dict[int, float]:
    """Batch fetch quality_score only, keyed by case_id — the shape
    report_generator / hierarchical_search actually want for weighting a
    list of similar cases, without pulling the full breakdown for each."""
    if not case_ids:
        return {}
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        placeholders = ",".join("?" for _ in case_ids)
        c.execute(f"SELECT case_id, quality_score FROM case_quality WHERE case_id IN ({placeholders})", case_ids)
        rows = c.fetchall()
        conn.close()
        return {r["case_id"]: r["quality_score"] for r in rows}
    except Exception as e:
        _log("get_quality_map", e)
        return {}


def weight_cases_by_quality(cases: List[Dict[str, Any]], case_id_field: str = "case_id",
                             default_quality: float = 60.0) -> List[Dict[str, Any]]:
    """Given a list of case dicts (e.g. similarity search results), attach
    a `quality_score` and `quality_weighted_similarity_pct` (only added if
    the case already carries a similarity/vector_similarity_pct field) to
    each — never mutates ranking order itself, just annotates, so callers
    decide whether/how to use the weighting."""
    ids = [c.get(case_id_field) for c in cases if c.get(case_id_field) is not None]
    quality_map = get_quality_map(ids)

    out = []
    for c in cases:
        c = dict(c)
        cid = c.get(case_id_field)
        q = quality_map.get(cid, default_quality)
        c["quality_score"] = q
        sim_field = "vector_similarity_pct" if "vector_similarity_pct" in c else ("score" if "score" in c else None)
        if sim_field:
            c["quality_weighted_similarity_pct"] = round(c[sim_field] * (q / 100.0), 1)
        out.append(c)
    return out
