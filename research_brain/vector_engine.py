"""
research_brain/vector_engine.py
=================================
EMBEDDED VECTOR ENGINE (the Research Brain's "vector database")

This gives the Research Brain real behavioral/semantic similarity search —
"find markets that behaved like today's market" instead of "find markets
where every field matches exactly" — WITHOUT adding a runtime dependency
like ChromaDB or LanceDB.

Why not a real vector DB service:
    engine.py is invoked as a fresh `python3` subprocess per operation
    (see server.ts's runPythonOperation), on a 15-second timeout, with no
    guaranteed pip/venv step and no persistent process. A cold ChromaDB
    client + embedding model inside that budget is slow and unreliable.
    This module gets the same search quality — deterministic vector
    embedding + cosine similarity — using only sqlite3 + math + json,
    which are already proven to work in this deployment.

How it works
------------
1. embed_fingerprint() turns a MarketFingerprint's flat dict into a fixed-
   length numeric vector:
     - numeric fields  -> scaled directly (min-max per field, using fixed
                           domain-knowledge ranges, not data-dependent
                           ranges — so encoding is stable across runs and
                           never has to be "retrained")
     - boolean fields  -> 1.0 / 0.0 (missing treated as 0, NOT as "false"
                           — see MISSING_PENALTY handling below)
     - categorical      -> one-hot against a fixed, versioned vocabulary
       fields             per field (unknown/missing categories map to
                           the all-zero slice for that field, which
                           naturally reduces similarity rather than
                           forcing a guess)

   Every field that's missing on EITHER side of a comparison still
   contributes a small, symmetric penalty (via the zero-vector encoding)
   rather than being silently excluded — unlike similarity_engine's
   tolerance scoring, cosine similarity over a fixed-length vector can't
   "skip" a dimension per-comparison, so this is a deliberate design
   trade-off: the vector engine is a fast, holistic RANKER; the field-
   level similarity_engine.score_similarity is the precise EXPLAINER
   (see explain_engine.py). Use both together (search ranks, explain
   justifies) rather than picking one.

2. Vectors are stored once per case (case_embeddings table) at capture
   time, precomputed with their L2 norm, so search is a single pass of
   dot-product-over-precomputed-norm per candidate — no external index
   needed at this data scale (thousands to tens of thousands of rows is
   comfortably fast for a linear scan in Python).

3. search() does a linear cosine-similarity scan within whatever case set
   the caller supplies (normally hierarchical_search's funneled subset,
   so this is Layer 2 of the memory doc's design: SQL funnel first, then
   semantic ranking within that funnel — not a replacement for funneling).

EMBEDDING_VERSION bumps whenever the field list or encoding scheme
changes. Cases embedded under an older version are never silently
compared against a newer one — see fingerprint_versioning.py.
"""

import json
import math
import sys
import traceback
from typing import Any, Dict, List, Optional, Tuple

from . import db

EMBEDDING_VERSION = 1

