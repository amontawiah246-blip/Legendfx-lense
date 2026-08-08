"""
research_brain/telegram_ledger.py
====================================
TELEGRAM LIVE TRADE LEDGER (notification layer)

Purpose
-------
A free, always-on, human-readable window into the trade lifecycle —
"signal opened", "signal closed (TP/SL/breakeven)" — sent to a Telegram
chat you control. This is deliberately a NOTIFICATION layer, not a
database: Telegram's Bot API has no reliable way to query "what's my
oldest open trade" back out of chat history, so the actual open/closed
STATE lives where it already lived before this module existed —
quant_signals.db's active_trades / trade_history tables (engine.py) —
with GitHub (github_sync.py) as the durable long-term copy.

Telegram's role here is purely "tell a human what just happened,"
matching the TRADELENS v29 doc's message formats.

HARD RULES (same posture as the rest of research_brain):
    This module never analyses the market, never predicts, never
    generates signals — it only formats and sends messages describing
    decisions already made elsewhere. Fail-soft: a Telegram outage must
    never block or alter the live trading path.

Config
------
    TELEGRAM_BOT_TOKEN  - bot token from @BotFather
    TELEGRAM_CHAT_ID    - target chat/channel id

If either is missing, every function here degrades to a no-op with
status "SKIPPED_NOT_CONFIGURED".
"""

import json
import os
import sys
import traceback
from typing import Any, Dict, Optional
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError

API_ROOT = "https://api.telegram.org"
REQUEST_TIMEOUT = 10


def _log(context: str, exc: Exception) -> None:
    print(f"[telegram_ledger] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _config() -> Optional[Dict[str, str]]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return None
    return {"token": token, "chat_id": chat_id}


def send_message(text: str, parse_mode: str = "Markdown") -> Dict[str, Any]:
    """Low-level send. Returns a status dict, never raises."""
    cfg = _config()
    if not cfg:
        return {"status": "SKIPPED_NOT_CONFIGURED"}

    url = f"{API_ROOT}/bot{cfg['token']}/sendMessage"
    body = json.dumps({
        "chat_id": cfg["chat_id"],
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return {"status": "OK" if parsed.get("ok") else "ERROR", "response": parsed}
    except HTTPError as e:
        try:
            raw = e.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {}
        return {"status": "ERROR", "error": str(e), "response": parsed}
    except URLError as e:
        return {"status": "ERROR", "error": str(e)}
    except Exception as e:
        _log("send_message", e)
        return {"status": "ERROR", "error": str(e)}


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value}{suffix}"


def notify_new_signal(signal: Dict[str, Any]) -> Dict[str, Any]:
    """Send the 'signal generated / OPEN' notification. Expected keys in
    `signal`: analysis_id, asset, direction, entry, sl, tp1, tp2, tp3,
    confidence, regime, mode/version (all optional — missing fields
    render as '—' rather than raising).
    """
    text = (
        f"🔵 *New Signal — OPEN*\n"
        f"Analysis ID: `{_fmt(signal.get('analysis_id'))}`\n"
        f"Symbol: *{_fmt(signal.get('asset'))}*\n"
        f"Direction: {_fmt(signal.get('direction'))}\n"
        f"Entry: {_fmt(signal.get('entry'))}\n"
        f"SL: {_fmt(signal.get('sl'))}\n"
        f"TP1: {_fmt(signal.get('tp1'))}  TP2: {_fmt(signal.get('tp2'))}  TP3: {_fmt(signal.get('tp3'))}\n"
        f"Market Regime: {_fmt(signal.get('regime'))}\n"
        f"Confidence: {_fmt(signal.get('confidence'), '%')}\n"
        f"Version: {_fmt(signal.get('version'), '')}"
    )
    return send_message(text)


def notify_trade_closed(result: Dict[str, Any]) -> Dict[str, Any]:
    """Send the 'trade closed' notification, in one of three formats
    (win / loss / breakeven) matching the TRADELENS v29 doc. Expected
    keys: analysis_id, asset, direction, outcome (WIN_TP1/WIN_TP2/
    WIN_TP3/LOSS/BREAKEVEN/...), r_multiple, holding_minutes, regime,
    confidence, version, reason (optional, mainly for losses).
    """
    outcome = (result.get("outcome") or "").upper()
    is_win = outcome.startswith("WIN")
    is_be = outcome in ("BREAKEVEN", "BE")

    if is_win:
        header = "🟢 *Trade Closed*"
        result_line = f"Result: ✅ {outcome.replace('_', ' ')}"
    elif is_be:
        header = "🟡 *Trade Closed*"
        result_line = "Result: ⚪ BREAK EVEN"
    else:
        header = "🔴 *Trade Closed*"
        result_line = f"Result: ❌ {outcome or 'SL HIT'}"

    holding = result.get("holding_minutes")
    holding_str = "—"
    if isinstance(holding, (int, float)):
        h = int(holding // 60)
        m = int(holding % 60)
        holding_str = f"{h}h {m}m" if h else f"{m}m"

    lines = [
        header,
        f"Analysis ID: `{_fmt(result.get('analysis_id'))}`",
        f"Symbol: *{_fmt(result.get('asset'))}*",
        f"Direction: {_fmt(result.get('direction'))}",
        result_line,
        f"Risk Reward: {_fmt(result.get('r_multiple'), 'R')}",
        f"Duration: {holding_str}",
        f"Market Regime: {_fmt(result.get('regime'))}",
        f"Confidence: {_fmt(result.get('confidence'), '%')}",
    ]
    if not is_win and not is_be and result.get("reason"):
        lines.append(f"Reason: {result.get('reason')}")
    lines.append(f"Version: {_fmt(result.get('version'))}")

    return send_message("\n".join(lines))
