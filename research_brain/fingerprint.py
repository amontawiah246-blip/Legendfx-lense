"""
research_brain/fingerprint.py
===============================
MARKET FINGERPRINT

The old `build_feature_vector` in memory_engine.py captured ~15 fields.
This module replaces it with a much richer, genuinely deterministic
"DNA of the market" — 40-60 properties pulled from exactly what engine.py
already computes (technical_evidence.etf_summary/htf_summary, wyckoff,
regime, structure, liquidity, sentiment, calendar), never invented.

A MarketFingerprint is deliberately layered rather than a single flat
dict, because that's what makes hierarchical_search.py possible: the
"category" layer (asset/mode/session/regime/direction/pattern) is used to
narrow the search space *before* any per-field similarity scoring happens
on the "detail" layer (the other ~40 properties). This mirrors exactly
the funnel from the spec:

    Gold -> Scalping -> London -> Trending -> Bullish -> Sweep -> OB -> score

Every field is Optional — a missing input is stored as None ("unknown"),
never coerced to a default that could be silently mistaken for a real
reading. Similarity scoring (similarity_engine.py) already treats None
as "exclude from comparison", and this module preserves that contract.
"""

import sys
import traceback
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Optional

# ── Category layer: used for hierarchical funneling BEFORE similarity math ──
CATEGORY_FIELDS = [
    "asset",
    "mode",
    "session",
    "regime",
    "direction",
    "pattern_key",
]

# ── Detail layer: the 40-60 properties that make up the market's "DNA" ─────
# Grouped here purely for readability; stored flat in the fingerprint dict.
DETAIL_FIELD_GROUPS = {
    "trend_structure": [
        "htf_trend", "etf_trend", "htf_trend_age", "etf_trend_age",
        "htf_trend_stale", "etf_trend_stale", "ema_trend", "all_tf_alignment",
        "bullish_tf_count", "bearish_tf_count", "total_tf_count",
    ],
    "market_structure": [
        "bos_choch_count", "last_structure_type", "fresh_order_blocks",
        "fresh_fvgs", "resting_bsl_count", "resting_ssl_count",
        "sweep_displacement_detected", "inducement_detected",
        "htf_polarity_flip", "etf_polarity_flip",
    ],
    "premium_discount": [
        "pd_status", "pd_pct", "pullback_stage", "zone_confluence_score",
        "has_order_block_in_zone",
    ],
    "regime_volatility": [
        "regime", "hurst", "adx", "adx_strength", "vol_percentile", "atr",
    ],
    "indicators": [
        "rsi", "rsi_zone", "rsi_divergence", "macd_direction",
        "ema20_relation", "ema50_relation", "ema200_relation",
        "bb_position", "bb_squeeze",
    ],
    "wyckoff_elliott_fib": [
        "wyckoff_htf_phase", "wyckoff_etf_phase", "wyckoff_aligned",
        "elliott_structure", "elliott_bias", "fib_golden_pocket",
    ],
    "confirmation_confluence": [
        "ltf_confirmation_type", "ltf_confirmed", "trigger_proximity_state",
        "confluence_score", "win_probability_pct", "expected_value_r",
    ],
    "context": [
        "session_score", "exhaustion_status", "candlestick_pattern",
        "calendar_hard_pause", "sentiment_label", "sentiment_divergence",
        "dxy_environment_label",
    ],
}


@dataclass
class MarketFingerprint:
    """The DNA of one market moment. `category` fields are used by
    hierarchical_search to funnel down the search space; `details` holds
    everything else for fine-grained similarity scoring within a funnel
    leaf. `raw` keeps the full flat dict for storage/back-compat."""
    category: Dict[str, Optional[str]] = field(default_factory=dict)
    details: Dict[str, Any] = field(default_factory=dict)

    def as_flat_dict(self) -> Dict[str, Any]:
        """Flat merge of category + details — this is what gets persisted
        and what similarity_engine's existing scoring function consumes,
        so nothing downstream needs to know about the layered structure."""
        flat = dict(self.category)
        flat.update(self.details)
        return flat

    def to_json_safe(self) -> Dict[str, Any]:
        return {"category": self.category, "details": self.details}


def _log(context: str, exc: Exception) -> None:
    print(f"[fingerprint] ERROR in {context}: {exc}\n{traceback.format_exc()}", file=sys.stderr)


def _g(d: Any, *path, default=None):
    cur = d
    for p in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(p)
    return cur if cur is not None else default


def _relation(price: Optional[float], level: Optional[float]) -> Optional[str]:
    """ABOVE/BELOW/AT relation between price and a moving average level —
    deterministic and cheap, avoids storing raw price levels (which are
    meaningless across time) while preserving the structural relationship
    (which IS comparable across time)."""
    if price is None or level is None:
        return None
    try:
        diff_pct = (float(price) - float(level)) / float(level) * 100.0 if level else None
    except (TypeError, ZeroDivisionError):
        return None
    if diff_pct is None:
        return None
    if abs(diff_pct) < 0.05:
        return "AT"
    return "ABOVE" if diff_pct > 0 else "BELOW"


