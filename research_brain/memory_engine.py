"""
research_brain/memory_engine.py
================================
BRAIN 1 — Market Memory Engine

Purpose: never forget. This is the write path into the Research Brain.
Every time the Main Quant Engine produces a trading thesis (Get Signal is
pressed), this module captures:

  1. The complete market snapshot (Phase 1 — everything measurable)
  2. The AI's prediction / thought layer (Phase 2 — what we expect to happen)

and opens a permanent `research_cases` row that every other brain in this
package attaches to. Nothing is ever deleted from here — resolution
(memory_engine.resolve_case) only ever appends/updates, never removes.

This module does NOT vote, does NOT judge quality, does NOT compute
statistics. It is pure, disciplined data capture. Statistics and judgment
live in the other brains, which read what this module writes.
"""

import json
import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db
from . import fingerprint as fingerprint_module


def _log(context: str, exc: Exception) -> None:
    print(f"[memory_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _safe_json(obj: Any) -> str:
    """Best-effort JSON serialization. Never raises — a snapshot that can't
    be perfectly serialized should still be captured in whatever form it
    can be, rather than losing the whole case."""
    try:
        return json.dumps(obj, default=str)
    except Exception:
        try:
            return json.dumps(str(obj))
        except Exception:
            return "null"


def build_feature_vector(snapshot: Dict[str, Any], asset: str = "", mode: str = "",
                          direction: Optional[str] = None, pattern_key: Optional[str] = None) -> Dict[str, Any]:
    """Derive a feature vector for similarity comparison. This now delegates
    to fingerprint.build_fingerprint (see fingerprint.py) for the full
    40-60 property "market DNA", falling back to this function's original
    ~15-field vector only if the fingerprint builder is unavailable —
    kept so any external code still calling build_feature_vector directly
    continues to get a usable (if smaller) result.
    """
    try:
        fp = fingerprint_module.build_fingerprint(
            asset=asset, mode=mode, direction=direction, pattern_key=pattern_key,
            engine_summary=snapshot.get("_summary", snapshot) or {},
        )
        flat = fp.as_flat_dict()
        if flat:
            return flat
    except Exception as e:
        _log("build_feature_vector->fingerprint delegation", e)

    summary = snapshot.get("_summary", snapshot) or {}

    def g(*path, default=None):
        cur: Any = summary
        for p in path:
            if not isinstance(cur, dict):
                return default
            cur = cur.get(p)
        return cur if cur is not None else default

    return {
        "htf_trend": g("htf_trend"),
        "etf_trend": summary.get("etf_trend") or g("thesis_status") and None,
        "session": g("session", "session"),
        "regime": g("unified_market_state", "regime") or g("contextual_win_rate", "regime"),
        "confluence_score": g("win_probability", "confluence_score") or summary.get("confluence_score"),
        "win_probability_pct": g("win_probability", "win_pct"),
        "expected_value_r": g("trade_expectancy", "expected_value_r"),
        "wyckoff_aligned": g("wyckoff_aligned"),
        "sweep_displacement_detected": g("sweep_displacement_pattern", "pattern_detected"),
        "inducement_detected": g("inducement_pattern", "inducement_detected"),
        "htf_polarity_flip": g("htf_polarity_flip", "flip_detected"),
        "etf_polarity_flip": g("etf_polarity_flip", "flip_detected"),
        "pullback_stage": g("pullback_stage"),
        "zone_confluence_score": g("zone_confluence", "score"),
        "ltf_confirmation_type": g("ltf_confirmation", "confirmation_type"),
    }


def capture_case(
    asset: str,
    mode: str,
    direction: Optional[str],
    verdict: Optional[str],
    engine_summary: Dict[str, Any],
    thesis_id: Optional[int] = None,
    signal_id: Optional[int] = None,
    ai_prediction: Optional[Dict[str, Any]] = None,
    pattern_key: Optional[str] = None,
) -> Optional[int]:
    """Capture one complete research case: structured columns + full JSON
    snapshot + optional AI prediction layer. Returns the new case_id, or
    None if capture failed (logged, never raised — a Research Brain
    failure must never break the live signal flow that calls it).
    """
    try:
        db.init_db()
        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()

        wp = engine_summary.get("win_probability") or {}
        te = engine_summary.get("trade_expectancy") or {}
        active_thesis = engine_summary.get("active_thesis") or {}

        entry_low = active_thesis.get("entry_low")
        entry_high = active_thesis.get("entry_high")
        sl = active_thesis.get("sl")
        tp1 = active_thesis.get("tp1")
        tp2 = active_thesis.get("tp2")
        tp3 = active_thesis.get("tp3")

        # etf_trend: read from technical_evidence.etf_summary.trend, which is
        # what engine.py actually populates for the execution-timeframe
        # trend (previously this column was accidentally set to mode_label).
        etf_trend = (
            (engine_summary.get("technical_evidence") or {}).get("etf_summary", {}).get("trend")
            if isinstance(engine_summary.get("technical_evidence"), dict) else None
        )

        c.execute(
            """INSERT INTO research_cases
               (created_at, asset, mode, thesis_id, signal_id, direction, verdict,
                session, regime, htf_trend, etf_trend, pattern_key, confluence_score,
                win_probability_pct, expected_value_r, entry_low, entry_high,
                sl, tp1, tp2, tp3, atr, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ts, asset, mode, thesis_id, signal_id, direction, verdict,
                (engine_summary.get("session") or {}).get("session"),
                engine_summary.get("unified_market_state", {}).get("regime")
                    if isinstance(engine_summary.get("unified_market_state"), dict) else None,
                engine_summary.get("htf_trend"),
                etf_trend,
                pattern_key,
                wp.get("confluence_score") or engine_summary.get("confluence_score"),
                wp.get("win_pct"),
                te.get("expected_value_r"),
                entry_low, entry_high, sl, tp1, tp2, tp3,
                engine_summary.get("trigger_proximity", {}).get("atr")
                    if isinstance(engine_summary.get("trigger_proximity"), dict) else None,
                "OPEN",
            ),
        )
        case_id = c.lastrowid

        feature_vector = build_feature_vector(
            {"_summary": engine_summary}, asset=asset, mode=mode,
            direction=direction, pattern_key=pattern_key,
        )
        c.execute(
            """INSERT INTO market_snapshots (case_id, created_at, snapshot_json, feature_vector_json)
               VALUES (?,?,?,?)""",
            (case_id, ts, _safe_json(engine_summary), _safe_json(feature_vector)),
        )

        if ai_prediction:
            c.execute(
                """INSERT INTO ai_predictions
                   (case_id, created_at, predicted_direction, predicted_playbook,
                    predicted_pullback_candles, predicted_tp1_minutes, predicted_tp2_minutes,
                    predicted_holding_minutes, predicted_momentum, expected_risks_json,
                    narrative_reference)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    case_id, ts,
                    ai_prediction.get("predicted_direction"),
                    ai_prediction.get("predicted_playbook"),
                    ai_prediction.get("predicted_pullback_candles"),
                    ai_prediction.get("predicted_tp1_minutes"),
                    ai_prediction.get("predicted_tp2_minutes"),
                    ai_prediction.get("predicted_holding_minutes"),
                    ai_prediction.get("predicted_momentum"),
                    _safe_json(ai_prediction.get("expected_risks", [])),
                    ai_prediction.get("narrative_reference"),
                ),
            )

        conn.commit()
        conn.close()
        return case_id
    except Exception as e:
        _log(f"capture_case(asset={asset}, mode={mode})", e)
        try:
            conn.close()
        except Exception:
            pass
        return None


