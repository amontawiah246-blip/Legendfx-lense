"""
research_brain/orchestrator.py
===============================
RESEARCH ORCHESTRATOR (the 11th module)

Deterministic coordination layer. It performs no analysis of its own — its
job is exactly what the spec describes:

  1. Receive the completed trading thesis from the Main Quant Engine.
  2. Trigger all 10 sub-brains in the correct order.
  3. Collect each brain's output.
  4. Assemble a single Historical Evidence Package.
  5. (Handled by server.ts) Send that package to Qwen, forward Qwen's report
     plus live evidence to Gemini.
  6. After the trade resolves, trigger the update cycle so every relevant
     brain learns from the outcome.

This is the ONLY module engine.py / server.ts should need to import from
research_brain — everything else in this package is an implementation
detail behind this class.

HARD RULE: nothing in this file, or anything it calls, ever returns a
BUY/SELL/WAIT verdict or a modified entry/SL/TP. It only returns evidence.
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import db
from . import memory_engine
from . import pattern_engine
from . import similarity_engine
from . import hierarchical_search
from . import fingerprint as fingerprint_module
from . import calibration_engine
from . import counterfactual_engine
from . import adaptive_weights
from . import replay_engine
from . import execution_engine
from . import psychology_engine
from . import regime_engine
from . import statistics_engine
from . import reflection_engine
from . import expectation_engine
from . import report_generator
from . import vector_engine
from . import fingerprint_versioning
from . import explain_engine
from . import quality_engine
from . import archive_engine
from . import knowledge_index
from . import github_sync


def _log(context: str, exc: Exception) -> None:
    print(f"[orchestrator] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


class ResearchOrchestrator:
    """Single public entrypoint for the entire Research Brain."""

    def __init__(self) -> None:
        db.init_db()

    # ── STAGE 1: capture a new case at signal time ──────────────────────────
    def capture_signal(
        self,
        asset: str,
        mode: str,
        direction: Optional[str],
        verdict: Optional[str],
        engine_summary: Dict[str, Any],
        thesis_id: Optional[int] = None,
        signal_id: Optional[int] = None,
        ai_prediction: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """Store this signal as a permanent research case. Call this once
        per Get Signal press, regardless of verdict (WAIT/AVOID cases are
        research data too — they're just as valuable for learning as
        executed trades). The pattern_key is computed once here and
        persisted as a real column, so hierarchical_search can filter on
        it directly instead of recomputing it from JSON on every query.
        """
        pattern_key = pattern_engine.build_pattern_key({"_summary": engine_summary})
        case_id = memory_engine.capture_case(
            asset=asset, mode=mode, direction=direction, verdict=verdict,
            engine_summary=engine_summary, thesis_id=thesis_id, signal_id=signal_id,
            ai_prediction=ai_prediction, pattern_key=pattern_key,
        )

        # Memory layer: stamp which research-system versions produced this
        # case, and compute its embedding for future vector similarity
        # search. Both are best-effort — a failure here must never prevent
        # the case itself from having been captured (case_id is already
        # committed by memory_engine.capture_case above).
        if case_id:
            try:
                fingerprint_versioning.stamp_case_version(case_id)
            except Exception as e:
                _log(f"capture_signal:stamp_version(case_id={case_id})", e)
            try:
                snapshot_row = memory_engine.get_snapshot(case_id)
                if snapshot_row and snapshot_row.get("feature_vector_json"):
                    import json as _json
                    feature_vector = _json.loads(snapshot_row["feature_vector_json"])
                    vector_engine.store_embedding(case_id, feature_vector)
            except Exception as e:
                _log(f"capture_signal:store_embedding(case_id={case_id})", e)

        return case_id

    # ── STAGE 2: produce the historical evidence package ────────────────────
    def get_historical_evidence(
        self,
        asset: str,
        engine_summary: Dict[str, Any],
        mode: str = "",
        current_case_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run all 10 sub-brains (plus the calibration brain and the
        hierarchical-search funnel) against this asset + the current
        market snapshot, and return the compact Historical Evidence
        Package that should be handed to Qwen. Never blocks or raises —
        on any internal failure, returns the smallest valid "insufficient
        data" package so the pipeline can always continue with
        Qwen/Gemini unaffected.
        """
        try:
            pattern_key = pattern_engine.build_pattern_key({"_summary": engine_summary})
            direction = (engine_summary.get("active_thesis") or {}).get("direction") or engine_summary.get("htf_trend")

            fp = fingerprint_module.build_fingerprint(
                asset=asset, mode=mode, direction=direction, pattern_key=pattern_key,
                engine_summary=engine_summary,
            )
            fingerprint_flat = fp.as_flat_dict()
            regime = fp.category.get("regime")

            # Hierarchical search funnels down Asset -> Mode -> Session ->
            # Regime -> Direction -> Pattern before scoring similarity,
            # falling back to the flat similarity_engine search if the
            # funnel itself errors for any reason.
            try:
                similarity_result = hierarchical_search.hierarchical_find_similar_cases(
                    asset=asset, mode=mode, fingerprint_flat=fingerprint_flat,
                )
                if similarity_result.get("status") == "ERROR":
                    raise RuntimeError("hierarchical search reported ERROR")
            except Exception:
                similarity_result = similarity_engine.find_similar_cases(asset, fingerprint_flat)

            pattern_stats = pattern_engine.get_pattern_stats(asset, pattern_key)
            execution_research = execution_engine.research_execution_quality(asset)
            regime_stats = regime_engine.get_regime_stats(asset, regime, direction)
            statistics = statistics_engine.get_statistics(asset)
            repeated_mistakes = psychology_engine.get_repeated_mistakes(asset)
            recent_lessons = reflection_engine.get_recent_lessons(asset)
            forecast_accuracy = expectation_engine.get_forecast_accuracy(asset)

            predicted_confidence = fingerprint_flat.get("win_probability_pct")
            calibration_note = calibration_engine.get_calibrated_confidence_note(asset, predicted_confidence)

            top_case_ids = [tc["case_id"] for tc in similarity_result.get("top_cases", [])]
            recent_stories = replay_engine.summarize_stories(top_case_ids, max_cases=5)

            # Memory Layer 2 — Embedded Vector Search: an independent
            # behavioral/semantic ranking alongside the tolerance-band
            # similarity_result above (hierarchical_search funnels by
            # exact category fields, then scores by per-field tolerance;
            # vector_engine instead ranks by overall cosine similarity
            # across the whole fingerprint — the two can and do surface
            # different cases, which is the point: one is precise-and-
            # narrow, the other is holistic-and-broad). If the tolerance
            # search already found candidates, re-rank exactly that set by
            # vector similarity so results stay consistent with the
            # funnel; otherwise fall back to an asset-wide vector scan so
            # a cold tolerance search doesn't also mean a cold vector
            # search. Best-effort: an empty/failed result here never
            # affects the primary similarity_result evidence already built.
            vector_search_result = vector_engine.search(
                fingerprint_flat,
                candidate_case_ids=top_case_ids or None,
                asset=asset if not top_case_ids else None,
            )

            # Down-weight low-quality historical cases rather than treating
            # every match as equally trustworthy evidence.
            if vector_search_result.get("results"):
                vector_search_result["results"] = quality_engine.weight_cases_by_quality(
                    vector_search_result["results"]
                )

            # Similarity explainability: for the top few vector matches,
            # show WHY they matched / differed in human-readable terms.
            explain_breakdown: List[Dict[str, Any]] = []
            if vector_search_result.get("results"):
                try:
                    top_for_explain = vector_search_result["results"][:5]
                    ids_for_explain = [r["case_id"] for r in top_for_explain]
                    conn_ = db.get_conn(row_factory=True)
                    cur_ = conn_.cursor()
                    placeholders = ",".join("?" for _ in ids_for_explain)
                    cur_.execute(
                        f"SELECT case_id, feature_vector_json FROM market_snapshots WHERE case_id IN ({placeholders})",
                        ids_for_explain,
                    )
                    import json as _json
                    fv_map = {r["case_id"]: _json.loads(r["feature_vector_json"] or "{}") for r in cur_.fetchall()}
                    conn_.close()
                    cases_for_explain = [{"case_id": cid, "feature_vector": fv_map.get(cid, {})} for cid in ids_for_explain]
                    explain_breakdown = explain_engine.explain_top_cases(fingerprint_flat, cases_for_explain)
                except Exception as e:
                    _log(f"get_historical_evidence:explain(asset={asset})", e)

            # Knowledge Index: published, evidence-backed lessons for this
            # asset (distilled from historical_patterns/regime_statistics —
            # does not query raw case rows).
            try:
                knowledge = knowledge_index.get_knowledge_for_asset(asset, min_confidence="LOW", limit=10)
            except Exception as e:
                _log(f"get_historical_evidence:knowledge(asset={asset})", e)
                knowledge = {"status": "ERROR", "lessons": []}

            evidence_package = report_generator.build_evidence_package(
                asset=asset,
                similarity_result=similarity_result,
                pattern_stats=pattern_stats,
                execution_research=execution_research,
                regime_stats=regime_stats,
                statistics=statistics,
                repeated_mistakes=repeated_mistakes,
                recent_lessons=recent_lessons,
                forecast_accuracy=forecast_accuracy,
                recent_stories=recent_stories,
                calibration_note=calibration_note,
            )
            evidence_package["confidence_calibration"] = calibration_note
            evidence_package["search_funnel"] = similarity_result.get("funnel")
            evidence_package["weight_profile_used"] = similarity_result.get(
                "weight_profile_used", adaptive_weights.profile_name(adaptive_weights.DEFAULT_PROFILE)
            )

            # Research Layer 4 — Counterfactual Research aggregate: what
            # history says about alternative entry timing for THIS asset,
            # simulated against real recorded price paths of past trades.
            evidence_package["counterfactual_research"] = counterfactual_engine.get_counterfactual_research(asset)

            # Memory Layer additions — all additive, never replace the
            # tolerance-based similarity_result that report_generator
            # already built the evidence_package around.
            evidence_package["vector_similarity_search"] = vector_search_result
            evidence_package["similarity_explained"] = explain_breakdown
            evidence_package["knowledge_index"] = knowledge.get("lessons", [])
            try:
                evidence_package["fingerprint_version_coverage"] = fingerprint_versioning.get_version_distribution(asset)
            except Exception as e:
                _log(f"get_historical_evidence:version_coverage(asset={asset})", e)

            if current_case_id:
                report_generator.archive_report(current_case_id, evidence_package)
                # Also record any deterministic psychology flags detected at
                # signal time, so they can be counted toward repeated-mistake
                # research once this case eventually resolves.
                flags = psychology_engine.detect_flags_from_snapshot(direction, {"_summary": engine_summary})
                psychology_engine.record_flags(current_case_id, flags)

            return evidence_package
        except Exception as e:
            _log(f"get_historical_evidence(asset={asset})", e)
            return {
                "asset": asset,
                "historical_database": {"total_completed_cases": 0},
                "similar_cases": {"count": 0, "top_examples": []},
                "historical_recommendation": "RESEARCH BRAIN UNAVAILABLE — proceeding on live engine evidence only.",
                "confidence_in_historical_evidence": "NONE",
                "error": str(e),
            }

    # ── STAGE 3: learn from a completed trade ────────────────────────────────
    def resolve_and_learn(
        self,
        case_id: int,
        outcome: str,
        observation: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Trigger the full update cycle after a trade resolves: store the
        observation, run reflection, update pattern/regime/statistics
        aggregates, and score forecast accuracy. This is the only path by
        which the Research Brain's judgment about the future changes —
        always from verified outcomes, never from opinions.
        """
        result: Dict[str, Any] = {"case_id": case_id, "steps": {}}
        try:
            case = memory_engine.get_case(case_id)
            if not case:
                return {"case_id": case_id, "status": "CASE_NOT_FOUND"}

            ok = memory_engine.resolve_case(case_id, outcome, observation)
            result["steps"]["resolve_case"] = ok

            reflection = reflection_engine.reflect_on_case(case_id)
            result["steps"]["reflection"] = bool(reflection)

            # Use the pattern_key persisted on the case at capture time
            # (real column, set once) rather than recomputing it from the
            # archived snapshot — avoids any drift if pattern_engine's
            # key-building logic changes between capture and resolution.
            pattern_key = case.get("pattern_key")
            if not pattern_key:
                snapshot_row = memory_engine.get_snapshot(case_id)
                snapshot = (snapshot_row or {}).get("snapshot") or {}
                pattern_key = pattern_engine.build_pattern_key({"_summary": snapshot})
            pattern_ok = pattern_engine.record_pattern_outcome(
                asset=case["asset"], pattern_key=pattern_key, outcome=outcome,
                pullback_candles=observation.get("pullback_candles"),
                tp1_minutes=observation.get("holding_minutes"),
                mfe_r=observation.get("mfe_r"), mae_r=observation.get("mae_r"),
            )
            result["steps"]["pattern_update"] = pattern_ok

            regime = case.get("regime")
            regime_ok = regime_engine.record_outcome(case["asset"], regime, case.get("direction"), outcome)
            result["steps"]["regime_update"] = regime_ok

            stats = statistics_engine.recompute_statistics(case["asset"])
            result["steps"]["statistics_update"] = stats.get("status") == "OK"

            expectation = expectation_engine.record_expectation_accuracy(case_id)
            result["steps"]["expectation_update"] = bool(expectation)

            # Research Layer 4 — Counterfactual Research: simulate
            # alternative entry rules against the SAME real recorded price
            # path this trade actually lived in. Only runs if the caller
            # provided a real candle_path in the observation — never
            # simulated from anything else.
            counterfactual_ok = False
            if observation.get("candle_path"):
                try:
                    cf_result = counterfactual_engine.simulate_alternatives(
                        direction=case.get("direction") or "BULLISH",
                        original_entry_price=observation.get("entry_price"),
                        sl=case.get("sl"),
                        tp1=case.get("tp1"),
                        atr=case.get("atr"),
                        candles_since_signal=observation.get("candle_path", []),
                        condition_timeline=observation.get("story", []),
                    )
                    if cf_result.get("status") == "OK":
                        counterfactual_ok = counterfactual_engine.record_counterfactuals(case_id, cf_result)
                except Exception as cf_err:
                    _log(f"resolve_and_learn:counterfactual(case_id={case_id})", cf_err)
            result["steps"]["counterfactual_update"] = counterfactual_ok

            # Memory layer: quality-score this case now that it has a full
            # observation record, then export the JSON archive bundle. Both
            # best-effort — a failure here must never roll back or fail the
            # resolution itself, since resolve_case already committed above.
            try:
                quality = quality_engine.score_case(case_id)
                result["steps"]["quality_scoring"] = quality.get("status") == "OK"
            except Exception as e:
                _log(f"resolve_and_learn:quality(case_id={case_id})", e)
                result["steps"]["quality_scoring"] = False

            try:
                archive = archive_engine.archive_case(case_id)
                result["steps"]["archive_export"] = archive.get("status") == "OK"
            except Exception as e:
                _log(f"resolve_and_learn:archive(case_id={case_id})", e)
                result["steps"]["archive_export"] = False

            # Durable off-container copy — pushes the same bundle
            # archive_engine just wrote locally up to GitHub, since this
            # app's local filesystem (including research_brain.db and
            # research_archive/) is not guaranteed to survive a restart in
            # its current hosting environment. Fail-soft: a GitHub outage
            # or missing config must never affect resolution itself, which
            # already committed above.
            try:
                github_push = github_sync.push_case_archive(case_id)
                result["steps"]["github_sync"] = github_push.get("status")
            except Exception as e:
                _log(f"resolve_and_learn:github_sync(case_id={case_id})", e)
                result["steps"]["github_sync"] = "ERROR"

            # Knowledge Index refresh is scoped to this asset only (not a
            # full-database rebuild) — cheap enough to run on every
            # resolution, and keeps published lessons current with the
            # pattern/regime aggregates just updated above.
            try:
                knowledge = knowledge_index.refresh_knowledge_index(asset=case["asset"])
                result["steps"]["knowledge_index_refresh"] = knowledge.get("status") == "OK"
            except Exception as e:
                _log(f"resolve_and_learn:knowledge(case_id={case_id})", e)
                result["steps"]["knowledge_index_refresh"] = False

            result["status"] = "OK"
            return result
        except Exception as e:
            _log(f"resolve_and_learn(case_id={case_id})", e)
            result["status"] = "ERROR"
            result["error"] = str(e)
            return result

    # ── Convenience passthroughs for direct inspection / dashboards ─────────
    def get_recent_cases(self, asset: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        return memory_engine.get_recent_cases(asset, limit)

    def get_case_story(self, case_id: int) -> Dict[str, Any]:
        return replay_engine.get_case_story(case_id)

    def get_counterfactual_research(self, asset: str) -> Dict[str, Any]:
        """Research Layer 4 aggregate: would waiting (or a specific
        trigger) have historically reduced MAE / improved profit factor,
        measured against the real recorded price paths of past trades."""
        return counterfactual_engine.get_counterfactual_research(asset)

    def get_calibration_report(self, asset: Optional[str] = None) -> Dict[str, Any]:
        """Full predicted-confidence-vs-actual-win-rate table (Confidence
        Calibration Brain). Scoped to one asset, or across every asset in
        the Research Brain if none is given."""
        return calibration_engine.get_calibration_report(asset=asset)

    # ── Memory Layer passthroughs ────────────────────────────────────────
    def get_case_quality(self, case_id: int) -> Optional[Dict[str, Any]]:
        """Research-data quality score (0-100) for one resolved case —
        how much this specific case should be trusted as evidence."""
        return quality_engine.get_quality(case_id)

    def get_knowledge_index(self, asset: str, min_confidence: str = "LOW") -> Dict[str, Any]:
        """Published, evidence-backed lessons for an asset (the living
        knowledge library — see knowledge_index.py)."""
        return knowledge_index.get_knowledge_for_asset(asset, min_confidence=min_confidence)

    def refresh_knowledge_index(self, asset: Optional[str] = None) -> Dict[str, Any]:
        """Force a knowledge-index rebuild for an asset (or the whole
        database if asset is None). Normally not needed — resolve_and_learn
        already refreshes the relevant asset automatically."""
        return knowledge_index.refresh_knowledge_index(asset=asset)

    def get_fingerprint_version_coverage(self, asset: Optional[str] = None) -> Dict[str, Any]:
        """Reports how many resolved cases exist under each fingerprint
        schema version — useful for deciding whether a reembed_all backfill
        is worth running after a schema change."""
        return fingerprint_versioning.get_version_distribution(asset=asset)

    def reembed_all_cases(self, asset: Optional[str] = None) -> Dict[str, Any]:
        """Maintenance operation: recompute vector embeddings for every
        case under the CURRENT embedding version. Run this once after
        deploying a vector_engine.py encoding change — not on every request."""
        return vector_engine.reembed_all(asset=asset)

    def backfill_archive(self, asset: Optional[str] = None, limit: int = 500) -> Dict[str, Any]:
        """Maintenance operation: export every RESOLVED case not yet in the
        JSON archive (or archived under an older ARCHIVE_VERSION)."""
        return archive_engine.backfill_archive(asset=asset, limit=limit)

    def vector_search(self, asset: str, engine_summary: Dict[str, Any], mode: str = "",
                       top_n: int = 20) -> Dict[str, Any]:
        """Direct behavioral/semantic similarity search (cosine similarity
        over the embedded fingerprint), independent of get_historical_evidence's
        full evidence-package assembly — useful for lighter-weight lookups."""
        try:
            pattern_key = pattern_engine.build_pattern_key({"_summary": engine_summary})
            direction = (engine_summary.get("active_thesis") or {}).get("direction") or engine_summary.get("htf_trend")
            fp = fingerprint_module.build_fingerprint(
                asset=asset, mode=mode, direction=direction, pattern_key=pattern_key,
                engine_summary=engine_summary,
            )
            return vector_engine.search(fp.as_flat_dict(), asset=asset, top_n=top_n)
        except Exception as e:
            _log(f"vector_search(asset={asset})", e)
            return {"status": "ERROR", "results": [], "error": str(e)}
