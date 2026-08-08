"""
research_brain/psychology_engine.py
====================================
BRAIN 6 — Trade Psychology Engine

Detects repeated behavioral mistakes from resolved cases — patterns like
buying into exhaustion, selling into support, ignoring an execution
warning the engine itself raised, poor session timing, or entering too
early/late relative to confirmation. These are derived deterministically
from data engine.py already computes (exhaustion_signals, ltf_confirmation,
session, thesis timing) — never inferred or guessed by an LLM.

Repeated mistakes reduce the CONFIDENCE the Research Brain reports for
similar future setups — they never override live structure or block a
trade. This module only tags and counts; the Main Quant Engine's verdict
logic is completely untouched by anything here.
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db

MISTAKE_TAGS = {
    "BUYING_EXHAUSTION": "Entered long during an active exhaustion warning.",
    "SELLING_INTO_SUPPORT": "Entered short into a zone the engine flagged as demand/support.",
    "IGNORED_EXECUTION_WARNING": "Traded through an LTF confirmation failure or unresolved warning.",
    "POOR_SESSION_TIMING": "Entered during a session with a historically weak win rate for this asset.",
    "EARLY_ENTRY": "Entered before the LTF confirmation trigger fired.",
    "LATE_ENTRY": "Entered well after the original zone/confirmation, chasing price.",
}


def _log(context: str, exc: Exception) -> None:
    print(f"[psychology_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def detect_flags_from_snapshot(direction: Optional[str], snapshot: Dict[str, Any]) -> List[Dict[str, str]]:
    """Deterministically derive psychology flags from a case's own market
    snapshot at signal time. Returns [] when nothing is detected — this
    function never invents a flag without a concrete data basis."""
    summary = snapshot.get("_summary", snapshot) or {}
    flags: List[Dict[str, str]] = []

    exhaustion = summary.get("exhaustion_signals") or {}
    if exhaustion.get("status") == "EXHAUSTION_WARNING":
        if direction == "BULLISH":
            flags.append({"tag": "BUYING_EXHAUSTION", "detail": exhaustion.get("description", "")})
        elif direction == "BEARISH":
            flags.append({"tag": "SELLING_INTO_SUPPORT", "detail": exhaustion.get("description", "")})

    ltf = summary.get("ltf_confirmation") or {}
    if ltf and ltf.get("confirmed") is False:
        flags.append({"tag": "IGNORED_EXECUTION_WARNING", "detail": "No valid LTF confirmation trigger had fired at signal time."})

    trigger = summary.get("trigger_proximity") or {}
    if trigger.get("state") == "FAR" or trigger.get("state") == "APPROACHING":
        flags.append({"tag": "EARLY_ENTRY", "detail": f"Price was {trigger.get('state', 'not yet')} at the entry zone."})
    elif trigger.get("state") == "PASSED" or trigger.get("state") == "OVERSHOT":
        flags.append({"tag": "LATE_ENTRY", "detail": "Price had already moved past the intended entry zone."})

    return flags


def record_flags(case_id: int, flags: List[Dict[str, str]]) -> bool:
    if not flags:
        return True
    try:
        db.init_db()
        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()
        for f in flags:
            c.execute(
                "INSERT INTO psychology_flags (case_id, created_at, mistake_tag, detail) VALUES (?,?,?,?)",
                (case_id, ts, f.get("tag", "UNKNOWN"), f.get("detail", "")),
            )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"record_flags(case_id={case_id})", e)
        try:
            conn.close()
        except Exception:
            pass
        return False


def get_repeated_mistakes(asset: str, min_occurrences: int = 3, lookback: int = 200) -> Dict[str, Any]:
    """Return which mistake tags recur most often for this asset among
    resolved LOSS cases — the pattern the spec calls out explicitly:
    "repeated mistakes reduce future confidence, never override live
    structure."""
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            """SELECT pf.mistake_tag, COUNT(*) as occurrences
               FROM psychology_flags pf
               JOIN research_cases rc ON rc.id = pf.case_id
               WHERE rc.asset=? AND rc.outcome = 'LOSS'
               AND rc.id IN (SELECT id FROM research_cases WHERE asset=? ORDER BY created_at DESC LIMIT ?)
               GROUP BY pf.mistake_tag
               ORDER BY occurrences DESC""",
            (asset, asset, lookback),
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        significant = [r for r in rows if r["occurrences"] >= min_occurrences]
        return {
            "status": "OK" if significant else "NO_REPEATED_MISTAKES_FOUND",
            "repeated_mistakes": [
                {
                    "tag": r["mistake_tag"],
                    "description": MISTAKE_TAGS.get(r["mistake_tag"], r["mistake_tag"]),
                    "occurrences_in_losses": r["occurrences"],
                }
                for r in significant
            ],
        }
    except Exception as e:
        _log(f"get_repeated_mistakes(asset={asset})", e)
        return {"status": "ERROR", "repeated_mistakes": []}
