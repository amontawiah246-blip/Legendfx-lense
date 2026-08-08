"""
research_brain/github_sync.py
================================
GITHUB PERSISTENT MEMORY LAYER

Why this exists
----------------
This app runs as a subprocess spawned fresh per request inside Google AI
Studio, which does NOT guarantee filesystem persistence across restarts /
redeploys. That means research_brain.db, quant_signals.db, and
research_archive/ can all be wiped at any time with no warning — every
restart, the Research Brain would otherwise go back to zero history.

This module is the fix: it pushes every resolved case's archive bundle
(already built by archive_engine.build_case_bundle) to a GitHub repo you
control, using the GitHub REST Contents API. GitHub is free, durable, and
requires no VPS or paid database — exactly the constraint this was built
for. On boot, restore_all_from_github() pulls everything back down and
replays it into a fresh research_brain.db, so the Research Brain never
actually starts from zero even if the container did.

HARD RULES (same posture as the rest of research_brain):
    This module NEVER votes, NEVER predicts, NEVER touches live trading
    decisions. It only moves already-verified, already-resolved case data
    between local SQLite and GitHub. A GitHub outage must never block or
    alter the live signal path — every public function here is fail-soft:
    it logs and returns a status dict, never raises.

Storage shape on GitHub
------------------------
One JSON file per resolved case, mirroring archive_engine's local layout:

    research_memory/YYYY/MM/CASE_<asset>_<case_id>_<date>.json

Plus one lightweight index file used for fast restore-on-boot without
listing the whole tree:

    research_memory/index.json
        { "cases": [{"case_id":.., "path":.., "sha":.., "asset":.., "created_at":..}, ...] }

Auth / config
-------------
Reads two env vars (deliberately DIFFERENT from GITHUB_TOKEN/GITHUB_TOKEN2,
which are already used elsewhere in this app for GitHub Models LLM calls):

    GITHUB_MEMORY_TOKEN   - a GitHub personal access token (repo scope)
    GITHUB_MEMORY_REPO    - "owner/repo" of the dedicated memory repo

If either is missing, every function here degrades to a harmless no-op
with status "SKIPPED_NOT_CONFIGURED" rather than failing.
"""

import base64
import json
import os
import sys
import traceback
from typing import Any, Dict, List, Optional
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError

from . import db
from . import memory_engine
from . import archive_engine

API_ROOT = "https://api.github.com"
INDEX_PATH = "research_memory/index.json"
REQUEST_TIMEOUT = 15