def resolve_case(
    case_id: int,
    outcome: str,
    observation: Optional[Dict[str, Any]] = None,
) -> bool:
    """Mark a case RESOLVED with its final outcome, and store the full
    market-observation record (Phase 3 — what actually happened). This is
    the point at which reflection_engine, statistics_engine, regime_engine,
    psychology_engine and expectation_engine all become able to learn from
    this case.
    """
    try:
        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()
        c.execute(
            "UPDATE research_cases SET status='RESOLVED', outcome=?, resolved_at=? WHERE id=?",
            (outcome, ts, case_id),
        )
        if observation:
            c.execute(
                """INSERT INTO market_observations
                   (case_id, updated_at, entry_price, exit_price, holding_minutes,
                    mfe_r, mae_r, pullback_depth_atr, pullback_candles,
                    pullback_duration_minutes, momentum_slowdown, momentum_recovery,
                    liquidity_sweep_observed, bos_observed, choch_observed,
                    execution_delay_minutes, trend_continuation, trend_failure,
                    vwap_distance_atr, story_json, candle_path_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(case_id) DO UPDATE SET
                     updated_at=excluded.updated_at, exit_price=excluded.exit_price,
                     holding_minutes=excluded.holding_minutes, mfe_r=excluded.mfe_r,
                     mae_r=excluded.mae_r, pullback_depth_atr=excluded.pullback_depth_atr,
                     pullback_candles=excluded.pullback_candles,
                     pullback_duration_minutes=excluded.pullback_duration_minutes,
                     momentum_slowdown=excluded.momentum_slowdown,
                     momentum_recovery=excluded.momentum_recovery,
                     liquidity_sweep_observed=excluded.liquidity_sweep_observed,
                     bos_observed=excluded.bos_observed, choch_observed=excluded.choch_observed,
                     execution_delay_minutes=excluded.execution_delay_minutes,
                     trend_continuation=excluded.trend_continuation,
                     trend_failure=excluded.trend_failure,
                     vwap_distance_atr=excluded.vwap_distance_atr, story_json=excluded.story_json,
                     candle_path_json=excluded.candle_path_json
                """,
                (
                    case_id, ts,
                    observation.get("entry_price"), observation.get("exit_price"),
                    observation.get("holding_minutes"), observation.get("mfe_r"),
                    observation.get("mae_r"), observation.get("pullback_depth_atr"),
                    observation.get("pullback_candles"), observation.get("pullback_duration_minutes"),
                    int(bool(observation.get("momentum_slowdown"))),
                    int(bool(observation.get("momentum_recovery"))),
                    int(bool(observation.get("liquidity_sweep_observed"))),
                    int(bool(observation.get("bos_observed"))),
                    int(bool(observation.get("choch_observed"))),
                    observation.get("execution_delay_minutes"),
                    int(bool(observation.get("trend_continuation"))),
                    int(bool(observation.get("trend_failure"))),
                    observation.get("vwap_distance_atr"),
                    _safe_json(observation.get("story", [])),
                    _safe_json(observation.get("candle_path", [])),
                ),
            )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"resolve_case(case_id={case_id})", e)
        try:
            conn.close()
        except Exception:
            pass
        return False


