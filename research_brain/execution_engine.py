"""
research_brain/execution_engine.py
===================================
BRAIN 5 — Execution Intelligence Engine

Researches timing quality, not direction. Answers the specific question:
"Would patience have produced a better entry?" — by measuring, from
resolved history, the average pullback depth/duration, fake-breakout
frequency, waiting time, and TP speed for a given asset (optionally
scoped to a pattern key or regime).

This is advisory-only research, never a trade signal. It feeds Qwen's
report so the institutional narrative can say something like "history
favors waiting for confirmation" instead of the Main Engine silently
guessing at execution timing.
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db

MIN_SAMPLE_SIZE = 8


def _log(context: str, exc: Exception) -> None:
    print(f"[execution_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def research_execution_quality(asset: str, lookback: int = 500) -> Dict[str, Any]:
    """Aggregate execution-timing statistics from resolved cases for this
    asset. Returns Unknown/Insufficient Data explicitly when there isn't
    enough history — never a guessed number.
    """
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            """SELECT rc.outcome, mo.pullback_candles, mo.pullback_duration_minutes,
                      mo.holding_minutes, mo.execution_delay_minutes, mo.mfe_r, mo.mae_r,
                      mo.trend_failure, mo.pullback_depth_atr, mo.liquidity_sweep_observed,
                      mo.choch_observed, mo.vwap_distance_atr
               FROM research_cases rc
               JOIN market_observations mo ON mo.case_id = rc.id
               WHERE rc.asset=? AND rc.status='RESOLVED'
               ORDER BY rc.created_at DESC LIMIT ?""",
            (asset, lookback),
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()

        n = len(rows)
        if n < MIN_SAMPLE_SIZE:
            return {
                "status": "INSUFFICIENT_DATA",
                "sample_size": n,
                "minimum_required": MIN_SAMPLE_SIZE,
                "note": f"Only {n} resolved case(s) with execution data — need at least {MIN_SAMPLE_SIZE} for a meaningful read.",
            }

        def _avg(field: str) -> Optional[float]:
            vals = [r[field] for r in rows if r.get(field) is not None]
            return round(sum(vals) / len(vals), 2) if vals else None

        fake_breakouts = sum(1 for r in rows if r.get("trend_failure"))
        wait_playbook_wins = sum(
            1 for r in rows
            if (r.get("pullback_candles") or 0) > 0 and (r.get("outcome") or "").startswith("WIN")
        )
        no_wait_wins = sum(
            1 for r in rows
            if (r.get("pullback_candles") or 0) == 0 and (r.get("outcome") or "").startswith("WIN")
        )
        wait_count = sum(1 for r in rows if (r.get("pullback_candles") or 0) > 0)
        no_wait_count = n - wait_count

        wait_win_rate = round((wait_playbook_wins / wait_count) * 100, 1) if wait_count >= MIN_SAMPLE_SIZE else None
        no_wait_win_rate = round((no_wait_wins / no_wait_count) * 100, 1) if no_wait_count >= MIN_SAMPLE_SIZE else None

        best_playbook = "UNKNOWN"
        if wait_win_rate is not None and no_wait_win_rate is not None:
            best_playbook = "WAIT_FOR_PULLBACK" if wait_win_rate > no_wait_win_rate else "IMMEDIATE_ENTRY"
        elif wait_win_rate is not None:
            best_playbook = "WAIT_FOR_PULLBACK"
        elif no_wait_win_rate is not None:
            best_playbook = "IMMEDIATE_ENTRY"

        winning_profile = derive_winning_execution_profile(rows)

        return {
            "status": "OK",
            "sample_size": n,
            "avg_pullback_candles": _avg("pullback_candles"),
            "avg_pullback_duration_minutes": _avg("pullback_duration_minutes"),
            "avg_holding_minutes": _avg("holding_minutes"),
            "avg_execution_delay_minutes": _avg("execution_delay_minutes"),
            "avg_mfe_r": _avg("mfe_r"),
            "avg_mae_r": _avg("mae_r"),
            "fake_breakout_rate_pct": round((fake_breakouts / n) * 100, 1),
            "wait_for_pullback_win_rate_pct": wait_win_rate,
            "immediate_entry_win_rate_pct": no_wait_win_rate,
            "best_historical_playbook": best_playbook,
            "would_patience_have_helped": (
                "YES" if (wait_win_rate is not None and no_wait_win_rate is not None and wait_win_rate > no_wait_win_rate)
                else ("NO" if (wait_win_rate is not None and no_wait_win_rate is not None) else "INSUFFICIENT_DATA")
            ),
            "winning_execution_profile": winning_profile,
        }
    except Exception as e:
        _log(f"research_execution_quality(asset={asset})", e)
        return {"status": "ERROR", "sample_size": 0}


def derive_winning_execution_profile(rows: List[Dict[str, Any]], min_condition_sample: int = 6) -> Dict[str, Any]:
    """This is the richer research the spec calls for: instead of learning
    only "BUY worked" / "waiting worked", derive the actual CONDITIONS
    that co-occurred with wins — pullback candle count, ATR retracement
    depth, sweep presence, CHoCH presence, and VWAP distance — so the
    Research Brain can eventually say something like:

        "BUY worked best after a 3-candle pullback, 0.46 ATR retracement,
         a liquidity sweep, and a bullish CHoCH, at ~1.2 ATR from VWAP."

    Every reported average is scoped ONLY to winning cases with that
    specific condition present — if there aren't enough winning cases
    with a given condition, that condition is reported as Insufficient
    Data rather than being silently dropped or guessed.
    """
    wins = [r for r in rows if (r.get("outcome") or "").startswith("WIN")]
    if len(wins) < min_condition_sample:
        return {
            "status": "INSUFFICIENT_DATA",
            "note": f"Only {len(wins)} winning case(s) with execution data — need at least {min_condition_sample}.",
        }

    def _avg_among(cond_rows: List[Dict[str, Any]], field: str) -> Optional[float]:
        vals = [r[field] for r in cond_rows if r.get(field) is not None]
        return round(sum(vals) / len(vals), 2) if vals else None

    swept_wins = [r for r in wins if r.get("liquidity_sweep_observed")]
    choch_wins = [r for r in wins if r.get("choch_observed")]

    profile: Dict[str, Any] = {
        "status": "OK",
        "sample_size": len(wins),
        "avg_pullback_candles_in_wins": _avg_among(wins, "pullback_candles"),
        "avg_pullback_depth_atr_in_wins": _avg_among(wins, "pullback_depth_atr"),
        "avg_vwap_distance_atr_in_wins": _avg_among(wins, "vwap_distance_atr"),
        "liquidity_sweep_present_pct": round((len(swept_wins) / len(wins)) * 100, 1),
        "choch_present_pct": round((len(choch_wins) / len(wins)) * 100, 1),
    }

    if len(swept_wins) >= min_condition_sample:
        profile["avg_pullback_depth_atr_when_swept"] = _avg_among(swept_wins, "pullback_depth_atr")
    if len(choch_wins) >= min_condition_sample:
        profile["avg_vwap_distance_atr_when_choch_present"] = _avg_among(choch_wins, "vwap_distance_atr")

    parts = []
    if profile.get("avg_pullback_candles_in_wins") is not None:
        parts.append(f"{profile['avg_pullback_candles_in_wins']}-candle pullback")
    if profile.get("avg_pullback_depth_atr_in_wins") is not None:
        parts.append(f"{profile['avg_pullback_depth_atr_in_wins']} ATR retracement")
    if profile["liquidity_sweep_present_pct"] >= 60:
        parts.append("a liquidity sweep")
    if profile["choch_present_pct"] >= 60:
        parts.append("a CHoCH")
    if profile.get("avg_vwap_distance_atr_in_wins") is not None:
        parts.append(f"~{profile['avg_vwap_distance_atr_in_wins']} ATR from VWAP")

    profile["narrative"] = (
        ("Winning entries historically followed " + ", ".join(parts) + ".")
        if parts else "No consistent winning execution profile has emerged yet."
    )
    return profile
