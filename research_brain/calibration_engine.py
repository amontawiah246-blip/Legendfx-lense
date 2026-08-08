"""
research_brain/calibration_engine.py
======================================
CONFIDENCE CALIBRATION BRAIN

Continually asks: "When I predicted X% confidence, what actually
happened?" Buckets every resolved case by its predicted win probability
(win_probability_pct, already captured on research_cases at signal time)
into 10-point bands, and tracks the REAL win rate within each band.

    Predicted Confidence | Actual Win Rate
    50-59%                | 54%
    60-69%                | 66%
    70-79%                | 75%
    80-89%                | 83%
    90-100%               | 91%

If a band's actual win rate drifts far from its predicted band, that is
reported as a calibration warning — never silently corrected. This brain
does not change the confidence score, the verdict, or anything upstream;
it only measures whether the confidence model is honest, and reports
that measurement as evidence for Qwen/Gemini to weigh.
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db

MIN_BUCKET_SAMPLE_SIZE = 10
# Drift beyond this many percentage points between the bucket's own
# predicted range and its observed win rate is flagged as miscalibrated.
DRIFT_WARNING_THRESHOLD_PCT = 10.0

BUCKETS = [
    (0, 49.999, "0-49%"),
    (50, 59.999, "50-59%"),
    (60, 69.999, "60-69%"),
    (70, 79.999, "70-79%"),
    (80, 89.999, "80-89%"),
    (90, 100.0, "90-100%"),
]


def _log(context: str, exc: Exception) -> None:
    print(f"[calibration_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _bucket_for(pct: Optional[float]) -> Optional[str]:
    if pct is None:
        return None
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        return None
    for lo, hi, label in BUCKETS:
        if lo <= pct <= hi:
            return label
    return None


def _bucket_midpoint(label: str) -> Optional[float]:
    for lo, hi, lbl in BUCKETS:
        if lbl == label:
            return (lo + min(hi, 100.0)) / 2.0
    return None


def get_calibration_report(asset: Optional[str] = None, lookback: int = 5000) -> Dict[str, Any]:
    """Compute the full predicted-confidence-vs-actual-win-rate table.
    Scoped to one asset if given, else calibration across the whole
    Research Brain (useful once enough history exists to say something
    about the confidence model in general, independent of any one asset).
    """
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        if asset:
            c.execute(
                """SELECT win_probability_pct, outcome FROM research_cases
                   WHERE asset=? AND status='RESOLVED'
                   AND outcome IN ('WIN_TP1','WIN_TP2','WIN_TP3','LOSS')
                   AND win_probability_pct IS NOT NULL
                   ORDER BY created_at DESC LIMIT ?""",
                (asset, lookback),
            )
        else:
            c.execute(
                """SELECT win_probability_pct, outcome FROM research_cases
                   WHERE status='RESOLVED'
                   AND outcome IN ('WIN_TP1','WIN_TP2','WIN_TP3','LOSS')
                   AND win_probability_pct IS NOT NULL
                   ORDER BY created_at DESC LIMIT ?""",
                (lookback,),
            )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()

        buckets: Dict[str, Dict[str, int]] = {label: {"wins": 0, "total": 0} for _, _, label in BUCKETS}
        for r in rows:
            label = _bucket_for(r["win_probability_pct"])
            if not label:
                continue
            buckets[label]["total"] += 1
            if (r["outcome"] or "").startswith("WIN"):
                buckets[label]["wins"] += 1

        table: List[Dict[str, Any]] = []
        warnings: List[str] = []
        for lo, hi, label in BUCKETS:
            stats = buckets[label]
            if stats["total"] == 0:
                table.append({
                    "predicted_confidence_band": label,
                    "sample_size": 0,
                    "actual_win_rate_pct": None,
                    "status": "NOT_YET_OBSERVED",
                })
                continue
            actual = round((stats["wins"] / stats["total"]) * 100.0, 1)
            status = "OK" if stats["total"] >= MIN_BUCKET_SAMPLE_SIZE else "INSUFFICIENT_DATA"
            midpoint = _bucket_midpoint(label)
            drift = round(actual - midpoint, 1) if midpoint is not None else None
            miscalibrated = (
                status == "OK" and drift is not None and abs(drift) >= DRIFT_WARNING_THRESHOLD_PCT
            )
            if miscalibrated:
                direction = "overconfident" if drift < 0 else "underconfident"
                warnings.append(
                    f"Band {label}: predicted ~{midpoint:.0f}% but actual win rate is {actual}% "
                    f"(n={stats['total']}) — the model appears {direction} in this band."
                )
            table.append({
                "predicted_confidence_band": label,
                "sample_size": stats["total"],
                "actual_win_rate_pct": actual,
                "drift_pct_points": drift,
                "status": status,
                "miscalibrated": miscalibrated,
            })

        total_cases = sum(b["total"] for b in buckets.values())
        return {
            "status": "OK" if total_cases > 0 else "NO_DATA",
            "asset": asset or "ALL_ASSETS",
            "total_cases_considered": total_cases,
            "calibration_table": table,
            "calibration_warnings": warnings,
            "is_well_calibrated": total_cases > 0 and len(warnings) == 0,
        }
    except Exception as e:
        _log(f"get_calibration_report(asset={asset})", e)
        return {
            "status": "ERROR", "asset": asset or "ALL_ASSETS",
            "total_cases_considered": 0, "calibration_table": [], "calibration_warnings": [],
        }


def get_calibrated_confidence_note(asset: str, predicted_confidence_pct: Optional[float]) -> Dict[str, Any]:
    """Convenience lookup used by the orchestrator: given the CURRENT
    signal's predicted confidence, report what history says actually
    happens at that confidence level for this asset. This is advisory
    text only — it never adjusts the number itself.
    """
    if predicted_confidence_pct is None:
        return {"status": "UNKNOWN_CONFIDENCE", "note": "No predicted confidence provided."}
    label = _bucket_for(predicted_confidence_pct)
    if not label:
        return {"status": "UNKNOWN_CONFIDENCE", "note": "Predicted confidence out of range."}

    report = get_calibration_report(asset=asset)
    match = next((row for row in report.get("calibration_table", []) if row["predicted_confidence_band"] == label), None)
    if not match or match["status"] != "OK":
        return {
            "status": "INSUFFICIENT_DATA",
            "predicted_confidence_band": label,
            "note": f"Not enough resolved history in the {label} confidence band yet to calibrate against.",
        }
    return {
        "status": "OK",
        "predicted_confidence_band": label,
        "historical_actual_win_rate_pct": match["actual_win_rate_pct"],
        "sample_size": match["sample_size"],
        "miscalibrated": match["miscalibrated"],
        "note": (
            f"History shows {label} confidence signals for this asset actually won "
            f"{match['actual_win_rate_pct']}% of the time (n={match['sample_size']})."
        ),
    }
