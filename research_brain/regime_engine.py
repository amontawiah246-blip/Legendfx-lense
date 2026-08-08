"""
research_brain/regime_engine.py
================================
BRAIN 7 — Regime Intelligence Engine

Maintains win-rate statistics conditioned on market regime (trending,
range, expansion, compression, accumulation, distribution, high/low
volatility) crossed with trade direction, per asset. Example question this
answers: "Trending Buy on EURUSD: 78% historical win rate (n=94)."

Historical weighting here is advisory only — exactly per the spec — and
statistics are withheld (reported as insufficient data) below a minimum
sample size rather than silently shown with false precision.
"""

import sys
import traceback
from typing import Any, Dict, Optional

from . import db

MIN_SAMPLE_SIZE = 10


def _log(context: str, exc: Exception) -> None:
    print(f"[regime_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def record_outcome(asset: str, regime: Optional[str], direction: Optional[str], outcome: str) -> bool:
    if not regime or not direction:
        return False
    is_decided = outcome in ("WIN_TP1", "WIN_TP2", "WIN_TP3", "LOSS")
    if not is_decided:
        return False
    is_win = 1 if outcome.startswith("WIN") else 0
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            "SELECT * FROM regime_statistics WHERE asset=? AND regime=? AND direction=?",
            (asset, regime, direction),
        )
        row = c.fetchone()
        ts = db.now_iso()
        if row:
            wins = row["wins"] + is_win
            losses = row["losses"] + (1 - is_win)
            total = wins + losses
            win_rate = round((wins / total) * 100.0, 1) if total > 0 else None
            c.execute(
                """UPDATE regime_statistics SET sample_size=?, wins=?, losses=?,
                     win_rate_pct=?, updated_at=? WHERE asset=? AND regime=? AND direction=?""",
                (total, wins, losses, win_rate, ts, asset, regime, direction),
            )
        else:
            c.execute(
                """INSERT INTO regime_statistics
                   (asset, regime, direction, sample_size, wins, losses, win_rate_pct, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (asset, regime, direction, 1, is_win, 1 - is_win,
                 100.0 if is_win else 0.0, ts),
            )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"record_outcome(asset={asset}, regime={regime})", e)
        try:
            conn.close()
        except Exception:
            pass
        return False


def get_regime_stats(asset: str, regime: Optional[str], direction: Optional[str]) -> Dict[str, Any]:
    if not regime or not direction:
        return {"status": "UNKNOWN_REGIME_OR_DIRECTION", "sample_size": 0}
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            "SELECT * FROM regime_statistics WHERE asset=? AND regime=? AND direction=?",
            (asset, regime, direction),
        )
        row = c.fetchone()
        conn.close()
        if not row:
            return {"status": "NOT_YET_OBSERVED", "regime": regime, "direction": direction, "sample_size": 0}
        d = dict(row)
        d["status"] = "OK" if d["sample_size"] >= MIN_SAMPLE_SIZE else "INSUFFICIENT_DATA"
        return d
    except Exception as e:
        _log(f"get_regime_stats(asset={asset}, regime={regime})", e)
        return {"status": "ERROR", "sample_size": 0}
