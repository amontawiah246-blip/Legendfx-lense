"""
research_brain/reflection_engine.py
====================================
BRAIN 9 — Reflection Engine

After every completed trade, asks the specific questions the spec lays
out: why did it win or lose, was execution early/late/perfect, did news
matter, did timing matter, would waiting have improved the result, was
history correct. Answers are derived deterministically from the case's
own prediction vs. observation data — never from unverified opinion, and
never estimated when data is missing.

Reflections become permanent, queryable lessons that psychology_engine and
Qwen's institutional report both draw on.
"""

import sys
import traceback
from typing import Any, Dict, Optional

from . import db
from . import memory_engine
from . import replay_engine


def _log(context: str, exc: Exception) -> None:
    print(f"[reflection_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def reflect_on_case(case_id: int) -> Optional[Dict[str, Any]]:
    """Generate and persist a reflection for one resolved case. Must be
    called AFTER memory_engine.resolve_case() so observation data exists.
    """
    try:
        case = memory_engine.get_case(case_id)
        if not case or case.get("status") != "RESOLVED":
            return None

        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM market_observations WHERE case_id=?", (case_id,))
        obs = c.fetchone()
        c.execute("SELECT * FROM ai_predictions WHERE case_id=?", (case_id,))
        pred = c.fetchone()
        conn.close()

        outcome = case.get("outcome") or "UNKNOWN"
        is_win = outcome.startswith("WIN")

        # Execution timing — derived from pullback data if present, else Unknown
        execution_timing = "UNKNOWN"
        if obs and obs["pullback_candles"] is not None:
            if obs["pullback_candles"] == 0:
                execution_timing = "IMMEDIATE"
            elif obs["pullback_candles"] <= 3:
                execution_timing = "GOOD"
            else:
                execution_timing = "LATE"

        # Would waiting have improved things? Only answerable if this was a
        # loss AND there was no pullback observed before entry (can't know
        # for a win where the entry already worked).
        waiting_would_have_improved = None
        if not is_win and obs and obs["pullback_candles"] == 0:
            waiting_would_have_improved = True
        elif not is_win:
            waiting_would_have_improved = None  # genuinely unknown, don't guess

        # Was history correct? Only meaningful if a prediction was recorded.
        history_was_correct = None
        if pred and pred["predicted_direction"]:
            history_was_correct = (pred["predicted_direction"] == case.get("direction"))

        why = []
        if is_win:
            if obs and obs["bos_observed"]:
                why.append("Break of structure confirmed direction before target was reached.")
            if obs and obs["liquidity_sweep_observed"]:
                why.append("Liquidity sweep preceded the move, consistent with the setup thesis.")
            if not why:
                why.append("Price reached target without a documented structural confirmation event.")
        else:
            if obs and obs["trend_failure"]:
                why.append("Trend failed to continue — structure broke against the thesis.")
            if obs and obs["momentum_slowdown"] and not obs["momentum_recovery"]:
                why.append("Momentum slowed and never recovered before stop-loss was hit.")
            if not why:
                why.append("Stop-loss was reached without a clearly documented structural cause.")

        lesson = "; ".join(why)

        confidence = "HIGH" if (obs and pred) else ("MEDIUM" if obs else "LOW")

        reflection = {
            "case_id": case_id,
            "why_won_or_lost": lesson,
            "execution_timing": execution_timing,
            "news_mattered": None,  # left Unknown — no reliable deterministic signal for this yet
            "timing_mattered": execution_timing in ("LATE", "IMMEDIATE"),
            "waiting_would_have_improved": waiting_would_have_improved,
            "history_was_correct": history_was_correct,
            "lesson_text": lesson,
            "confidence": confidence,
        }

        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()
        c.execute(
            """INSERT INTO reflections
               (case_id, created_at, why_won_or_lost, execution_timing, news_mattered,
                timing_mattered, waiting_would_have_improved, history_was_correct,
                lesson_text, confidence)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(case_id) DO UPDATE SET
                 why_won_or_lost=excluded.why_won_or_lost, execution_timing=excluded.execution_timing,
                 news_mattered=excluded.news_mattered, timing_mattered=excluded.timing_mattered,
                 waiting_would_have_improved=excluded.waiting_would_have_improved,
                 history_was_correct=excluded.history_was_correct, lesson_text=excluded.lesson_text,
                 confidence=excluded.confidence
            """,
            (
                case_id, ts, reflection["why_won_or_lost"], reflection["execution_timing"],
                reflection["news_mattered"], reflection["timing_mattered"],
                reflection["waiting_would_have_improved"], reflection["history_was_correct"],
                reflection["lesson_text"], reflection["confidence"],
            ),
        )
        conn.commit()
        conn.close()
        return reflection
    except Exception as e:
        _log(f"reflect_on_case(case_id={case_id})", e)
        return None


def get_recent_lessons(asset: str, limit: int = 5) -> Dict[str, Any]:
    """Return the most recent reflections for an asset — used to give
    Qwen concrete, recent lessons rather than only aggregate stats."""
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            """SELECT r.*, rc.outcome, rc.created_at as case_created_at
               FROM reflections r
               JOIN research_cases rc ON rc.id = r.case_id
               WHERE rc.asset=?
               ORDER BY r.created_at DESC LIMIT ?""",
            (asset, limit),
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        if not rows:
            return {"status": "NO_REFLECTIONS_YET", "lessons": []}
        return {"status": "OK", "lessons": rows}
    except Exception as e:
        _log(f"get_recent_lessons(asset={asset})", e)
        return {"status": "ERROR", "lessons": []}
