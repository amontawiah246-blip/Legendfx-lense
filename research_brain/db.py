"""
research_brain/db.py
=====================
Owns the Research Brain's dedicated SQLite database: research_brain.db.

Deliberately separate from quant_signals.db (the Main Quant Engine's
execution database). The Research Brain's workload — long-term historical
storage, similarity search, pattern mining, statistics, reflection — is
fundamentally different from the live engine's fast, real-time execution
workload. Keeping them in separate files means:

  - a huge historical table can never slow down live trade execution
  - the Research Brain can be backed up / migrated / rebuilt independently
  - a bug in research code cannot corrupt the live trading DB

This module intentionally mirrors the connection/error-handling style
already used in engine.py (get_conn / _log_db_error) so the two databases
feel like one coherent system to anyone reading both files.
"""

import os
import sqlite3
import sys
import traceback
from datetime import datetime, timezone

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "research_brain.db")


def _log_db_error(context: str, exc: Exception) -> None:
    """Same pattern as engine.py's _log_db_error — log to stderr only, never
    let a research-brain storage failure crash or block the caller. The
    Research Brain is advisory; it must fail soft, always."""
    print(
        f"[research_brain.db] ERROR in {context}: {exc}\n{traceback.format_exc()}",
        file=sys.stderr,
    )


