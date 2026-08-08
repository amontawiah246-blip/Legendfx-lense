"""
research_brain/explain_engine.py
==================================
SIMILARITY EXPLAINABILITY

similarity_engine.score_similarity already computes, per comparison,
exactly which fields matched (matched_on) and which were unusable
(unknown_fields) — this module doesn't re-derive anything; it turns that
same data into the transparent "Matched / Different" breakdown a human
(or the AI layer) can read directly, per the design brief's example:

    Similarity: 96%
    Matched:    Instrument, Session, Regime, HTF Trend, Order Block, ...
    Different:  Higher ATR today, Stronger momentum, Higher news risk

"Different" fields need a bit more than a field name — a raw field name
like "adx" isn't self-explanatory the way "Higher ATR today" is. This
module maps known fields to short human phrases, falling back to the
raw field name for anything not in the phrase table (never silently
drops a field just because it isn't in the table).
"""

import sys
import traceback
from typing import Any, Dict, List, Optional

from . import similarity_engine
from . import adaptive_weights

# Friendly display names for the category-layer fields (always shown
# first in "Matched", since these are what hierarchical_search funneled
# on — the strongest signal of relevance).
CATEGORY_DISPLAY_NAMES: Dict[str, str] = {
    "asset": "Instrument",
    "mode": "Trading Mode",
    "session": "Session",
    "regime": "Regime",
    "direction": "Direction",
    "pattern_key": "Setup Pattern",
}

# Friendly display names for detail-layer fields.
DETAIL_DISPLAY_NAMES: Dict[str, str] = {
    "htf_trend": "HTF Trend", "etf_trend": "Execution TF Trend",
    "htf_trend_age": "HTF Trend Age", "etf_trend_age": "ETF Trend Age",
    "htf_trend_stale": "HTF Trend Freshness", "etf_trend_stale": "ETF Trend Freshness",
    "all_tf_alignment": "Timeframe Alignment",
    "bos_choch_count": "BOS/CHoCH Count", "last_structure_type": "Last Structure Type",
    "fresh_order_blocks": "Order Block", "fresh_fvgs": "Fair Value Gap",
    "resting_bsl_count": "Resting Buy-Side Liquidity", "resting_ssl_count": "Resting Sell-Side Liquidity",
    "sweep_displacement_detected": "Liquidity Sweep", "inducement_detected": "Inducement",
    "htf_polarity_flip": "HTF Polarity Flip", "etf_polarity_flip": "ETF Polarity Flip",
    "pd_status": "Premium/Discount Zone", "pd_pct": "Premium/Discount %",
    "pullback_stage": "Pullback Stage", "zone_confluence_score": "Zone Confluence",
    "has_order_block_in_zone": "Order Block In Zone",
    "regime": "Regime", "hurst": "Hurst Exponent", "adx": "ATR/Trend Strength",
    "adx_strength": "ADX Strength", "vol_percentile": "Volatility Percentile", "atr": "ATR",
    "rsi": "RSI", "rsi_zone": "RSI Zone", "rsi_divergence": "RSI Divergence",
    "macd_direction": "MACD Direction",
    "ema20_relation": "Price vs EMA20", "ema50_relation": "Price vs EMA50", "ema200_relation": "Price vs EMA200",
    "bb_position": "Bollinger Band Position", "bb_squeeze": "Bollinger Squeeze",
    "wyckoff_htf_phase": "Wyckoff HTF Phase", "wyckoff_etf_phase": "Wyckoff ETF Phase",
    "wyckoff_aligned": "Wyckoff Alignment",
    "elliott_structure": "Elliott Structure", "elliott_bias": "Elliott Bias", "fib_golden_pocket": "Fib Golden Pocket",
    "ltf_confirmation_type": "LTF Confirmation", "ltf_confirmed": "LTF Confirmed",
    "trigger_proximity_state": "Trigger Proximity",
    "confluence_score": "Confluence Score", "win_probability_pct": "Win Probability", "expected_value_r": "Expected Value (R)",
    "session_score": "Session Quality", "exhaustion_status": "Exhaustion",
    "candlestick_pattern": "Candlestick Pattern", "calendar_hard_pause": "Calendar Pause",
    "sentiment_label": "Sentiment", "sentiment_divergence": "Sentiment Divergence",
    "dxy_environment_label": "DXY Environment",
}

