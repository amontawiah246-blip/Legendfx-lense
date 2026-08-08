"""
research_brain/counterfactual_engine.py
==========================================
RESEARCH LAYER 4 — Counterfactual Research (What Else Could Have Happened)

For every resolved trade, the Research Brain already knows what happened
with the actual entry that was taken. This module answers a different,
much rarer question: given the SAME real market path after the signal
(the actual candle-by-candle high/low/close — never synthesized), what
would have happened under alternative, purely mechanical entry rules?

    Alternative 1: Immediate entry            -> MAE 0.80R, MFE 2.40R
    Alternative 2: Wait 1 candle               -> MAE 0.55R, MFE 2.40R
    Alternative 3: Wait for liquidity sweep     -> MAE 0.28R, PF +18%
    Alternative 4: Wait for bullish CHoCH       -> Holding time -12%

HARD RULES (same contract as the rest of the Research Brain):
  - This NEVER changes the direction of the trade (BUY stays BUY).
  - This NEVER proposes a different SL/TP than what the Main Engine set —
    it only asks "what if the ENTRY moment had been different, using the
    engine's own levels and the real subsequent path?"
  - Every alternative is simulated against real recorded candles. If the
    candle path wasn't captured for a case, the counterfactual is reported
    as Not Available rather than estimated.
  - This is research feeding the report, never a second execution engine.

Simulation model: deliberately simple and auditable. Each alternative
entry rule picks an entry index into the candle path (immediate = index 0,
"wait N candles" = index N, "wait for condition" = first index at which a
recorded condition-timeline event occurred). From that entry index
onward, MAE/MFE/outcome are computed mechanically against the actual
SL/TP1 levels using candle highs/lows — the same logic the live outcome
checker already uses, just re-run from a later starting point.
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db


def _log(context: str, exc: Exception) -> None:
    print(f"[counterfactual_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _atr_multiple(entry: float, level: float, atr: float) -> Optional[float]:
    if not atr or atr == 0:
        return None
    return round(abs(entry - level) / atr, 3)


def _simulate_from_index(
    candles: List[Dict[str, Any]],
    start_idx: int,
    direction: str,
    entry_price: float,
    sl: float,
    tp1: float,
    atr: Optional[float],
) -> Optional[Dict[str, Any]]:
    """Mechanically replay the real candle path starting at start_idx,
    tracking MAE/MFE in R-multiples and the first of SL/TP1 to be touched.
    Returns None if start_idx is out of range (i.e. the alternative entry
    condition never actually occurred within the recorded path — reported
    as Not Available, never guessed).
    """
    if start_idx >= len(candles) or start_idx < 0:
        return None

    is_bullish = direction in ("BULLISH", "BUY", "LONG")
    risk = abs(entry_price - sl)
    if risk <= 0:
        return None

    mae_price = entry_price
    mfe_price = entry_price
    outcome = "OPEN_AT_END_OF_RECORDED_PATH"
    holding_candles = 0

    for i in range(start_idx, len(candles)):
        c = candles[i]
        high, low = c.get("high"), c.get("low")
        if high is None or low is None:
            continue
        holding_candles += 1

        if is_bullish:
            mae_price = min(mae_price, low)
            mfe_price = max(mfe_price, high)
            if low <= sl:
                outcome = "LOSS"
                break
            if high >= tp1:
                outcome = "WIN_TP1"
                break
        else:
            mae_price = max(mae_price, high)
            mfe_price = min(mfe_price, low)
            if high >= sl:
                outcome = "LOSS"
                break
            if low <= tp1:
                outcome = "WIN_TP1"
                break

    mae_r = round(abs(entry_price - mae_price) / risk, 3)
    mfe_r = round(abs(mfe_price - entry_price) / risk, 3)

    return {
        "entry_index": start_idx,
        "entry_price": round(entry_price, 6),
        "outcome": outcome,
        "mae_r": mae_r,
        "mfe_r": mfe_r,
        "holding_candles": holding_candles,
        "vwap_distance_atr": _atr_multiple(entry_price, candles[start_idx].get("close", entry_price), atr) if atr else None,
    }


def simulate_alternatives(
    direction: str,
    original_entry_price: float,
    sl: float,
    tp1: float,
    atr: Optional[float],
    candles_since_signal: List[Dict[str, Any]],
    condition_timeline: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run the standard set of counterfactual entry alternatives against
    one case's real recorded price path. `condition_timeline` is the same
    kind of {time/iso, event, note} list replay_engine.TimelineBuilder
    produces — used to find the FIRST recorded index at which a
    liquidity sweep / CHoCH actually happened, so "wait for X" is anchored
    to a real observed event, not a guess.
    """
    if not candles_since_signal or len(candles_since_signal) < 2:
        return {
            "status": "NOT_AVAILABLE",
            "note": "No recorded candle path for this case — counterfactual simulation requires the real post-signal price path, which wasn't captured.",
        }

    alternatives: Dict[str, Any] = {}

    immediate = _simulate_from_index(candles_since_signal, 0, direction, original_entry_price, sl, tp1, atr)
    if immediate:
        alternatives["immediate_entry"] = immediate

    for n in (1, 2, 3):
        if n < len(candles_since_signal):
            entry_price_n = candles_since_signal[n].get("close", original_entry_price)
            wait_n = _simulate_from_index(candles_since_signal, n, direction, entry_price_n, sl, tp1, atr)
            if wait_n:
                alternatives[f"wait_{n}_candle" + ("s" if n > 1 else "")] = wait_n

    # Condition-anchored alternatives: find the first index in the
    # recorded candle path that lines up with a real timeline event.
    # We only have candle *indices* here, not the timeline's own
    # timestamps mapped 1:1 to candle epochs in every case, so this is
    # best-effort — if the timeline has no LIQUIDITY_SWEEP / CHOCH event,
    # that alternative is simply omitted rather than guessed.
    if condition_timeline:
        for event_type, key in (("LIQUIDITY_SWEEP", "wait_for_liquidity_sweep"), ("CHOCH", "wait_for_choch")):
            evt = next((e for e in condition_timeline if e.get("event") == event_type), None)
            if evt is None:
                continue
            evt_iso = evt.get("iso")
            idx = None
            if evt_iso:
                for i, c in enumerate(candles_since_signal):
                    c_epoch = c.get("epoch")
                    if c_epoch is None:
                        continue
                    try:
                        import datetime as _dt
                        c_iso = _dt.datetime.fromtimestamp(c_epoch, tz=_dt.timezone.utc).isoformat()
                        if c_iso >= evt_iso:
                            idx = i
                            break
                    except Exception:
                        continue
            if idx is not None and idx < len(candles_since_signal):
                entry_price_c = candles_since_signal[idx].get("close", original_entry_price)
                sim = _simulate_from_index(candles_since_signal, idx, direction, entry_price_c, sl, tp1, atr)
                if sim:
                    alternatives[key] = sim

    if not alternatives:
        return {"status": "NOT_AVAILABLE", "note": "Recorded path too short to simulate any alternative."}

    return {"status": "OK", "alternatives": alternatives}


