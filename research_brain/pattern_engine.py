"""
research_brain/pattern_engine.py
=================================
BRAIN 2 — Historical Pattern Engine

Finds repeated institutional behavior by grouping resolved cases into named,
deterministic "pattern keys" (e.g. BULLISH_OB+LIQ_SWEEP+DISCOUNT+LONDON) and
maintaining rolling statistics for each. This is coarser and faster than
similarity_engine's per-case comparison — it answers "how has THIS EXACT
category of setup performed", which is the natural language a trader
already thinks in ("bullish order block plus liquidity sweep in London").

Historical evidence here is advisory only, exactly as the spec requires:
new patterns only gain influence once they have a statistically meaningful
sample size (default minimum: 8 resolved cases).
"""

import sys
import traceback
from typing import Any, Dict, Optional

from . import db

MIN_SAMPLE_SIZE = 8


def _log(context: str, exc: Exception) -> None:
    print(f"[pattern_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def build_pattern_key(snapshot: Dict[str, Any]) -> str:
    """Deterministically derive a human-readable pattern key from a market
    snapshot. Uses only fields that are reliably present; missing pieces
    are simply omitted from the key rather than guessed."""
    summary = snapshot.get("_summary", snapshot) or {}
    parts = []

    direction = summary.get("htf_trend") or (summary.get("active_thesis") or {}).get("direction")
    if direction:
        parts.append(f"{direction}_BIAS")

    ob = (summary.get("zone_confluence") or {}).get("has_order_block")
    if ob:
        parts.append("OB")

    sweep = (summary.get("sweep_displacement_pattern") or {}).get("pattern_detected")
    if sweep:
        parts.append("LIQ_SWEEP")

    inducement = (summary.get("inducement_pattern") or {}).get("inducement_detected")
    if inducement:
        parts.append("INDUCEMENT")

    pd_zone = summary.get("pullback_stage")
    if pd_zone:
        parts.append(str(pd_zone).upper())

    session = (summary.get("session") or {}).get("session")
    if session:
        parts.append(str(session).upper())

    return "+".join(parts) if parts else "UNCATEGORIZED"


def record_pattern_outcome(
    asset: str,
    pattern_key: str,
    outcome: str,
    pullback_candles: Optional[float] = None,
    tp1_minutes: Optional[float] = None,
    mfe_r: Optional[float] = None,
    mae_r: Optional[float] = None,
) -> bool:
    """Incrementally update the rolling statistics for a pattern key. Uses
    a running-average update so we never need to re-scan full history."""
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            "SELECT * FROM historical_patterns WHERE asset=? AND pattern_key=?",
            (asset, pattern_key),
        )
        row = c.fetchone()
        is_win = 1 if (outcome or "").startswith("WIN") else 0
        is_decided = 1 if outcome in ("WIN_TP1", "WIN_TP2", "WIN_TP3", "LOSS") else 0
        ts = db.now_iso()

        def _running_avg(old_avg, old_n, new_val):
            if new_val is None:
                return old_avg
            if old_avg is None or old_n == 0:
                return new_val
            return ((old_avg * old_n) + new_val) / (old_n + 1)

        if row:
            old_n = row["sample_size"] or 0
            new_n = old_n + (1 if is_decided else 0)
            wins = (row["win_rate_pct"] or 0) / 100.0 * old_n if row["win_rate_pct"] else 0
            wins += is_win if is_decided else 0
            win_rate = round((wins / new_n) * 100.0, 1) if new_n > 0 else None
            c.execute(
                """UPDATE historical_patterns SET
                     sample_size=?, win_rate_pct=?,
                     avg_pullback_candles=?, avg_tp1_minutes=?, avg_mfe_r=?, avg_mae_r=?,
                     updated_at=?
                   WHERE asset=? AND pattern_key=?""",
                (
                    new_n, win_rate,
                    _running_avg(row["avg_pullback_candles"], old_n, pullback_candles),
                    _running_avg(row["avg_tp1_minutes"], old_n, tp1_minutes),
                    _running_avg(row["avg_mfe_r"], old_n, mfe_r),
                    _running_avg(row["avg_mae_r"], old_n, mae_r),
                    ts, asset, pattern_key,
                ),
            )
        else:
            win_rate = 100.0 if (is_decided and is_win) else (0.0 if is_decided else None)
            c.execute(
                """INSERT INTO historical_patterns
                   (asset, pattern_key, sample_size, win_rate_pct,
                    avg_pullback_candles, avg_tp1_minutes, avg_mfe_r, avg_mae_r, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    asset, pattern_key, (1 if is_decided else 0), win_rate,
                    pullback_candles, tp1_minutes, mfe_r, mae_r, ts,
                ),
            )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"record_pattern_outcome(asset={asset}, pattern_key={pattern_key})", e)
        try:
            conn.close()
        except Exception:
            pass
        return False


def get_pattern_stats(asset: str, pattern_key: str) -> Dict[str, Any]:
    """Return advisory statistics for a pattern key. Explicitly flags
    insufficient sample size rather than reporting a misleadingly precise
    win rate from a handful of cases."""
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            "SELECT * FROM historical_patterns WHERE asset=? AND pattern_key=?",
            (asset, pattern_key),
        )
        row = c.fetchone()
        conn.close()
        if not row:
            return {
                "pattern_key": pattern_key,
                "status": "NOT_YET_OBSERVED",
                "sample_size": 0,
                "win_rate_pct": None,
                "advisory_weight": "NONE",
            }
        d = dict(row)
        d["advisory_weight"] = "MEANINGFUL" if d["sample_size"] >= MIN_SAMPLE_SIZE else "LOW_SAMPLE_CAUTION"
        d["status"] = "OK"
        return d
    except Exception as e:
        _log(f"get_pattern_stats(asset={asset}, pattern_key={pattern_key})", e)
        return {"pattern_key": pattern_key, "status": "ERROR", "sample_size": 0}
