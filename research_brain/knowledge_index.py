"""
research_brain/knowledge_index.py
===================================
KNOWLEDGE INDEX — reusable, evidence-backed lessons

historical_patterns and regime_statistics already hold the raw aggregate
numbers (sample_size, win_rate_pct, etc per pattern/regime). This module
doesn't recompute any of that — it distills those existing aggregates
into short, human-readable "lessons" that read like something a
researcher would actually write down and reuse, per the design brief:

    Knowledge ID: K-000143
    Lesson: Bullish continuation setups in trending London sessions that
            include a liquidity sweep followed by a bullish CHoCH
            achieved an 83% win rate.
    Evidence: Based on 486 completed cases.
    Confidence: High
    Last Updated: 2026-07-08

refresh_knowledge_index() rebuilds the knowledge_index table from the
CURRENT contents of historical_patterns (and, more coarsely, from
regime_statistics for cases that don't have enough pattern-level sample
size yet but do have regime-level sample size). It's meant to be called
as a periodic maintenance step (e.g. after resolve_and_learn, or on a
schedule) — not on every single request — since it's a full rebuild pass
over the aggregate tables, not an incremental update.
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db

# Sample-size thresholds for confidence labeling — intentionally the same
# spirit as pattern_engine.MIN_SAMPLE_SIZE, but knowledge_index keeps its
# own thresholds since a "lesson" is a stronger claim than an "advisory
# weight" and deserves a stricter bar.
_HIGH_CONFIDENCE_MIN_SAMPLE = 100
_MEDIUM_CONFIDENCE_MIN_SAMPLE = 30
_LOW_CONFIDENCE_MIN_SAMPLE = 10  # below this, no lesson is generated at all


def _log(context: str, exc: Exception) -> None:
    print(f"[knowledge_index] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _confidence_for_sample(sample_size: int) -> Optional[str]:
    if sample_size >= _HIGH_CONFIDENCE_MIN_SAMPLE:
        return "HIGH"
    if sample_size >= _MEDIUM_CONFIDENCE_MIN_SAMPLE:
        return "MEDIUM"
    if sample_size >= _LOW_CONFIDENCE_MIN_SAMPLE:
        return "LOW"
    return None  # not enough evidence to publish a lesson yet


def _humanize_pattern_key(pattern_key: str) -> str:
    """pattern_engine.build_pattern_key produces keys like
    'BULLISH_OB+LIQ_SWEEP+DISCOUNT+LONDON' — split on '+' and title-case
    each token into a readable phrase, rather than showing the raw key."""
    if not pattern_key:
        return "this setup"
    tokens = [t.replace("_", " ").strip().title() for t in pattern_key.split("+") if t.strip()]
    if not tokens:
        return "this setup"
    if len(tokens) == 1:
        return tokens[0]
    return ", ".join(tokens[:-1]) + " with " + tokens[-1]


def _lesson_from_pattern(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    sample_size = row.get("sample_size") or 0
    confidence = _confidence_for_sample(sample_size)
    if confidence is None:
        return None

    win_rate = row.get("win_rate_pct")
    if win_rate is None:
        return None

    description = _humanize_pattern_key(row.get("pattern_key", ""))
    win_rate_str = f"{win_rate:.0f}%" if isinstance(win_rate, (int, float)) else "an unresolved"
    lesson_text = (
        f"{description} setups on {row.get('asset', 'this asset')} achieved a {win_rate_str} win rate."
    )

    extras = []
    if row.get("avg_pullback_candles") is not None:
        extras.append(f"average pullback of {row['avg_pullback_candles']:.1f} candles")
    if row.get("avg_mfe_r") is not None and row.get("avg_mae_r") is not None:
        extras.append(f"average MFE/MAE of {row['avg_mfe_r']:.2f}R / {row['avg_mae_r']:.2f}R")
    if extras:
        lesson_text += " " + ("Also notable: " + "; ".join(extras) + ".")

    key = f"{row.get('asset','')}|PATTERN|{row.get('pattern_key','')}"
    return {
        "knowledge_key": key,
        "asset": row.get("asset"),
        "lesson_text": lesson_text,
        "sample_size": sample_size,
        "win_rate_pct": win_rate,
        "confidence": confidence,
        "evidence": {"source": "historical_patterns", "pattern_key": row.get("pattern_key")},
    }


def _lesson_from_regime(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    sample_size = row.get("sample_size") or 0
    confidence = _confidence_for_sample(sample_size)
    if confidence is None:
        return None

    win_rate = row.get("win_rate_pct")
    if win_rate is None:
        return None

    direction = (row.get("direction") or "").title()
    regime = (row.get("regime") or "").title()
    win_rate_str = f"{win_rate:.0f}%"
    lesson_text = (
        f"{direction} setups in {regime} regimes on {row.get('asset', 'this asset')} "
        f"achieved a {win_rate_str} win rate."
    )

    key = f"{row.get('asset','')}|REGIME|{row.get('regime','')}|{row.get('direction','')}"
    return {
        "knowledge_key": key,
        "asset": row.get("asset"),
        "lesson_text": lesson_text,
        "sample_size": sample_size,
        "win_rate_pct": win_rate,
        "confidence": confidence,
        "evidence": {"source": "regime_statistics", "regime": row.get("regime"), "direction": row.get("direction")},
    }


def refresh_knowledge_index(asset: Optional[str] = None) -> Dict[str, Any]:
    """Rebuild knowledge_index from the current state of historical_patterns
    and regime_statistics. Upserts by knowledge_key, so lessons update in
    place as sample sizes/win rates change over time — this is what makes
    the index 'living' rather than a one-time snapshot.
    """
    conn = None
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()

        asset_clause = "WHERE asset=?" if asset else ""
        params: List[Any] = [asset] if asset else []

        c.execute(f"SELECT * FROM historical_patterns {asset_clause}", params)
        pattern_rows = [dict(r) for r in c.fetchall()]

        c.execute(f"SELECT * FROM regime_statistics {asset_clause}", params)
        regime_rows = [dict(r) for r in c.fetchall()]

        lessons: List[Dict[str, Any]] = []
        for row in pattern_rows:
            lesson = _lesson_from_pattern(row)
            if lesson:
                lessons.append(lesson)
        for row in regime_rows:
            lesson = _lesson_from_regime(row)
            if lesson:
                lessons.append(lesson)

        ts = db.now_iso()
        upserted = 0
        for lesson in lessons:
            c.execute(
                """INSERT INTO knowledge_index
                   (knowledge_key, asset, lesson_text, sample_size, win_rate_pct,
                    confidence, evidence_json, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(knowledge_key) DO UPDATE SET
                     lesson_text=excluded.lesson_text, sample_size=excluded.sample_size,
                     win_rate_pct=excluded.win_rate_pct, confidence=excluded.confidence,
                     evidence_json=excluded.evidence_json, updated_at=excluded.updated_at""",
                (
                    lesson["knowledge_key"], lesson["asset"], lesson["lesson_text"],
                    lesson["sample_size"], lesson["win_rate_pct"], lesson["confidence"],
                    __import__("json").dumps(lesson["evidence"]), ts, ts,
                ),
            )
            upserted += 1

        conn.commit()
        conn.close()
        return {"status": "OK", "lessons_upserted": upserted, "candidates_evaluated": len(pattern_rows) + len(regime_rows)}
    except Exception as e:
        _log(f"refresh_knowledge_index(asset={asset})", e)
        try:
            if conn:
                conn.close()
        except Exception:
            pass
        return {"status": "ERROR", "lessons_upserted": 0, "error": str(e)}


def get_knowledge_for_asset(asset: str, min_confidence: str = "LOW", limit: int = 20) -> Dict[str, Any]:
    """Fetch published lessons for an asset, ranked by sample_size
    (strongest evidence first). min_confidence filters out weaker
    lessons — pass 'MEDIUM' or 'HIGH' to only surface well-evidenced
    knowledge in a report."""
    confidence_rank = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
    min_rank = confidence_rank.get(min_confidence.upper(), 0)
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            "SELECT * FROM knowledge_index WHERE asset=? ORDER BY sample_size DESC LIMIT ?",
            (asset, limit * 2),  # over-fetch, then filter by confidence in Python (rank isn't a SQL column)
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()

        filtered = [r for r in rows if confidence_rank.get(r.get("confidence", "LOW"), 0) >= min_rank][:limit]
        for r in filtered:
            try:
                import json as _json
                r["evidence"] = _json.loads(r.pop("evidence_json") or "{}")
            except Exception:
                r["evidence"] = {}

        return {"status": "OK", "asset": asset, "lessons": filtered, "count": len(filtered)}
    except Exception as e:
        _log(f"get_knowledge_for_asset(asset={asset})", e)
        return {"status": "ERROR", "asset": asset, "lessons": [], "count": 0}