def _log(context: str, exc: Exception) -> None:
    print(f"[github_sync] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _config() -> Optional[Dict[str, str]]:
    token = os.environ.get("GITHUB_MEMORY_TOKEN")
    repo = os.environ.get("GITHUB_MEMORY_REPO")
    if not token or not repo:
        return None
    return {"token": token, "repo": repo}


def _request(method: str, path: str, cfg: Dict[str, str], body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Minimal GitHub REST API caller using only stdlib (urllib), matching
    the rest of this codebase's no-extra-dependency style. Returns a dict
    with at least {"_status": int} plus the parsed JSON body, or
    {"_status": 0, "_error": "..."} on a transport-level failure.
    """
    # GitHub's API documents that a trailing slash on an endpoint causes a
    # 404 even for a valid, reachable repo — so a bare repo-level request
    # (path="") must NOT leave a dangling "/" before the query, or every
    # check_repo_access call would incorrectly report "not found."
    url = f"{API_ROOT}/repos/{cfg['repo']}" + (f"/{path}" if path else "")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {cfg['token']}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "tradelens-research-memory")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            if isinstance(parsed, dict):
                parsed["_status"] = resp.status
                return parsed
            return {"_status": resp.status, "_body": parsed}
    except HTTPError as e:
        try:
            raw = e.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {}
        parsed["_status"] = e.code
        parsed["_error"] = str(e)
        return parsed
    except URLError as e:
        return {"_status": 0, "_error": str(e)}
    except Exception as e:
        return {"_status": 0, "_error": str(e)}


def _get_file(path: str, cfg: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """Returns {"content": <decoded str>, "sha": ...} or None if it
    doesn't exist / couldn't be fetched."""
    result = _request("GET", f"contents/{path}", cfg)
    if result.get("_status") != 200 or "content" not in result:
        return None
    try:
        decoded = base64.b64decode(result["content"]).decode("utf-8")
        return {"content": decoded, "sha": result.get("sha")}
    except Exception as e:
        _log(f"_get_file({path})", e)
        return None


def check_repo_access(cfg: Dict[str, str]) -> Dict[str, Any]:
    """Verifies GITHUB_MEMORY_TOKEN/GITHUB_MEMORY_REPO actually point at a
    reachable repo BEFORE restore_all_from_github runs, so a typo'd repo
    name, wrong owner, or bad/expired token produces a loud, distinct error
    instead of silently looking identical to "this is a fresh repo with no
    cases yet" — both previously returned the exact same
    {"restored": 0, "note": "no index..."} response, which meant a
    misconfigured repo would silently look like a successful restore of
    nothing, and nobody would ever notice their memory wasn't actually
    being saved.
    """
    result = _request("GET", "", cfg)  # GET /repos/{owner}/{repo}
    status = result.get("_status")
    if status == 200:
        return {"reachable": True}
    if status == 404:
        return {"reachable": False, "reason": f"Repo '{cfg['repo']}' not found — check GITHUB_MEMORY_REPO is exactly \"owner/repo\" and the repo exists."}
    if status in (401, 403):
        return {"reachable": False, "reason": f"GitHub rejected the request (HTTP {status}) — check GITHUB_MEMORY_TOKEN is valid and has 'repo' scope access to '{cfg['repo']}'."}
    return {"reachable": False, "reason": f"GitHub Sync Disabled (HTTP {status}): {result.get('_error') or result.get('message') or 'unknown error'}."}


def _put_file(path: str, content_str: str, cfg: Dict[str, str], message: str, sha: Optional[str] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "message": message,
        "content": base64.b64encode(content_str.encode("utf-8")).decode("ascii"),
    }
    if sha:
        body["sha"] = sha
    return _request("PUT", f"contents/{path}", cfg, body=body)


def _load_index(cfg: Dict[str, str]) -> Dict[str, Any]:
    existing = _get_file(INDEX_PATH, cfg)
    if not existing:
        return {"cases": [], "_sha": None}
    try:
        parsed = json.loads(existing["content"])
        parsed["_sha"] = existing["sha"]
        parsed.setdefault("cases", [])
        return parsed
    except Exception as e:
        _log("_load_index", e)
        return {"cases": [], "_sha": None}


def _save_index(index: Dict[str, Any], cfg: Dict[str, str]) -> bool:
    sha = index.pop("_sha", None)
    result = _put_file(
        INDEX_PATH, json.dumps(index, indent=2, default=str), cfg,
        message="tradelens: update research memory index", sha=sha,
    )
    return result.get("_status") in (200, 201)


def push_case_archive(case_id: int) -> Dict[str, Any]:
    """Push one resolved case's archive bundle to GitHub. Call this right
    after archive_engine.archive_case(case_id) succeeds locally — this is
    the durable copy that survives a container restart. Fail-soft: a
    GitHub outage here must never break trade resolution.
    """
    cfg = _config()
    if not cfg:
        return {"status": "SKIPPED_NOT_CONFIGURED", "case_id": case_id}

    try:
        bundle = archive_engine.build_case_bundle(case_id)
        if not bundle:
            return {"status": "CASE_NOT_FOUND", "case_id": case_id}

        case = bundle["case"]
        asset = (case.get("asset") or "UNKNOWN").replace("/", "-").replace(" ", "_")
        created_at = case.get("created_at") or db.now_iso()
        try:
            year, month = created_at[0:4], created_at[5:7]
        except Exception:
            year, month = "unknown", "unknown"
        rel_path = f"research_memory/{year}/{month}/CASE_{asset}_{case_id}_{created_at[:10]}.json"

        existing = _get_file(rel_path, cfg)
        sha = existing["sha"] if existing else None

        put_result = _put_file(
            rel_path, json.dumps(bundle, indent=2, default=str), cfg,
            message=f"tradelens: archive case {case_id} ({asset}, {case.get('outcome') or 'resolved'})",
            sha=sha,
        )
        if put_result.get("_status") not in (200, 201):
            return {"status": "ERROR", "case_id": case_id, "error": put_result.get("_error") or put_result.get("message")}

        new_sha = (put_result.get("content") or {}).get("sha")

        # Update the index so restore-on-boot doesn't need to list the tree
        index = _load_index(cfg)
        cases = index.get("cases", [])
        cases = [c for c in cases if c.get("case_id") != case_id]
        cases.append({
            "case_id": case_id, "path": rel_path, "sha": new_sha,
            "asset": case.get("asset"), "created_at": created_at,
            "outcome": case.get("outcome"),
        })
        index["cases"] = cases
        _save_index(index, cfg)

        return {"status": "OK", "case_id": case_id, "path": rel_path}
    except Exception as e:
        _log(f"push_case_archive(case_id={case_id})", e)
        return {"status": "ERROR", "case_id": case_id, "error": str(e)}


def _case_already_local(case_id: int) -> bool:
    try:
        return memory_engine.get_case(case_id) is not None
    except Exception:
        return False


def restore_all_from_github(limit: int = 2000) -> Dict[str, Any]:
    """Pull every archived case bundle from GitHub and replay it into a
    fresh local research_brain.db. Intended to run ONCE at process boot,
    only when the local DB looks empty (see server.ts wiring) — this is
    what makes a container restart non-destructive to the Research Brain.

    This restores research_cases / market_snapshots / ai_predictions /
    market_observations — i.e. everything a fresh similarity search or
    statistics query needs. It deliberately does NOT try to restore
    derived tables (reflections, counterfactuals, quality scores,
    knowledge_index) verbatim, since orchestrator.resolve_and_learn's own
    logic can re-derive those cheaply from the restored base rows the
    next time it touches them — restoring only the source-of-truth rows
    keeps this function simple and avoids duplicating five other
    modules' write logic.
    """
    cfg = _config()
    if not cfg:
        return {"status": "SKIPPED_NOT_CONFIGURED", "restored": 0}

    access = check_repo_access(cfg)
    if not access.get("reachable"):
        if access.get("is_transient"):
            # Don't trigger the loud CONFIG_ERROR for proxy blocks or transient GitHub outages
            return {"status": "SKIPPED_NOT_CONFIGURED", "restored": 0, "note": access.get("reason")}
        # Deliberately a DIFFERENT status than the "genuinely empty repo"
        # case below (status "OK", restored 0) — a bad token or wrong repo
        # name must be visibly distinguishable from "nothing to restore
        # yet," or a misconfiguration would silently look like success
        # forever, and nobody would notice their memory was never actually
        # being backed up.
        return {"status": "CONFIG_ERROR", "restored": 0, "error": access.get("reason")}

    try:
        db.init_db()
        index = _load_index(cfg)
        cases = index.get("cases", [])[:limit]
        if not cases:
            return {"status": "OK", "restored": 0, "note": "no index or empty index on GitHub"}

        restored, skipped, failed = 0, 0, 0
        for entry in cases:
            case_id = entry.get("case_id")
            path = entry.get("path")
            if case_id is None or not path:
                failed += 1
                continue
            if _case_already_local(case_id):
                skipped += 1
                continue
            fetched = _get_file(path, cfg)
            if not fetched:
                failed += 1
                continue
            try:
                bundle = json.loads(fetched["content"])
            except Exception as e:
                _log(f"restore_all_from_github parse({path})", e)
                failed += 1
                continue

            ok = _replay_bundle(bundle)
            if ok:
                restored += 1
            else:
                failed += 1

        return {"status": "OK", "restored": restored, "skipped_already_local": skipped, "failed": failed, "total_in_index": len(cases)}
    except Exception as e:
        _log("restore_all_from_github", e)
        return {"status": "ERROR", "restored": 0, "error": str(e)}


def _replay_bundle(bundle: Dict[str, Any]) -> bool:
    """Re-insert one archive bundle's base rows back into research_brain.db
    using the ORIGINAL case_id, so cross-references (thesis_id, feature
    vectors keyed by case_id, etc.) stay valid after a restore.
    """
    conn = None
    try:
        case = bundle.get("case") or {}
        case_id = bundle.get("case_id") or case.get("id")
        if case_id is None:
            return False

        conn = db.get_conn()
        c = conn.cursor()

        c.execute(
            """INSERT OR REPLACE INTO research_cases
               (id, created_at, asset, mode, thesis_id, signal_id, direction, verdict,
                session, regime, htf_trend, etf_trend, pattern_key, confluence_score,
                win_probability_pct, expected_value_r, entry_low, entry_high,
                sl, tp1, tp2, tp3, atr, status, outcome, resolved_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                case_id, case.get("created_at"), case.get("asset"), case.get("mode"),
                case.get("thesis_id"), case.get("signal_id"), case.get("direction"), case.get("verdict"),
                case.get("session"), case.get("regime"), case.get("htf_trend"), case.get("etf_trend"),
                case.get("pattern_key"), case.get("confluence_score"), case.get("win_probability_pct"),
                case.get("expected_value_r"), case.get("entry_low"), case.get("entry_high"),
                case.get("sl"), case.get("tp1"), case.get("tp2"), case.get("tp3"), case.get("atr"),
                case.get("status") or "RESOLVED", case.get("outcome"), case.get("resolved_at"),
            ),
        )

        snapshot = bundle.get("market_snapshot")
        fingerprint = bundle.get("fingerprint")
        if snapshot is not None or fingerprint is not None:
            c.execute(
                """INSERT OR REPLACE INTO market_snapshots
                   (case_id, created_at, snapshot_json, feature_vector_json)
                   VALUES (?,?,?,?)""",
                (case_id, case.get("created_at") or db.now_iso(),
                 json.dumps(snapshot, default=str) if snapshot is not None else None,
                 json.dumps(fingerprint, default=str) if fingerprint is not None else None),
            )

        ai_prediction = bundle.get("ai_prediction")
        if ai_prediction:
            c.execute(
                """INSERT OR REPLACE INTO ai_predictions
                   (case_id, created_at, predicted_direction, predicted_playbook,
                    predicted_pullback_candles, predicted_tp1_minutes, predicted_tp2_minutes,
                    predicted_holding_minutes, predicted_momentum, expected_risks_json,
                    narrative_reference)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    case_id, ai_prediction.get("created_at") or db.now_iso(),
                    ai_prediction.get("predicted_direction"), ai_prediction.get("predicted_playbook"),
                    ai_prediction.get("predicted_pullback_candles"), ai_prediction.get("predicted_tp1_minutes"),
                    ai_prediction.get("predicted_tp2_minutes"), ai_prediction.get("predicted_holding_minutes"),
                    ai_prediction.get("predicted_momentum"),
                    json.dumps(ai_prediction.get("expected_risks", []), default=str),
                    ai_prediction.get("narrative_reference"),
                ),
            )

        observation = bundle.get("outcome_observation")
        if observation:
            c.execute(
                """INSERT OR REPLACE INTO market_observations
                   (case_id, updated_at, entry_price, exit_price, holding_minutes,
                    mfe_r, mae_r, pullback_depth_atr, pullback_candles,
                    pullback_duration_minutes, momentum_slowdown, momentum_recovery,
                    liquidity_sweep_observed, bos_observed, choch_observed,
                    execution_delay_minutes, trend_continuation, trend_failure,
                    vwap_distance_atr, story_json, candle_path_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    case_id, observation.get("updated_at") or db.now_iso(),
                    observation.get("entry_price"), observation.get("exit_price"),
                    observation.get("holding_minutes"), observation.get("mfe_r"), observation.get("mae_r"),
                    observation.get("pullback_depth_atr"), observation.get("pullback_candles"),
                    observation.get("pullback_duration_minutes"),
                    int(bool(observation.get("momentum_slowdown"))), int(bool(observation.get("momentum_recovery"))),
                    int(bool(observation.get("liquidity_sweep_observed"))), int(bool(observation.get("bos_observed"))),
                    int(bool(observation.get("choch_observed"))), observation.get("execution_delay_minutes"),
                    int(bool(observation.get("trend_continuation"))), int(bool(observation.get("trend_failure"))),
                    observation.get("vwap_distance_atr"),
                    json.dumps(observation.get("story", []), default=str),
                    json.dumps(observation.get("candle_path", []), default=str),
                ),
            )

        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log(f"_replay_bundle(case_id={bundle.get('case_id')})", e)
        try:
            if conn:
                conn.close()
        except Exception:
            pass
        return False


def is_local_db_empty() -> bool:
    """Cheap check used at boot to decide whether a restore is worth
    attempting — avoids hitting GitHub on every single process spawn."""
    try:
        db.init_db()
        conn = db.get_conn()
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM research_cases")
        count = c.fetchone()[0]
        conn.close()
        return count == 0
    except Exception as e:
        _log("is_local_db_empty", e)
        return True
