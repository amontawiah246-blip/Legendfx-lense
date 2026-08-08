"""
QUANT-X RESEARCH BRAIN (QRB)
Institutional Historical Intelligence & Learning Engine
=========================================================

This package is QUANT-X's permanent institutional research department,
historical memory, behavioral analyst, and continuous learning system.

HARD RULE (enforced throughout this package):
    The Research Brain NEVER votes. It never produces BUY / SELL / EXIT.
    It never overrides the Main Quant Engine (engine.py).
    It never invents data. Missing data is reported as
    "Unknown" / "Insufficient Data" / "Not Yet Observed" — never estimated.

It exists to answer one question better than anything else in the system:
    "What does history teach us about today's market?"

Architecture
------------
    engine.py  (Main Quant Engine — today's truth, deterministic)
         |
         v
    research_brain.orchestrator.ResearchOrchestrator   <- single public entrypoint
         |
         +-- fingerprint            (Market Fingerprint — the "DNA" of a market moment,
         |                            40-60 deterministic properties, layered into a
         |                            category funnel + a detail layer for similarity)
         +-- hierarchical_search     (funnels Asset -> Mode -> Session -> Regime ->
         |                            Direction -> Pattern before scoring similarity,
         |                            so matches are drawn from a relevant subset
         |                            instead of noisy asset-wide history)
         +-- memory_engine        (Brain 1 - permanent case storage)
         +-- pattern_engine        (Brain 2 - repeated institutional behavior)
         +-- similarity_engine     (Brain 3 - nearest historical cases; also the
         |                          scoring primitive hierarchical_search calls)
         +-- replay_engine         (Brain 4 - full timestamped story reconstruction)
         +-- execution_engine      (Brain 5 - pullback/timing research + winning
         |                          execution profiles: pullback depth, sweep,
         |                          CHoCH, VWAP distance co-occurring with wins)
         +-- psychology_engine     (Brain 6 - repeated behavioral mistakes)
         +-- regime_engine         (Brain 7 - regime-conditioned statistics)
         +-- statistics_engine     (Brain 8 - win rate, Sharpe, expectancy, etc.)
         +-- reflection_engine     (Brain 9 - post-trade why-did-it-win/lose)
         +-- expectation_engine    (Brain 10 - prediction vs reality)
         +-- calibration_engine    (Confidence Calibration Brain - predicted
         |                          confidence band vs actual observed win rate)
         +-- counterfactual_engine (Research Layer 4 - simulates alternative
         |                          entry rules against the REAL recorded
         |                          price path of each resolved trade: would
         |                          waiting, or waiting for a specific
         |                          trigger, have reduced MAE / improved
         |                          profit factor? Never a separate backtest.)
         +-- adaptive_weights      (Research Layer 6 - regime-conditioned
         |                          similarity weight profiles: what matters
         |                          most for "similar" changes between
         |                          trending / ranging / high-volatility
         |                          markets, feeding similarity_engine)
         |
         +── MEMORY LAYER (persistent knowledge infrastructure) ─────────────
         |
         +-- vector_engine          (embedded "vector database" — deterministic
         |                            fingerprint embedding + cosine similarity
         |                            search, dependency-free, lives in
         |                            research_brain.db alongside everything
         |                            else. Ranks cases behaviorally/holistically
         |                            as a complement to similarity_engine's
         |                            precise per-field tolerance scoring.)
         +-- fingerprint_versioning (stamps every case with the exact
         |                            fingerprint/similarity/embedding/execution
         |                            schema versions that produced it, so
         |                            historical cases stay traceable as the
         |                            research system evolves — "git for the
         |                            research engine" at the per-case grain)
         +-- explain_engine         (turns similarity_engine's matched_on /
         |                            unknown_fields into a human-readable
         |                            "Matched / Different" breakdown per case)
         +-- quality_engine         (Research Quality Score 0-100 per resolved
         |                            case — data completeness, clean execution,
         |                            verified outcome, candle-path presence —
         |                            so noisy cases can be down-weighted
         |                            rather than treated as equal evidence)
         +-- archive_engine         (JSON archive export — one human-readable,
         |                            portable file per resolved case under
         |                            research_archive/YYYY/MM/. Best-effort
         |                            backup/portability layer; SQLite remains
         |                            the source of truth)
         +-- knowledge_index        (living library of evidence-backed lessons
         |                            distilled from historical_patterns /
         |                            regime_statistics — refreshed automatically
         |                            as new trades resolve)
         |
         v
    Historical Evidence Package (compact, deterministic, JSON-serializable)
         |
         v
    Qwen Research Analyst  (turns the package into an institutional report)
         |
         v
    Gemini Decision Layer  (final verdict — BUY / SELL / WAIT)

Storage
-------
Everything lives in its own database, `research_brain.db`, completely
separate from `quant_signals.db` (the Main Quant Engine's execution
database). This keeps the live trading engine fast and deterministic while
the Research Brain is free to accumulate an unbounded amount of history.
See `research_brain/db.py` for the full schema.
"""

from .orchestrator import ResearchOrchestrator

__all__ = ["ResearchOrchestrator"]
