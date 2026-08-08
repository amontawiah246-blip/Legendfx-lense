"""
research_brain/adaptive_weights.py
=====================================
RESEARCH LAYER 6 — Adaptive Weight Engine

Not every market regime should weigh the same evidence the same way. A
liquidity sweep matters enormously in a ranging market and much less in a
strongly trending one; session matters more when volatility is normal and
far less when volatility is extreme. This module holds regime-conditioned
weight PROFILES for similarity_engine.score_similarity, so the same
underlying comparison function automatically emphasizes different fields
depending on the current regime — without similarity_engine itself needing
to know anything about regimes.

Each profile is a deliberate, hand-specified set of category weights
(trend / structure / liquidity / session / news, roughly) mapped onto the
concrete fields similarity_engine actually compares. These are starting
priors, not learned weights — this module does NOT fit weights from data
(that would risk overfitting on a still-small database and silently
drifting the definition of "similar" underneath the rest of the system).
If a regime has no defined profile, the DEFAULT profile is used, which is
exactly the fixed weight table similarity_engine shipped with originally —
so nothing regresses for unrecognized or novel regime labels.
"""

from typing import Dict, Optional, Tuple

# Each profile mirrors similarity_engine's three weight tables. Numeric
# fields carry (tolerance, weight); categorical/boolean fields carry only
# a weight. Every profile is deliberately kept to the SAME set of fields
# similarity_engine already understands — this file only reallocates how
# much each one counts, it never introduces fields similarity_engine
# doesn't know how to compare.

DEFAULT_PROFILE = {
    "categorical": {
        "htf_trend": 15, "session": 10, "regime": 15,
        "pullback_stage": 10, "ltf_confirmation_type": 8,
    },
    "boolean": {
        "wyckoff_aligned": 8, "sweep_displacement_detected": 10,
        "inducement_detected": 6, "htf_polarity_flip": 4, "etf_polarity_flip": 4,
    },
    "numeric": {
        "confluence_score": (10, 10), "win_probability_pct": (12, 10),
        "zone_confluence_score": (10, 10),
    },
}

# TRENDING: trend alignment and structure dominate; liquidity/session
# matter less because a strong trend tends to override local liquidity
# noise. Roughly mirrors the spec's Trend 40% / Structure 30% / Liquidity
# 15% / Session 10% / News 5% split, reallocated across the concrete
# fields this engine has.
TRENDING_PROFILE = {
    "categorical": {
        "htf_trend": 22, "session": 6, "regime": 12,
        "pullback_stage": 12, "ltf_confirmation_type": 8,
    },
    "boolean": {
        "wyckoff_aligned": 10, "sweep_displacement_detected": 8,
        "inducement_detected": 4, "htf_polarity_flip": 6, "etf_polarity_flip": 6,
    },
    "numeric": {
        "confluence_score": (10, 12), "win_probability_pct": (12, 8),
        "zone_confluence_score": (10, 6),
    },
}

# RANGING: liquidity behavior (sweeps, inducement) and structure at the
# extremes of the range matter far more than trend, which is close to
# meaningless in a range by definition. Mirrors the spec's Liquidity 35% /
# Sweep 30% / Support-Resistance 20% / Trend 10% / News 5% split.
RANGE_PROFILE = {
    "categorical": {
        "htf_trend": 6, "session": 8, "regime": 10,
        "pullback_stage": 14, "ltf_confirmation_type": 10,
    },
    "boolean": {
        "wyckoff_aligned": 6, "sweep_displacement_detected": 20,
        "inducement_detected": 14, "htf_polarity_flip": 4, "etf_polarity_flip": 4,
    },
    "numeric": {
        "confluence_score": (10, 8), "win_probability_pct": (12, 8),
        "zone_confluence_score": (10, 14),
    },
}

# HIGH VOLATILITY / EXPANSION: volatility context and execution timing
# dominate; a session or trend match means much less when the range of
# outcomes has widened this much. Mirrors the spec's ATR 25% / Liquidity
# 25% / Risk 20% / Execution Timing 15% / Trend 15% split — volatility
# itself isn't a similarity_engine field yet, so its weight is folded into
# confluence/win-probability tolerance bands (tighter tolerance = more
# discriminating in this regime) plus liquidity/structure fields.
HIGH_VOLATILITY_PROFILE = {
    "categorical": {
        "htf_trend": 10, "session": 4, "regime": 14,
        "pullback_stage": 10, "ltf_confirmation_type": 12,
    },
    "boolean": {
        "wyckoff_aligned": 6, "sweep_displacement_detected": 16,
        "inducement_detected": 10, "htf_polarity_flip": 6, "etf_polarity_flip": 6,
    },
    "numeric": {
        "confluence_score": (8, 12), "win_probability_pct": (10, 10),
        "zone_confluence_score": (8, 10),
    },
}

# Maps the regime labels engine.py/fingerprint.py actually produce onto a
# profile. Anything not listed here falls back to DEFAULT_PROFILE.
_REGIME_PROFILE_MAP = {
    "TRENDING": TRENDING_PROFILE,
    "TREND": TRENDING_PROFILE,
    "STRONG_TREND": TRENDING_PROFILE,
    "RANGE": RANGE_PROFILE,
    "RANGING": RANGE_PROFILE,
    "ACCUMULATION": RANGE_PROFILE,
    "DISTRIBUTION": RANGE_PROFILE,
    "EXPANSION": HIGH_VOLATILITY_PROFILE,
    "HIGH_VOLATILITY": HIGH_VOLATILITY_PROFILE,
    "COMPRESSION": RANGE_PROFILE,
}


def get_weight_profile(regime: Optional[str], vol_percentile: Optional[float] = None) -> Dict:
    """Return the weight profile to use for this comparison. Volatility
    percentile, when available, can override a regime's default profile
    if volatility is extreme regardless of the regime label — this
    matches the spec's framing that HIGH VOLATILITY is itself a condition
    that changes what matters, independent of trend/range classification.
    """
    if vol_percentile is not None:
        try:
            if float(vol_percentile) >= 90:
                return HIGH_VOLATILITY_PROFILE
        except (TypeError, ValueError):
            pass
    if not regime:
        return DEFAULT_PROFILE
    return _REGIME_PROFILE_MAP.get(str(regime).upper(), DEFAULT_PROFILE)


def profile_name(profile: Dict) -> str:
    """Reverse-lookup a human-readable name for a profile, purely for
    transparency in the evidence package (so Qwen/Gemini can see which
    weighting was actually used, not just trust it silently)."""
    if profile is TRENDING_PROFILE:
        return "TRENDING"
    if profile is RANGE_PROFILE:
        return "RANGE"
    if profile is HIGH_VOLATILITY_PROFILE:
        return "HIGH_VOLATILITY"
    return "DEFAULT"
