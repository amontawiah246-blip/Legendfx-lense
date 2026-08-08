"""
research_brain/expectation_engine.py
=====================================
BRAIN 10 — Expectation vs Reality Engine

Compares what the AI prediction layer (ai_predictions, captured at signal
time) expected against what market_observations actually recorded, and
measures forecasting accuracy. This is the framework the spec explicitly
says should exist from day one even though it can only fill in as more
resolved cases with recorded predictions accumulate — metrics simply stay
NULL/Unknown until there is enough evidence, which is a complete system
correctly describing its own current knowledge, not an incomplete one.
"""

import sys
import traceback
from typing import Any, Dict, Optional

from . import db


def _log(context: str, exc: Exception) -> None:
    print(f"[expectation_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _pct_accuracy(predicted: Optional[float], actual: Optional[float]) -> Optional[float]:
    if predicted is None or actual is None:
        return None
    if predicted == 0 and actual == 0:
        return 100.0
    denom = max(abs(predicted), abs(actual), 1e-9)
    error = abs(predicted - actual) / denom
    return round(max(0.0, 1.0 - error) * 100.0, 1)


def record_expectation_accuracy(case_id: int) -> Optional[Dict[str, Any]]:
    """Compute and persist prediction-vs-reality for one resolved case.
    Requires both an ai_predictions row and a market_observations row to
    exist — if either is missing, records Unknown rather than guessing.
    """
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM ai_predictions WHERE case_id=?", (case_id,))
        pred = c.fetchone()
        c.execute("SELECT * FROM market_observations WHERE case_id=?", (case_id,))
        obs = c.fetchone()
        conn.close()

        if not pred or not obs:
            return {
                "case_id": case_id,
                "status": "INSUFFICIENT_DATA",
                "note": "Missing prediction or observation record — cannot compare.",
            }

        pullback_acc = _pct_accuracy(pred["predicted_pullback_candles"], obs["pullback_candles"])
        tp1_acc = _pct_accuracy(pred["predicted_tp1_minutes"], obs["holding_minutes"])
        momentum_match = None
        if pred["predicted_momentum"] and obs["momentum_recovery"] is not None:
            momentum_match = (
                (pred["predicted_momentum"].upper() == "IMMEDIATE" and not obs["momentum_slowdown"]) or
                (pred["predicted_momentum"].upper() == "DELAYED" and obs["momentum_slowdown"] and obs["momentum_recovery"])
            )

        accuracies = [a for a in (pullback_acc, tp1_acc) if a is not None]
        overall_accuracy = round(sum(accuracies) / len(accuracies), 1) if accuracies else None

        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()
        c.execute(
            """INSERT INTO expectation_accuracy
               (case_id, created_at, pullback_candles_predicted, pullback_candles_actual,
                tp1_minutes_predicted, tp1_minutes_actual, momentum_predicted, momentum_actual,
                prediction_accuracy_pct)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(case_id) DO UPDATE SET
                 pullback_candles_predicted=excluded.pullback_candles_predicted,
                 pullback_candles_actual=excluded.pullback_candles_actual,
                 tp1_minutes_predicted=excluded.tp1_minutes_predicted,
                 tp1_minutes_actual=excluded.tp1_minutes_actual,
                 momentum_predicted=excluded.momentum_predicted,
                 momentum_actual=excluded.momentum_actual,
                 prediction_accuracy_pct=excluded.prediction_accuracy_pct
            """,
            (
                case_id, ts, pred["predicted_pullback_candles"], obs["pullback_candles"],
                pred["predicted_tp1_minutes"], obs["holding_minutes"],
                pred["predicted_momentum"],
                ("RECOVERED" if obs["momentum_recovery"] else ("SLOWED" if obs["momentum_slowdown"] else "STEADY")),
                overall_accuracy,
            ),
        )
        conn.commit()
        conn.close()

        return {
            "case_id": case_id,
            "status": "OK",
            "pullback_accuracy_pct": pullback_acc,
            "tp1_timing_accuracy_pct": tp1_acc,
            "momentum_prediction_matched": momentum_match,
            "overall_accuracy_pct": overall_accuracy,
        }
    except Exception as e:
        _log(f"record_expectation_accuracy(case_id={case_id})", e)
        return None


def get_forecast_accuracy(asset: str, lookback: int = 200) -> Dict[str, Any]:
    """Aggregate forecast accuracy across recent cases for this asset."""
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            """SELECT ea.prediction_accuracy_pct
               FROM expectation_accuracy ea
               JOIN research_cases rc ON rc.id = ea.case_id
               WHERE rc.asset=? AND ea.prediction_accuracy_pct IS NOT NULL
               ORDER BY rc.created_at DESC LIMIT ?""",
            (asset, lookback),
        )
        vals = [r["prediction_accuracy_pct"] for r in c.fetchall()]
        conn.close()
        if len(vals) < 5:
            return {"status": "INSUFFICIENT_DATA", "sample_size": len(vals), "average_accuracy_pct": None}
        return {
            "status": "OK",
            "sample_size": len(vals),
            "average_accuracy_pct": round(sum(vals) / len(vals), 1),
        }
    except Exception as e:
        _log(f"get_forecast_accuracy(asset={asset})", e)
        return {"status": "ERROR", "sample_size": 0, "average_accuracy_pct": None}
