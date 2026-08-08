"""
research_brain/archive_engine.py
==================================
JSON ARCHIVE LAYER

Exports each RESOLVED case as a single, human-readable JSON document under
research_archive/YYYY/MM/CASE_<asset>_<case_id>_<date>.json, bundling
everything the Research Brain knows about that case: market snapshot,
fingerprint, AI prediction, outcome, replay timeline, reflection,
counterfactual research, quality score, and version stamps.

IMPORTANT — read before relying on this for backup:
    SQLite (research_brain.db) remains the single source of truth. This
    archive is a BEST-EFFORT, portable, human-readable export — not a
    guaranteed durable backup. This app runs as a subprocess spawned
    fresh per request in an environment (Google AI Studio) whose
    filesystem persistence across redeploys is NOT something this code
    can verify or guarantee. If you need real backups, periodically pull
    research_archive/ (or research_brain.db itself) to storage you
    control — don't assume files written here survive indefinitely.

Export is idempotent: re-running archive_case() for the same case_id just
overwrites that case's file and updates its archive_ledger row — safe to
call repeatedly, e.g. as part of a periodic re-sync job.
"""

import json
import os
import sys
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from . import db
from . import memory_engine
from . import quality_engine
from . import fingerprint_versioning

ARCHIVE_VERSION = 1

# Rooted next to the research_brain package itself (same directory family
# as research_brain.db) rather than a path assumption about the wider app,
# so this works regardless of where the app's cwd ends up.
_ARCHIVE_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "research_archive")


