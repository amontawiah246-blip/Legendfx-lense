"""
research_brain/fingerprint_versioning.py
==========================================
RESEARCH SYSTEM VERSIONING ("git for the research engine")

Not about versioning trades — about versioning the logic that produced
each historical case, so years from now you can tell exactly which
fingerprint schema, similarity weighting, embedding scheme, and execution
research logic generated any given case_id.

This is intentionally simple: one row per case in `research_versions`,
stamped at capture time from the CURRENT_VERSIONS constants below. When
any subsystem's schema changes in a way that would make old and new cases
non-comparable, bump the relevant constant here AND in that subsystem's
own module (fingerprint.py doesn't currently define a version constant of
its own — this module is the single source of truth for all four
version numbers, so there is exactly one place to bump, not four).

Mixing versions is NOT an error — hierarchical_search / vector_engine
still compare across versions where the field sets still line up — but
every evidence package reports the version mix it drew from, so nothing
is silently presented as more consistent than it is.
"""

import sys
import traceback
from typing import Any, Dict, Optional

from . import db
from . import vector_engine

# Bump whenever fingerprint.py's DETAIL_FIELD_GROUPS / CATEGORY_FIELDS
# changes in a way that adds/removes/renames a field.
FINGERPRINT_VERSION = 1

# Bump whenever similarity_engine.py's weight tables or scoring formula
# changes in a way that would make an old score_similarity result not
# directly comparable to a new one.
SIMILARITY_VERSION = 1

# Mirrors vector_engine.EMBEDDING_VERSION — kept as its own constant here
# (rather than importing and re-exporting) so this module stays the
# single readable source of truth for "what version is everything at",
# while vector_engine remains the source of truth for the encoding itself.
EMBEDDING_VERSION = vector_engine.EMBEDDING_VERSION

# Bump whenever execution_engine.py's playbook-detection rules change.
EXECUTION_VERSION = 1

CURRENT_VERSIONS: Dict[str, int] = {
    "fingerprint_version": FINGERPRINT_VERSION,
    "similarity_version": SIMILARITY_VERSION,
    "embedding_version": EMBEDDING_VERSION,
    "execution_version": EXECUTION_VERSION,
}


def _log(context: str, exc: Exception) -> None:
    print(f"[fingerprint_versioning] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def stamp_case_version(case_id: int) -> bool:
    """Record the current research-system version set against a case.
    Call once at capture time (memory_engine.capture_case), right after
    the case_id is known."""
    conn = None
    try:
        db.init_db()
        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()
        c.execute(
            """INSERT INTO research_versions
               (case_id, created_at, fingerprint_version, similarity_version,
                embedding_version, execution_version)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(case_id) DO UPDATE SET
                 fingerprint_version=excluded.fingerprint_version,
                 similarity_version=excluded.similarity_version,
                 embedding_version=excluded.embedding_version,
                 execution_version=excluded.execution_version""",
            (case_id, ts, FINGERPRINT_VERSION, SIMILARITY_VERSION, EMBEDDING_VERSION, EXECUTION_VERSION),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"stamp_case_version(case_id={case_id})", e)
        try:
            if conn:
                conn.close()
        except Exception:
            pass
        return False


def get_case_version(case_id: int) -> Optional[Dict[str, Any]]:
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        c.execute("SELECT * FROM research_versions WHERE case_id=?", (case_id,))
        row = c.fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        _log(f"get_case_version(case_id={case_id})", e)
        return None


def get_version_distribution(asset: Optional[str] = None) -> Dict[str, Any]:
    """Reports how many resolved cases exist under each fingerprint
    version for an asset (or the whole database). Useful for deciding
    when it's worth running vector_engine.reembed_all after a schema
    bump — if the vast majority of history is still on an old version,
    a fresh evidence package is quietly drawing on stale-schema
    comparisons more than it might look."""
    try:
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        asset_clause = "WHERE rc.asset=?" if asset else ""
        params = [asset] if asset else []
        c.execute(
            f"""SELECT rv.fingerprint_version, COUNT(*) as n
                FROM research_versions rv
                JOIN research_cases rc ON rc.id = rv.case_id
                {asset_clause}
                GROUP BY rv.fingerprint_version
                ORDER BY rv.fingerprint_version DESC""",
            params,
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return {
            "status": "OK",
            "current_fingerprint_version": FINGERPRINT_VERSION,
            "distribution": rows,
            "is_up_to_date": (not rows) or (rows[0]["fingerprint_version"] == FINGERPRINT_VERSION and len(rows) == 1),
        }
    except Exception as e:
        _log("get_version_distribution", e)
        return {"status": "ERROR", "distribution": []}