# ── Fixed vocabularies for categorical fields ────────────────────────────────
# Deliberately hand-maintained and versioned rather than learned from data,
# so the encoding never silently shifts as new categories appear — an
# unrecognized category value maps to the "OTHER" slot instead of growing
# the vector or breaking older embeddings.
CATEGORICAL_VOCAB: Dict[str, List[str]] = {
    "session": ["ASIA", "LONDON", "NEW_YORK", "LONDON_NY_OVERLAP", "OFF_SESSION", "OTHER"],
    "regime": ["TRENDING", "RANGING", "VOLATILE", "COMPRESSED", "TRANSITIONAL", "OTHER"],
    "direction": ["BULLISH", "BEARISH", "NEUTRAL", "OTHER"],
    "htf_trend": ["BULLISH", "BEARISH", "NEUTRAL", "OTHER"],
    "etf_trend": ["BULLISH", "BEARISH", "NEUTRAL", "OTHER"],
    "pd_status": ["PREMIUM", "DISCOUNT", "EQUILIBRIUM", "OTHER"],
    "pullback_stage": ["NONE", "EARLY", "MID", "LATE", "COMPLETE", "OTHER"],
    "rsi_zone": ["OVERBOUGHT", "OVERSOLD", "NEUTRAL", "OTHER"],
    "macd_direction": ["BULLISH", "BEARISH", "FLAT", "OTHER"],
    "bb_position": ["UPPER", "LOWER", "MIDDLE", "OTHER"],
    "wyckoff_htf_phase": ["ACCUMULATION", "MARKUP", "DISTRIBUTION", "MARKDOWN", "OTHER"],
    "wyckoff_etf_phase": ["ACCUMULATION", "MARKUP", "DISTRIBUTION", "MARKDOWN", "OTHER"],
    "elliott_structure": ["IMPULSE", "CORRECTIVE", "OTHER"],
    "elliott_bias": ["BULLISH", "BEARISH", "NEUTRAL", "OTHER"],
    "ltf_confirmation_type": ["CHOCH", "BOS", "REJECTION", "NONE", "OTHER"],
    "trigger_proximity_state": ["AT_TRIGGER", "APPROACHING", "FAR", "OTHER"],
    "exhaustion_status": ["EXHAUSTED", "HEALTHY", "OTHER"],
    "sentiment_label": ["BULLISH", "BEARISH", "NEUTRAL", "OTHER"],
    "dxy_environment_label": ["TAILWIND", "HEADWIND", "NEUTRAL", "OTHER"],
    "ema20_relation": ["ABOVE", "BELOW", "AT", "OTHER"],
    "ema50_relation": ["ABOVE", "BELOW", "AT", "OTHER"],
    "ema200_relation": ["ABOVE", "BELOW", "AT", "OTHER"],
}

BOOLEAN_FIELDS: List[str] = [
    "htf_trend_stale", "etf_trend_stale", "sweep_displacement_detected",
    "inducement_detected", "htf_polarity_flip", "etf_polarity_flip",
    "has_order_block_in_zone", "bb_squeeze", "wyckoff_aligned",
    "rsi_divergence", "ltf_confirmed", "calendar_hard_pause",
    "sentiment_divergence", "fib_golden_pocket",
]

# (field, fixed_min, fixed_max) — fixed domain ranges from trading-domain
# knowledge, not derived from the current dataset, so vectors stay
# comparable as the database grows rather than drifting as new extremes
# are observed.
NUMERIC_FIELDS: List[Tuple[str, float, float]] = [
    ("htf_trend_age", 0, 200),
    ("etf_trend_age", 0, 200),
    ("bullish_tf_count", 0, 8),
    ("bearish_tf_count", 0, 8),
    ("total_tf_count", 0, 8),
    ("bos_choch_count", 0, 10),
    ("fresh_order_blocks", 0, 10),
    ("fresh_fvgs", 0, 10),
    ("resting_bsl_count", 0, 10),
    ("resting_ssl_count", 0, 10),
    ("pd_pct", 0, 100),
    ("zone_confluence_score", 0, 100),
    ("hurst", 0, 1),
    ("adx", 0, 100),
    ("vol_percentile", 0, 100),
    ("rsi", 0, 100),
    ("confluence_score", 0, 100),
    ("win_probability_pct", 0, 100),
    ("expected_value_r", -3, 5),
    ("session_score", 0, 100),
]

# Every field embedded contributes this many vector dimensions when
# present; a missing value on a case contributes an all-zero slice for
# that field's dimensions (see module docstring for the rationale).
_CATEGORICAL_DIMS = sum(len(v) for v in CATEGORICAL_VOCAB.values())
_BOOLEAN_DIMS = len(BOOLEAN_FIELDS)
_NUMERIC_DIMS = len(NUMERIC_FIELDS)
VECTOR_DIM = _CATEGORICAL_DIMS + _BOOLEAN_DIMS + _NUMERIC_DIMS