def get_case(case_id: int) -> Optional[Dict[str, Any]]:
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM research_cases WHERE id=?", (case_id,))
        row = c.fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        _log(f"get_case(case_id={case_id})", e)
        return None


def get_recent_cases(asset: Optional[str] = None, limit: int = 500) -> List[Dict[str, Any]]:
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        if asset:
            c.execute(
                "SELECT * FROM research_cases WHERE asset=? ORDER BY created_at DESC LIMIT ?",
                (asset, limit),
            )
        else:
            c.execute("SELECT * FROM research_cases ORDER BY created_at DESC LIMIT ?", (limit,))
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        _log("get_recent_cases", e)
        return []


def get_snapshot(case_id: int) -> Optional[Dict[str, Any]]:
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM market_snapshots WHERE case_id=?", (case_id,))
        row = c.fetchone()
        conn.close()
        if not row:
            return None
        d = dict(row)
        try:
            d["snapshot"] = json.loads(d.get("snapshot_json") or "null")
        except Exception:
            d["snapshot"] = None
        try:
            d["feature_vector"] = json.loads(d.get("feature_vector_json") or "null")
        except Exception:
            d["feature_vector"] = None
        return d
    except Exception as e:
        _log(f"get_snapshot(case_id={case_id})", e)
        return None


def get_observation(case_id: int) -> Optional[Dict[str, Any]]:
    """Return the market_observations row for a resolved case, with
    story_json/candle_path_json parsed back into Python objects. Used by
    counterfactual_engine to retrieve the real recorded price path.
    """
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM market_observations WHERE case_id=?", (case_id,))
        row = c.fetchone()
        conn.close()
        if not row:
            return None
        d = dict(row)
        try:
            d["story"] = json.loads(d.get("story_json") or "[]")
        except Exception:
            d["story"] = []
        try:
            d["candle_path"] = json.loads(d.get("candle_path_json") or "[]")
        except Exception:
            d["candle_path"] = []
        return d
    except Exception as e:
        _log(f"get_observation(case_id={case_id})", e)
        return None