def record_counterfactuals(case_id: int, counterfactual_result: Dict[str, Any]) -> bool:
    """Persist the counterfactual simulation result for one case, so it
    can be aggregated later (get_counterfactual_research) instead of
    re-simulating on every query."""
    if counterfactual_result.get("status") != "OK":
        return False
    try:
        db.init_db()
        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()
        import json as _json
        c.execute(
            """INSERT INTO counterfactual_cases (case_id, created_at, alternatives_json)
               VALUES (?,?,?)
               ON CONFLICT(case_id) DO UPDATE SET
                 created_at=excluded.created_at, alternatives_json=excluded.alternatives_json
            """,
            (case_id, ts, _json.dumps(counterfactual_result.get("alternatives", {}), default=str)),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"record_counterfactuals(case_id={case_id})", e)
        try:
            conn.close()
        except Exception:
            pass
        return False


def get_counterfactual_research(asset: str, lookback: int = 300, min_sample: int = 8) -> Dict[str, Any]:
    """Aggregate counterfactual simulations across resolved cases for this
    asset, answering the specific execution-research questions from the
    spec: would waiting have reduced MAE, improved profit factor, or
    shortened holding time — measured against the SAME real market paths
    the actual trades occurred in, not a separate backtest.
    """
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            """SELECT cc.alternatives_json, rc.outcome
               FROM counterfactual_cases cc
               JOIN research_cases rc ON rc.id = cc.case_id
               WHERE rc.asset=? ORDER BY rc.created_at DESC LIMIT ?""",
            (asset, lookback),
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()

        import json as _json
        parsed_rows = []
        for r in rows:
            try:
                parsed_rows.append(_json.loads(r["alternatives_json"] or "{}"))
            except Exception:
                continue

        n = len(parsed_rows)
        if n < min_sample:
            return {
                "status": "INSUFFICIENT_DATA",
                "sample_size": n,
                "minimum_required": min_sample,
            }

        def _agg(key: str) -> Optional[Dict[str, Any]]:
            vals = [r[key] for r in parsed_rows if key in r]
            if len(vals) < min_sample:
                return None
            avg_mae = round(sum(v["mae_r"] for v in vals) / len(vals), 3)
            avg_mfe = round(sum(v["mfe_r"] for v in vals) / len(vals), 3)
            wins = sum(1 for v in vals if (v.get("outcome") or "").startswith("WIN"))
            win_rate = round((wins / len(vals)) * 100, 1)
            avg_holding = round(sum(v.get("holding_candles", 0) for v in vals) / len(vals), 1)
            return {
                "sample_size": len(vals),
                "avg_mae_r": avg_mae,
                "avg_mfe_r": avg_mfe,
                "win_rate_pct": win_rate,
                "avg_holding_candles": avg_holding,
            }

        summary = {}
        for key, label in (
            ("immediate_entry", "immediate_entry"),
            ("wait_1_candle", "wait_1_candle"),
            ("wait_2_candles", "wait_2_candles"),
            ("wait_3_candles", "wait_3_candles"),
            ("wait_for_liquidity_sweep", "wait_for_liquidity_sweep"),
            ("wait_for_choch", "wait_for_choch"),
        ):
            agg = _agg(key)
            if agg:
                summary[label] = agg

        best_key, best_mae = None, None
        for key, agg in summary.items():
            if best_mae is None or agg["avg_mae_r"] < best_mae:
                best_mae = agg["avg_mae_r"]
                best_key = key

        mae_improvement_pct = None
        if best_key and best_key != "immediate_entry" and "immediate_entry" in summary and summary["immediate_entry"]["avg_mae_r"] > 0:
            base = summary["immediate_entry"]["avg_mae_r"]
            mae_improvement_pct = round(((base - best_mae) / base) * 100, 1)

        return {
            "status": "OK",
            "sample_size": n,
            "alternatives_summary": summary,
            "best_alternative_by_mae": best_key,
            "mae_improvement_pct_vs_immediate": mae_improvement_pct,
        }
    except Exception as e:
        _log(f"get_counterfactual_research(asset={asset})", e)
        return {"status": "ERROR", "sample_size": 0}