def build_fingerprint(
    asset: str,
    mode: str,
    direction: Optional[str],
    pattern_key: Optional[str],
    engine_summary: Dict[str, Any],
) -> MarketFingerprint:
    """Build a full MarketFingerprint from one engine.py `_summary` block.
    Every field is read defensively — a missing nested path simply yields
    None rather than raising, so a partial/older engine_summary shape
    still produces a usable (if sparser) fingerprint.
    """
    try:
        s = engine_summary or {}
        te = s.get("technical_evidence") or {}
        etf_sum = te.get("etf_summary") or {}
        htf_sum = te.get("htf_summary") or {}

        category = {
            "asset": asset,
            "mode": mode,
            "session": _g(s, "session", "session"),
            "regime": _g(s, "unified_market_state", "regime") or etf_sum.get("regime"),
            "direction": direction or s.get("htf_trend"),
            "pattern_key": pattern_key,
        }

        price = etf_sum.get("current_price")
        exhaustion = s.get("exhaustion_signals") or {}
        candle_patterns = s.get("candlestick_patterns") or {}
        sentiment = _g(s, "sentiment_intel") or {}
        dxy = _g(s, "fundamental_intel", "dxy_environment") or {}

        details: Dict[str, Any] = {
            # trend_structure
            "htf_trend": s.get("htf_trend"),
            "etf_trend": etf_sum.get("trend"),
            "htf_trend_age": htf_sum.get("trend_age"),
            "etf_trend_age": etf_sum.get("trend_age"),
            "htf_trend_stale": htf_sum.get("trend_stale"),
            "etf_trend_stale": etf_sum.get("trend_stale"),
            "ema_trend": s.get("htf_ema_trend"),
            "all_tf_alignment": te.get("all_tf_alignment"),
            "bullish_tf_count": len(te.get("bullish_timeframes") or []),
            "bearish_tf_count": len(te.get("bearish_timeframes") or []),
            "total_tf_count": te.get("total_timeframes"),

            # market_structure
            "bos_choch_count": etf_sum.get("bos_choch_count"),
            "last_structure_type": _g(etf_sum, "last_structure", "type"),
            "fresh_order_blocks": etf_sum.get("fresh_obs"),
            "fresh_fvgs": etf_sum.get("fresh_fvgs"),
            "resting_bsl_count": etf_sum.get("resting_bsl"),
            "resting_ssl_count": etf_sum.get("resting_ssl"),
            "sweep_displacement_detected": _g(s, "sweep_displacement_pattern", "pattern_detected"),
            "inducement_detected": _g(s, "inducement_pattern", "inducement_detected"),
            "htf_polarity_flip": _g(s, "htf_polarity_flip", "flip_detected"),
            "etf_polarity_flip": _g(s, "etf_polarity_flip", "flip_detected"),

            # premium_discount
            "pd_status": etf_sum.get("pd_status"),
            "pd_pct": etf_sum.get("pd_pct"),
            "pullback_stage": s.get("pullback_stage"),
            "zone_confluence_score": _g(s, "zone_confluence", "score"),
            "has_order_block_in_zone": _g(s, "zone_confluence", "has_order_block"),

            # regime_volatility
            "regime": etf_sum.get("regime"),
            "hurst": etf_sum.get("hurst"),
            "adx": etf_sum.get("adx"),
            "adx_strength": etf_sum.get("adx_strength"),
            "vol_percentile": etf_sum.get("vol_percentile"),
            "atr": etf_sum.get("atr"),

            # indicators
            "rsi": etf_sum.get("rsi"),
            "rsi_zone": etf_sum.get("rsi_zone"),
            "rsi_divergence": (s.get("rsi_divergence") or {}).get("status") if isinstance(s.get("rsi_divergence"), dict) else None,
            "macd_direction": etf_sum.get("macd_direction"),
            "ema20_relation": _relation(price, etf_sum.get("ema20")),
            "ema50_relation": _relation(price, etf_sum.get("ema50")),
            "ema200_relation": _relation(price, etf_sum.get("ema200")),
            "bb_position": etf_sum.get("bb_position"),
            "bb_squeeze": etf_sum.get("bb_squeeze"),

            # wyckoff_elliott_fib
            "wyckoff_htf_phase": _g(s, "wyckoff_htf", "phase"),
            "wyckoff_etf_phase": _g(s, "wyckoff_etf", "phase"),
            "wyckoff_aligned": s.get("wyckoff_aligned"),
            "elliott_structure": etf_sum.get("elliott_structure"),
            "elliott_bias": etf_sum.get("elliott_bias"),
            "fib_golden_pocket": etf_sum.get("fib_golden_pocket"),

            # confirmation_confluence
            "ltf_confirmation_type": _g(s, "ltf_confirmation", "confirmation_type"),
            "ltf_confirmed": _g(s, "ltf_confirmation", "confirmed"),
            "trigger_proximity_state": _g(s, "trigger_proximity", "state"),
            "confluence_score": _g(s, "win_probability", "confluence_score"),
            "win_probability_pct": _g(s, "win_probability", "win_pct"),
            "expected_value_r": _g(s, "trade_expectancy", "expected_value_r"),

            # context
            "session_score": _g(s, "session", "score"),
            "exhaustion_status": exhaustion.get("status"),
            "candlestick_pattern": _g(candle_patterns, "latest_confirmation", "pattern"),
            "calendar_hard_pause": _g(s, "calendar", "hard_pause"),
            "sentiment_label": sentiment.get("ai_sentiment_label") or sentiment.get("sentiment_label"),
            "sentiment_divergence": sentiment.get("sentiment_divergence"),
            "dxy_environment_label": dxy.get("interpretation"),
        }

        return MarketFingerprint(category=category, details=details)
    except Exception as e:
        _log("build_fingerprint", e)
        return MarketFingerprint(category={"asset": asset, "mode": mode, "direction": direction}, details={})
