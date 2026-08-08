"""
research_brain/report_generator.py
===================================
Assembles the final, compact "Historical Evidence Package" that gets
handed to Qwen. This is deterministic Python, not AI — it selects only the
most relevant historical cases (top N, not thousands), aggregates
statistics, and structures everything so Qwen's job is purely
interpretation, never database searching.

This module also archives the evidence package (research_reports table)
so every Gemini decision can be traced back to the exact historical
context it was given — the spec's "complete auditability" requirement.
"""

import sys
import traceback
from typing import Any, Dict, Optional

from . import db


def _log(context: str, exc: Exception) -> None:
    print(f"[report_generator] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def build_evidence_package(
    asset: str,
    similarity_result: Dict[str, Any],
    pattern_stats: Dict[str, Any],
    execution_research: Dict[str, Any],
    regime_stats: Dict[str, Any],
    statistics: Dict[str, Any],
    repeated_mistakes: Dict[str, Any],
    recent_lessons: Dict[str, Any],
    forecast_accuracy: Dict[str, Any],
    recent_stories: list,
    calibration_note: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Combine every sub-brain's output into one compact package. Every
    field explicitly carries its own status so nothing here is ever
    silently mistaken for a confident number when data is thin.
    """
    total_cases = similarity_result.get("total_historical_cases", 0)
    similar_n = similarity_result.get("similar_cases_found", 0)

    confidence = "LOW"
    if total_cases >= 200 and similar_n >= 20:
        confidence = "HIGH"
    elif total_cases >= 50 and similar_n >= 8:
        confidence = "MEDIUM"

    # A miscalibrated confidence band is itself evidence that the
    # historical read should be trusted less right now, even if the
    # sample size looks large — downgrade one notch rather than silently
    # keeping a HIGH/MEDIUM confidence label.
    if calibration_note and calibration_note.get("miscalibrated"):
        confidence = "MEDIUM" if confidence == "HIGH" else "LOW"

    recommendation = "INSUFFICIENT HISTORY FOR A RECOMMENDATION"
    if execution_research.get("status") == "OK":
        playbook = execution_research.get("best_historical_playbook")
        if playbook == "WAIT_FOR_PULLBACK":
            recommendation = "History favors patience before execution."
        elif playbook == "IMMEDIATE_ENTRY":
            recommendation = "History favors immediate execution over waiting."

    return {
        "asset": asset,
        "historical_database": {
            "total_completed_cases": total_cases,
        },
        "similar_cases": {
            "count": similar_n,
            "average_similarity_pct": similarity_result.get("average_similarity"),
            "win_rate_pct": similarity_result.get("win_rate_pct_of_top_matches"),
            "sample_size_for_win_rate": similarity_result.get("sample_size_for_win_rate"),
            "top_examples": recent_stories,
        },
        "pattern_statistics": pattern_stats,
        "execution_research": execution_research,
        "regime_statistics": regime_stats,
        "aggregate_statistics": statistics,
        "repeated_mistakes": repeated_mistakes.get("repeated_mistakes", []),
        "recent_lessons": recent_lessons.get("lessons", [])[:3],
        "forecast_accuracy": forecast_accuracy,
        "historical_recommendation": recommendation,
        "confidence_in_historical_evidence": confidence,
    }


def archive_report(case_id: int, evidence_package: Dict[str, Any], qwen_report_text: Optional[str] = None, model_used: Optional[str] = None) -> bool:
    try:
        db.init_db()
        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()
        import json as _json
        c.execute(
            """INSERT INTO research_reports (case_id, created_at, evidence_package_json, qwen_report_text, model_used)
               VALUES (?,?,?,?,?)
               ON CONFLICT(case_id) DO UPDATE SET
                 evidence_package_json=excluded.evidence_package_json,
                 qwen_report_text=excluded.qwen_report_text,
                 model_used=excluded.model_used
            """,
            (case_id, ts, _json.dumps(evidence_package, default=str), qwen_report_text, model_used),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"archive_report(case_id={case_id})", e)
        try:
            conn.close()
        except Exception:
            pass
        return False