def _log(context: str, exc: Exception) -> None:
    print(f"[archive_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _safe_json_load(raw: Optional[str]) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _archive_path_for(case_id: int, asset: str, created_at: str) -> str:
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except Exception:
        dt = datetime.now(timezone.utc)
    year, month = f"{dt.year:04d}", f"{dt.month:02d}"
    safe_asset = (asset or "UNKNOWN").replace("/", "-").replace(" ", "_")
    filename = f"CASE_{safe_asset}_{case_id}_{dt.strftime('%Y%m%d')}.json"
    return os.path.join(_ARCHIVE_ROOT, year, month, filename)


def build_case_bundle(case_id: int) -> Optional[Dict[str, Any]]:
    """Assemble the complete archive document for one case from every
    table that references it. Read-only — never writes anything itself
    (see archive_case for the write step). Returns None only if the base
    case row doesn't exist; every other section degrades gracefully to
    null/empty rather than failing the whole bundle.
    """
    try:
        case = memory_engine.get_case(case_id)
        if not case:
            return None

        snapshot_row = memory_engine.get_snapshot(case_id)
        snapshot = _safe_json_load((snapshot_row or {}).get("snapshot_json")) if snapshot_row else None
        feature_vector = _safe_json_load((snapshot_row or {}).get("feature_vector_json")) if snapshot_row else None

        conn = db.get_conn(row_factory=True)
        c = conn.cursor()

        c.execute("SELECT * FROM ai_predictions WHERE case_id=?", (case_id,))
        row = c.fetchone()
        ai_prediction = dict(row) if row else None
        if ai_prediction and ai_prediction.get("expected_risks_json"):
            ai_prediction["expected_risks"] = _safe_json_load(ai_prediction.pop("expected_risks_json"))

        c.execute("SELECT * FROM market_observations WHERE case_id=?", (case_id,))
        row = c.fetchone()
        observation = dict(row) if row else None
        if observation:
            observation["story"] = _safe_json_load(observation.pop("story_json", None))
            observation["candle_path"] = _safe_json_load(observation.pop("candle_path_json", None))

        c.execute("SELECT * FROM reflections WHERE case_id=?", (case_id,))
        row = c.fetchone()
        reflection = dict(row) if row else None

        c.execute("SELECT * FROM counterfactual_cases WHERE case_id=?", (case_id,))
        row = c.fetchone()
        counterfactual = None
        if row:
            counterfactual = dict(row)
            counterfactual["alternatives"] = _safe_json_load(counterfactual.pop("alternatives_json", None))

        c.execute("SELECT * FROM research_reports WHERE case_id=?", (case_id,))
        row = c.fetchone()
        evidence_at_signal_time = None
        if row:
            evidence_at_signal_time = _safe_json_load(row["evidence_package_json"])

        conn.close()

        quality = quality_engine.get_quality(case_id)
        version = fingerprint_versioning.get_case_version(case_id)

        return {
            "archive_version": ARCHIVE_VERSION,
            "case_id": case_id,
            "case": case,
            "market_snapshot": snapshot,
            "fingerprint": feature_vector,
            "ai_prediction": ai_prediction,
            "outcome_observation": observation,
            "reflection": reflection,
            "counterfactual_research": counterfactual,
            "evidence_package_at_signal_time": evidence_at_signal_time,
            "research_quality": quality,
            "research_system_versions": version,
        }
    except Exception as e:
        _log(f"build_case_bundle(case_id={case_id})", e)
        return None


def archive_case(case_id: int) -> Dict[str, Any]:
    """Export one case to research_archive/YYYY/MM/... and record it in
    archive_ledger. Only meaningful for RESOLVED cases (an OPEN case's
    bundle is incomplete by definition) — call this from
    orchestrator.resolve_and_learn once resolution succeeds. Safe to
    re-run; overwrites the same file and upserts the ledger row.
    """
    conn = None
    try:
        bundle = build_case_bundle(case_id)
        if not bundle:
            return {"status": "CASE_NOT_FOUND", "case_id": case_id}

        case = bundle["case"]
        path = _archive_path_for(case_id, case.get("asset", "UNKNOWN"), case.get("created_at") or db.now_iso())
        os.makedirs(os.path.dirname(path), exist_ok=True)

        with open(path, "w", encoding="utf-8") as f:
            json.dump(bundle, f, indent=2, default=str)

        ts = db.now_iso()
        conn = db.get_conn()
        c = conn.cursor()
        c.execute(
            """INSERT INTO archive_ledger (case_id, archived_at, archive_path, archive_version)
               VALUES (?,?,?,?)
               ON CONFLICT(case_id) DO UPDATE SET
                 archived_at=excluded.archived_at, archive_path=excluded.archive_path,
                 archive_version=excluded.archive_version""",
            (case_id, ts, path, ARCHIVE_VERSION),
        )
        conn.commit()
        conn.close()

        return {"status": "OK", "case_id": case_id, "path": path}
    except Exception as e:
        _log(f"archive_case(case_id={case_id})", e)
        try:
            if conn:
                conn.close()
        except Exception:
            pass
        return {"status": "ERROR", "case_id": case_id, "error": str(e)}


def backfill_archive(asset: Optional[str] = None, limit: int = 500) -> Dict[str, Any]:
    """Archive every RESOLVED case not yet in archive_ledger (or whose
    ledger entry predates the current ARCHIVE_VERSION). Intended as an
    occasional maintenance operation, not something run on every signal.
    """
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        asset_clause = "AND rc.asset=?" if asset else ""
        params = [asset] if asset else []
        c.execute(
            f"""SELECT rc.id FROM research_cases rc
                LEFT JOIN archive_ledger al ON al.case_id = rc.id
                WHERE rc.status='RESOLVED' {asset_clause}
                  AND (al.case_id IS NULL OR al.archive_version < ?)
                ORDER BY rc.created_at DESC LIMIT ?""",
            params + [ARCHIVE_VERSION, limit],
        )
        rows = c.fetchall()
        conn.close()

        archived, failed = 0, 0
        for row in rows:
            result = archive_case(row["id"])
            if result.get("status") == "OK":
                archived += 1
            else:
                failed += 1

        return {"status": "OK", "archived": archived, "failed": failed, "candidates": len(rows)}
    except Exception as e:
        _log("backfill_archive", e)
        return {"status": "ERROR", "archived": 0, "failed": 0, "error": str(e)}