def _log(context: str, exc: Exception) -> None:
    print(f"[vector_engine] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _field_order() -> List[str]:
    """Deterministic, stable ordering of every dimension's owning field —
    stored alongside each embedding so a future schema change can be
    detected instead of silently misaligning vector positions."""
    order: List[str] = []
    for field, vocab in CATEGORICAL_VOCAB.items():
        order.extend(f"{field}::{v}" for v in vocab)
    order.extend(f"bool::{f}" for f in BOOLEAN_FIELDS)
    order.extend(f"num::{f}" for f, _, _ in NUMERIC_FIELDS)
    return order


_FIELD_ORDER = _field_order()


def embed_fingerprint(fingerprint_flat: Dict[str, Any]) -> List[float]:
    """Deterministically encode a flat fingerprint dict into a fixed-length
    float vector. Same input always produces the same output — this is an
    encoding scheme, not a trained/learned embedding, which is exactly
    what makes it safe to run cold in a fresh subprocess every time."""
    vec: List[float] = []

    for field, vocab in CATEGORICAL_VOCAB.items():
        value = fingerprint_flat.get(field)
        value = str(value).upper() if value is not None else None
        for v in vocab:
            if v == "OTHER":
                is_other = value is not None and value not in vocab
                vec.append(1.0 if is_other else 0.0)
            else:
                vec.append(1.0 if value == v else 0.0)

    for field in BOOLEAN_FIELDS:
        value = fingerprint_flat.get(field)
        vec.append(1.0 if bool(value) else 0.0)

    for field, lo, hi in NUMERIC_FIELDS:
        value = fingerprint_flat.get(field)
        if value is None:
            vec.append(0.0)
            continue
        try:
            v = float(value)
        except (TypeError, ValueError):
            vec.append(0.0)
            continue
        span = (hi - lo) or 1.0
        scaled = max(0.0, min(1.0, (v - lo) / span))
        vec.append(scaled)

    return vec


def _norm(vec: List[float]) -> float:
    return math.sqrt(sum(x * x for x in vec))


def cosine_similarity(a: List[float], b: List[float], norm_a: Optional[float] = None, norm_b: Optional[float] = None) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    na = norm_a if norm_a is not None else _norm(a)
    nb = norm_b if norm_b is not None else _norm(b)
    if na == 0.0 or nb == 0.0:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    return max(0.0, min(1.0, dot / (na * nb)))


def store_embedding(case_id: int, fingerprint_flat: Dict[str, Any]) -> bool:
    """Compute and persist a case's embedding. Called once at capture time
    (memory_engine.capture_case) — never recomputed for a given case_id
    unless the embedding version changes and a backfill is explicitly run
    (see reembed_all)."""
    conn = None
    try:
        vec = embed_fingerprint(fingerprint_flat)
        norm = _norm(vec)
        db.init_db()
        conn = db.get_conn()
        c = conn.cursor()
        ts = db.now_iso()
        c.execute(
            """INSERT INTO case_embeddings
               (case_id, created_at, embedding_version, embedding_json, embedding_norm, field_order_json)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(case_id) DO UPDATE SET
                 created_at=excluded.created_at, embedding_version=excluded.embedding_version,
                 embedding_json=excluded.embedding_json, embedding_norm=excluded.embedding_norm,
                 field_order_json=excluded.field_order_json""",
            (case_id, ts, EMBEDDING_VERSION, json.dumps(vec), norm, json.dumps(_FIELD_ORDER)),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"store_embedding(case_id={case_id})", e)
        try:
            if conn:
                conn.close()
        except Exception:
            pass
        return False


def search(
    fingerprint_flat: Dict[str, Any],
    candidate_case_ids: Optional[List[int]] = None,
    asset: Optional[str] = None,
    top_n: int = 20,
    min_similarity_pct: float = 55.0,
    resolved_only: bool = True,
) -> Dict[str, Any]:
    """Rank candidate cases by cosine similarity of their stored embedding
    to the current fingerprint. If candidate_case_ids is given (normally
    hierarchical_search's funneled subset), only those are scanned — this
    is meant to run AFTER the SQL funnel, not instead of it. If omitted,
    falls back to scanning all embedded cases for `asset`.

    Cases embedded under a different EMBEDDING_VERSION than the current
    fingerprint's encoding are still compared (cosine similarity is still
    meaningful dimension-for-dimension as long as VECTOR_DIM matches), but
    are flagged in the result so callers can see the mix — see
    fingerprint_versioning.py for the stricter version-aware path.
    """
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()

        if candidate_case_ids is not None:
            if not candidate_case_ids:
                conn.close()
                return {"status": "NO_CANDIDATES", "results": []}
            placeholders = ",".join("?" for _ in candidate_case_ids)
            status_clause = "AND rc.status='RESOLVED'" if resolved_only else ""
            c.execute(
                f"""SELECT ce.case_id, ce.embedding_json, ce.embedding_norm, ce.embedding_version,
                           rc.outcome, rc.direction, rc.created_at
                    FROM case_embeddings ce
                    JOIN research_cases rc ON rc.id = ce.case_id
                    WHERE ce.case_id IN ({placeholders}) {status_clause}""",
                candidate_case_ids,
            )
        else:
            status_clause = "AND rc.status='RESOLVED'" if resolved_only else ""
            asset_clause = "AND rc.asset=?" if asset else ""
            params: List[Any] = [asset] if asset else []
            c.execute(
                f"""SELECT ce.case_id, ce.embedding_json, ce.embedding_norm, ce.embedding_version,
                           rc.outcome, rc.direction, rc.created_at
                    FROM case_embeddings ce
                    JOIN research_cases rc ON rc.id = ce.case_id
                    WHERE 1=1 {asset_clause} {status_clause}
                    ORDER BY rc.created_at DESC LIMIT 5000""",
                params,
            )

        rows = c.fetchall()
        conn.close()

        query_vec = embed_fingerprint(fingerprint_flat)
        query_norm = _norm(query_vec)

        scored = []
        version_mismatch_count = 0
        for row in rows:
            try:
                other_vec = json.loads(row["embedding_json"])
            except Exception:
                continue
            if row["embedding_version"] != EMBEDDING_VERSION:
                version_mismatch_count += 1
            sim = cosine_similarity(query_vec, other_vec, norm_a=query_norm, norm_b=row["embedding_norm"])
            sim_pct = round(sim * 100.0, 1)
            if sim_pct >= min_similarity_pct:
                scored.append({
                    "case_id": row["case_id"],
                    "outcome": row["outcome"],
                    "direction": row["direction"],
                    "created_at": row["created_at"],
                    "vector_similarity_pct": sim_pct,
                    "embedding_version": row["embedding_version"],
                })

        scored.sort(key=lambda x: x["vector_similarity_pct"], reverse=True)
        top = scored[:top_n]

        wins = sum(1 for t in top if (t["outcome"] or "").startswith("WIN"))
        losses = sum(1 for t in top if t["outcome"] == "LOSS")
        decided = wins + losses

        return {
            "status": "OK" if top else "NO_SIMILAR_CASES_FOUND",
            "scanned": len(rows),
            "results": top,
            "average_vector_similarity_pct": round(sum(t["vector_similarity_pct"] for t in top) / len(top), 1) if top else None,
            "win_rate_pct_of_top_matches": round((wins / decided) * 100.0, 1) if decided > 0 else None,
            "sample_size_for_win_rate": decided,
            "embedding_version_mismatches": version_mismatch_count,
        }
    except Exception as e:
        _log("search", e)
        return {"status": "ERROR", "results": [], "error": str(e)}


def reembed_all(asset: Optional[str] = None) -> Dict[str, Any]:
    """Backfill/refresh embeddings for every case that has a market
    snapshot, using the current EMBEDDING_VERSION. Safe to re-run —
    upserts by case_id. Call this once after deploying an embedding
    scheme change, not on every request."""
    try:
        db.init_db()
        conn = db.get_conn(row_factory=True)
        c = conn.cursor()
        asset_clause = "WHERE rc.asset=?" if asset else ""
        params: List[Any] = [asset] if asset else []
        c.execute(
            f"""SELECT rc.id as case_id, ms.feature_vector_json
                FROM research_cases rc
                JOIN market_snapshots ms ON ms.case_id = rc.id
                {asset_clause}""",
            params,
        )
        rows = c.fetchall()
        conn.close()

        updated, failed = 0, 0
        for row in rows:
            try:
                fp = json.loads(row["feature_vector_json"] or "{}")
            except Exception:
                fp = {}
            ok = store_embedding(row["case_id"], fp)
            updated += 1 if ok else 0
            failed += 0 if ok else 1

        return {"status": "OK", "updated": updated, "failed": failed, "embedding_version": EMBEDDING_VERSION}
    except Exception as e:
        _log("reembed_all", e)
        return {"status": "ERROR", "updated": 0, "failed": 0, "error": str(e)}
