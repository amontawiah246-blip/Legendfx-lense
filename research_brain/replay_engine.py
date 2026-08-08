"""
research_brain/replay_engine.py
================================
BRAIN 4 — Market Replay Engine

Replays the complete story of a resolved case instead of collapsing it to
a single WIN/LOSS label. "Trade Won" tells you nothing useful for future
decisions. A full timeline does:

    09:30  Sell-side liquidity swept
    09:35  Entered bullish order block
    09:40  3-candle pullback
    09:45  Bullish CHoCH
    09:48  Momentum acceleration
    10:05  TP1
    10:37  TP2

This module owns the TIMELINE FORMAT itself (see `TimelineEvent` /
`TimelineBuilder` below) as well as reading it back for replay. Any code
capturing an observation (typically wired from engine.py's live trade
monitor) should build its story with `TimelineBuilder` rather than
constructing raw dicts, so every case in the database has a consistent,
renderable event stream — timestamped, ordered, and human-readable —
rather than an unordered bag of {epoch, event} pairs.

This module does not compute new statistics itself — that's
statistics_engine / execution_engine's job — it exists purely to make
history *replayable* and human-legible for Qwen's institutional narrative
and for a future UI replay view.
"""

import json
import sys
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from . import db


def _log(context: str, exc: Exception) -> None:
    print(f"[replay_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


# Canonical event types a timeline entry can carry. Not enforced strictly
# (a novel event type is still stored and displayed), but used to keep
# narration consistent across every producer that builds a timeline.
KNOWN_EVENT_TYPES = [
    "SIGNAL_CREATED", "LIQUIDITY_SWEEP", "ENTRY", "PULLBACK_START",
    "PULLBACK_END", "BOS", "CHOCH", "MOMENTUM_SLOWDOWN", "MOMENTUM_RECOVERY",
    "MOMENTUM_ACCELERATION", "TP1_HIT", "TP2_HIT", "TP3_HIT", "SL_HIT",
    "TRAIL_STOP_ADJUSTED", "TRADE_CLOSED", "THESIS_INVALIDATED",
]

_EVENT_LABELS = {
    "SIGNAL_CREATED": "Signal created",
    "LIQUIDITY_SWEEP": "Liquidity swept",
    "ENTRY": "Entered position",
    "PULLBACK_START": "Pullback began",
    "PULLBACK_END": "Pullback ended",
    "BOS": "Break of structure",
    "CHOCH": "Change of character",
    "MOMENTUM_SLOWDOWN": "Momentum slowed",
    "MOMENTUM_RECOVERY": "Momentum recovered",
    "MOMENTUM_ACCELERATION": "Momentum accelerated",
    "TP1_HIT": "TP1 reached",
    "TP2_HIT": "TP2 reached",
    "TP3_HIT": "TP3 reached",
    "SL_HIT": "Stop-loss hit",
    "TRAIL_STOP_ADJUSTED": "Trailing stop adjusted",
    "TRADE_CLOSED": "Trade closed",
    "THESIS_INVALIDATED": "Thesis invalidated",
}


class TimelineBuilder:
    """Builds an ordered, timestamped list of timeline events for one
    case's observation.story. Use this instead of hand-building dicts so
    every case's timeline is stored in one consistent, renderable shape:

        {"time": "09:30", "iso": "...", "event": "LIQUIDITY_SWEEP", "note": "..."}

    Usage:
        tb = TimelineBuilder()
        tb.add("LIQUIDITY_SWEEP", note="Swept the 1.0920 sell-side pool")
        tb.add("ENTRY", note="Entered at 1.0945")
        ...
        observation["story"] = tb.events
    """

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def add(self, event_type: str, note: str = "", at: Optional[datetime] = None) -> "TimelineBuilder":
        ts = at or datetime.now(timezone.utc)
        self.events.append({
            "time": ts.strftime("%H:%M"),
            "iso": ts.isoformat(),
            "event": event_type,
            "label": _EVENT_LABELS.get(event_type, event_type.replace("_", " ").title()),
            "note": note or "",
        })
        return self

    def as_list(self) -> List[Dict[str, Any]]:
        # Always return chronologically ordered, regardless of add() order.
        return sorted(self.events, key=lambda e: e.get("iso", ""))


def render_timeline_narrative(events: List[Dict[str, Any]]) -> str:
    """Render a stored timeline into the human-readable arrow-chain format
    from the spec: "09:30 Sell-side liquidity swept -> 09:35 Entered
    bullish order block -> ...". Handles both the new {time, label, note}
    shape and the older bare {epoch, event} shape defensively, so replay
    of cases captured before this upgrade still works.
    """
    if not events:
        return "No timeline recorded for this case."
    lines = []
    for e in events:
        if "time" in e and "label" in e:
            time_str = e.get("time", "?")
            label = e.get("label", e.get("event", "event"))
            note = e.get("note")
            lines.append(f"{time_str}  {label}" + (f" — {note}" if note else ""))
        else:
            # Legacy shape: {"epoch": ..., "event": ...}
            epoch = e.get("epoch")
            try:
                time_str = datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%H:%M") if epoch else "?"
            except Exception:
                time_str = "?"
            lines.append(f"{time_str}  {e.get('event', 'event')}")
    return " -> ".join(lines)


def get_case_story(case_id: int) -> Dict[str, Any]:
    """Return the full replayable story for one resolved case: the
    prediction that was made, and the sequence of what actually happened.
    """
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM research_cases WHERE id=?", (case_id,))
        case_row = c.fetchone()
        if not case_row:
            conn.close()
            return {"status": "NOT_FOUND", "case_id": case_id}

        c.execute("SELECT * FROM ai_predictions WHERE case_id=?", (case_id,))
        pred_row = c.fetchone()

        c.execute("SELECT * FROM market_observations WHERE case_id=?", (case_id,))
        obs_row = c.fetchone()
        conn.close()

        story_events: List[Any] = []
        if obs_row and obs_row["story_json"]:
            try:
                story_events = json.loads(obs_row["story_json"])
            except Exception:
                story_events = []

        return {
            "status": "OK",
            "case_id": case_id,
            "asset": case_row["asset"],
            "direction": case_row["direction"],
            "outcome": case_row["outcome"],
            "created_at": case_row["created_at"],
            "resolved_at": case_row["resolved_at"],
            "prediction": dict(pred_row) if pred_row else None,
            "observation": {
                "holding_minutes": obs_row["holding_minutes"] if obs_row else None,
                "mfe_r": obs_row["mfe_r"] if obs_row else None,
                "mae_r": obs_row["mae_r"] if obs_row else None,
                "pullback_candles": obs_row["pullback_candles"] if obs_row else None,
                "pullback_duration_minutes": obs_row["pullback_duration_minutes"] if obs_row else None,
                "liquidity_sweep_observed": bool(obs_row["liquidity_sweep_observed"]) if obs_row else None,
                "bos_observed": bool(obs_row["bos_observed"]) if obs_row else None,
                "choch_observed": bool(obs_row["choch_observed"]) if obs_row else None,
                "trend_continuation": bool(obs_row["trend_continuation"]) if obs_row else None,
                "trend_failure": bool(obs_row["trend_failure"]) if obs_row else None,
                "vwap_distance_atr": obs_row["vwap_distance_atr"] if (obs_row and "vwap_distance_atr" in obs_row.keys()) else None,
            } if obs_row else None,
            "timeline": story_events,
            "timeline_narrative": render_timeline_narrative(story_events),
        }
    except Exception as e:
        _log(f"get_case_story(case_id={case_id})", e)
        return {"status": "ERROR", "case_id": case_id}


def summarize_stories(case_ids: List[int], max_cases: int = 5) -> List[Dict[str, Any]]:
    """Compact multi-case replay summary used to hand Qwen a small number
    of concrete "here's exactly what happened" examples rather than raw
    statistics alone. Caps at max_cases to keep the evidence package small.
    Prefers the full timeline narrative when one was recorded; falls back
    to the older stat-line summary for cases captured before timelines
    were wired in, or where no story was ever recorded.
    """
    out = []
    for cid in case_ids[:max_cases]:
        story = get_case_story(cid)
        if story.get("status") == "OK":
            obs = story.get("observation") or {}
            has_timeline = bool(story.get("timeline"))
            summary = (
                story["timeline_narrative"] if has_timeline else
                (
                    f"{story.get('direction', 'UNKNOWN')} setup, outcome {story.get('outcome', 'UNKNOWN')}, "
                    f"pullback {obs.get('pullback_candles', 'unknown')} candles, "
                    f"MFE {obs.get('mfe_r', 'unknown')}R / MAE {obs.get('mae_r', 'unknown')}R"
                )
            )
            out.append({
                "case_id": cid,
                "outcome": story.get("outcome"),
                "one_line_summary": summary,
            })
    return out
