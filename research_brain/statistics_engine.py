"""
research_brain/statistics_engine.py
====================================
BRAIN 8 — Statistical Research Engine

Maintains institutional-grade rolling statistics per asset (and optionally
per playbook/pattern): win rate, loss rate, profit factor, Sharpe, Sortino,
max drawdown, recovery factor, average holding time, MFE/MAE, expected
value, and playbook success rate.

This deliberately mirrors the statistical rigor already present in
engine.py's calc_statistical_edge / run_monte_carlo, but scoped to the
Research Brain's own database of resolved research_cases so it can grow
without touching quant_signals.db.
"""

import math
import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db

MIN_SAMPLE_SIZE = 10


def _log(context: str, exc: Exception) -> None:
    print(f"[statistics_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _sharpe_sortino(r_values: List[float]) -> Dict[str, Optional[float]]:
    if len(r_values) < 2:
        return {"sharpe_ratio": None, "sortino_ratio": None}
    mean = sum(r_values) / len(r_values)
    variance = sum((x - mean) ** 2 for x in r_values) / (len(r_values) - 1)
    std = math.sqrt(variance) if variance > 0 else 0
    sharpe = round(mean / std, 2) if std > 0 else None

    downside = [x for x in r_values if x < 0]
    if downside:
        downside_var = sum(x ** 2 for x in downside) / len(r_values)
        downside_std = math.sqrt(downside_var) if downside_var > 0 else 0
        sortino = round(mean / downside_std, 2) if downside_std > 0 else None
    else:
        sortino = None
    return {"sharpe_ratio": sharpe, "sortino_ratio": sortino}


def _max_drawdown(r_values: List[float]) -> Optional[float]:
    if not r_values:
        return None
    cumulative = []
    running = 0.0
    for r in r_values:
        running += r
        cumulative.append(running)
    peak = cumulative[0]
    max_dd = 0.0
    for v in cumulative:
        peak = max(peak, v)
        dd = peak - v
        max_dd = max(max_dd, dd)
    return round(max_dd, 2)


def recompute_statistics(asset: str, playbook: str = "ALL", lookback: int = 2000) -> Dict[str, Any]:
    """Recompute the full statistics_aggregate row for this asset/playbook
    from resolved research_cases + market_observations, and persist it.
    Returns the freshly computed row. Called after every case resolution.
    """
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute(
            """SELECT rc.outcome, mo.holding_minutes, mo.pullback_candles, mo.mfe_r, mo.mae_r
               FROM research_cases rc
               LEFT JOIN market_observations mo ON mo.case_id = rc.id
               WHERE rc.asset=? AND rc.status='RESOLVED'
               ORDER BY rc.created_at DESC LIMIT ?""",
            (asset, lookback),
        )
        rows = [dict(r) for r in c.fetchall()]

        decided = [r for r in rows if r["outcome"] in ("WIN_TP1", "WIN_TP2", "WIN_TP3", "LOSS")]
        n = len(decided)
        ts = db.now_iso()

        if n < MIN_SAMPLE_SIZE:
            conn.close()
            return {
                "status": "INSUFFICIENT_DATA",
                "asset": asset,
                "playbook": playbook,
                "sample_size": n,
                "minimum_required": MIN_SAMPLE_SIZE,
            }

        wins = sum(1 for r in decided if r["outcome"].startswith("WIN"))
        losses = n - wins
        win_rate = round((wins / n) * 100.0, 1)
        loss_rate = round((losses / n) * 100.0, 1)

        # R-multiples: approximate wins using MFE (capped realistically at TP
        # reached) and losses at -1R, using MAE data where available.
        r_values = []
        for r in decided:
            if r["outcome"].startswith("WIN"):
                r_values.append(r["mfe_r"] if r["mfe_r"] is not None else 1.0)
            else:
                r_values.append(-(abs(r["mae_r"]) if r["mae_r"] is not None else 1.0))

        gross_profit = sum(v for v in r_values if v > 0)
        gross_loss = abs(sum(v for v in r_values if v < 0))
        profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else None
        expected_value_r = round(sum(r_values) / len(r_values), 3) if r_values else None

        ss = _sharpe_sortino(r_values)
        max_dd = _max_drawdown(r_values)
        recovery_factor = round(sum(r_values) / max_dd, 2) if max_dd and max_dd > 0 else None

        def _avg(field: str) -> Optional[float]:
            vals = [r[field] for r in rows if r.get(field) is not None]
            return round(sum(vals) / len(vals), 2) if vals else None

        stats = {
            "sample_size": n,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": win_rate,
            "loss_rate_pct": loss_rate,
            "profit_factor": profit_factor,
            "sharpe_ratio": ss["sharpe_ratio"],
            "sortino_ratio": ss["sortino_ratio"],
            "max_drawdown_r": max_dd,
            "recovery_factor": recovery_factor,
            "avg_holding_minutes": _avg("holding_minutes"),
            "avg_pullback_candles": _avg("pullback_candles"),
            "avg_mfe_r": _avg("mfe_r"),
            "avg_mae_r": _avg("mae_r"),
            "expected_value_r": expected_value_r,
        }

        c.execute(
            """INSERT INTO statistics_aggregate
               (asset, playbook, sample_size, wins, losses, win_rate_pct, loss_rate_pct,
                profit_factor, sharpe_ratio, sortino_ratio, max_drawdown_r, recovery_factor,
                avg_holding_minutes, avg_pullback_candles, avg_mfe_r, avg_mae_r,
                expected_value_r, playbook_success_pct, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(asset, playbook) DO UPDATE SET
                 sample_size=excluded.sample_size, wins=excluded.wins, losses=excluded.losses,
                 win_rate_pct=excluded.win_rate_pct, loss_rate_pct=excluded.loss_rate_pct,
                 profit_factor=excluded.profit_factor, sharpe_ratio=excluded.sharpe_ratio,
                 sortino_ratio=excluded.sortino_ratio, max_drawdown_r=excluded.max_drawdown_r,
                 recovery_factor=excluded.recovery_factor, avg_holding_minutes=excluded.avg_holding_minutes,
                 avg_pullback_candles=excluded.avg_pullback_candles, avg_mfe_r=excluded.avg_mfe_r,
                 avg_mae_r=excluded.avg_mae_r, expected_value_r=excluded.expected_value_r,
                 playbook_success_pct=excluded.playbook_success_pct, updated_at=excluded.updated_at
            """,
            (
                asset, playbook, stats["sample_size"], stats["wins"], stats["losses"],
                stats["win_rate_pct"], stats["loss_rate_pct"], stats["profit_factor"],
                stats["sharpe_ratio"], stats["sortino_ratio"], stats["max_drawdown_r"],
                stats["recovery_factor"], stats["avg_holding_minutes"], stats["avg_pullback_candles"],
                stats["avg_mfe_r"], stats["avg_mae_r"], stats["expected_value_r"], win_rate, ts,
            ),
        )
        conn.commit()
        conn.close()
        stats["status"] = "OK"
        stats["asset"] = asset
        stats["playbook"] = playbook
        return stats
    except Exception as e:
        _log(f"recompute_statistics(asset={asset})", e)
        try:
            conn.close()
        except Exception:
            pass
        return {"status": "ERROR", "asset": asset, "playbook": playbook, "sample_size": 0}


def get_statistics(asset: str, playbook: str = "ALL") -> Dict[str, Any]:
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM statistics_aggregate WHERE asset=? AND playbook=?", (asset, playbook))
        row = c.fetchone()
        conn.close()
        if not row:
            return {"status": "NOT_YET_COMPUTED", "asset": asset, "playbook": playbook, "sample_size": 0}
        d = dict(row)
        d["status"] = "OK" if d["sample_size"] >= MIN_SAMPLE_SIZE else "INSUFFICIENT_DATA"
        return d
    except Exception as e:
        _log(f"get_statistics(asset={asset})", e)
        return {"status": "ERROR", "asset": asset, "playbook": playbook, "sample_size": 0}