def get_conn(row_factory: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute("PRAGMA foreign_keys=ON")
    if row_factory:
        conn.row_factory = sqlite3.Row
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─── SCHEMA ──────────────────────────────────────────────────────────────────
# One table per concern. Every table that represents a "case" links back to
# research_cases.id, which is the spine of the whole database — one row per
# signal ever produced, whether it became a trade or not.

SCHEMA_STATEMENTS = [
    # ── Brain 1: Market Memory Engine ────────────────────────────────────────
    # The permanent case record. Nothing here is ever deleted.
    """
    CREATE TABLE IF NOT EXISTS research_cases (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at          TEXT NOT NULL,
        asset               TEXT NOT NULL,
        mode                TEXT NOT NULL,
        thesis_id           INTEGER,
        signal_id           INTEGER,
        direction           TEXT,
        verdict             TEXT,
        session             TEXT,
        regime              TEXT,
        htf_trend           TEXT,
        etf_trend           TEXT,
        pattern_key         TEXT,
        confluence_score    REAL,
        win_probability_pct REAL,
        expected_value_r    REAL,
        entry_low           REAL,
        entry_high          REAL,
        sl                  REAL,
        tp1                 REAL,
        tp2                 REAL,
        tp3                 REAL,
        atr                 REAL,
        status              TEXT NOT NULL DEFAULT 'OPEN',
            -- OPEN | RESOLVED | DISCARDED
        outcome             TEXT,
            -- WIN_TP1 | WIN_TP2 | WIN_TP3 | LOSS | BREAKEVEN | SUPERSEDED | CANCELLED | UNKNOWN
        resolved_at         TEXT
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_cases_asset_mode ON research_cases(asset, mode);",
    "CREATE INDEX IF NOT EXISTS idx_cases_status ON research_cases(status);",
    "CREATE INDEX IF NOT EXISTS idx_cases_created ON research_cases(created_at);",
    "CREATE INDEX IF NOT EXISTS idx_cases_hierarchy ON research_cases(asset, mode, session, regime, direction, pattern_key);",

    # Full market snapshot at the moment of signal — everything measurable,
    # stored as JSON so the schema never has to change when engine.py grows
    # new indicators. Structured columns above stay queryable/fast; this
    # table is the deep archive for similarity search and replay.
    """
    CREATE TABLE IF NOT EXISTS market_snapshots (
        case_id             INTEGER PRIMARY KEY REFERENCES research_cases(id),
        created_at          TEXT NOT NULL,
        snapshot_json       TEXT NOT NULL,
            -- OHLCV context, indicators, structure (BOS/CHoCH/FVG/OB/liquidity),
            -- wyckoff, elliott, fibonacci, volume profile, session, calendar,
            -- macro, sentiment — the full technical + fundamental evidence
            -- packages already built by engine.py, archived verbatim.
        feature_vector_json TEXT
            -- compact numeric feature vector used by similarity_engine,
            -- derived deterministically from snapshot_json.
    );
    """,

    # ── Brain 2 / AI Thought Capture: prediction layer ───────────────────────
    """
    CREATE TABLE IF NOT EXISTS ai_predictions (
        case_id                 INTEGER PRIMARY KEY REFERENCES research_cases(id),
        created_at              TEXT NOT NULL,
        predicted_direction     TEXT,
        predicted_playbook      TEXT,
        predicted_pullback_candles   REAL,
        predicted_tp1_minutes       REAL,
        predicted_tp2_minutes       REAL,
        predicted_holding_minutes   REAL,
        predicted_momentum          TEXT,
        expected_risks_json          TEXT,
        narrative_reference          TEXT
            -- optional short pointer/id to the AI narrative text stored
            -- elsewhere (e.g. quant_signals.db), not duplicated here.
    );
    """,

    # ── Brain 3 (support table) / Market Observation Engine ─────────────────
    # Populated incrementally as a trade lives, then finalized at resolution.
    """
    CREATE TABLE IF NOT EXISTS market_observations (
        case_id             INTEGER PRIMARY KEY REFERENCES research_cases(id),
        updated_at          TEXT NOT NULL,
        entry_price         REAL,
        exit_price          REAL,
        holding_minutes     REAL,
        mfe_r               REAL,   -- maximum favorable excursion, in R
        mae_r               REAL,   -- maximum adverse excursion, in R
        pullback_depth_atr  REAL,
        pullback_candles    REAL,
        pullback_duration_minutes REAL,
        momentum_slowdown   INTEGER,   -- 0/1 boolean
        momentum_recovery   INTEGER,   -- 0/1 boolean
        liquidity_sweep_observed INTEGER,
        bos_observed        INTEGER,
        choch_observed      INTEGER,
        execution_delay_minutes REAL,
        trend_continuation  INTEGER,
        trend_failure       INTEGER,
        vwap_distance_atr   REAL,
            -- distance from VWAP at entry, in ATR units — part of the
            -- "execution profile" (Brain 5 richer research: BUY worked
            -- best after N-candle pullback + X ATR retracement + sweep
            -- + CHoCH + VWAP distance Y).
        story_json          TEXT,
            -- ordered, timestamped list of {time, event, note} — the full
            -- replayable "real market story" Brain 4 (Replay) reconstructs
            -- from. See replay_engine.py for the richer timeline format.
        candle_path_json    TEXT
            -- the REAL recorded candle path since signal creation
            -- ({epoch, high, low, close} per candle), verbatim from
            -- engine.py's fetch_current_price_deriv. This is the raw
            -- material counterfactual_engine.py replays alternative entry
            -- rules against — never a separate/synthesized backtest.
    );
    """,

    # ── Brain 9: Reflection Engine ────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS reflections (
        case_id             INTEGER PRIMARY KEY REFERENCES research_cases(id),
        created_at          TEXT NOT NULL,
        why_won_or_lost     TEXT,
        execution_timing    TEXT,      -- EARLY | LATE | GOOD | UNKNOWN
        news_mattered       INTEGER,
        timing_mattered      INTEGER,
        waiting_would_have_improved INTEGER,
        history_was_correct  INTEGER,
        lesson_text          TEXT,
        confidence           TEXT       -- HIGH | MEDIUM | LOW
    );
    """,

    # ── Brain 6: Trade Psychology Engine ─────────────────────────────────────
    # One row per detected behavioral-mistake tag on a case (many-to-one).
    """
    CREATE TABLE IF NOT EXISTS psychology_flags (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        case_id             INTEGER NOT NULL REFERENCES research_cases(id),
        created_at          TEXT NOT NULL,
        mistake_tag         TEXT NOT NULL,
            -- e.g. BUYING_EXHAUSTION | SELLING_SUPPORT | IGNORED_EXECUTION_WARNING
            -- | POOR_SESSION_TIMING | EARLY_ENTRY | LATE_ENTRY
        detail              TEXT
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_psych_asset_tag ON psychology_flags(case_id, mistake_tag);",

    # ── Brain 10: Expectation vs Reality Engine ──────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS expectation_accuracy (
        case_id                     INTEGER PRIMARY KEY REFERENCES research_cases(id),
        created_at                  TEXT NOT NULL,
        pullback_candles_predicted  REAL,
        pullback_candles_actual     REAL,
        tp1_minutes_predicted       REAL,
        tp1_minutes_actual          REAL,
        momentum_predicted          TEXT,
        momentum_actual             TEXT,
        prediction_accuracy_pct     REAL
    );
    """,

    # ── Brain 7: Regime Intelligence Engine (aggregate, not per-case) ────────
    """
    CREATE TABLE IF NOT EXISTS regime_statistics (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        asset               TEXT NOT NULL,
        regime              TEXT NOT NULL,
        direction           TEXT NOT NULL,
        sample_size         INTEGER NOT NULL DEFAULT 0,
        wins                INTEGER NOT NULL DEFAULT 0,
        losses              INTEGER NOT NULL DEFAULT 0,
        win_rate_pct        REAL,
        updated_at          TEXT NOT NULL,
        UNIQUE(asset, regime, direction)
    );
    """,

    # ── Brain 5 + Brain 8: Execution / Statistical Research Engine ──────────
    # Aggregate rolling statistics, one row per asset (+ optional playbook tag).
    """
    CREATE TABLE IF NOT EXISTS statistics_aggregate (
        id                      INTEGER PRIMARY KEY AUTOINCREMENT,
        asset                   TEXT NOT NULL,
        playbook                TEXT NOT NULL DEFAULT 'ALL',
        sample_size             INTEGER NOT NULL DEFAULT 0,
        wins                    INTEGER NOT NULL DEFAULT 0,
        losses                  INTEGER NOT NULL DEFAULT 0,
        win_rate_pct            REAL,
        loss_rate_pct           REAL,
        profit_factor           REAL,
        sharpe_ratio            REAL,
        sortino_ratio           REAL,
        max_drawdown_r          REAL,
        recovery_factor         REAL,
        avg_holding_minutes     REAL,
        avg_pullback_candles    REAL,
        avg_mfe_r               REAL,
        avg_mae_r               REAL,
        expected_value_r        REAL,
        playbook_success_pct    REAL,
        updated_at              TEXT NOT NULL,
        UNIQUE(asset, playbook)
    );
    """,

    # ── Brain 2: Historical Pattern Engine (named, recurring setups) ────────
    """
    CREATE TABLE IF NOT EXISTS historical_patterns (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        asset               TEXT NOT NULL,
        pattern_key         TEXT NOT NULL,
            -- deterministic key describing the setup, e.g.
            -- "BULLISH_OB+LIQ_SWEEP+DISCOUNT+LONDON"
        sample_size         INTEGER NOT NULL DEFAULT 0,
        win_rate_pct        REAL,
        avg_pullback_candles REAL,
        avg_tp1_minutes      REAL,
        avg_mfe_r            REAL,
        avg_mae_r            REAL,
        updated_at           TEXT NOT NULL,
        UNIQUE(asset, pattern_key)
    );
    """,

    # Research reports produced by Qwen — archived for audit trail, so every
    # Gemini decision can be traced back to the exact historical narrative
    # it was given.
    """
    CREATE TABLE IF NOT EXISTS research_reports (
        case_id             INTEGER PRIMARY KEY REFERENCES research_cases(id),
        created_at          TEXT NOT NULL,
        evidence_package_json TEXT NOT NULL,
        qwen_report_text      TEXT,
        model_used            TEXT
    );
    """,

    # Research Layer 4: Counterfactual Research. One row per resolved case,
    # storing the simulated outcome of each alternative entry rule (see
    # counterfactual_engine.py) against the SAME real recorded price path
    # the actual trade lived in. Never a separate backtest — always the
    # real market path that already happened.
    """
    CREATE TABLE IF NOT EXISTS counterfactual_cases (
        case_id             INTEGER PRIMARY KEY REFERENCES research_cases(id),
        created_at          TEXT NOT NULL,
        alternatives_json    TEXT NOT NULL
            -- {"immediate_entry": {...}, "wait_1_candle": {...},
            --  "wait_for_liquidity_sweep": {...}, "wait_for_choch": {...}}
    );
    """,

    # ── Memory Layer: Embedded Vector Engine ─────────────────────────────────
    # Deterministic numeric embedding of each case's fingerprint, stored as a
    # JSON float array + L2 norm (precomputed so cosine similarity search is
    # just a dot-product scan, no re-normalization per comparison). This is
    # the Research Brain's "vector database" — no external service, no new
    # dependency, lives in the same file as everything else. See
    # vector_engine.py for the embedding scheme and search implementation.
    """
    CREATE TABLE IF NOT EXISTS case_embeddings (
        case_id             INTEGER PRIMARY KEY REFERENCES research_cases(id),
        created_at          TEXT NOT NULL,
        embedding_version   INTEGER NOT NULL,
        embedding_json      TEXT NOT NULL,
        embedding_norm      REAL NOT NULL,
        field_order_json    TEXT NOT NULL
            -- ordered list of field names the embedding vector's positions
            -- correspond to, at the time of encoding — lets us detect and
            -- skip stale-schema comparisons instead of silently comparing
            -- vectors built from different field sets.
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_embeddings_version ON case_embeddings(embedding_version);",

    # ── Fingerprint / Research Engine Versioning ─────────────────────────────
    # One row per completed case recording exactly which version of each
    # research subsystem produced it, so historical cases remain traceable
    # even as the fingerprint/similarity/embedding logic evolves. This is
    # "git for the research system" at the per-case grain — see
    # fingerprint_versioning.py.
    """
    CREATE TABLE IF NOT EXISTS research_versions (
        case_id             INTEGER PRIMARY KEY REFERENCES research_cases(id),
        created_at          TEXT NOT NULL,
        fingerprint_version INTEGER NOT NULL,
        similarity_version  INTEGER NOT NULL,
        embedding_version   INTEGER NOT NULL,
        execution_version   INTEGER NOT NULL
    );
    """,

    # ── Research Quality Score ───────────────────────────────────────────────
    # Not every historical case is equally trustworthy evidence. This table
    # scores each case's data completeness/cleanliness so weaker cases can
    # be down-weighted rather than treated as equal evidence to a clean,
    # fully-observed one. See quality_engine.py.
    """
    CREATE TABLE IF NOT EXISTS case_quality (
        case_id                 INTEGER PRIMARY KEY REFERENCES research_cases(id),
        updated_at              TEXT NOT NULL,
        quality_score           REAL NOT NULL,
            -- 0-100. See quality_engine.py for the factor breakdown.
        completeness_pct        REAL,
        has_clean_execution     INTEGER,
        has_verified_outcome    INTEGER,
        has_candle_path         INTEGER,
        missing_fields_count    INTEGER,
        anomaly_flags_json      TEXT
    );
    """,

    # ── Knowledge Index ───────────────────────────────────────────────────────
    # Reusable, evidence-backed lessons distilled from historical_patterns /
    # regime_statistics, rather than raw case rows. Refreshed automatically
    # whenever the supporting statistics change. See knowledge_index.py.
    """
    CREATE TABLE IF NOT EXISTS knowledge_index (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        knowledge_key        TEXT NOT NULL UNIQUE,
            -- deterministic key derived from asset+regime+session+pattern,
            -- e.g. "GOLD|LONDON|TRENDING|BULLISH_OB+LIQ_SWEEP"
        asset                TEXT NOT NULL,
        lesson_text          TEXT NOT NULL,
        sample_size          INTEGER NOT NULL DEFAULT 0,
        win_rate_pct         REAL,
        confidence           TEXT,
            -- HIGH | MEDIUM | LOW, derived from sample_size thresholds
        evidence_json        TEXT,
            -- the source stats this lesson was derived from (pattern_key,
            -- regime, direction, session, etc.) for full traceability
        created_at           TEXT NOT NULL,
        updated_at           TEXT NOT NULL
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_knowledge_asset ON knowledge_index(asset);",

    # ── JSON Archive Ledger ───────────────────────────────────────────────────
    # SQLite remains the source of truth. This table just tracks which cases
    # have been exported to the human-readable JSON archive on disk (best-
    # effort backup/portability layer — see archive_engine.py) and when, so
    # exports are idempotent and re-runnable without duplicating work.
    """
    CREATE TABLE IF NOT EXISTS archive_ledger (
        case_id             INTEGER PRIMARY KEY REFERENCES research_cases(id),
        archived_at         TEXT NOT NULL,
        archive_path        TEXT NOT NULL,
        archive_version     INTEGER NOT NULL
    );
    """,
]


def _migrate_columns(conn: sqlite3.Connection) -> None:
    """Add columns that were introduced after a database may already have
    been created, without ever dropping or rewriting existing data.
    SQLite has no 'ADD COLUMN IF NOT EXISTS', so we inspect PRAGMA
    table_info first. Safe to call every time init_db runs."""
    migrations = [
        ("research_cases", "pattern_key", "TEXT"),
        ("market_observations", "vwap_distance_atr", "REAL"),
        ("market_observations", "candle_path_json", "TEXT"),
    ]
    c = conn.cursor()
    for table, column, coltype in migrations:
        try:
            c.execute(f"PRAGMA table_info({table})")
            existing_cols = {row[1] for row in c.fetchall()}
            if column not in existing_cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
        except Exception as e:
            _log_db_error(f"_migrate_columns({table}.{column})", e)


def init_db() -> None:
    """Idempotent — safe to call at the top of every research_brain entrypoint."""
    try:
        conn = get_conn()
        c = conn.cursor()
        for stmt in SCHEMA_STATEMENTS:
            c.execute(stmt)
        conn.commit()
        _migrate_columns(conn)
        conn.commit()
        conn.close()
    except Exception as e:
        _log_db_error("init_db", e)