_ALL_DISPLAY_NAMES: Dict[str, str] = {**CATEGORY_DISPLAY_NAMES, **DETAIL_DISPLAY_NAMES}


def _display_name(field: str) -> str:
    return _ALL_DISPLAY_NAMES.get(field, field.replace("_", " ").title())


def _describe_difference(field: str, a: Any, b: Any) -> str:
    """Best-effort human phrase for why a field differs, using the
    display name plus the two raw values — always falls back to a
    generic 'differs' phrase rather than omitting the field."""
    name = _display_name(field)
    if a is None or b is None:
        return f"{name}: not comparable (missing on one side)"
    try:
        fa, fb = float(a), float(b)
        if fa > fb:
            return f"{name} higher today ({fa:g} vs {fb:g} historically)"
        elif fa < fb:
            return f"{name} lower today ({fa:g} vs {fb:g} historically)"
    except (TypeError, ValueError):
        pass
    return f"{name} differs today ({a} vs {b} historically)"


def explain_similarity(
    fingerprint_flat_a: Dict[str, Any],
    fingerprint_flat_b: Dict[str, Any],
    weight_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Produce the transparent Matched / Different breakdown for one pair
    of fingerprints. Wraps similarity_engine.score_similarity — does not
    duplicate its scoring logic, only formats its output for display.
    """
    try:
        result = similarity_engine.score_similarity(fingerprint_flat_a, fingerprint_flat_b, weight_profile=weight_profile)

        matched_display = [_display_name(f) for f in result.get("matched_on", [])]

        # "Different" = every field present in the weight profile that was
        # NOT in matched_on and NOT in unknown_fields — i.e. it was
        # comparable but didn't match closely.
        profile = weight_profile or adaptive_weights.DEFAULT_PROFILE
        all_scored_fields = list(profile.get("categorical", {}).keys()) + \
            list(profile.get("boolean", {}).keys()) + \
            list(profile.get("numeric", {}).keys())
        matched_set = set(result.get("matched_on", []))
        unknown_set = set(result.get("unknown_fields", []))

        different_display: List[str] = []
        for field in all_scored_fields:
            if field in matched_set or field in unknown_set:
                continue
            a, b = fingerprint_flat_a.get(field), fingerprint_flat_b.get(field)
            different_display.append(_describe_difference(field, a, b))

        return {
            "similarity_pct": result.get("score"),
            "matched": matched_display,
            "different": different_display,
            "not_comparable": [_display_name(f) for f in result.get("unknown_fields", [])],
            "insufficient_basis": result.get("insufficient_basis", False),
        }
    except Exception as e:
        print(f"[explain_engine] ERROR in explain_similarity: {e}\n{traceback.format_exc()}", file=sys.stderr)
        return {"similarity_pct": None, "matched": [], "different": [], "not_comparable": [], "insufficient_basis": True}


def explain_top_cases(
    fingerprint_flat: Dict[str, Any],
    top_cases_with_vectors: List[Dict[str, Any]],
    weight_profile: Optional[Dict[str, Any]] = None,
    max_cases: int = 5,
) -> List[Dict[str, Any]]:
    """Convenience batch helper: given the current fingerprint and a list
    of {"case_id":..., "feature_vector": {...}} dicts (already fetched by
    the caller — this module never queries the DB directly), return the
    explanation block for each, capped at max_cases so the evidence
    package stays compact."""
    out = []
    for case in top_cases_with_vectors[:max_cases]:
        explanation = explain_similarity(fingerprint_flat, case.get("feature_vector") or {}, weight_profile=weight_profile)
        out.append({"case_id": case.get("case_id"), **explanation})
    return out
