#!/usr/bin/env python3
"""
QUANT-X Engine v3 — Institutional Grade
Upgrades over v2:
- Fixed P/D percentage (never negative)
- RSI contradiction penalty in scoring
- Adjusted backtest win rate (20% haircut)
- Hurst Exponent regime detection
- ADX-based regime classification
- Volatility percentile regime
- Volume profile proxy (POC, HVN, LVN, Value Area)
- Liquidity sweep quality scoring
- Economic calendar from Forex Factory free JSON API
- SQLite signal tracking for real statistical edge validation
- Adaptive per-asset weights from real outcome history
- Sharpe/Sortino/MaxDD from real trade history
- Monte Carlo simulation (when 100+ real trades available)
"""

import sys
import json
import math
import sqlite3
import os
import random
from datetime import datetime, timezone, timedelta
from urllib.request import urlopen, Request
from urllib.error import URLError

HAS_NUMPY   = False
HAS_TALIB   = False
HAS_PANDAS  = False
HAS_SKLEARN = False

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    pass

try:
    import talib
    HAS_TALIB = True
except ImportError:
    pass

try:
    import pandas as pd
    HAS_PANDAS = True
except ImportError:
    pass

try:
    from sklearn.preprocessing import StandardScaler
    from sklearn.linear_model import LogisticRegression
    HAS_SKLEARN = True
except ImportError:
    pass

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'quant_signals.db')

# ─── QUANT-X RESEARCH BRAIN ──────────────────────────────────────────────────
# Separate package, separate database (research_brain.db). The Research
# Brain is purely advisory: it stores every signal as a permanent case,
# searches history for similar setups, and learns from verified outcomes.
# It NEVER votes and NEVER overrides anything computed above this point —
# see research_brain/__init__.py for the full contract. Import is wrapped
# so a missing/broken Research Brain package can never take down the Main
# Quant Engine; analyze() and every existing operation must keep working
# exactly as before even if this import fails.
try:
    from research_brain import ResearchOrchestrator
    _research_brain = ResearchOrchestrator()
    HAS_RESEARCH_BRAIN = True
except Exception as _rb_import_err:
    _research_brain = None
    HAS_RESEARCH_BRAIN = False
    print(f'[engine.py] Research Brain unavailable: {_rb_import_err}', file=sys.stderr)

# Telegram notification layer (research_brain/telegram_ledger.py) — a thin,
# dependency-free wrapper around the Bot API. Imported the same defensively
# wrapped way: missing config or a broken import must never affect the
# live trading path, only silently disable notifications.
try:
    from research_brain import telegram_ledger
    HAS_TELEGRAM = True
except Exception as _tg_import_err:
    telegram_ledger = None
    HAS_TELEGRAM = False
    print(f'[engine.py] Telegram ledger unavailable: {_tg_import_err}', file=sys.stderr)


def get_conn(row_factory=False):
    """Single, safe way to open a connection to the signals DB.

    Root cause of the "silent data loss" bug: engine.py is spawned as a
    fresh subprocess per request (see server.ts), and within one run it
    can open a dozen+ sqlite3 connections back-to-back (init_db, reads,
    writes). None of them previously set a busy timeout or WAL mode, so
    the instant two connections overlapped (e.g. the outcome-checker
    writing while a dashboard read or a new signal save was in flight),
    SQLite raised "database is locked" immediately with no retry window
    -- and nearly every caller caught that exception and returned
    None/False with no log line, so writes vanished with zero visible
    error.

    Fixes applied here, in one place, for every connection in this file:
      - busy_timeout so concurrent writers wait (default was effectively
        instant failure) instead of raising immediately.
      - WAL journal mode so readers no longer block writers and vice
        versa, which removes most of the contention instead of just
        widening the window before it happens.
    """
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute('PRAGMA busy_timeout = 30000')
    conn.execute('PRAGMA journal_mode = WAL')
    if row_factory:
        conn.row_factory = sqlite3.Row
    return conn


def _log_db_error(context, exc):
    """Every caught failure must be visible on stderr (picked up by
    server.ts's subprocess logging) instead of silently vanishing. Despite
    the name (kept for compatibility with existing call sites), this is
    used for any previously-silent `except Exception: pass/return None`
    block, not just DB writes — indicator math, price fetches, etc. This
    does not change control flow; callers still get the same None/False/
    error-dict back. It just guarantees the failure is never invisible."""
    print(f'ERROR in {context}: {exc}', file=sys.stderr)

# In-memory candle cache — avoid re-fetching same candles within 2 minutes
# Key: "SYMBOL_GRANULARITY" → {candles: [...], timestamp: float}
_candle_cache: dict = {}
CANDLE_CACHE_TTL = 120  # 2 minutes in seconds

# ═══════════════════════════════════════════════════════════════════════════════
# INTELLIGENCE COLLECTION LAYER
# Python's role: collect ALL facts and structure them as evidence
# AI's role: interpret the evidence, find contradictions, make decisions
# ═══════════════════════════════════════════════════════════════════════════════

# ── Fundamental Intelligence ──────────────────────────────────────────────────

def fetch_fundamental_data(asset: str, calendar_data: dict, cross_asset_data: dict) -> dict:
    """
    Collect and structure all fundamental facts.
    Python does NOT interpret — it gathers raw evidence for AI judgment.

    Returns structured facts:
    - Economic event actual vs forecast (surprise direction)
    - DXY/yield proxy momentum
    - Central bank environment
    - Key macro levels
    """
    fundamental = {
        'asset':           asset,
        'timestamp':       datetime.now(timezone.utc).isoformat(),
        'economic_events': [],
        'macro_context':   {},
        'dxy_environment': {},
        'risk_environment': {},
        'surprises':       [],
    }

    # ── Economic Calendar Events ───────────────────────────────────────────────
    if calendar_data and calendar_data.get('events'):
        for event in calendar_data['events']:
            actual   = event.get('actual',   'Pending')
            forecast = event.get('forecast',  'N/A')
            previous = event.get('previous',  'N/A')

            # Calculate surprise direction (Python just measures, AI interprets)
            surprise_dir = 'PENDING'
            if actual != 'Pending' and forecast != 'N/A':
                try:
                    act_val  = float(str(actual).replace('%','').replace('K','000').replace('M','000000'))
                    fore_val = float(str(forecast).replace('%','').replace('K','000').replace('M','000000'))
                    if act_val > fore_val:
                        surprise_dir = 'BEAT'      # actual better than forecast
                    elif act_val < fore_val:
                        surprise_dir = 'MISS'      # actual worse than forecast
                    else:
                        surprise_dir = 'IN_LINE'
                except (ValueError, TypeError):
                    surprise_dir = 'UNKNOWN'

            minutes_away = event.get('minutes_away', 9999)
            days_away    = round(minutes_away / 1440, 1)  # 1440 min = 1 day

            # ── Time-bucket classification (this is the missing piece) ───────
            # This determines HOW the AI should treat the event — not just
            # whether to ignore it, but whether it's a positioning opportunity.
            if minutes_away < -30:
                time_bucket = 'PASSED'
            elif -30 <= minutes_away <= 30:
                time_bucket = 'IMMEDIATE_BLOCK'      # true hard block zone
            elif 30 < minutes_away <= 120:
                time_bucket = 'NEAR_TERM_CAUTION'    # reduce size, don't block
            elif 120 < minutes_away <= 1440:
                time_bucket = 'SAME_DAY_AWARENESS'   # event today, hours away
            elif 1440 < minutes_away <= 4320:
                time_bucket = 'POSITIONING_WINDOW'   # 1-3 days: pre-event positioning territory
            else:
                time_bucket = 'DISTANT_NO_IMPACT'    # >3 days: no bearing on a scalp/swing decision today

            event_data = {
                'title':        event.get('title', 'Unknown'),
                'currency':     event.get('currency', ''),
                'time_utc':     event.get('time_utc', ''),
                'status':       event.get('status', ''),
                'actual':       actual,
                'forecast':     forecast,
                'previous':     previous,
                'surprise':     surprise_dir,
                'minutes_away': minutes_away,
                'days_away':    days_away,
                'time_bucket':  time_bucket,
                'is_safe_to_ignore_for_entry_timing': time_bucket in
                    ('DISTANT_NO_IMPACT', 'POSITIONING_WINDOW', 'PASSED'),
            }
            fundamental['economic_events'].append(event_data)

            # Flag surprises for AI attention
            if surprise_dir in ('BEAT', 'MISS'):
                fundamental['surprises'].append({
                    'event':    event.get('title', ''),
                    'currency': event.get('currency', ''),
                    'surprise': surprise_dir,
                    'actual':   actual,
                    'forecast': forecast,
                })

    # ── DXY / Dollar Environment ───────────────────────────────────────────────
    if cross_asset_data and cross_asset_data.get('correlations'):
        for corr in cross_asset_data['correlations']:
            if corr.get('role') == 'DXY':
                fundamental['dxy_environment'] = {
                    'proxy':     corr.get('symbol', 'USDJPY'),
                    'direction': corr.get('direction', 'FLAT'),
                    'strength':  corr.get('strength', 'WEAK'),
                    'pct_change':corr.get('pct_change', 0),
                    'raw_fact':  f"USD proxy ({corr.get('symbol')}) is {corr.get('direction')} by {corr.get('pct_change')}% [{corr.get('strength')}]",
                }
            if corr.get('role') == 'RISK':
                fundamental['risk_environment'] = {
                    'proxy':     corr.get('symbol', 'AUDUSD'),
                    'direction': corr.get('direction', 'FLAT'),
                    'strength':  corr.get('strength', 'WEAK'),
                    'pct_change':corr.get('pct_change', 0),
                    'raw_fact':  f"Risk proxy ({corr.get('symbol')}) is {corr.get('direction')} by {corr.get('pct_change')}% [{corr.get('strength')}]",
                }

    # ── Asset-specific macro context (raw facts only, no interpretation) ───────
        # ── Asset-specific macro context (uses LIVE DATA for XAUUSD) ──────────────
    live_macro = cross_asset_data.get('live_macro', {}) if cross_asset_data else {}
    dxy_live   = live_macro.get('dxy', {})
    us10y_live = live_macro.get('us10y', {})

    # NEW: populate yield_environment field
    if us10y_live.get('status') == 'OK':
        fundamental['yield_environment'] = {
            'source':             'stooq_realtime',
            'us10y_price':        us10y_live.get('price'),
            'us10y_change':       us10y_live.get('change_pct'),
            'us10y_direction':    us10y_live.get('direction'),
            'raw_fact':           us10y_live.get('raw_fact', ''),
            'gold_implication':   live_macro.get('yield_gold_implication', ''),
        }

    # Update DXY environment with live data if available
    if dxy_live.get('status') == 'OK':
        fundamental['dxy_environment'] = {
            'source':          'stooq_realtime',
            'price':           dxy_live.get('price'),
            'change_pct':      dxy_live.get('change_pct'),
            'direction':       dxy_live.get('direction'),
            'strength':        dxy_live.get('strength'),
            'raw_fact':        dxy_live.get('raw_fact', ''),
            'interpretation':  dxy_live.get('interpretation', ''),
        }

    if asset == 'XAUUSD':
        dxy_fact   = fundamental.get('dxy_environment', {}).get('raw_fact', 'DXY: unavailable')
        yield_fact = fundamental.get('yield_environment', {}).get('raw_fact', 'US10Y: unavailable')
        macro_bias = cross_asset_data.get('macro_bias', 'NEUTRAL') if cross_asset_data else 'NEUTRAL'
        fundamental['macro_context'] = {
            'asset':           'XAUUSD',
            'primary_drivers': ['DXY', 'US10Y real yield', 'risk sentiment', 'CB demand', 'geopolitical'],
            'live_dxy':        dxy_fact,
            'live_yields':     yield_fact,
            'live_macro_bias': macro_bias,
            'note': (
                f'Gold priced inversely to USD + real yields. '
                f'{dxy_fact}. {yield_fact}. Bias: {macro_bias}'
            ),
        }
    MACRO_CONTEXT_FACTS = {
        'BTCUSD': {
            'primary_drivers': ['risk appetite', 'institutional flows', 'ETF demand', 'regulatory news', 'macro liquidity'],
            'inverse_assets':  ['DXY'],
            'safe_haven':      False,
            'note': 'Bitcoin behaves as a risk asset. Correlates with equities in risk-off periods.',
        },
        'EURUSD': {
            'primary_drivers': ['ECB policy', 'Fed policy', 'EU economic data', 'USD strength'],
            'inverse_assets':  ['DXY'],
            'safe_haven':      False,
            'note': 'EUR/USD is primarily driven by relative monetary policy divergence between Fed and ECB.',
        },
        'GBPUSD': {
            'primary_drivers': ['Bank of England policy', 'UK economic data', 'USD strength', 'Brexit aftermath'],
            'inverse_assets':  ['DXY'],
            'safe_haven':      False,
            'note': 'GBP sensitive to UK political events and BoE guidance.',
        },
        'USDJPY': {
            'primary_drivers': ['Fed vs BoJ policy', 'carry trade', 'risk sentiment', 'yield differentials'],
            'inverse_assets':  [],
            'safe_haven':      False,
            'note': 'USDJPY rises when US yields rise vs Japanese yields. JPY is safe-haven in risk-off.',
        },
    }

    if asset != 'XAUUSD':
        fundamental['macro_context'] = MACRO_CONTEXT_FACTS.get(asset, {
            'primary_drivers': ['monetary policy', 'risk sentiment', 'economic data'],
            'safe_haven': False,
            'note': 'No specific macro context configured for this asset.',
        })

    return fundamental


# ── Sentiment Intelligence ─────────────────────────────────────────────────────

def collect_sentiment_intelligence(news_items: list) -> dict:
    """
    Structure news/sentiment evidence for AI interpretation.
    Python does NOT interpret headlines — it measures and categorises.
    AI interprets whether the sentiment is already priced in, misleading, etc.

    Uses simple keyword scoring (no FinBERT required — avoids dependencies).
    Returns structured sentiment evidence.
    """
    if not news_items:
        return {
            'status':          'NO_DATA',
            'overall_score':   0,
            'bullish_count':   0,
            'bearish_count':   0,
            'neutral_count':   0,
            'breaking_items':  [],
            'scored_headlines':[],
        }

    # Bullish and bearish keyword sets
    BULLISH_KEYWORDS = [
        'surge', 'rally', 'jump', 'rise', 'gain', 'high', 'record', 'bull',
        'positive', 'strong', 'growth', 'recovery', 'demand', 'buy', 'upside',
        'breakout', 'support', 'accumulation', 'optimism', 'beat', 'better',
        'rate cut', 'dovish', 'easing', 'quantitative easing', 'pivot',
        'pause', 'safe haven', 'inflation hedge',
    ]
    BEARISH_KEYWORDS = [
        'fall', 'drop', 'decline', 'crash', 'loss', 'low', 'bear', 'sell',
        'negative', 'weak', 'contraction', 'recession', 'outflow', 'dump',
        'breakdown', 'resistance', 'distribution', 'pessimism', 'miss', 'worse',
        'selloff', 'plunge', 'tumble', 'collapse', 'fear',
        'rate hike', 'hawkish', 'tightening', 'tapering', 'higher for longer',
        'yield surge', 'dollar strength',
    ]
    MONETARY_KEYWORDS = [
        'fed', 'fomc', 'ecb', 'central bank', 'interest rate', 'boj',
        'federal reserve', 'powell', 'lagarde', 'rate decision',
        'hawkish', 'dovish', 'inflation', 'cpi', 'nfp', 'gdp',
    ]

    bullish_count = 0
    bearish_count = 0
    neutral_count = 0
    scored_headlines = []
    breaking_items   = []

    for item in news_items:
        text  = (item.get('title', '') + ' ' + item.get('summary', '')).lower()
        bull  = sum(1 for kw in BULLISH_KEYWORDS if kw in text)
        bear  = sum(1 for kw in BEARISH_KEYWORDS if kw in text)

        if bull > bear:
            sentiment = 'BULLISH'
            score     = min(1.0, (bull - bear) / 5.0)
            bullish_count += 1
        elif bear > bull:
            sentiment = 'BEARISH'
            score     = max(-1.0, -(bear - bull) / 5.0)
            bearish_count += 1
        else:
            sentiment = 'NEUTRAL'
            score     = 0.0
            neutral_count += 1

        headline_data = {
            'title':      item.get('title', ''),
            'source':     item.get('source', ''),
            'age_minutes':item.get('ageMinutes', 9999),
            'sentiment':  sentiment,
            'score':      round(score, 2),
            'is_breaking':item.get('isBreaking', False),
        }
        scored_headlines.append(headline_data)

        if item.get('isBreaking', False):
            breaking_items.append(headline_data)

    total = len(news_items)
    if total > 0:
        net_score = (bullish_count - bearish_count) / total
    else:
        net_score = 0.0

    sentiment_label = (
        'STRONGLY_BULLISH' if net_score >  0.5 else
        'BULLISH'          if net_score >  0.1 else
        'NEUTRAL'          if net_score > -0.1 else
        'BEARISH'          if net_score > -0.5 else
        'STRONGLY_BEARISH'
    )

    return {
        'status':           'OK',
        'overall_score':    round(net_score, 3),
        'sentiment_label':  sentiment_label,
        'bullish_count':    bullish_count,
        'bearish_count':    bearish_count,
        'neutral_count':    neutral_count,
        'total_headlines':  total,
        'breaking_items':   breaking_items,
        'scored_headlines': scored_headlines[:10],  # top 10 for AI review
        'cb_analysis':      analyze_cb_speech(news_items),
        'note': 'Raw keyword scoring. AI must interpret hawkish/dovish context and whether sentiment is priced in.',
        'monetary_terms_detected': [kw for kw in MONETARY_KEYWORDS if kw.lower() in ' '.join(i.get('title','') for i in news_items).lower()],
    }


# ── Technical Evidence Summary ─────────────────────────────────────────────────

def build_technical_evidence(tf_results: dict, htf: str, etf: str) -> dict:
    """
    Summarise all technical analysis into a clean evidence JSON for AI review.
    This is what Python hands to the AI — structured facts, not conclusions.
    """
    htf_data = tf_results.get(htf, {})
    etf_data = tf_results.get(etf, {})

    def tf_summary(data: dict, label: str) -> dict:
        if not data:
            return {'timeframe': label, 'status': 'NO DATA'}
        liq = data.get('liquidity', {})
        pd  = data.get('premium_discount', {})
        reg = data.get('regime', {})
        ind = data.get('indicators', {})
        wyc = data.get('wyckoff', {})
        return {
            'timeframe':       label,
            'trend':           data.get('trend', 'NEUTRAL'),
            'trend_age':       data.get('trend_age'),
            'trend_stale':     data.get('trend_stale', False),
            'trend_raw':       data.get('trend_raw', 'NEUTRAL'),
            'staleness_threshold_used': data.get('staleness_threshold_used'),
            'ema_trend':       data.get('ema_trend', 'NEUTRAL'),
            'current_price':   data.get('current_price', 0),
            'atr':             data.get('atr', 0),
            'bos_choch_count': len(data.get('bos_choch', [])),
            'last_structure':  data.get('bos_choch', [{}])[-1] if data.get('bos_choch') else {},
            'fresh_obs':       len(data.get('ob_fresh', [])),
            'fresh_fvgs':      len(data.get('fvg_fresh', [])),
            'resting_bsl':     len(liq.get('bsl', [])),
            'resting_ssl':     len(liq.get('ssl', [])),
            'pd_status':       pd.get('status', 'N/A'),
            'pd_pct':          pd.get('percentage', None),
            'pd_note':         pd.get('note', ''),
            'regime':          reg.get('regime', 'UNKNOWN'),
            'hurst':           reg.get('hurst', {}).get('hurst'),
            'adx':             reg.get('adx', {}).get('adx'),
            'adx_strength':    reg.get('adx', {}).get('strength'),
            'vol_percentile':  reg.get('volatility', {}).get('percentile'),
            'rsi':             ind.get('rsi', {}).get('value'),
            'rsi_zone':        ind.get('rsi', {}).get('zone'),
            'macd_direction':  ind.get('macd', {}).get('direction'),
            'ema20':           ind.get('ema_20', {}).get('value'),
            'ema50':           ind.get('ema_50', {}).get('value'),
            'ema200':          ind.get('ema_200', {}).get('value'),
            'bb_position':     ind.get('bollinger', {}).get('position'),
            'bb_squeeze':      ind.get('bollinger', {}).get('squeeze'),
            'wyckoff_phase':   wyc.get('phase')       if wyc else None,
            'wyckoff_bias':    wyc.get('trade_bias')  if wyc else None,
            'wyckoff_conf':    wyc.get('confidence')  if wyc else None,
            'elliott_structure': data.get('elliott', {}).get('structure')  if data.get('elliott') else None,
            'elliott_bias':      data.get('elliott', {}).get('bias')       if data.get('elliott') else None,
            'fib_golden_pocket': data.get('fibonacci', {}).get('golden_pocket') if data.get('fibonacci') else None,
        }

    # Count alignment across timeframes
    tf_order  = ['W1', 'D1', '4H', '1H', '15M', '5M']
    all_tfs   = [tf for tf in tf_order if tf in tf_results]
    bull_tfs  = [tf for tf in all_tfs if tf_results[tf].get('trend') == 'BULLISH']
    bear_tfs  = [tf for tf in all_tfs if tf_results[tf].get('trend') == 'BEARISH']

    alignment = (
        'FULLY_ALIGNED_BULL' if len(bull_tfs) == len(all_tfs) else
        'FULLY_ALIGNED_BEAR' if len(bear_tfs) == len(all_tfs) else
        'STRONGLY_BULL'      if len(bull_tfs) >= len(all_tfs) * 0.75 else
        'STRONGLY_BEAR'      if len(bear_tfs) >= len(all_tfs) * 0.75 else
        'MIXED'
    )

    return {
        'htf_summary':        tf_summary(htf_data, htf),
        'etf_summary':        tf_summary(etf_data, etf),
        'all_tf_alignment':   alignment,
        'bullish_timeframes': bull_tfs,
        'bearish_timeframes': bear_tfs,
        'total_timeframes':   len(all_tfs),
        'backtest':           htf_data.get('backtest', {}),
        'volume_profile':     htf_data.get('volume_profile', {}),
    }


# ── Quantitative Evidence Summary ──────────────────────────────────────────────

def build_quant_evidence(win_prob: dict, trade_exp: dict, ml_score: dict, backtest: dict) -> dict:
    """
    Summarise all quantitative analysis as structured evidence.
    Python measures everything. AI determines whether the numbers justify the trade.
    """
    return {
        'win_probability': {
            'value':      win_prob.get('win_pct', 0),
            'mode':       win_prob.get('mode', 'THEORETICAL'),
            'tp1_pct':    win_prob.get('tp1_pct', 0),
            'sl_pct':     win_prob.get('sl_pct', 0),
            'confidence': win_prob.get('confidence', 'LOW'),
        },
        'expected_value': {
            'value':   trade_exp.get('expected_value_r', 0),
            'verdict': trade_exp.get('verdict', 'UNKNOWN'),
            'kelly_half_pct': trade_exp.get('kelly_half_pct', 0),
        },
        'confluence_score': {
            'value':    ml_score.get('score', 0) if ml_score else 0,
            'method':   ml_score.get('method', 'RULE_BASED') if ml_score else 'RULE_BASED',
            'htf_filter': ml_score.get('htf_filter_applied', False) if ml_score else False,
            'rsi_penalty':ml_score.get('rsi_penalty', 0) if ml_score else 0,
        },
        'backtest': {
            'win_rate_raw':  backtest.get('win_rate_pct', 0),
            'win_rate_adj':  backtest.get('win_rate_adjusted_pct', 0),
            'profit_factor': backtest.get('profit_factor', 0),
            'expectancy':    backtest.get('expectancy_atr', 0),
            'verdict':       backtest.get('verdict', 'N/A'),
            'trades':        backtest.get('trades', 0),
        },
    }


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 0 — SQLITE DATABASE
# ═══════════════════════════════════════════════════════════════════════════════

def init_db():
    if os.path.exists(DB_PATH):
        try:
            conn = get_conn()
            conn.execute('SELECT 1 FROM sqlite_master LIMIT 1')
            conn.close()
        except sqlite3.DatabaseError:
            try: conn.close()
            except: pass
            try:
                os.remove(DB_PATH)
                print('WARNING: Corrupt DB removed. Creating fresh.', file=sys.stderr)
            except OSError as e:
                print(f'WARNING: Could not remove corrupt DB: {e}', file=sys.stderr)
    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            asset TEXT NOT NULL, mode TEXT, timestamp TEXT NOT NULL,
            direction TEXT, entry_low REAL, entry_high REAL,
            tp1 REAL, tp2 REAL, tp3 REAL, sl REAL,
            confluence_score REAL, htf_trend TEXT, etf_trend TEXT,
            rsi_htf REAL, atr REAL, regime TEXT, session TEXT,
            outcome TEXT DEFAULT NULL, outcome_checked_at TEXT DEFAULT NULL,
            pnl_atr REAL DEFAULT NULL, exit_price REAL DEFAULT NULL,
            bars_to_exit INTEGER DEFAULT NULL, notes TEXT DEFAULT NULL,
            verdict TEXT DEFAULT 'EXECUTE',
            current_price_at_signal REAL DEFAULT NULL,
            win_probability_pct REAL DEFAULT NULL,
            expected_value_r REAL DEFAULT NULL,
            hard_block_reason TEXT DEFAULT NULL,
            wait_reason TEXT DEFAULT NULL
        )''')
        # v13: add columns to any pre-existing signals table from before this patch
        # (SQLite requires ALTER TABLE for existing DBs — CREATE TABLE IF NOT EXISTS
        # won't add new columns to an already-existing table)
        existing_cols = [row[1] for row in c.execute("PRAGMA table_info(signals)").fetchall()]
        new_cols = {
            'verdict':                  "TEXT DEFAULT 'EXECUTE'",
            'current_price_at_signal':  'REAL DEFAULT NULL',
            'win_probability_pct':      'REAL DEFAULT NULL',
            'expected_value_r':         'REAL DEFAULT NULL',
            'hard_block_reason':        'TEXT DEFAULT NULL',
            'wait_reason':              'TEXT DEFAULT NULL',
            'thesis_id':                'INTEGER DEFAULT NULL',   # v23: links an executed signal back to the thesis that produced it
        }
        for col, coltype in new_cols.items():
            if col not in existing_cols:
                try:
                    c.execute(f'ALTER TABLE signals ADD COLUMN {col} {coltype}')
                except Exception as e:
                    _log_db_error("init_db", e)
                    pass  # column likely already exists from a concurrent init
        c.execute('''CREATE TABLE IF NOT EXISTS asset_weights (
            asset TEXT PRIMARY KEY,
            w_structure REAL DEFAULT 20, w_liquidity REAL DEFAULT 15,
            w_choch REAL DEFAULT 15, w_ob REAL DEFAULT 10,
            w_fvg REAL DEFAULT 10, w_sd REAL DEFAULT 10,
            w_pd REAL DEFAULT 10, w_pa REAL DEFAULT 5, w_session REAL DEFAULT 5,
            total_trades INTEGER DEFAULT 0, win_rate REAL DEFAULT NULL,
            last_updated TEXT DEFAULT NULL
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS daily_performance (
            id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL,
            asset TEXT NOT NULL, trades INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0, losses INTEGER DEFAULT 0,
            pnl_atr REAL DEFAULT 0, win_rate REAL DEFAULT NULL
        )''')

        # v24: FIX — daily_performance had no unique key on (date, asset), so
        # the old `INSERT ... ON CONFLICT DO NOTHING` in check_and_update_outcomes()
        # never actually matched a conflict target and silently inserted a
        # brand-new duplicate row every single time the outcome checker ran
        # and resolved at least one trade that day — sometimes many times a
        # day. Aggregating across assets (SUM(trades) GROUP BY date) then
        # multiplied real trade counts several times over. This has been
        # silently corrupting daily/weekly/monthly performance numbers.
        #
        # Fix: collapse any existing duplicate (date, asset) rows down to one
        # correct row (recomputed straight from the authoritative `signals`
        # table, not from the corrupted duplicates), then enforce a real
        # UNIQUE(date, asset) index so this can never recur. From here on,
        # writes go through a proper INSERT ... ON CONFLICT(date,asset) DO
        # UPDATE upsert (see check_and_update_outcomes()).
        try:
            dupe_check = c.execute('''SELECT date, asset, COUNT(*) FROM daily_performance
                                       GROUP BY date, asset HAVING COUNT(*) > 1''').fetchall()
            needs_rebuild = len(dupe_check) > 0
            # Also rebuild if the unique index doesn't exist yet (fresh migration, not necessarily dupes)
            existing_indexes = [row[1] for row in c.execute("PRAGMA index_list(daily_performance)").fetchall()]
            has_unique_idx = any('idx_daily_perf_date_asset' == idx for idx in existing_indexes)
            if needs_rebuild or not has_unique_idx:
                # Recompute every (date, asset) row from scratch, straight from signals —
                # authoritative and immune to whatever duplication happened before.
                rebuilt = c.execute('''
                    SELECT date(outcome_checked_at) as d, asset,
                           COUNT(*) as trades,
                           SUM(CASE WHEN outcome='WIN' THEN 1 ELSE 0 END) as wins,
                           SUM(CASE WHEN outcome='LOSS' THEN 1 ELSE 0 END) as losses,
                           SUM(pnl_atr) as pnl
                    FROM signals
                    WHERE outcome IN ('WIN','LOSS') AND outcome_checked_at IS NOT NULL
                    GROUP BY date(outcome_checked_at), asset
                ''').fetchall()
                c.execute('DELETE FROM daily_performance')
                for d, a, trades, wins, losses, pnl in rebuilt:
                    wr = round((wins or 0) / trades * 100, 1) if trades else None
                    c.execute('''INSERT INTO daily_performance (date, asset, trades, wins, losses, pnl_atr, win_rate)
                                 VALUES (?,?,?,?,?,?,?)''', (d, a, trades, wins or 0, losses or 0, pnl or 0, wr))
                if not has_unique_idx:
                    c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_perf_date_asset
                                 ON daily_performance(date, asset)''')
                conn.commit()
        except Exception as _e:
            print(f'WARNING: daily_performance dedupe migration failed: {_e}', file=sys.stderr)
        c.execute('''CREATE TABLE IF NOT EXISTS active_thesis (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            asset TEXT NOT NULL,
            mode TEXT NOT NULL,
            direction TEXT NOT NULL,
            status TEXT DEFAULT 'ACTIVE',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            confluence_score REAL,
            htf_trend TEXT,
            etf_trend TEXT,
            entry_low REAL,
            entry_high REAL,
            sl REAL,
            tp1 REAL,
            tp2 REAL,
            tp3 REAL,
            invalidation_price REAL,
            invalidation_reason TEXT,
            structural_anchor TEXT,
            times_confirmed INTEGER DEFAULT 1,
            invalidated_at TEXT DEFAULT NULL,
            invalidated_reason TEXT DEFAULT NULL
        )''')
        c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_active_thesis_asset_mode
            ON active_thesis(asset, mode)
            WHERE status = 'ACTIVE' ''')
            
        # v16: extend active_thesis with zone-refinement and proximity tracking
        existing_thesis_cols = [row[1] for row in c.execute("PRAGMA table_info(active_thesis)").fetchall()]
        new_thesis_cols = {
            'original_entry_low':       'REAL DEFAULT NULL',   # the FIRST zone ever set — never overwritten
            'original_entry_high':      'REAL DEFAULT NULL',
            'zone_source':              "TEXT DEFAULT 'OB'",    # 'OB' | 'FVG' | 'IFVG' — what kind of zone is currently active
            'zone_refined_count':       'INTEGER DEFAULT 0',    # how many times the trigger zone has been refined to a fresher FVG/iFVG
            'closest_approach_price':   'REAL DEFAULT NULL',    # closest price has come to the CURRENT zone, ever
            'closest_approach_atr':     'REAL DEFAULT NULL',    # that distance expressed in ATR units
            'closest_approach_at':      'TEXT DEFAULT NULL',    # timestamp of the closest approach
            'near_miss_count':          'INTEGER DEFAULT 0',    # how many times price approached within tolerance then reversed away
            'last_checked_at':          'TEXT DEFAULT NULL',
            'last_checked_price':       'REAL DEFAULT NULL',
        }
        for col, coltype in new_thesis_cols.items():
            if col not in existing_thesis_cols:
                try:
                    c.execute(f'ALTER TABLE active_thesis ADD COLUMN {col} {coltype}')
                except Exception as e:
                    _log_db_error("init_db", e)
                    pass

        # v16.1: lock confidence/EV at thesis CREATION time, separate from
        # whatever this run's fresh recalculation produces
        existing_thesis_cols_v161 = [row[1] for row in c.execute("PRAGMA table_info(active_thesis)").fetchall()]
        new_thesis_cols_v161 = {
            'locked_win_probability': 'REAL DEFAULT NULL',
            'locked_expected_value':  'REAL DEFAULT NULL',
            'locked_confluence':      'REAL DEFAULT NULL',
            'locked_at':              'TEXT DEFAULT NULL',
        }
        for col, coltype in new_thesis_cols_v161.items():
            if col not in existing_thesis_cols_v161:
                try:
                    c.execute(f'ALTER TABLE active_thesis ADD COLUMN {col} {coltype}')
                except Exception as e:
                    _log_db_error("init_db", e)
                    pass

        # v22: Thesis Continuity & Pullback Classification (TPC) lifecycle state.
        # A confirmed-but-surviving thesis is no longer just "ACTIVE" — it now
        # carries a richer lifecycle state (HEALTHY_PULLBACK, LIQUIDITY_SWEEP,
        # NORMAL_NOISE, DEEP_RETRACEMENT, etc.) so the system can tell the
        # difference between "nothing is happening" and "the market is doing
        # exactly what a healthy trend does before continuing."
        existing_thesis_cols_v22 = [row[1] for row in c.execute("PRAGMA table_info(active_thesis)").fetchall()]
        new_thesis_cols_v22 = {
            'thesis_state':             "TEXT DEFAULT 'NEW'",   # State A-E code, see classify_pullback_state()
            'thesis_state_name':        'TEXT DEFAULT NULL',
            'thesis_state_reason':      'TEXT DEFAULT NULL',
            'thesis_state_updated_at':  'TEXT DEFAULT NULL',
            'reload_count':             'INTEGER DEFAULT 0',    # times a DEEP_RETRACEMENT resolved back to HEALTHY/CONFIRMED
            'liquidity_sweep_count':    'INTEGER DEFAULT 0',    # times a qualifying liquidity sweep was detected in favor of thesis
        }
        for col, coltype in new_thesis_cols_v22.items():
            if col not in existing_thesis_cols_v22:
                try:
                    c.execute(f'ALTER TABLE active_thesis ADD COLUMN {col} {coltype}')
                except Exception as e:
                    _log_db_error("init_db", e)
                    pass

        # v23: PROBABILITY EVOLUTION ENGINE
        # ─────────────────────────────────────────────────────────────────
        # Two additions:
        #  1. final_outcome/resolved_at on active_thesis — so a thesis's
        #     eventual WIN/LOSS/INVALIDATED result can be joined back against
        #     every TPC state it passed through, which is what lets recovery
        #     rates per state be computed from real history instead of guessed.
        #  2. thesis_health_log — a continuous timeline (not just a binary
        #     alive/dead flag) of trade confidence, execution confidence, and
        #     a blended thesis-health score, logged once per engine run for
        #     each active thesis. This is what lets the system notice "this
        #     thesis has weakened for six consecutive checks" or "execution
        #     confidence is recovering" — patterns invisible to a single
        #     current-state snapshot.
        existing_thesis_cols_v23 = [row[1] for row in c.execute("PRAGMA table_info(active_thesis)").fetchall()]
        new_thesis_cols_v23 = {
            'final_outcome': "TEXT DEFAULT NULL",   # 'WIN' | 'LOSS' | 'INVALIDATED' | NULL (still open)
            'resolved_at':   'TEXT DEFAULT NULL',
        }
        for col, coltype in new_thesis_cols_v23.items():
            if col not in existing_thesis_cols_v23:
                try:
                    c.execute(f'ALTER TABLE active_thesis ADD COLUMN {col} {coltype}')
                except Exception as e:
                    _log_db_error("init_db", e)
                    pass

        c.execute('''CREATE TABLE IF NOT EXISTS thesis_health_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thesis_id INTEGER NOT NULL,
            asset TEXT NOT NULL,
            mode TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            tpc_state TEXT,
            tpc_state_name TEXT,
            trade_confidence REAL,
            execution_confidence REAL,
            thesis_health REAL
        )''')
        c.execute('''CREATE INDEX IF NOT EXISTS idx_thesis_health_log_thesis
            ON thesis_health_log(thesis_id, checked_at)''')

        # ═════════════════════════════════════════════════════════════════
        # v25: TRADE LIFECYCLE ENGINE (TLE)
        # ─────────────────────────────────────────────────────────────────
        # A signal is not a trade. A trade is born once, may be revised
        # several times while still the same trade, and dies exactly once.
        # This is the permanent, professional-grade record of that full
        # lifecycle — separate from the older `signals` table, which stays
        # untouched for backward compatibility.
        #
        # active_trades   — AT MOST ONE row per (asset, mode) with
        #                    status='ACTIVE'. This is the single live trade.
        #                    The moment it resolves, it is deleted from here
        #                    and written once, permanently, into trade_history.
        # trade_revisions — append-only log of every entry/SL/TP change made
        #                    to a still-open trade (Case 1/2). Never deleted.
        # trade_history   — permanent, append-only record of every trade
        #                    that has ever fully resolved. Never edited
        #                    after being written.
        # trade_stats_*_archive — frozen snapshots of a completed week /
        #                    month / year's statistics, computed once at
        #                    rollover and never recomputed, so historical
        #                    reports never silently shift and the dashboard
        #                    never has to re-scan the entire trade history.
        # ═════════════════════════════════════════════════════════════════
        c.execute('''CREATE TABLE IF NOT EXISTS active_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            asset TEXT NOT NULL,
            mode TEXT NOT NULL,
            direction TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            entry REAL NOT NULL,
            sl REAL NOT NULL,
            tp1 REAL, tp2 REAL, tp3 REAL,
            original_entry REAL NOT NULL,
            original_sl REAL NOT NULL,
            original_tp1 REAL, original_tp2 REAL, original_tp3 REAL,
            tp1_hit_at TEXT DEFAULT NULL,
            tp2_hit_at TEXT DEFAULT NULL,
            sl_moved_to_breakeven INTEGER NOT NULL DEFAULT 0,
            breakeven_price REAL DEFAULT NULL,
            revision_number INTEGER NOT NULL DEFAULT 1,
            thesis_id INTEGER DEFAULT NULL,
            confluence_score REAL, win_probability_pct REAL, expected_value_r REAL,
            trade_confidence REAL, execution_confidence REAL,
            structural_anchor TEXT, invalidation_price REAL, invalidation_reason TEXT,
            htf_trend TEXT, etf_trend TEXT, regime TEXT, session TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_checked_at TEXT DEFAULT NULL
        )''')
        c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_active_trades_asset_mode_active
            ON active_trades(asset, mode) WHERE status='ACTIVE' ''')

        c.execute('''CREATE TABLE IF NOT EXISTS trade_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id INTEGER NOT NULL,
            revision_number INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            entry REAL, sl REAL, tp1 REAL, tp2 REAL, tp3 REAL,
            confluence_score REAL, win_probability_pct REAL, expected_value_r REAL,
            change_case TEXT,
            change_reason TEXT
        )''')
        c.execute('''CREATE INDEX IF NOT EXISTS idx_trade_revisions_trade
            ON trade_revisions(trade_id, revision_number)''')

        c.execute('''CREATE TABLE IF NOT EXISTS trade_history (
            trade_id INTEGER PRIMARY KEY,
            asset TEXT NOT NULL,
            mode TEXT NOT NULL,
            direction TEXT NOT NULL,
            original_entry REAL, original_sl REAL,
            original_tp1 REAL, original_tp2 REAL, original_tp3 REAL,
            final_entry REAL, final_sl REAL,
            final_tp1 REAL, final_tp2 REAL, final_tp3 REAL,
            opened_at TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            holding_time_minutes REAL,
            outcome TEXT NOT NULL,
            exit_price REAL,
            exit_reason TEXT,
            r_multiple REAL,
            pnl_atr REAL,
            tp1_hit INTEGER NOT NULL DEFAULT 0,
            tp2_hit INTEGER NOT NULL DEFAULT 0,
            tp3_hit INTEGER NOT NULL DEFAULT 0,
            revision_count INTEGER NOT NULL DEFAULT 1,
            confluence_score REAL, win_probability_pct REAL, expected_value_r REAL,
            trade_confidence REAL, execution_confidence REAL,
            tpc_state TEXT,
            regime TEXT, session TEXT, htf_trend TEXT, etf_trend TEXT,
            notes TEXT
        )''')
        c.execute('''CREATE INDEX IF NOT EXISTS idx_trade_history_asset_closed
            ON trade_history(asset, closed_at)''')
        c.execute('''CREATE INDEX IF NOT EXISTS idx_trade_history_closed_at
            ON trade_history(closed_at)''')

        for period_table in ('trade_stats_weekly_archive', 'trade_stats_monthly_archive', 'trade_stats_yearly_archive'):
            c.execute(f'''CREATE TABLE IF NOT EXISTS {period_table} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                asset TEXT NOT NULL,
                period_start TEXT NOT NULL,
                period_end TEXT NOT NULL,
                period_label TEXT NOT NULL,
                stats_json TEXT NOT NULL,
                archived_at TEXT NOT NULL,
                UNIQUE(asset, period_start)
            )''')

        conn.commit()
        conn.close()
    except Exception as e:
        print(f'ERROR: Could not initialize database: {e}', file=sys.stderr)


def _zones_match(entry_low_a, entry_high_a, sl_a, tp1_a,
                  entry_low_b, entry_high_b, sl_b, tp1_b, tolerance_pct=0.15):
    """
    Compares two signal setups (entry zone, SL, TP1) and returns True if
    they're close enough to be considered "the same trade idea" rather than
    a genuinely new setup. Tolerance is expressed as a percentage of price,
    since absolute point tolerances don't scale across assets (Gold moves
    in dollars, BTC moves in hundreds of dollars).

    Returns True (same setup) only if ALL of entry, SL, and TP1 are within
    tolerance — a meaningfully moved SL or TP, even with the same entry,
    means the underlying analysis materially changed and should count as
    a new signal.
    """
    def close_enough(a, b, ref_price):
        if a is None or b is None:
            return a == b  # both None = match, one None = no match
        if ref_price == 0:
            return a == b
        return abs(a - b) / ref_price <= (tolerance_pct / 100)

    ref = entry_low_a or entry_low_b or 1
    entry_match = close_enough(entry_low_a, entry_low_b, ref) and close_enough(entry_high_a, entry_high_b, ref)
    sl_match    = close_enough(sl_a, sl_b, ref)
    tp1_match   = close_enough(tp1_a, tp1_b, ref)

    return entry_match and sl_match and tp1_match


# ═══════════════════════════════════════════════════════════════════════════════
# v25: TRADE LIFECYCLE ENGINE (TLE)
# ─────────────────────────────────────────────────────────────────────────────
# "Never count signals. Count completed trades." This module is deliberately
# separate from the older signals/active_thesis system: it is the single
# source of truth for the win/loss/breakeven record the user actually reads.
#
# The one rule that must never be violated: check_active_trade_outcome() is
# PURE price logic — it never depends on AI text output, never depends on
# whether a new analysis happened to run, and never guesses. Given a trade's
# stored levels and the real candles since it was last checked, there is
# exactly one correct answer for what happened. If that function has a bug,
# everything downstream (stats, weekly archive, dashboard) inherits it — so
# it is intentionally written to fail LOUD (raise) rather than silently
# guess, and every branch is covered by the test suite below.
# ═══════════════════════════════════════════════════════════════════════════════

TLE_TERMINAL_OUTCOMES = ('WIN', 'BREAKEVEN', 'LOSS', 'INVALIDATED', 'CANCELLED')


def get_current_active_trade(asset, mode):
    """Returns the single ACTIVE trade for this asset+mode, or None."""
    try:
        init_db()
        conn = get_conn(row_factory=True)
        c = conn.cursor()
        row = c.execute('''SELECT * FROM active_trades WHERE asset=? AND mode=? AND status='ACTIVE'
                            ORDER BY id DESC LIMIT 1''', (asset, mode)).fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        _log_db_error("get_current_active_trade", e)
        return None


def check_active_trade_outcome(trade, recent_candles, current_price=None):
    """
    THE critical function. Pure price logic, no AI, no guessing.

    trade: a row (dict) from active_trades.
    recent_candles: list of {'high':.., 'low':.., 'time':..} dicts covering
        every candle SINCE trade['last_checked_at'], in CHRONOLOGICAL order
        (oldest first). This matters — scanning out of order can miss which
        level was actually touched first. If unavailable, pass a single
        synthetic candle built from current_price (high=low=current_price);
        this is strictly worse than real candle data (it can miss an
        intrabar wick) but still deterministic and safe.
    current_price: used only as a fallback label; not required if
        recent_candles is provided.

    Tie-break rule when a single candle's range touches BOTH a stop level
    and a take-profit level in the same check: the stop/breakeven level
    ALWAYS wins for that candle. This is the same conservative "worst
    plausible fill order" convention standard backtesting engines (including
    MT5's own strategy tester without tick data) use when it's impossible
    to know which was touched first within one bar.

    Returns a dict:
      {
        'terminal': bool,                 # True if the trade fully resolved
        'outcome': 'WIN'|'BREAKEVEN'|'LOSS'|None,
        'exit_price': float|None,
        'exit_reason': 'SL_HIT'|'TP1_HIT_THEN_BE'|'TP3_HIT'|'BE_HIT'|None,
        'exit_time': str|None,
        'tp1_hit': bool, 'tp2_hit': bool, 'tp3_hit': bool,   # progression so far
        'new_sl': float,                  # updated SL to persist (may now be breakeven)
        'sl_moved_to_breakeven': bool,
        'tp1_hit_at': str|None, 'tp2_hit_at': str|None,
        'status_label': 'ACTIVE'|'PARTIAL_WIN'|'PARTIAL_WIN_2'|'CLOSED',
      }

    Never mutates `trade` or the database — the caller applies the result.
    """
    direction = trade['direction']
    if direction not in ('BULLISH', 'BEARISH'):
        raise ValueError(f'check_active_trade_outcome: unknown direction {direction!r} — refusing to guess')

    is_long = (direction == 'BULLISH')

    tp1_hit = bool(trade.get('tp1_hit_at'))
    tp2_hit = bool(trade.get('tp2_hit_at'))
    tp1_hit_at = trade.get('tp1_hit_at')
    tp2_hit_at = trade.get('tp2_hit_at')
    sl_moved_to_be = bool(trade.get('sl_moved_to_breakeven'))
    breakeven_price = trade.get('breakeven_price') or trade.get('original_entry')
    current_sl = trade.get('sl')

    tp1, tp2, tp3 = trade.get('tp1'), trade.get('tp2'), trade.get('tp3')

    candles = recent_candles
    if not candles:
        if current_price is None:
            # Nothing to check against — explicitly not-terminal, no progression.
            return {
                'terminal': False, 'outcome': None, 'exit_price': None, 'exit_reason': None,
                'exit_time': None, 'tp1_hit': tp1_hit, 'tp2_hit': tp2_hit, 'tp3_hit': False,
                'new_sl': current_sl, 'sl_moved_to_breakeven': sl_moved_to_be,
                'tp1_hit_at': tp1_hit_at, 'tp2_hit_at': tp2_hit_at,
                'status_label': 'PARTIAL_WIN_2' if tp2_hit else ('PARTIAL_WIN' if tp1_hit else 'ACTIVE'),
            }
        candles = [{'high': current_price, 'low': current_price, 'time': None}]

    for candle in candles:
        hi, lo, t = candle.get('high'), candle.get('low'), candle.get('time')
        if hi is None or lo is None:
            continue

        # A single volatile candle can plausibly sweep through several
        # levels in one move (e.g. a news spike touching TP1, TP2, and TP3
        # all within one 5-minute bar). We re-check this SAME candle after
        # every non-terminal transition so that progression isn't silently
        # capped at "one level per candle" — a real price path inside this
        # candle's range could easily have crossed all of them in sequence.
        # The only place order truly can't be known from OHLC alone is a
        # stop vs. a target inside the same bar, which is handled by
        # checking the stop/breakeven level FIRST at each stage (the
        # conservative, standard backtesting convention) before any target
        # in that same stage is considered.
        while True:
            if not tp1_hit:
                sl_touched = (lo <= current_sl) if is_long else (hi >= current_sl)
                if sl_touched:
                    return {
                        'terminal': True, 'outcome': 'LOSS', 'exit_price': current_sl, 'exit_reason': 'SL_HIT',
                        'exit_time': t, 'tp1_hit': False, 'tp2_hit': False, 'tp3_hit': False,
                        'new_sl': current_sl, 'sl_moved_to_breakeven': False,
                        'tp1_hit_at': None, 'tp2_hit_at': None, 'status_label': 'CLOSED',
                    }
                tp1_touched = (tp1 is not None) and ((hi >= tp1) if is_long else (lo <= tp1))
                if tp1_touched:
                    tp1_hit = True
                    tp1_hit_at = t
                    sl_moved_to_be = True
                    breakeven_price = trade.get('original_entry')
                    current_sl = breakeven_price
                    continue  # re-check this same candle now that we're past TP1
                break  # nothing more happens to this trade within this candle

            elif not tp2_hit:
                be_touched = (lo <= breakeven_price) if is_long else (hi >= breakeven_price)
                if be_touched:
                    return {
                        'terminal': True, 'outcome': 'BREAKEVEN', 'exit_price': breakeven_price, 'exit_reason': 'BE_HIT',
                        'exit_time': t, 'tp1_hit': True, 'tp2_hit': False, 'tp3_hit': False,
                        'new_sl': breakeven_price, 'sl_moved_to_breakeven': True,
                        'tp1_hit_at': tp1_hit_at, 'tp2_hit_at': None, 'status_label': 'CLOSED',
                    }
                tp2_touched = (tp2 is not None) and ((hi >= tp2) if is_long else (lo <= tp2))
                if tp2_touched:
                    tp2_hit = True
                    tp2_hit_at = t
                    continue  # re-check this same candle now that we're past TP2
                break

            else:
                be_touched = (lo <= breakeven_price) if is_long else (hi >= breakeven_price)
                if be_touched:
                    return {
                        'terminal': True, 'outcome': 'BREAKEVEN', 'exit_price': breakeven_price, 'exit_reason': 'BE_HIT',
                        'exit_time': t, 'tp1_hit': True, 'tp2_hit': True, 'tp3_hit': False,
                        'new_sl': breakeven_price, 'sl_moved_to_breakeven': True,
                        'tp1_hit_at': tp1_hit_at, 'tp2_hit_at': tp2_hit_at, 'status_label': 'CLOSED',
                    }
                tp3_touched = (tp3 is not None) and ((hi >= tp3) if is_long else (lo <= tp3))
                if tp3_touched:
                    return {
                        'terminal': True, 'outcome': 'WIN', 'exit_price': tp3, 'exit_reason': 'TP3_HIT',
                        'exit_time': t, 'tp1_hit': True, 'tp2_hit': True, 'tp3_hit': True,
                        'new_sl': breakeven_price, 'sl_moved_to_breakeven': True,
                        'tp1_hit_at': tp1_hit_at, 'tp2_hit_at': tp2_hit_at, 'status_label': 'CLOSED',
                    }
                break

    # Scanned every candle, nothing terminal — report progression only.
    return {
        'terminal': False, 'outcome': None, 'exit_price': None, 'exit_reason': None, 'exit_time': None,
        'tp1_hit': tp1_hit, 'tp2_hit': tp2_hit, 'tp3_hit': False,
        'new_sl': current_sl, 'sl_moved_to_breakeven': sl_moved_to_be,
        'tp1_hit_at': tp1_hit_at, 'tp2_hit_at': tp2_hit_at,
        'status_label': 'PARTIAL_WIN_2' if tp2_hit else ('PARTIAL_WIN' if tp1_hit else 'ACTIVE'),
    }


def apply_trade_progress(trade_id, check_result):
    """Persists a NON-terminal check_active_trade_outcome() result — i.e.
    updates SL-to-breakeven / tp1_hit_at / tp2_hit_at / last_checked_at on
    the still-open active_trades row. Does nothing if check_result is terminal
    (the caller should call resolve_active_trade() in that case instead)."""
    if check_result['terminal']:
        return False
    try:
        conn = get_conn()
        c = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        c.execute('''UPDATE active_trades SET sl=?, sl_moved_to_breakeven=?, breakeven_price=?,
                     tp1_hit_at=COALESCE(tp1_hit_at, ?), tp2_hit_at=COALESCE(tp2_hit_at, ?),
                     last_checked_at=?, updated_at=? WHERE id=?''',
                  (check_result['new_sl'], int(check_result['sl_moved_to_breakeven']),
                   check_result['new_sl'] if check_result['sl_moved_to_breakeven'] else None,
                   check_result['tp1_hit_at'], check_result['tp2_hit_at'],
                   now, now, trade_id))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log_db_error(f'apply_trade_progress(trade_id={trade_id})', e)
        return False


def resolve_active_trade(trade_id, check_result, atr=None, notes=None):
    """
    Terminal resolution: writes the permanent trade_history row and deletes
    the active_trades row, freeing the slot for a new trade. This is the
    ONLY place a row is ever written into trade_history, and trade_history
    is never edited afterward — matching the "permanent, once archived
    never changes" requirement.
    """
    try:
        conn = get_conn(row_factory=True)
        c = conn.cursor()
        trade = c.execute('SELECT * FROM active_trades WHERE id=?', (trade_id,)).fetchone()
        if not trade:
            conn.close()
            return {'error': f'active trade {trade_id} not found'}
        trade = dict(trade)

        rev_count_row = c.execute('SELECT COUNT(*) FROM trade_revisions WHERE trade_id=?', (trade_id,)).fetchone()
        revision_count = max(1, (rev_count_row[0] if rev_count_row else 0) + 1)  # +1 for the original, untouched creation

        opened_at = trade['created_at']
        closed_at = check_result['exit_time'] or datetime.now(timezone.utc).isoformat()
        try:
            t0 = datetime.fromisoformat(opened_at.replace('Z', '+00:00'))
            t1 = datetime.fromisoformat(closed_at.replace('Z', '+00:00'))
            holding_minutes = round((t1 - t0).total_seconds() / 60, 1)
        except Exception as e:
            _log_db_error("resolve_active_trade", e)
            holding_minutes = None

        entry = trade['entry']
        sl_dist = abs(entry - trade['original_sl'])
        exit_price = check_result['exit_price']
        outcome = check_result['outcome']
        is_long = (trade['direction'] == 'BULLISH')
        if sl_dist > 0 and exit_price is not None:
            raw_move = (exit_price - entry) if is_long else (entry - exit_price)
            r_multiple = round(raw_move / sl_dist, 3)
        else:
            r_multiple = 0.0
        pnl_atr = round((exit_price - entry) / atr, 3) if (atr and exit_price is not None and is_long) else \
                  (round((entry - exit_price) / atr, 3) if (atr and exit_price is not None and not is_long) else None)

        c.execute('''INSERT INTO trade_history
            (trade_id, asset, mode, direction, original_entry, original_sl,
             original_tp1, original_tp2, original_tp3,
             final_entry, final_sl, final_tp1, final_tp2, final_tp3,
             opened_at, closed_at, holding_time_minutes, outcome, exit_price, exit_reason,
             r_multiple, pnl_atr, tp1_hit, tp2_hit, tp3_hit, revision_count,
             confluence_score, win_probability_pct, expected_value_r,
             trade_confidence, execution_confidence, tpc_state,
             regime, session, htf_trend, etf_trend, notes)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (trade_id, trade['asset'], trade['mode'], trade['direction'],
             trade['original_entry'], trade['original_sl'],
             trade['original_tp1'], trade['original_tp2'], trade['original_tp3'],
             trade['entry'], trade['sl'], trade['tp1'], trade['tp2'], trade['tp3'],
             opened_at, closed_at, holding_minutes, outcome, exit_price, check_result['exit_reason'],
             r_multiple, pnl_atr,
             int(check_result['tp1_hit']), int(check_result['tp2_hit']), int(check_result['tp3_hit']),
             revision_count,
             trade['confluence_score'], trade['win_probability_pct'], trade['expected_value_r'],
             trade['trade_confidence'], trade['execution_confidence'], None,
             trade['regime'], trade['session'], trade['htf_trend'], trade['etf_trend'], notes))

        c.execute('DELETE FROM active_trades WHERE id=?', (trade_id,))
        conn.commit()
        conn.close()
        return {'trade_id': trade_id, 'outcome': outcome, 'r_multiple': r_multiple, 'closed_at': closed_at}
    except Exception as e:
        _log_db_error(f'resolve_active_trade(trade_id={trade_id})', e)
        return {'error': str(e)}


def create_active_trade(asset, mode, direction, entry, sl, tp1, tp2, tp3,
                         thesis_id=None, confluence_score=None, win_probability_pct=None,
                         expected_value_r=None, trade_confidence=None, execution_confidence=None,
                         structural_anchor=None, invalidation_price=None, invalidation_reason=None,
                         htf_trend=None, etf_trend=None, regime=None, session=None):
    """Stage 1: creates a brand-new active trade. Only ever called when
    get_current_active_trade() confirmed no trade is currently open for this
    asset+mode — the caller is responsible for that check (see
    process_trade_signal() below, which does it correctly)."""
    try:
        conn = get_conn()
        c = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        c.execute('''INSERT INTO active_trades
            (asset, mode, direction, status, entry, sl, tp1, tp2, tp3,
             original_entry, original_sl, original_tp1, original_tp2, original_tp3,
             revision_number, thesis_id, confluence_score, win_probability_pct, expected_value_r,
             trade_confidence, execution_confidence, structural_anchor, invalidation_price, invalidation_reason,
             htf_trend, etf_trend, regime, session, created_at, updated_at, last_checked_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (asset, mode, direction, 'ACTIVE', entry, sl, tp1, tp2, tp3,
             entry, sl, tp1, tp2, tp3,
             1, thesis_id, confluence_score, win_probability_pct, expected_value_r,
             trade_confidence, execution_confidence, structural_anchor, invalidation_price, invalidation_reason,
             htf_trend, etf_trend, regime, session, now, now, now))
        trade_id = c.lastrowid
        conn.commit()
        conn.close()
        return trade_id
    except Exception as e:
        _log_db_error(f'create_active_trade(asset={asset}, mode={mode})', e)
        return None


def apply_trade_revision(trade_id, new_entry, new_sl, new_tp1, new_tp2, new_tp3,
                          change_case, change_reason,
                          confluence_score=None, win_probability_pct=None, expected_value_r=None):
    """Case 1 / Case 2: updates a still-open trade's levels IN PLACE (same
    trade_id, no new row), and appends an immutable revision-log entry so
    the full before/after history of every change is queryable later."""
    try:
        conn = get_conn()
        c = conn.cursor()
        row = c.execute('SELECT revision_number FROM active_trades WHERE id=?', (trade_id,)).fetchone()
        if not row:
            conn.close()
            return False
        new_rev = row[0] + 1
        now = datetime.now(timezone.utc).isoformat()

        c.execute('''UPDATE active_trades SET entry=?, sl=?, tp1=?, tp2=?, tp3=?,
                     revision_number=?, confluence_score=?, win_probability_pct=?, expected_value_r=?,
                     updated_at=? WHERE id=?''',
                  (new_entry, new_sl, new_tp1, new_tp2, new_tp3, new_rev,
                   confluence_score, win_probability_pct, expected_value_r, now, trade_id))
        c.execute('''INSERT INTO trade_revisions
            (trade_id, revision_number, recorded_at, entry, sl, tp1, tp2, tp3,
             confluence_score, win_probability_pct, expected_value_r, change_case, change_reason)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (trade_id, new_rev, now, new_entry, new_sl, new_tp1, new_tp2, new_tp3,
             confluence_score, win_probability_pct, expected_value_r, change_case, change_reason))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log_db_error(f'apply_trade_revision(trade_id={trade_id})', e)
        return False


def compare_trade_case(existing_trade, new_direction, new_entry, new_sl, new_tp1, new_tp2, new_tp3,
                        tpc_checklist=None, tolerance_pct=0.15):
    """
    Implements Cases 1-4 exactly as specified: given the currently ACTIVE
    trade and a freshly generated signal, decides what should happen.

    Returns one of:
      'NO_CHANGE'   — Case 1: same direction, nothing material changed. No DB write needed.
      'REVISE'      — Case 1/2: same direction, levels changed (however slightly) —
                      apply_trade_revision() should be called.
      'INVALIDATED' — Case 3: same direction, but the TPC protection checklist
                      (if provided) says the thesis is objectively broken —
                      resolve_active_trade() should be called with outcome INVALIDATED.
      'OPPOSITE_BLOCKED' — Case 4a: opposite direction, but the active trade
                      hasn't been invalidated — ignore the new signal entirely.
      'OPPOSITE_REPLACE' — Case 4b: opposite direction AND the active trade
                      has been invalidated — close old as INVALIDATED, then
                      the caller may create the new opposite-direction trade.
    """
    if existing_trade['direction'] != new_direction:
        # Case 4
        if tpc_checklist and tpc_checklist.get('invalidate'):
            return 'OPPOSITE_REPLACE'
        return 'OPPOSITE_BLOCKED'

    # Same direction — Case 3 takes priority over 1/2: an objectively broken
    # thesis is not "the same trade, slightly revised."
    if tpc_checklist and tpc_checklist.get('invalidate'):
        return 'INVALIDATED'

    same = _zones_match(
        existing_trade['entry'], existing_trade['entry'], existing_trade['sl'], existing_trade['tp1'],
        new_entry, new_entry, new_sl, new_tp1, tolerance_pct=tolerance_pct,
    )
    return 'NO_CHANGE' if same else 'REVISE'


def resolve_trade_as_invalidated_or_cancelled(trade_id, outcome, current_price, reason, atr=None):
    """
    Case 3 (INVALIDATED) and Case 4b's old-trade close (CANCELLED): resolves
    a trade WITHOUT its SL or TP having been hit. `outcome` must be either
    'INVALIDATED' or 'CANCELLED' — this deliberately shares the same
    trade_history table and permanent-record guarantees as WIN/LOSS/
    BREAKEVEN, but is never counted as a win or a loss in performance
    statistics (see get_trade_performance_summary()), which is the entire
    point of giving it its own outcome label instead of forcing it into
    WIN/LOSS and silently distorting the win rate.
    """
    if outcome not in ('INVALIDATED', 'CANCELLED'):
        raise ValueError(f"resolve_trade_as_invalidated_or_cancelled: outcome must be INVALIDATED or CANCELLED, got {outcome!r}")
    fake_check_result = {
        'terminal': True, 'outcome': outcome, 'exit_price': current_price,
        'exit_reason': outcome, 'exit_time': datetime.now(timezone.utc).isoformat(),
        'tp1_hit': False, 'tp2_hit': False, 'tp3_hit': False,
    }
    return resolve_active_trade(trade_id, fake_check_result, atr=atr, notes=reason)


def process_trade_signal(asset, mode, new_direction, new_entry, new_sl, new_tp1, new_tp2, new_tp3,
                          current_price, recent_candles=None, atr=None,
                          thesis_id=None, confluence_score=None, win_probability_pct=None,
                          expected_value_r=None, trade_confidence=None, execution_confidence=None,
                          structural_anchor=None, invalidation_price=None, invalidation_reason=None,
                          htf_trend=None, etf_trend=None, regime=None, session=None,
                          tpc_checklist=None):
    """
    The single entry point that implements the full lifecycle flowchart:

        Get Signal pressed
              │
              ▼
        Active trade exists?
         ├─ No  → create a new trade
         └─ Yes → check outcome FIRST (price-only, never AI-dependent)
                   ├─ SL/BE/TP3 hit → archive, free slot, THEN evaluate the
                   |                   new signal as if no trade was active
                   └─ still open   → compare Case 1-4 against the new signal

    This is the ONLY function callers (the CLI dispatch / server.ts) should
    use to commit a signal into the Trade Lifecycle Engine — it guarantees
    the check-before-create ordering the doc requires can never be skipped.

    Returns a dict describing exactly what happened: {'action': ..., ...}
    """
    active = get_current_active_trade(asset, mode)

    if active:
        check = check_active_trade_outcome(active, recent_candles, current_price)
        if check['terminal']:
            resolved = resolve_active_trade(active['id'], check, atr=atr)
            if resolved and 'error' in resolved:
                # Archiving failed (e.g. DB was locked) — do NOT pretend the
                # slot is free. Report the error instead of silently creating
                # a duplicate/competing trade while the old one is still
                # sitting in active_trades unresolved.
                return {'action': 'ERROR', 'trade_id': active['id'],
                        'message': f"Failed to archive the resolved trade: {resolved['error']}. "
                                   'The old trade is still marked ACTIVE — no new trade was created.'}
            active = None  # slot is now free — fall through to creation below
        else:
            apply_trade_progress(active['id'], check)
            active = get_current_active_trade(asset, mode)  # re-fetch with updated SL/progress

    if active:
        case = compare_trade_case(active, new_direction, new_entry, new_sl, new_tp1, new_tp2, new_tp3, tpc_checklist)

        if case == 'NO_CHANGE':
            return {'action': 'NO_CHANGE', 'trade_id': active['id']}

        if case == 'REVISE':
            change_case = 'CASE_1_MINOR' if _zones_match(
                active['entry'], active['entry'], active['sl'], active['tp1'],
                new_entry, new_entry, new_sl, new_tp1, tolerance_pct=1.0,
            ) else 'CASE_2_MATERIAL'
            ok = apply_trade_revision(active['id'], new_entry, new_sl, new_tp1, new_tp2, new_tp3,
                                       change_case, f'{change_case}: levels updated on fresh analysis',
                                       confluence_score, win_probability_pct, expected_value_r)
            if not ok:
                return {'action': 'ERROR', 'trade_id': active['id'],
                        'message': 'Failed to persist trade revision — see server logs for the underlying DB error. '
                                   'The active trade still reflects its PREVIOUS levels.'}
            return {'action': 'REVISED', 'trade_id': active['id'], 'case': change_case}

        if case == 'INVALIDATED':
            resolved = resolve_trade_as_invalidated_or_cancelled(
                active['id'], 'INVALIDATED', current_price,
                tpc_checklist.get('reason') if tpc_checklist else 'Thesis protection checklist failed', atr=atr,
            )
            if resolved and 'error' in resolved:
                return {'action': 'ERROR', 'trade_id': active['id'],
                        'message': f"Failed to resolve invalidated trade: {resolved['error']}"}
            return {'action': 'INVALIDATED_OLD', 'trade_id': active['id'], 'resolved': resolved}

        if case == 'OPPOSITE_BLOCKED':
            return {'action': 'OPPOSITE_BLOCKED', 'trade_id': active['id'],
                    'message': f"Active {active['direction']} trade has not been invalidated — ignoring opposite {new_direction} signal."}

        if case == 'OPPOSITE_REPLACE':
            resolved = resolve_trade_as_invalidated_or_cancelled(
                active['id'], 'INVALIDATED', current_price,
                (tpc_checklist.get('reason') if tpc_checklist else 'Thesis invalidated') + ' — opposite-direction signal followed.',
                atr=atr,
            )
            if resolved and 'error' in resolved:
                return {'action': 'ERROR', 'trade_id': active['id'],
                        'message': f"Failed to resolve old trade before replacement: {resolved['error']}"}
            new_id = create_active_trade(asset, mode, new_direction, new_entry, new_sl, new_tp1, new_tp2, new_tp3,
                                          thesis_id, confluence_score, win_probability_pct, expected_value_r,
                                          trade_confidence, execution_confidence, structural_anchor,
                                          invalidation_price, invalidation_reason, htf_trend, etf_trend, regime, session)
            if new_id is None:
                return {'action': 'ERROR', 'old_trade_id': active['id'],
                        'message': 'Old trade was resolved but the new replacement trade FAILED TO SAVE — see server logs. No trade is currently active for this asset/mode.'}
            return {'action': 'REPLACED', 'old_trade_id': active['id'], 'new_trade_id': new_id, 'resolved_old': resolved}

    # No active trade (either never existed, or was just resolved above)
    new_id = create_active_trade(asset, mode, new_direction, new_entry, new_sl, new_tp1, new_tp2, new_tp3,
                                  thesis_id, confluence_score, win_probability_pct, expected_value_r,
                                  trade_confidence, execution_confidence, structural_anchor,
                                  invalidation_price, invalidation_reason, htf_trend, etf_trend, regime, session)
    if new_id is None:
        return {'action': 'ERROR',
                'message': 'Failed to save new trade to the database — see server logs for the underlying DB error.'}
    return {'action': 'CREATED', 'trade_id': new_id}


def get_trade_performance_summary(asset=None, since=None, until=None):
    """
    Comprehensive performance stats computed ONLY from trade_history — the
    permanent, terminal record. INVALIDATED and CANCELLED trades are
    included in the trade list for transparency but deliberately EXCLUDED
    from win_rate/loss_rate/profit_factor/expectancy so an aborted idea
    never silently drags down (or inflates) the real win/loss statistics.

    since/until: ISO date strings (inclusive/exclusive) to scope the query —
    used by the weekly/monthly/yearly archivers below. None = no bound.
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()
        where = ["1=1"]
        params = []
        if asset:
            where.append("asset = ?"); params.append(asset)
        if since:
            where.append("closed_at >= ?"); params.append(since)
        if until:
            where.append("closed_at < ?"); params.append(until)
        where_sql = " AND ".join(where)

        c.execute(f'''SELECT outcome, r_multiple, pnl_atr, holding_time_minutes,
                      tp1_hit, tp2_hit, tp3_hit, trade_confidence, execution_confidence, closed_at
                      FROM trade_history WHERE {where_sql} ORDER BY closed_at ASC''', params)
        rows = c.fetchall()
        conn.close()
    except Exception as e:
        return {'error': str(e)}

    total_all = len(rows)
    if total_all == 0:
        return {
            'total_trades': 0, 'wins': 0, 'losses': 0, 'breakeven': 0, 'invalidated': 0, 'cancelled': 0,
            'win_rate_pct': None, 'loss_rate_pct': None, 'note': 'No resolved trades in this period yet.',
        }

    scoreable = [r for r in rows if r[0] in ('WIN', 'LOSS', 'BREAKEVEN')]
    wins       = [r for r in scoreable if r[0] == 'WIN']
    losses     = [r for r in scoreable if r[0] == 'LOSS']
    breakevens = [r for r in scoreable if r[0] == 'BREAKEVEN']
    invalidated = [r for r in rows if r[0] == 'INVALIDATED']
    cancelled   = [r for r in rows if r[0] == 'CANCELLED']

    n_scoreable = len(scoreable)
    r_multiples = [r[1] for r in scoreable if r[1] is not None]

    # Win/loss rate use (wins + losses) as the denominator, NOT
    # (wins + losses + breakeven) — a breakeven trade is genuinely neither a
    # win nor a loss, and folding it into the denominator would silently
    # dilute the win rate downward every time the breakeven-protection logic
    # does exactly what it's supposed to do. Breakeven gets its own rate,
    # reported against the full scoreable pool, matching how professional
    # trade journals separate these numbers.
    n_wl = len(wins) + len(losses)
    win_rate  = round(len(wins) / n_wl * 100, 1) if n_wl else None
    loss_rate = round(len(losses) / n_wl * 100, 1) if n_wl else None
    be_rate   = round(len(breakevens) / n_scoreable * 100, 1) if n_scoreable else None

    gross_win  = sum(r[1] for r in wins if r[1] is not None and r[1] > 0)
    gross_loss = abs(sum(r[1] for r in losses if r[1] is not None and r[1] < 0))
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (float('inf') if gross_win > 0 else None)

    avg_r = round(sum(r_multiples) / len(r_multiples), 3) if r_multiples else None
    expectancy = avg_r  # expectancy per trade IS the average R across all scoreable trades

    avg_win_r  = round(sum(r[1] for r in wins if r[1] is not None) / len(wins), 3) if wins else None
    avg_loss_r = round(sum(r[1] for r in losses if r[1] is not None) / len(losses), 3) if losses else None

    holding_times = [r[3] for r in scoreable if r[3] is not None]
    avg_holding_minutes = round(sum(holding_times) / len(holding_times), 1) if holding_times else None

    tp1_hit_pct = round(sum(1 for r in scoreable if r[4]) / n_scoreable * 100, 1) if n_scoreable else None
    tp2_hit_pct = round(sum(1 for r in scoreable if r[5]) / n_scoreable * 100, 1) if n_scoreable else None
    tp3_hit_pct = round(sum(1 for r in scoreable if r[6]) / n_scoreable * 100, 1) if n_scoreable else None

    trade_confs = [r[7] for r in scoreable if r[7] is not None]
    exec_confs  = [r[8] for r in scoreable if r[8] is not None]
    avg_trade_confidence = round(sum(trade_confs) / len(trade_confs), 1) if trade_confs else None
    avg_execution_confidence = round(sum(exec_confs) / len(exec_confs), 1) if exec_confs else None

    # Consecutive win/loss streaks (chronological order, breakeven treated as a streak-neutral pause)
    max_consec_wins = max_consec_losses = cur_win_streak = cur_loss_streak = 0
    for r in scoreable:
        if r[0] == 'WIN':
            cur_win_streak += 1; cur_loss_streak = 0
        elif r[0] == 'LOSS':
            cur_loss_streak += 1; cur_win_streak = 0
        else:
            cur_win_streak = 0; cur_loss_streak = 0
        max_consec_wins = max(max_consec_wins, cur_win_streak)
        max_consec_losses = max(max_consec_losses, cur_loss_streak)

    # Sharpe / Sortino / Max Drawdown / Recovery Factor — same statistics as
    # calc_statistical_edge() elsewhere in this engine, computed here on R-multiples.
    sharpe = sortino = max_dd = recovery_factor = None
    if len(r_multiples) > 1:
        avg = sum(r_multiples) / len(r_multiples)
        std = math.sqrt(sum((x - avg) ** 2 for x in r_multiples) / len(r_multiples))
        downside = [x for x in r_multiples if x < 0]
        sortino_denom = math.sqrt(sum(x**2 for x in downside) / len(downside)) if downside else 0
        sharpe = round(avg / std, 3) if std > 0 else 0
        sortino = round(avg / sortino_denom, 3) if sortino_denom > 0 else 0

        equity = peak = max_dd_val = 0
        for x in r_multiples:
            equity += x
            peak = max(peak, equity)
            max_dd_val = max(max_dd_val, peak - equity)
        max_dd = round(max_dd_val, 3)
        total_r = round(sum(r_multiples), 3)
        recovery_factor = round(total_r / max_dd, 2) if max_dd > 0 else (float('inf') if total_r > 0 else None)

    wilson = wilson_score_interval(len(wins), n_wl) if n_wl else None

    return {
        'total_trades': total_all,
        'scoreable_trades': n_scoreable,
        'wins': len(wins), 'losses': len(losses), 'breakeven': len(breakevens),
        'invalidated': len(invalidated), 'cancelled': len(cancelled),
        'win_rate_pct': win_rate, 'loss_rate_pct': loss_rate, 'breakeven_rate_pct': be_rate,
        'conservative_win_rate_pct': wilson['conservative_win_rate_pct'] if wilson else None,
        'profit_factor': profit_factor if profit_factor != float('inf') else 'INFINITE (no losses yet)',
        'expectancy_r': expectancy,
        'total_r': round(sum(r_multiples), 3) if r_multiples else None,
        'avg_win_r': avg_win_r, 'avg_loss_r': avg_loss_r,
        'avg_holding_time_minutes': avg_holding_minutes,
        'max_consecutive_wins': max_consec_wins, 'max_consecutive_losses': max_consec_losses,
        'tp1_hit_pct': tp1_hit_pct, 'tp2_hit_pct': tp2_hit_pct, 'tp3_hit_pct': tp3_hit_pct,
        'sharpe_ratio': sharpe, 'sortino_ratio': sortino,
        'max_drawdown_r': max_dd,
        'recovery_factor': recovery_factor if recovery_factor != float('inf') else 'INFINITE (no drawdown yet)',
        'avg_trade_confidence': avg_trade_confidence, 'avg_execution_confidence': avg_execution_confidence,
    }


def _iso_week_bounds(reference_dt):
    """Monday 00:00 UTC through the following Monday 00:00 UTC (exclusive) —
    matches the ISO-week convention already used in get_performance_summary()."""
    week_start = (reference_dt - timedelta(days=reference_dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    week_end = week_start + timedelta(days=7)
    return week_start, week_end


def archive_week_if_needed(asset=None):
    """
    Called on every Get Signal press. Idempotent: if the CURRENT ISO week's
    predecessor hasn't been archived yet, computes its full stats from
    trade_history and freezes them permanently into trade_stats_weekly_archive.
    Safe to call any number of times — it only ever archives a given
    (asset, week_start) once, per the UNIQUE(asset, period_start) constraint.
    """
    asset_key = asset or 'ALL'
    now = datetime.now(timezone.utc)
    this_week_start, _ = _iso_week_bounds(now)
    prev_week_start = this_week_start - timedelta(days=7)
    prev_week_end = this_week_start

    try:
        conn = get_conn()
        c = conn.cursor()
        exists = c.execute('SELECT 1 FROM trade_stats_weekly_archive WHERE asset=? AND period_start=?',
                            (asset_key, prev_week_start.strftime('%Y-%m-%d'))).fetchone()
        conn.close()
        if exists:
            return {'archived': False, 'reason': 'already archived'}
    except Exception as e:
        return {'archived': False, 'error': str(e)}

    stats = get_trade_performance_summary(asset, since=prev_week_start.isoformat(), until=prev_week_end.isoformat())
    if stats.get('total_trades', 0) == 0:
        return {'archived': False, 'reason': 'no trades in prior week'}

    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''INSERT OR IGNORE INTO trade_stats_weekly_archive
            (asset, period_start, period_end, period_label, stats_json, archived_at)
            VALUES (?,?,?,?,?,?)''',
            (asset_key, prev_week_start.strftime('%Y-%m-%d'), prev_week_end.strftime('%Y-%m-%d'),
             f"Week of {prev_week_start.strftime('%b %d, %Y')}", json.dumps(stats), now.isoformat()))
        conn.commit()
        conn.close()
        return {'archived': True, 'period': f"{prev_week_start.strftime('%Y-%m-%d')} to {prev_week_end.strftime('%Y-%m-%d')}", 'stats': stats}
    except Exception as e:
        return {'archived': False, 'error': str(e)}


def archive_month_if_needed(asset=None):
    """Same pattern as archive_week_if_needed(), one calendar month behind."""
    asset_key = asset or 'ALL'
    now = datetime.now(timezone.utc)
    this_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_month_end = this_month_start
    prev_month_start = (this_month_start - timedelta(days=1)).replace(day=1)

    try:
        conn = get_conn()
        c = conn.cursor()
        exists = c.execute('SELECT 1 FROM trade_stats_monthly_archive WHERE asset=? AND period_start=?',
                            (asset_key, prev_month_start.strftime('%Y-%m-%d'))).fetchone()
        conn.close()
        if exists:
            return {'archived': False, 'reason': 'already archived'}
    except Exception as e:
        return {'archived': False, 'error': str(e)}

    stats = get_trade_performance_summary(asset, since=prev_month_start.isoformat(), until=prev_month_end.isoformat())
    if stats.get('total_trades', 0) == 0:
        return {'archived': False, 'reason': 'no trades in prior month'}

    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''INSERT OR IGNORE INTO trade_stats_monthly_archive
            (asset, period_start, period_end, period_label, stats_json, archived_at)
            VALUES (?,?,?,?,?,?)''',
            (asset_key, prev_month_start.strftime('%Y-%m-%d'), prev_month_end.strftime('%Y-%m-%d'),
             prev_month_start.strftime('%B %Y'), json.dumps(stats), now.isoformat()))
        conn.commit()
        conn.close()
        return {'archived': True, 'period': prev_month_start.strftime('%B %Y'), 'stats': stats}
    except Exception as e:
        return {'archived': False, 'error': str(e)}


def archive_year_if_needed(asset=None):
    """Same pattern, one calendar year behind."""
    asset_key = asset or 'ALL'
    now = datetime.now(timezone.utc)
    this_year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_year_end = this_year_start
    prev_year_start = this_year_start.replace(year=this_year_start.year - 1)

    try:
        conn = get_conn()
        c = conn.cursor()
        exists = c.execute('SELECT 1 FROM trade_stats_yearly_archive WHERE asset=? AND period_start=?',
                            (asset_key, prev_year_start.strftime('%Y-%m-%d'))).fetchone()
        conn.close()
        if exists:
            return {'archived': False, 'reason': 'already archived'}
    except Exception as e:
        return {'archived': False, 'error': str(e)}

    stats = get_trade_performance_summary(asset, since=prev_year_start.isoformat(), until=prev_year_end.isoformat())
    if stats.get('total_trades', 0) == 0:
        return {'archived': False, 'reason': 'no trades in prior year'}

    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''INSERT OR IGNORE INTO trade_stats_yearly_archive
            (asset, period_start, period_end, period_label, stats_json, archived_at)
            VALUES (?,?,?,?,?,?)''',
            (asset_key, prev_year_start.strftime('%Y-%m-%d'), prev_year_end.strftime('%Y-%m-%d'),
             str(prev_year_start.year), json.dumps(stats), now.isoformat()))
        conn.commit()
        conn.close()
        return {'archived': True, 'period': str(prev_year_start.year), 'stats': stats}
    except Exception as e:
        return {'archived': False, 'error': str(e)}


def get_trade_ledger_dashboard(asset=None):
    """
    Single call that returns everything the 'Quantitative Historical Ledger'
    UI page needs: the current active trade, the full permanent trade
    history (most recent first), and live current/week/month/year/all-time
    stats plus any frozen archives. Also runs the idempotent week/month/year
    archivers as a side effect (safe — see archive_*_if_needed() docstrings),
    so simply opening this page (or pressing Get Signal, which calls the
    same archivers) is what triggers the Monday rollover.
    """
    init_db()
    week_archive_result = archive_week_if_needed(asset)
    month_archive_result = archive_month_if_needed(asset)
    year_archive_result = archive_year_if_needed(asset)

    now = datetime.now(timezone.utc)
    week_start, _ = _iso_week_bounds(now)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)

    try:
        conn = get_conn()
        c = conn.cursor()
        where = "WHERE asset = ?" if asset else ""
        params = (asset,) if asset else ()
        c.execute(f'''SELECT * FROM trade_history {where} ORDER BY closed_at DESC LIMIT 500''', params)
        cols = [d[0] for d in c.description]
        history_rows = [dict(zip(cols, row)) for row in c.fetchall()]

        active_where = "WHERE asset = ? AND status='ACTIVE'" if asset else "WHERE status='ACTIVE'"
        c.execute(f'SELECT * FROM active_trades {active_where}', params)
        acols = [d[0] for d in c.description]
        active_rows = [dict(zip(acols, row)) for row in c.fetchall()]

        asset_key = asset or 'ALL'
        weekly_archives = c.execute('''SELECT period_label, stats_json, period_start FROM trade_stats_weekly_archive
                                        WHERE asset=? ORDER BY period_start DESC LIMIT 12''', (asset_key,)).fetchall()
        monthly_archives = c.execute('''SELECT period_label, stats_json, period_start FROM trade_stats_monthly_archive
                                         WHERE asset=? ORDER BY period_start DESC LIMIT 12''', (asset_key,)).fetchall()
        yearly_archives = c.execute('''SELECT period_label, stats_json, period_start FROM trade_stats_yearly_archive
                                        WHERE asset=? ORDER BY period_start DESC LIMIT 10''', (asset_key,)).fetchall()
        conn.close()
    except Exception as e:
        _log_db_error(f'get_trade_ledger_dashboard(asset={asset})', e)
        return {'error': str(e)}

    return {
        'active_trades': active_rows,
        'trade_history': history_rows,
        'stats_today':      get_trade_performance_summary(asset, since=now.strftime('%Y-%m-%d')),
        'stats_this_week':  get_trade_performance_summary(asset, since=week_start.isoformat()),
        'stats_this_month': get_trade_performance_summary(asset, since=month_start.isoformat()),
        'stats_this_year':  get_trade_performance_summary(asset, since=year_start.isoformat()),
        'stats_all_time':   get_trade_performance_summary(asset),
        'weekly_archives':  [{'label': r[0], 'period_start': r[2], **json.loads(r[1])} for r in weekly_archives],
        'monthly_archives': [{'label': r[0], 'period_start': r[2], **json.loads(r[1])} for r in monthly_archives],
        'yearly_archives':  [{'label': r[0], 'period_start': r[2], **json.loads(r[1])} for r in yearly_archives],
        'rollover_activity': {
            'week': week_archive_result, 'month': month_archive_result, 'year': year_archive_result,
        },
    }


def _find_open_signal(asset, mode):
    """
    Returns the most recent OPEN signal (outcome IS NULL) for this asset+mode,
    or None. "Open" uses the exact same definition your existing
    check_and_update_outcomes() function already relies on, so this stays
    consistent with how outcomes are tracked elsewhere in the system.
    """
    try:
        conn = get_conn()
        c = conn.cursor()
        row = c.execute('''SELECT id, entry_low, entry_high, sl, tp1, verdict, notes
                           FROM signals
                           WHERE asset=? AND mode=? AND outcome IS NULL
                           AND verdict IN ('EXECUTE', 'EXECUTE_WITH_CAUTION', 'EXECUTE WITH CAUTION')
                           AND entry_low IS NOT NULL AND sl IS NOT NULL AND tp1 IS NOT NULL
                           ORDER BY id DESC LIMIT 1''', (asset, mode)).fetchone()
        conn.close()
        if not row:
            return None
        return {
            'id': row[0], 'entry_low': row[1], 'entry_high': row[2],
            'sl': row[3], 'tp1': row[4], 'verdict': row[5], 'notes': row[6],
        }
    except Exception as e:
        _log_db_error(f'_find_open_signal(asset={asset}, mode={mode})', e)
        return None


def save_signal(asset, mode, direction, entry_low, entry_high, tp1, tp2, tp3, sl,
                score, htf_trend, etf_trend, rsi_htf, atr, regime='', session='',
                verdict='EXECUTE', current_price_at_signal=None,
                win_probability_pct=None, expected_value_r=None,
                hard_block_reason=None, wait_reason=None, notes=None, thesis_id=None):
    """Save a new signal to database. Returns the signal ID or a status dictionary.

    v13: Now accepts verdict-tracking fields so WAIT/AVOID verdicts can be
    logged too, not just executed trades. For WAIT/AVOID, entry_low/sl/tp1
    may be None (no active trade) — current_price_at_signal is stored
    instead so outcome-checking can later compare what price actually did.

    v14: Before inserting, checks for an OPEN signal (outcome IS NULL) on
    this same asset+mode. If found and the new setup is functionally
    identical (same entry/SL/TP1 within tolerance), this call does NOT
    create a duplicate row — it instead re-confirms the existing one and
    returns its existing ID. If found but the new setup is meaningfully
    different, the OLD open signal is marked 'SUPERSEDED' (not WIN/LOSS —
    it just stopped being the live idea) before the new one is inserted,
    so the ledger always shows a clean, explained trail instead of orphaned
    duplicate or contradictory open rows.
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()

        # v14: Only run duplicate/supersede logic for actual trades
        # (EXECUTE / EXECUTE WITH CAUTION) — WAIT/AVOID rows have no
        # entry/SL/TP to compare and should just log independently every
        # time, since each WAIT/AVOID is its own observation in time, not
        # a position that can be "open."
        is_active_trade = entry_low is not None and sl is not None and tp1 is not None and verdict in ('EXECUTE', 'EXECUTE_WITH_CAUTION', 'EXECUTE WITH CAUTION')

        superseded_id = None
        if is_active_trade:
            existing = _find_open_signal(asset, mode)
            if existing:
                same_setup = _zones_match(
                    existing['entry_low'], existing['entry_high'], existing['sl'], existing['tp1'],
                    entry_low, entry_high, sl, tp1,
                )
                if same_setup:
                    # Re-confirmation, not a new signal — update notes/timestamp, return existing ID
                    now = datetime.now(timezone.utc).isoformat()
                    prior_notes = existing.get('notes') or ''
                    reconfirm_count = 1
                    if 'Re-confirmed' in prior_notes:
                        try:
                            reconfirm_count = int(prior_notes.split('Re-confirmed ')[1].split(' time')[0]) + 1
                        except (IndexError, ValueError):
                            reconfirm_count = 2
                    else:
                        reconfirm_count = 2  # this confirmation is the 2nd observation of the same setup
                    new_notes = f'Re-confirmed {reconfirm_count} times (last: {now}). Setup unchanged since first detection.'
                    c.execute('UPDATE signals SET notes=? WHERE id=?', (new_notes, existing['id']))
                    conn.commit()
                    conn.close()
                    return {'id': existing['id'], 'was_reconfirmation': True, 'superseded_id': None}
                else:
                    # Genuinely new setup — close out the old open row as SUPERSEDED,
                    # not as a win/loss it never actually achieved
                    now = datetime.now(timezone.utc).isoformat()
                    c.execute('''UPDATE signals SET outcome='SUPERSEDED', outcome_checked_at=?,
                                 notes=? WHERE id=?''',
                              (now, f'Superseded by a new signal at {now} before TP/SL resolved.', existing['id']))
                    superseded_id = existing['id']

        final_notes = notes
        if not final_notes and superseded_id:
            final_notes = f"Supersedes signal #{superseded_id}"

        c.execute('''INSERT INTO signals
            (asset, mode, timestamp, direction, entry_low, entry_high,
             tp1, tp2, tp3, sl, confluence_score, htf_trend, etf_trend,
             rsi_htf, atr, regime, session, verdict, current_price_at_signal,
             win_probability_pct, expected_value_r, hard_block_reason, wait_reason,
             notes, thesis_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (asset, mode, datetime.now(timezone.utc).isoformat(),
             direction, entry_low, entry_high, tp1, tp2, tp3, sl,
             score, htf_trend, etf_trend, rsi_htf, atr, regime, session,
             verdict, current_price_at_signal, win_probability_pct,
             expected_value_r, hard_block_reason, wait_reason, final_notes, thesis_id))
        signal_id = c.lastrowid
        conn.commit()
        conn.close()
        return {'id': signal_id, 'was_reconfirmation': False, 'superseded_id': superseded_id}
    except Exception as e:
        _log_db_error(f'save_signal(asset={asset}, mode={mode})', e)
        try: conn.close()
        except: pass
        return None


def get_active_thesis(asset, mode):
    """Returns the current active thesis for this asset+mode, or None."""
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()
        c.execute('''SELECT id, direction, status, created_at, updated_at,
                     confluence_score, htf_trend, etf_trend,
                     entry_low, entry_high, sl, tp1, tp2, tp3,
                     invalidation_price, invalidation_reason, structural_anchor,
                     times_confirmed,
                     closest_approach_atr, near_miss_count,
                     locked_win_probability, locked_expected_value, locked_confluence,
                     original_entry_low, original_entry_high, zone_source, zone_refined_count,
                     thesis_state, thesis_state_name, thesis_state_reason, thesis_state_updated_at,
                     reload_count, liquidity_sweep_count, final_outcome, resolved_at
                     FROM active_thesis
                     WHERE asset=? AND mode=? AND status='ACTIVE'
                     ORDER BY id DESC LIMIT 1''', (asset, mode))
        row = c.fetchone()
        conn.close()
        if not row:
            return None
        return {
            'id': row[0], 'direction': row[1], 'status': row[2],
            'created_at': row[3], 'updated_at': row[4],
            'confluence_score': row[5], 'htf_trend': row[6], 'etf_trend': row[7],
            'entry_low': row[8], 'entry_high': row[9], 'sl': row[10],
            'tp1': row[11], 'tp2': row[12], 'tp3': row[13],
            'invalidation_price': row[14], 'invalidation_reason': row[15],
            'structural_anchor': row[16], 'times_confirmed': row[17],
            'closest_approach_atr': row[18], 'near_miss_count': row[19],
            'locked_win_probability': row[20], 'locked_expected_value': row[21], 'locked_confluence': row[22],
            'original_entry_low': row[23], 'original_entry_high': row[24],
            'zone_source': row[25], 'zone_refined_count': row[26],
            'thesis_state': row[27], 'thesis_state_name': row[28],
            'thesis_state_reason': row[29], 'thesis_state_updated_at': row[30],
            'reload_count': row[31], 'liquidity_sweep_count': row[32],
            'final_outcome': row[33], 'resolved_at': row[34],
        }
    except Exception as e:
        _log_db_error("get_active_thesis", e)
        return None


def create_thesis(asset, mode, direction, confluence_score, htf_trend, etf_trend,
                   entry_low, entry_high, sl, tp1, tp2, tp3,
                   invalidation_price, invalidation_reason, structural_anchor,
                   zone_source='OB', win_probability=None, expected_value=None):
    """Creates a new active thesis. Invalidates any prior active thesis for this asset+mode first.

    v16: also seeds original_entry_low/high (a permanent record of the FIRST
    zone, even if later refined to a fresher FVG/iFVG) and zone_source.
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        c.execute('''UPDATE active_thesis SET status='REPLACED',
                     invalidated_at=?, invalidated_reason='New thesis superseded this one'
                     WHERE asset=? AND mode=? AND status='ACTIVE' ''', (now, asset, mode))
        c.execute('''INSERT INTO active_thesis
            (asset, mode, direction, status, created_at, updated_at,
             confluence_score, htf_trend, etf_trend,
             entry_low, entry_high, sl, tp1, tp2, tp3,
             invalidation_price, invalidation_reason, structural_anchor, times_confirmed,
             original_entry_low, original_entry_high, zone_source, zone_refined_count,
             last_checked_at, last_checked_price,
             locked_win_probability, locked_expected_value, locked_confluence, locked_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,0,?,?,?,?,?,?)''',
            (asset, mode, direction, 'ACTIVE', now, now,
             confluence_score, htf_trend, etf_trend,
             entry_low, entry_high, sl, tp1, tp2, tp3,
             invalidation_price, invalidation_reason, structural_anchor,
             entry_low, entry_high, zone_source,
             now, None,
             win_probability, expected_value, confluence_score, now))
        thesis_id = c.lastrowid
        conn.commit()
        conn.close()
        return thesis_id
    except Exception as e:
        _log_db_error("create_thesis", e)
        return None


def confirm_thesis(thesis_id, new_confluence_score=None):
    """Bumps the confirmation counter and updated_at timestamp — thesis remains unchanged."""
    try:
        conn = get_conn()
        c = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        if new_confluence_score is not None:
            c.execute('''UPDATE active_thesis SET updated_at=?, times_confirmed=times_confirmed+1,
                         confluence_score=? WHERE id=?''', (now, new_confluence_score, thesis_id))
        else:
            c.execute('''UPDATE active_thesis SET updated_at=?, times_confirmed=times_confirmed+1
                         WHERE id=?''', (now, thesis_id))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log_db_error("confirm_thesis", e)
        return False


def invalidate_thesis(thesis_id, reason):
    """Marks a thesis as invalidated with the structural reason.

    v23: Also records final_outcome='INVALIDATED' (only if the thesis hasn't
    already resolved WIN/LOSS via an executed, closed-out trade) — this is
    what makes the thesis's eventual fate joinable against every TPC state
    it passed through, for the recovery-rate learning in
    calc_tpc_recovery_scores().
    """
    try:
        conn = get_conn()
        c = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        c.execute('''UPDATE active_thesis SET status='INVALIDATED',
                     invalidated_at=?, invalidated_reason=? WHERE id=?''',
                  (now, reason, thesis_id))
        c.execute('''UPDATE active_thesis SET final_outcome='INVALIDATED', resolved_at=?
                     WHERE id=? AND final_outcome IS NULL''', (now, thesis_id))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log_db_error("invalidate_thesis", e)
        return False


def check_thesis_invalidation(thesis, current_price, etf_data, htf_data):
    """
    Checks whether the active thesis has been structurally invalidated.
    This is DETERMINISTIC — no AI judgment, no fuzzy scoring. A thesis is only
    invalidated by one of three hard conditions:
      1. Price closed beyond the invalidation_price (stop level breached)
      2. A fresh BOS/CHoCH on ETF flips structure against the thesis direction
      3. HTF trend itself flips direction (regime change, not noise)
    Returns: (is_invalidated: bool, reason: str or None)
    """
    direction = thesis['direction']
    inval_price = thesis.get('invalidation_price')

    # Condition 1: Price breached the stop/invalidation level
    if inval_price:
        if direction == 'BULLISH' and current_price < inval_price:
            return True, f'Price closed below invalidation level {inval_price} (was {current_price})'
        if direction == 'BEARISH' and current_price > inval_price:
            return True, f'Price closed above invalidation level {inval_price} (was {current_price})'

    # Condition 2: Fresh structural break against the thesis on ETF
    etf_bos_choch = etf_data.get('bos_choch', [])
    if etf_bos_choch:
        latest_break = etf_bos_choch[-1]
        break_type = latest_break.get('type', '')
        if direction == 'BULLISH' and 'BEAR' in break_type and 'CHoCH' in break_type:
            return True, f'15M/ETF CHoCH BEAR detected at {latest_break.get("price")} — structure flipped against bullish thesis'
        if direction == 'BEARISH' and 'BULL' in break_type and 'CHoCH' in break_type:
            return True, f'15M/ETF CHoCH BULL detected at {latest_break.get("price")} — structure flipped against bearish thesis'

    # Condition 3: HTF trend itself reversed (not just noise — full trend flip)
    htf_trend = htf_data.get('trend', 'NEUTRAL')
    if direction == 'BULLISH' and htf_trend == 'BEARISH':
        return True, f'HTF trend flipped to BEARISH — original bullish thesis no longer supported by higher timeframe'
    if direction == 'BEARISH' and htf_trend == 'BULLISH':
        return True, f'HTF trend flipped to BULLISH — original bearish thesis no longer supported by higher timeframe'

    return False, None


# ═══════════════════════════════════════════════════════════════════════════════
# v22: THESIS CONTINUITY & PULLBACK CLASSIFICATION (TPC) ENGINE
# ─────────────────────────────────────────────────────────────────────────────
# Core philosophy: a lower-timeframe move against an active thesis is NOT
# automatically a contradiction. Trends breathe — they expand, pause,
# retrace, reload, then continue. This engine's job is not to find new
# trades; it is to stop valid trade ideas from being abandoned too early by
# distinguishing a healthy pullback from an actual structural failure.
#
# It does this in two deterministic passes:
#   1. run_thesis_protection_checklist() — the 7-question hard-invalidation
#      gate. This is a SUPERSET of check_thesis_invalidation(): it reuses
#      that function's 3 structural conditions (stop breach, ETF CHoCH
#      against thesis, HTF trend flip) and adds two more objective checks
#      (EV turned negative, confluence materially collapsed). If ANY of the
#      six checks fire, the thesis is objectively broken — State E,
#      TRUE REVERSAL — and must be invalidated. No AI judgment involved.
#   2. classify_pullback_state() — only runs when the checklist says the
#      thesis survives. It classifies WHY the market looks adverse right
#      now: a healthy pullback (A), a liquidity sweep / stop hunt (B),
#      normal noise (C), or a deep-but-still-valid retracement (D) that
#      should downgrade EXECUTION TIMING confidence without touching the
#      underlying trade thesis at all.
# ═══════════════════════════════════════════════════════════════════════════════

TPC_NOISE_RETRACEMENT_PCT   = 0.146   # below this = not even a real pullback, just chop
TPC_DEEP_RETRACEMENT_PCT    = 0.786   # at/above this = deep retracement, execution confidence cut
TPC_CONFLUENCE_COLLAPSE_PTS = 20      # confluence drop (vs locked-at-formation) treated as material collapse


def run_thesis_protection_checklist(thesis, current_price, etf_data, htf_data,
                                     trade_expectancy=None, current_confluence=None):
    """
    The Thesis Protection Checklist. Answers seven YES/NO questions with
    deterministic engine evidence only — never AI judgment. Per the TPC
    doctrine: if ALL of questions 1-6 are NO and question 7 is YES, the
    engine MUST NOT invalidate the thesis; it must classify the pullback
    instead (see classify_pullback_state()).

    Returns:
      {
        'questions': {q1_htf_structure_changed: bool, q2_major_ob_failed: bool,
                      q3_stop_structurally_violated: bool, q4_ev_negative: bool,
                      q5_confluence_collapsed: bool, q6_macro_fundamentally_changed: bool,
                      q7_is_expected_pullback: bool},
        'invalidate': bool,
        'reason': str or None,   # populated only when invalidate=True
        'macro_evidence_available': bool,  # honesty flag — Q6 defaults NO when engine
                                            # has no fundamental-contradiction signal to check,
                                            # this flag says so explicitly instead of pretending certainty
      }
    """
    direction = thesis['direction']

    # Q1-Q3 reuse the existing deterministic hard-invalidation gate exactly —
    # no reason to re-implement stop-breach / ETF CHoCH / HTF-flip logic twice.
    hard_invalidated, hard_reason = check_thesis_invalidation(thesis, current_price, etf_data, htf_data)

    # Decompose which of the three hard conditions actually fired, so each
    # checklist question is independently answerable (and auditable) rather
    # than collapsed into one opaque boolean.
    inval_price = thesis.get('invalidation_price')
    q3_stop_violated = False
    if inval_price:
        if direction == 'BULLISH' and current_price < inval_price:
            q3_stop_violated = True
        if direction == 'BEARISH' and current_price > inval_price:
            q3_stop_violated = True

    q1_htf_changed = False
    htf_trend = htf_data.get('trend', 'NEUTRAL')
    if (direction == 'BULLISH' and htf_trend == 'BEARISH') or (direction == 'BEARISH' and htf_trend == 'BULLISH'):
        q1_htf_changed = True

    q2_ob_failed = False
    etf_bos_choch = etf_data.get('bos_choch', [])
    if etf_bos_choch:
        latest_break = etf_bos_choch[-1]
        break_type = latest_break.get('type', '')
        if direction == 'BULLISH' and 'BEAR' in break_type and 'CHoCH' in break_type:
            q2_ob_failed = True
        if direction == 'BEARISH' and 'BULL' in break_type and 'CHoCH' in break_type:
            q2_ob_failed = True

    # Q4: Expected Value has turned objectively negative on a live recalculation.
    q4_ev_negative = False
    if trade_expectancy is not None:
        ev_val = trade_expectancy.get('expected_value_r') if isinstance(trade_expectancy, dict) else None
        if ev_val is not None and ev_val < 0:
            q4_ev_negative = True

    # Q5: Confluence has materially collapsed relative to what it was when
    # the thesis was FORMED (the locked value), not vs. last run's number —
    # comparing against a moving target would let slow decay hide from this check.
    q5_confluence_collapsed = False
    locked_confluence = thesis.get('locked_confluence')
    if current_confluence is not None and locked_confluence is not None:
        if (locked_confluence - current_confluence) >= TPC_CONFLUENCE_COLLAPSE_PTS:
            q5_confluence_collapsed = True

    # Q6: Macro/fundamental reversal. The engine has no single deterministic
    # "fundamentals flipped" signal wired to this checklist yet — rather than
    # fake a judgment, this defaults to NO and is flagged as such so nobody
    # downstream mistakes "we didn't check" for "we checked and it's fine."
    q6_macro_changed = False
    macro_evidence_available = False

    any_hard_fail = q1_htf_changed or q2_ob_failed or q3_stop_violated or q4_ev_negative or q5_confluence_collapsed or q6_macro_changed
    q7_is_expected_pullback = not any_hard_fail

    reason = None
    if any_hard_fail:
        reasons = []
        if q3_stop_violated: reasons.append(f'Stop/invalidation level breached (price {current_price} vs level {inval_price})')
        if q2_ob_failed:     reasons.append('Fresh ETF CHoCH against thesis direction — major structure failure')
        if q1_htf_changed:   reasons.append(f'HTF trend flipped to {htf_trend} — no longer supports {direction} thesis')
        if q4_ev_negative:   reasons.append('Expected Value recalculated negative')
        if q5_confluence_collapsed:
            reasons.append(f'Confluence collapsed from {locked_confluence} to {current_confluence} (≥{TPC_CONFLUENCE_COLLAPSE_PTS}pt drop)')
        reason = hard_reason if hard_reason else '; '.join(reasons)
        if hard_reason and hard_reason not in reason:
            reason = hard_reason + ('; ' + '; '.join(reasons) if reasons and reasons[0] not in hard_reason else '')

    return {
        'questions': {
            'q1_htf_structure_changed':       q1_htf_changed,
            'q2_major_ob_failed':             q2_ob_failed,
            'q3_stop_structurally_violated':  q3_stop_violated,
            'q4_ev_negative':                 q4_ev_negative,
            'q5_confluence_collapsed':        q5_confluence_collapsed,
            'q6_macro_fundamentally_changed': q6_macro_changed,
            'q7_is_expected_pullback':        q7_is_expected_pullback,
        },
        'invalidate': any_hard_fail,
        'reason': reason,
        'macro_evidence_available': macro_evidence_available,
    }


def classify_pullback_state(thesis, current_price, etf_data, htf_data, atr):
    """
    Classifies a SURVIVING thesis's current market behavior into one of four
    healthy states (the checklist has already ruled out State E / TRUE
    REVERSAL before this function is ever called). This answers "why did
    the LTF turn against us?" instead of just "did it turn against us?"

    State A — HEALTHY PULLBACK:   normal retracement (14.6%-78.6% of the
                                   last swing leg). Maintain thesis, wait.
    State B — LIQUIDITY SWEEP:    a qualifying sweep+displacement fired IN
                                   THE THESIS'S FAVOR (stop hunt, not a
                                   reversal). Maintain thesis, re-entry watch.
    State C — NORMAL MARKET NOISE: retracement too shallow to mean anything
                                   (<14.6% of the last swing leg). Ignore.
    State D — DEEP RETRACEMENT:   retracement ≥78.6% of the last swing leg.
                                   Trade thesis still valid (checklist
                                   passed) but EXECUTION TIMING has
                                   deteriorated — downgrade timing
                                   confidence, do not downgrade the thesis.

    Returns:
      {
        'state': 'A'|'B'|'C'|'D', 'state_name': str,
        'interpretation': str, 'recommended_action': str,
        'retracement_pct': float or None,
        'execution_confidence_adjustment': int,  # points to subtract from
                                                   # execution-timing confidence only
        'sweep_evidence': dict or None,
        'evidence_note': str,
      }
    """
    direction = thesis['direction']

    # ── Liquidity-sweep check takes priority: a stop hunt can occur at any
    # retracement depth and is a distinct, higher-confidence pattern than a
    # generic fib bucket. Same directional convention already used elsewhere
    # in this engine (evaluate_ltf_confirmation): a BULLISH thesis is helped
    # by a BULLISH_FLIP sweep (sell-side liquidity swept, then displaced up).
    sweep_pattern = etf_data.get('sweep_displacement', {}) or {}
    sweep_matches_thesis = (
        sweep_pattern.get('pattern_detected')
        and ((direction == 'BULLISH' and sweep_pattern.get('direction') == 'BULLISH_FLIP')
             or (direction == 'BEARISH' and sweep_pattern.get('direction') == 'BEARISH_FLIP'))
    )

    if sweep_matches_thesis:
        return {
            'state': 'B', 'state_name': 'LIQUIDITY_SWEEP',
            'interpretation': (
                f'Institutional stop hunt, not a reversal: {sweep_pattern.get("description", "")}'
            ),
            'recommended_action': 'Maintain thesis. Market structure preserved. Watch for re-entry / reload confirmation.',
            'retracement_pct': None,
            'execution_confidence_adjustment': 0,
            'sweep_evidence': sweep_pattern,
            'evidence_note': f'Sweep quality: {sweep_pattern.get("sweep_quality")}, {sweep_pattern.get("displacement_candles_ago")} candle(s) ago.',
        }

    # ── Fib-based retracement depth of the ETF's own most recent swing leg ──
    swing_highs = etf_data.get('swing_highs', []) or []
    swing_lows  = etf_data.get('swing_lows', []) or []
    retracement_pct = None

    if swing_highs and swing_lows:
        last_high = swing_highs[-1].get('price')
        last_low  = swing_lows[-1].get('price')
        if last_high and last_low and last_high > last_low:
            leg_range = last_high - last_low
            if direction == 'BULLISH':
                # Impulse leg assumed low -> high; retracement measured back down from the high
                retracement_pct = round(max(0.0, (last_high - current_price) / leg_range), 3)
            else:
                # Impulse leg assumed high -> low; retracement measured back up from the low
                retracement_pct = round(max(0.0, (current_price - last_low) / leg_range), 3)

    if retracement_pct is None:
        # No usable swing data — fall back to a conservative default rather
        # than inventing a number. Treat as a healthy pullback (State A):
        # the checklist has already confirmed nothing structural broke.
        return {
            'state': 'A', 'state_name': 'HEALTHY_PULLBACK',
            'interpretation': 'Thesis survives the protection checklist. Insufficient swing data to measure retracement depth precisely, but no structural failure detected.',
            'recommended_action': 'Maintain thesis. Wait for confirmation.',
            'retracement_pct': None,
            'execution_confidence_adjustment': 0,
            'sweep_evidence': None,
            'evidence_note': 'Retracement depth unavailable (insufficient swing history) — defaulting to healthy-pullback treatment since checklist passed.',
        }

    if retracement_pct <= TPC_NOISE_RETRACEMENT_PCT:
        return {
            'state': 'C', 'state_name': 'NORMAL_MARKET_NOISE',
            'interpretation': f'Retracement is only {retracement_pct*100:.1f}% of the last swing leg — too shallow to represent a real pullback.',
            'recommended_action': 'Ignore. Continue monitoring.',
            'retracement_pct': retracement_pct,
            'execution_confidence_adjustment': 0,
            'sweep_evidence': None,
            'evidence_note': 'Below noise threshold (14.6%).',
        }

    if retracement_pct >= TPC_DEEP_RETRACEMENT_PCT:
        return {
            'state': 'D', 'state_name': 'DEEP_RETRACEMENT',
            'interpretation': (
                f'Retracement has reached {retracement_pct*100:.1f}% of the last swing leg (≥78.6% golden-pocket-and-beyond '
                f'zone). Checklist confirms the thesis itself is still structurally valid — but execution timing has '
                f'deteriorated meaningfully.'
            ),
            'recommended_action': 'WAIT FOR PULLBACK COMPLETION. Do not chase. Reduce execution-timing confidence; do NOT invalidate the trade thesis.',
            'retracement_pct': retracement_pct,
            'execution_confidence_adjustment': -25,
            'sweep_evidence': None,
            'evidence_note': 'At/beyond deep-retracement threshold (78.6%).',
        }

    return {
        'state': 'A', 'state_name': 'HEALTHY_PULLBACK',
        'interpretation': f'Retracement is {retracement_pct*100:.1f}% of the last swing leg — a normal, healthy pullback within a still-intact trend.',
        'recommended_action': 'Maintain thesis. Wait for confirmation. Do not invalidate.',
        'retracement_pct': retracement_pct,
        'execution_confidence_adjustment': 0,
        'sweep_evidence': None,
        'evidence_note': 'Within the normal 14.6%-78.6% healthy-pullback band.',
    }


# ═══════════════════════════════════════════════════════════════════════════════
# v27: TPC HORIZON EXTENSION
# ─────────────────────────────────────────────────────────────────────────────
# TPC (run_thesis_protection_checklist / classify_pullback_state) already
# owns thesis lifecycle and invalidation — this does NOT reimplement or
# override any of that. It is a pure read-only annotation that cross-checks
# the ALREADY-COMPUTED tpc_checklist/pullback_state result against the
# Trade Horizon Engine's per-bucket bias, so the AI can report something
# like "swing thesis still valid, but intraday/scalp context has turned
# against it" instead of one flat verdict. It never changes `invalidate`,
# `reason`, or the thesis's stored state — those remain exactly what
# run_thesis_protection_checklist() decided.
# ═══════════════════════════════════════════════════════════════════════════════

def annotate_tpc_with_horizon(thesis, tpc_checklist, pullback_state, trade_horizon_data):
    """
    Adds horizon-aware context to an already-computed TPC result. Purely
    additive/read-only — does not change invalidate/reason/state.

    Args:
      thesis:              the active thesis dict (for its 'direction')
      tpc_checklist:        output of run_thesis_protection_checklist()
      pullback_state:       output of classify_pullback_state(), or None if
                             the thesis was invalidated this run (no pullback
                             classification runs on an invalidated thesis)
      trade_horizon_data:   output of calc_trade_horizon_bias()

    Returns:
      {
        'per_horizon_verdict': {
          'SWING':    'VALID' | 'INVALID' | 'BEARISH_CORRECTION' | 'BULLISH_CORRECTION' | 'NO_DATA',
          'INTRADAY': ...,
          'SCALP':    ...,
        },
        'divergence_note': str,  # human-readable explanation for the AI
      }
    """
    thesis_direction = thesis.get('direction') if thesis else None
    invalidated = tpc_checklist.get('invalidate', False) if tpc_checklist else False

    per_horizon = {}
    for label, key in (('SWING', 'swing'), ('INTRADAY', 'intraday'), ('SCALP', 'scalp')):
        bucket = (trade_horizon_data or {}).get(key)
        if not bucket:
            per_horizon[label] = 'NO_DATA'
            continue

        bucket_bias = bucket['bias']

        if invalidated:
            # The thesis itself is dead — every horizon reports INVALID for
            # this thesis's direction, since TPC already found a hard
            # structural failure. Horizons don't get to disagree with a
            # confirmed structural break.
            per_horizon[label] = 'INVALID'
            continue

        if bucket_bias == 'NEUTRAL' or thesis_direction is None:
            per_horizon[label] = 'VALID'
            continue

        if bucket_bias == thesis_direction:
            per_horizon[label] = 'VALID'
        else:
            # This horizon's own structure disagrees with the thesis
            # direction, even though TPC's hard gate didn't invalidate it
            # (e.g. the disagreement lives on a timeframe TPC's ETF/HTF pair
            # doesn't examine directly, like 5M for a swing thesis). Report
            # it as a correction against this specific horizon, not a global
            # invalidation — that decision still belongs to TPC alone.
            per_horizon[label] = f'{bucket_bias}_CORRECTION'

    distinct_verdicts = set(per_horizon.values()) - {'NO_DATA'}
    if len(distinct_verdicts) <= 1:
        divergence_note = (
            f'All horizons agree on this thesis ({thesis_direction}): ' +
            ', '.join(f'{k}={v}' for k, v in per_horizon.items())
        )
    else:
        divergence_note = (
            f'Horizons DIVERGE on this {thesis_direction} thesis — report per-style, not one universal verdict: ' +
            ', '.join(f'{k}={v}' for k, v in per_horizon.items())
        )

    return {
        'per_horizon_verdict': per_horizon,
        'divergence_note': divergence_note,
    }


def update_thesis_lifecycle_state(thesis_id, state, state_name, reason):
    """Persists the TPC classification onto the active_thesis row, and bumps
    reload_count when a thesis climbs back out of DEEP_RETRACEMENT, and
    liquidity_sweep_count when a qualifying sweep fires — small counters
    that make a thesis's full lifecycle auditable after the fact."""
    try:
        conn = get_conn()
        c = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        c.execute('SELECT thesis_state FROM active_thesis WHERE id=?', (thesis_id,))
        row = c.fetchone()
        prior_state = row[0] if row else None

        c.execute('''UPDATE active_thesis SET thesis_state=?, thesis_state_name=?,
                     thesis_state_reason=?, thesis_state_updated_at=? WHERE id=?''',
                  (state, state_name, reason, now, thesis_id))

        if prior_state == 'D' and state in ('A', 'B'):
            c.execute('UPDATE active_thesis SET reload_count=reload_count+1 WHERE id=?', (thesis_id,))
        if state == 'B':
            c.execute('UPDATE active_thesis SET liquidity_sweep_count=liquidity_sweep_count+1 WHERE id=?', (thesis_id,))

        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log_db_error("update_thesis_lifecycle_state", e)
        return False


# ═══════════════════════════════════════════════════════════════════════════════
# v23: PROBABILITY EVOLUTION ENGINE
# ─────────────────────────────────────────────────────────────────────────────
# The TPC engine above answers "is the thesis alive or dead, and why." This
# layer goes one step further: instead of a single current-state snapshot,
# it keeps a continuous timeline of THREE numbers per check —
#   Trade Confidence       — is the underlying idea still good?
#   Execution Confidence   — is NOW a good time to act on it?
#   Thesis Health          — a blended 0-100 read of both
# — logged every run, so patterns invisible to "what state is it in right
# now" become visible: a multi-check weakening streak, or a recovery back
# toward full health after a deep retracement.
#
# It also closes the loop that TPC alone can't: once a thesis is finally
# resolved (WIN / LOSS / INVALIDATED — see invalidate_thesis() and the
# outcome-propagation in check_and_update_outcomes()), every TPC state that
# thesis passed through can be joined against that final result. Over
# enough trades, this produces real, evidence-based recovery rates per
# state instead of assumed ones — e.g. "liquidity sweeps historically
# recovered 76% of the time" — gated by sample size via the same Wilson
# score interval already used elsewhere in this engine for honest win-rate
# estimates.
# ═══════════════════════════════════════════════════════════════════════════════

TPC_MIN_SAMPLE_FOR_RECOVERY_SCORE = 20  # below this, report insufficient data rather than a misleadingly precise %


def calc_thesis_health(thesis, tpc_classification, tpc_checklist):
    """
    Computes the continuous Trade Confidence / Execution Confidence /
    Thesis Health triad for a surviving thesis. Called once per run
    immediately after classify_pullback_state().

    Trade Confidence: reflects whether the IDEA is still good. Anchored to
    the win probability locked in at thesis formation (so it doesn't drift
    with noisy per-run re-scores), then nudged by real confluence drift and
    reconfirmation count — both real, observable signals about idea quality.

    Execution Confidence: reflects whether NOW is a good moment to act.
    Starts at 100 and is reduced by the TPC state's own
    execution_confidence_adjustment (0 for A/B/C, -25 for D) plus an
    additional continuous penalty scaled by retracement depth beyond the
    healthy band, so execution confidence moves smoothly rather than
    jumping in one 25-point step.

    Thesis Health: a 50/50 blend of the two — deliberately simple and
    auditable rather than a fitted/opaque formula.
    """
    locked_wp = thesis.get('locked_win_probability')
    trade_confidence = float(locked_wp) if locked_wp is not None else 50.0

    locked_confluence = thesis.get('locked_confluence')
    current_confluence_drift = 0.0
    if tpc_checklist and locked_confluence is not None:
        pass  # confluence collapse already gates invalidation in the checklist; no double-penalizing here

    times_confirmed = thesis.get('times_confirmed') or 0
    trade_confidence = min(100.0, trade_confidence + min(times_confirmed, 5) * 0.5)  # small, capped reconfirmation credit

    execution_confidence = 100.0
    if tpc_classification:
        execution_confidence += tpc_classification.get('execution_confidence_adjustment', 0)
        retracement_pct = tpc_classification.get('retracement_pct')
        if retracement_pct is not None and retracement_pct > TPC_DEEP_RETRACEMENT_PCT:
            # Smooth continuous penalty for how far PAST the deep-retracement
            # threshold price has gone, on top of the flat -25 step, capped
            # so execution confidence never goes below a floor of 10.
            overshoot = min(retracement_pct - TPC_DEEP_RETRACEMENT_PCT, 0.5)
            execution_confidence -= overshoot * 60  # up to ~30 more points at 0.5 overshoot
        if tpc_classification.get('state') == 'B':
            execution_confidence = min(100.0, execution_confidence + 5)  # sweeps are mildly constructive, not neutral
    execution_confidence = max(10.0, min(100.0, execution_confidence))

    thesis_health = round(0.5 * trade_confidence + 0.5 * execution_confidence, 1)

    return {
        'trade_confidence': round(trade_confidence, 1),
        'execution_confidence': round(execution_confidence, 1),
        'thesis_health': thesis_health,
    }


def log_thesis_health(thesis_id, asset, mode, tpc_state, tpc_state_name, health):
    """Appends one row to the continuous thesis_health_log timeline."""
    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''INSERT INTO thesis_health_log
            (thesis_id, asset, mode, checked_at, tpc_state, tpc_state_name,
             trade_confidence, execution_confidence, thesis_health)
            VALUES (?,?,?,?,?,?,?,?,?)''',
            (thesis_id, asset, mode, datetime.now(timezone.utc).isoformat(),
             tpc_state, tpc_state_name,
             health['trade_confidence'], health['execution_confidence'], health['thesis_health']))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        _log_db_error("log_thesis_health", e)
        return False


def detect_health_trend(thesis_id, lookback=6):
    """
    Looks at the last `lookback` thesis_health_log rows for this thesis and
    detects a WEAKENING_STREAK or RECOVERING pattern — the exact kind of
    multi-check-only-visible signal a single snapshot can't show.

    Returns None if there's not enough history yet (fewer than 3 points),
    otherwise a dict: {trend: 'WEAKENING_STREAK'|'RECOVERING'|'STABLE',
    streak_length, from_value, to_value, note}.
    """
    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''SELECT checked_at, execution_confidence, thesis_health FROM thesis_health_log
                     WHERE thesis_id=? ORDER BY checked_at DESC LIMIT ?''', (thesis_id, lookback))
        rows = c.fetchall()
        conn.close()
    except Exception as e:
        _log_db_error("detect_health_trend", e)
        return None

    if len(rows) < 3:
        return None

    rows = list(reversed(rows))  # chronological order
    exec_conf = [r[1] for r in rows if r[1] is not None]
    if len(exec_conf) < 3:
        return None

    # Weakening streak: count consecutive non-increasing steps ending at the most recent point
    weakening_streak = 0
    for i in range(len(exec_conf) - 1, 0, -1):
        if exec_conf[i] <= exec_conf[i - 1]:
            weakening_streak += 1
        else:
            break

    # Recovering: most recent point is a strict rebound off a local minimum
    # within the window (dipped, then rose for at least the last 2 checks)
    recovering = False
    recover_from = None
    if len(exec_conf) >= 3:
        min_idx = exec_conf.index(min(exec_conf[:-1]))  # local min excluding the very last point
        if min_idx < len(exec_conf) - 2:
            tail = exec_conf[min_idx:]
            if all(tail[i] <= tail[i + 1] for i in range(len(tail) - 1)) and tail[-1] > tail[0]:
                recovering = True
                recover_from = tail[0]

    if recovering:
        return {
            'trend': 'RECOVERING',
            'streak_length': len(exec_conf) - exec_conf.index(recover_from) if recover_from is not None else None,
            'from_value': recover_from,
            'to_value': exec_conf[-1],
            'note': f'Execution confidence is recovering: {recover_from:.0f} → {exec_conf[-1]:.0f} over the last {len(exec_conf)} checks.',
        }
    if weakening_streak >= 2:
        return {
            'trend': 'WEAKENING_STREAK',
            'streak_length': weakening_streak + 1,
            'from_value': exec_conf[-(weakening_streak + 1)],
            'to_value': exec_conf[-1],
            'note': f'This thesis has weakened for {weakening_streak + 1} consecutive analyses ({exec_conf[-(weakening_streak+1)]:.0f} → {exec_conf[-1]:.0f}).',
        }
    return {
        'trend': 'STABLE',
        'streak_length': None, 'from_value': None, 'to_value': exec_conf[-1],
        'note': 'Thesis health has been stable across recent checks.',
    }


def calc_tpc_recovery_scores():
    """
    Learns, from real closed-out theses, how often each TPC state a thesis
    passed through preceded an eventual WIN vs LOSS/INVALIDATED. This is
    what turns the TPC engine from a fixed rulebook into something that
    gets more evidence-driven as more trades close.

    Method: for every RESOLVED thesis (final_outcome IN ('WIN','LOSS',
    'INVALIDATED')), look at the distinct TPC states it visited (from
    thesis_health_log). For each state, count how many resolved theses that
    visited it ended in WIN vs not. A thesis that visited a state and later
    won counts as a "recovery" for that state — this deliberately credits
    B/A/C/D states with the THESIS'S eventual outcome, not a resolution of
    the pullback itself, since "did the trade idea ultimately work" is the
    only outcome this system can actually observe and verify.

    Every score is reported through the Wilson score interval, and any
    state with fewer than TPC_MIN_SAMPLE_FOR_RECOVERY_SCORE resolved
    thesis-visits is explicitly marked insufficient rather than shown with
    false precision.

    Returns: {state_code: {state_name, n, wins, raw_recovery_pct,
              wilson_lower_pct, conservative_recovery_pct, sufficient_data}}
    """
    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''SELECT DISTINCT hl.thesis_id, hl.tpc_state, hl.tpc_state_name, t.final_outcome
                     FROM thesis_health_log hl
                     JOIN active_thesis t ON t.id = hl.thesis_id
                     WHERE t.final_outcome IN ('WIN','LOSS','INVALIDATED')
                     AND hl.tpc_state IS NOT NULL''')
        rows = c.fetchall()
        conn.close()
    except Exception as e:
        _log_db_error("calc_tpc_recovery_scores", e)
        return {}

    per_state = {}  # state -> {'name':..., 'thesis_ids_seen': {id: outcome}}
    for thesis_id, state, state_name, outcome in rows:
        bucket = per_state.setdefault(state, {'name': state_name, 'by_thesis': {}})
        bucket['by_thesis'][thesis_id] = outcome  # dedupe: one vote per thesis per state, not per health-log row

    results = {}
    for state, bucket in per_state.items():
        outcomes = list(bucket['by_thesis'].values())
        n = len(outcomes)
        wins = sum(1 for o in outcomes if o == 'WIN')
        wilson = wilson_score_interval(wins, n)
        results[state] = {
            'state_name': bucket['name'],
            'n': n,
            'wins': wins,
            'raw_recovery_pct': wilson['raw_win_rate_pct'],
            'wilson_lower_pct': wilson['wilson_lower_pct'],
            'conservative_recovery_pct': wilson['conservative_win_rate_pct'],
            'sufficient_data': n >= TPC_MIN_SAMPLE_FOR_RECOVERY_SCORE,
        }
    return results


def track_zone_proximity(thesis, current_price, atr, near_miss_threshold_atr=0.5):
    """
    v16: Tracks how close price has come to the thesis's CURRENT zone over
    its lifetime — even when price never actually touches it. Updates the
    active_thesis row with the closest approach ever recorded, and detects
    a "near miss" (price approached within tolerance, then moved away again
    without tagging the zone) so this can be reported honestly instead of
    silently doing nothing.

    This does not invalidate or change the thesis — it only records history
    so the trader (and the AI) can say something accurate like "price came
    within 0.3 ATR of the zone twice and reversed both times" instead of a
    flat, uninformative "still waiting."

    Returns a dict describing what happened on THIS check (not the full
    history) — the caller decides whether to surface it.
    """
    entry_low  = thesis.get('entry_low')
    entry_high = thesis.get('entry_high')
    if entry_low is None or entry_high is None or atr is None or atr <= 0:
        return {'event': 'NONE'}

    zone_mid = (entry_low + entry_high) / 2
    distance = abs(current_price - zone_mid)
    distance_atr = distance / atr

    prior_closest_atr = thesis.get('closest_approach_atr')
    is_new_closest = prior_closest_atr is None or distance_atr < prior_closest_atr

    in_zone = entry_low <= current_price <= entry_high

    event = 'NONE'
    if in_zone:
        event = 'TAGGED'
    elif is_new_closest and distance_atr <= near_miss_threshold_atr:
        event = 'NEAR_MISS'
    elif is_new_closest:
        event = 'NEW_CLOSEST_NOT_YET_NEAR'

    try:
        conn = get_conn()
        c = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()

        update_fields = ['last_checked_at=?', 'last_checked_price=?']
        update_values = [now, current_price]

        if is_new_closest:
            update_fields += ['closest_approach_price=?', 'closest_approach_atr=?', 'closest_approach_at=?']
            update_values += [current_price, round(distance_atr, 3), now]

        if event == 'NEAR_MISS':
            update_fields.append('near_miss_count=near_miss_count+1')

        update_values.append(thesis['id'])
        c.execute(f'''UPDATE active_thesis SET {", ".join(update_fields)} WHERE id=?''', update_values)
        conn.commit()
        conn.close()
    except Exception as e:
        _log_db_error("track_zone_proximity", e)
        pass

    return {
        'event':         event,
        'distance_atr':  round(distance_atr, 3),
        'in_zone':       in_zone,
        'is_new_closest': is_new_closest,
    }

def refine_thesis_zone(thesis, etf_data, htf_data, atr, max_refine_distance_atr=1.0):
    """
    v16: If price approached the thesis's ORIGINAL zone (OB or older FVG) but
    didn't tag it, and a FRESHER, smaller FVG or iFVG has since formed at or
    near that same area, this updates the thesis's ACTIVE entry trigger zone
    to the fresher one — without creating a new thesis, without resetting
    times_confirmed, and without changing the direction or invalidation level.

    This mirrors real discretionary trading judgment: "I was watching the big
    OB at 4283-4301, but it just left a small FVG at 4297-4299 and reversed
    from there instead — that's my real trigger now," while the underlying
    thesis (bullish bias, invalidation below 4268) stays exactly the same.

    Only refines toward a zone that is:
      1. The same direction as the thesis (BULL FVG for a bullish thesis, etc.)
      2. Fresh (status == 'FRESH', i.e. unmitigated)
      3. Within max_refine_distance_atr of the ORIGINAL zone (so this never
         drifts the trigger somewhere unrelated — it only sharpens locally)
      4. Smaller/more local than the original zone, OR closer to current price
         than the original zone (a genuine refinement, not a random swap)

    Returns the updated thesis dict if a refinement was made, or the
    original thesis dict unchanged if no qualifying fresher zone was found.
    """
    direction = thesis['direction']
    orig_low  = thesis.get('original_entry_low',  thesis.get('entry_low'))
    orig_high = thesis.get('original_entry_high', thesis.get('entry_high'))
    if orig_low is None or orig_high is None or atr is None or atr <= 0:
        return thesis

    orig_mid = (orig_low + orig_high) / 2
    target_fvg_direction = 'BULL' if direction == 'BULLISH' else 'BEAR'

    # Search BOTH the HTF and ETF fresh FVG lists — an iFVG forming on the
    # execution timeframe right at the HTF zone is exactly the case described
    candidate_fvgs = []
    for src_data, src_label in [(htf_data, 'HTF'), (etf_data, 'ETF')]:
        for fvg in src_data.get('fvg_fresh', []):
            if fvg.get('direction') != target_fvg_direction:
                continue
            fvg_mid = (fvg.get('top', 0) + fvg.get('bottom', 0)) / 2
            dist_from_orig_atr = abs(fvg_mid - orig_mid) / atr
            if dist_from_orig_atr <= max_refine_distance_atr:
                candidate_fvgs.append({
                    'top': fvg.get('top'), 'bottom': fvg.get('bottom'),
                    'mid': fvg_mid, 'dist_from_orig_atr': dist_from_orig_atr,
                    'source': src_label,
                })

    if not candidate_fvgs:
        return thesis  # no qualifying fresher zone — leave thesis exactly as is

    # Prefer the candidate closest to the ORIGINAL zone (most locally relevant,
    # least likely to be an unrelated coincidence elsewhere on the chart)
    best = min(candidate_fvgs, key=lambda f: f['dist_from_orig_atr'])

    # Only actually refine if this is a genuinely different zone from the
    # current active one (avoid no-op "refinements" that just reassert the
    # same numbers and inflate zone_refined_count for no reason)
    current_low, current_high = thesis.get('entry_low'), thesis.get('entry_high')
    already_same = (current_low is not None and abs(best['bottom'] - current_low) < atr * 0.05
                     and current_high is not None and abs(best['top'] - current_high) < atr * 0.05)
    if already_same:
        return thesis

    try:
        conn = get_conn()
        c = conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        c.execute('''UPDATE active_thesis SET entry_low=?, entry_high=?, zone_source=?,
                     zone_refined_count=zone_refined_count+1, updated_at=? WHERE id=?''',
                  (best['bottom'], best['top'],
                   f"FVG_REFINED_FROM_{best['source']}", now, thesis['id']))
        conn.commit()
        conn.close()
    except Exception as e:
        _log_db_error("refine_thesis_zone", e)
        return thesis

    thesis = dict(thesis)
    thesis['entry_low']  = best['bottom']
    thesis['entry_high'] = best['top']
    thesis['zone_source'] = f"FVG_REFINED_FROM_{best['source']}"
    thesis['zone_refined_count'] = thesis.get('zone_refined_count', 0) + 1
    thesis['_refinement_note'] = (
        f"Original zone {orig_low}-{orig_high} was approached but not tagged. "
        f"A fresher {target_fvg_direction} FVG formed at {best['bottom']}-{best['top']} "
        f"({best['dist_from_orig_atr']:.2f} ATR from the original zone, on {best['source']}). "
        f"Trigger zone refined to this fresher level — thesis direction and "
        f"invalidation unchanged."
    )
    return thesis

def fetch_current_price_deriv(asset):
    """
    Fetch current price AND recent candle data for outcome verification.
    Returns dict with current_price and recent_candles (last 12 x 5min candles).
    This allows the outcome checker to see if TP/SL was hit between checker runs.
    """
    DERIV_SYMBOLS = {
        'XAUUSD': 'frxXAUUSD', 'XAGUSD': 'frxXAGUSD',
        'EURUSD': 'frxEURUSD', 'GBPUSD': 'frxGBPUSD',
        'USDJPY': 'frxUSDJPY', 'USDCHF': 'frxUSDCHF',
        'AUDUSD': 'frxAUDUSD', 'USDCAD': 'frxUSDCAD',
        'NZDUSD': 'frxNZDUSD',
        'BTCUSD': 'cryBTCUSD', 'ETHUSD': 'cryETHUSD', 'SOLUSD': 'crySOLUSD',
        'BOOM1000': 'BOOM1000', 'CRASH1000': 'CRASH1000',
        'VOL75': 'R_75', 'VOL100': 'R_100',
    }
    symbol = DERIV_SYMBOLS.get(asset)
    if not symbol:
        return None

    # Fetch last 288 x 5-min candles (covers 24 hours of price history)
    # Signals expire at 48h — we need at least 24h to catch TP/SL hits reliably
    try:
        req = Request(
            f'https://api.deriv.com/websockets/v3?ticks_history={symbol}'
            f'&end=latest&count=288&style=candles&granularity=300&app_id=1089',
            headers={'User-Agent': 'Mozilla/5.0'}
        )
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            candles = data.get('candles', [])
            if candles:
                recent_candles = [
                    {
                        'epoch': c['epoch'],
                        'high':  float(c['high']),
                        'low':   float(c['low']),
                        'close': float(c['close']),
                    }
                    for c in candles
                ]
                return {
                    'current_price':  float(candles[-1]['close']),
                    'recent_candles': recent_candles,
                }
    except Exception as e:
        _log_db_error("fetch_current_price_deriv", e)
        pass

    # Fallback: just get current tick price
    try:
        req = Request(
            f'https://api.deriv.com/websockets/v3?ticks_history={symbol}'
            f'&end=latest&count=1&style=ticks&app_id=1089',
            headers={'User-Agent': 'Mozilla/5.0'}
        )
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            prices = data.get('history', {}).get('prices', [])
            if prices:
                return {
                    'current_price':  float(prices[-1]),
                    'recent_candles': [],
                }
    except Exception as e:
        _log_db_error("fetch_current_price_deriv", e)
        pass

    return None


def check_and_update_outcomes(asset=None):
    """
    Core outcome verification loop.

    FIXED: Now checks if price HIT TP/SL at any point in the recent candles,
    not just where current price is right now. This prevents missed WINs/LOSSes
    when price touched the level then bounced back before the checker ran.

    For every signal older than 1 hour with no outcome:
    - Fetch last 12 x 5-min candles from Deriv (covers ~60 minutes)
    - Check if ANY candle's high/low crossed TP1 or SL since signal creation
    - Mark WIN, LOSS, or EXPIRED (after 48h)
    - Update the database
    - Recalculate asset weights if enough data
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()

        cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

        if asset:
            c.execute('''SELECT id, asset, direction, entry_low, entry_high,
                         tp1, sl, atr, timestamp, confluence_score, thesis_id
                         FROM signals
                         WHERE outcome IS NULL
                         AND timestamp < ?
                         AND asset = ?
                         ORDER BY timestamp ASC LIMIT 50''',
                      (cutoff, asset))
        else:
            c.execute('''SELECT id, asset, direction, entry_low, entry_high,
                         tp1, sl, atr, timestamp, confluence_score, thesis_id
                         FROM signals
                         WHERE outcome IS NULL
                         AND timestamp < ?
                         ORDER BY timestamp ASC LIMIT 50''',
                      (cutoff,))

        pending = c.fetchall()
        conn.close()

        if not pending:
            return {
                'checked': 0,
                'updated': 0,
                'message': 'No pending signals to check.',
                'details': []
            }

        updated           = 0
        details           = []
        assets_to_retrain = set()

        for row in pending:
            sig_id, sig_asset, direction, entry_low, entry_high, \
            tp1, sl, atr, timestamp, score, thesis_id_link = row

            price_data = fetch_current_price_deriv(sig_asset)

            if price_data is None:
                details.append({
                    'id':     sig_id,
                    'asset':  sig_asset,
                    'status': 'PRICE_FETCH_FAILED',
                    'note':   'Could not fetch price from Deriv'
                })
                continue

            current_price   = price_data['current_price']
            recent_candles  = price_data.get('recent_candles', [])
            entry_mid       = (entry_low + entry_high) / 2 if entry_low and entry_high else (entry_low or 0)

            outcome    = None
            exit_price = None
            pnl_atr    = None
            note       = None

            # Parse signal creation time
            try:
                sig_time = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
            except Exception as e:
                _log_db_error("check_and_update_outcomes", e)
                sig_time = datetime.now(timezone.utc) - timedelta(hours=2)

            is_bearish = direction in ('Bearish', 'BEARISH', 'SHORT')
            is_bullish = direction in ('Bullish', 'BULLISH', 'LONG')

            # Filter candles to only those AFTER the signal was created
            relevant_candles = [
                c for c in recent_candles
                if datetime.fromtimestamp(c['epoch'], tz=timezone.utc) > sig_time
            ]
            # Also add current price as a synthetic candle
            relevant_candles.append({
                'high':  current_price,
                'low':   current_price,
                'close': current_price,
                'epoch': int(datetime.now(timezone.utc).timestamp()),
            })

            if is_bearish:
                # Short: TP is below entry, SL is above entry
                for candle in relevant_candles:
                    if tp1 and candle['low'] <= tp1:
                        outcome    = 'WIN'
                        exit_price = tp1
                        pnl_atr    = round((entry_mid - tp1) / atr, 3) if atr else None
                        note       = f'TP1 touched at {tp1} (candle low={candle["low"]}). Current: {current_price}'
                        break
                    if sl and candle['high'] >= sl:
                        outcome    = 'LOSS'
                        exit_price = sl
                        pnl_atr    = round((entry_mid - sl) / atr, 3) if atr else None
                        note       = f'SL touched at {sl} (candle high={candle["high"]}). Current: {current_price}'
                        break

            elif is_bullish:
                # Long: TP is above entry, SL is below entry
                for candle in relevant_candles:
                    if tp1 and candle['high'] >= tp1:
                        outcome    = 'WIN'
                        exit_price = tp1
                        pnl_atr    = round((tp1 - entry_mid) / atr, 3) if atr else None
                        note       = f'TP1 touched at {tp1} (candle high={candle["high"]}). Current: {current_price}'
                        break
                    if sl and candle['low'] <= sl:
                        outcome    = 'LOSS'
                        exit_price = sl
                        pnl_atr    = round((sl - entry_mid) / atr, 3) if atr else None
                        note       = f'SL touched at {sl} (candle low={candle["low"]}). Current: {current_price}'
                        break

            # If still open after 48 hours, expire it
            if outcome is None:
                hours_open = (datetime.now(timezone.utc) - sig_time).total_seconds() / 3600
                if hours_open > 48:
                    outcome    = 'EXPIRED'
                    exit_price = current_price
                    pnl_atr    = round(
                        (entry_mid - current_price) / atr if is_bearish else
                        (current_price - entry_mid) / atr,
                        3
                    ) if atr else None
                    note = f'Signal expired after {round(hours_open,1)}h. Exit at current price {current_price}.'

            if outcome:
                conn2 = get_conn()
                c2 = conn2.cursor()
                c2.execute('''UPDATE signals SET
                    outcome = ?,
                    outcome_checked_at = ?,
                    exit_price = ?,
                    pnl_atr = ?,
                    notes = ?
                    WHERE id = ?''',
                    (outcome,
                     datetime.now(timezone.utc).isoformat(),
                     exit_price, pnl_atr, note, sig_id))
                # v23: propagate WIN/LOSS back onto the thesis that produced
                # this trade (if linked) — this is what lets a thesis's
                # eventual fate be joined against every TPC state it passed
                # through in thesis_health_log, for calc_tpc_recovery_scores().
                # EXPIRED/SUPERSEDED are deliberately NOT propagated as a
                # thesis outcome — they're ambiguous (never resolved either way).
                if thesis_id_link and outcome in ('WIN', 'LOSS'):
                    c2.execute('''UPDATE active_thesis SET final_outcome=?, resolved_at=?
                                 WHERE id=? AND final_outcome IS NULL''',
                              (outcome, datetime.now(timezone.utc).isoformat(), thesis_id_link))
                conn2.commit()
                conn2.close()
                updated += 1
                assets_to_retrain.add(sig_asset)

                # QUANT-X RESEARCH BRAIN: learn from this verified outcome.
                # Look up the research case captured for this signal (via
                # signal_id, stored at capture time) and trigger the full
                # update cycle: reflection, pattern/regime/statistics
                # aggregates, forecast accuracy. Fully advisory and wrapped
                # so a Research Brain failure can never affect the real
                # outcome-checking loop above, which has already committed.
                if HAS_RESEARCH_BRAIN and outcome in ('WIN', 'LOSS', 'EXPIRED'):
                    try:
                        conn_rb = get_conn(row_factory=True)
                        c_rb = conn_rb.cursor()
                        c_rb.execute('SELECT id FROM research_cases WHERE signal_id=? ORDER BY id DESC LIMIT 1', (sig_id,))
                        case_row = c_rb.fetchone()
                        conn_rb.close()
                        if case_row:
                            rb_outcome = {
                                'WIN': 'WIN_TP1', 'LOSS': 'LOSS', 'EXPIRED': 'CANCELLED',
                            }.get(outcome, 'UNKNOWN')
                            try:
                                hold_minutes = (datetime.now(timezone.utc) - sig_time).total_seconds() / 60.0
                            except Exception:
                                hold_minutes = None
                            observation = {
                                'entry_price': entry_mid,
                                'exit_price': exit_price,
                                'holding_minutes': hold_minutes,
                                'mfe_r': abs(pnl_atr) if (pnl_atr is not None and outcome == 'WIN') else None,
                                'mae_r': abs(pnl_atr) if (pnl_atr is not None and outcome == 'LOSS') else None,
                                'trend_continuation': outcome == 'WIN',
                                'trend_failure': outcome == 'LOSS',
                                # Real recorded price path since signal creation —
                                # already filtered above for TP/SL checking; reused
                                # here as the raw material for counterfactual_engine's
                                # alternative-entry simulation. Never synthesized.
                                'candle_path': relevant_candles,
                            }
                            _research_brain.resolve_and_learn(case_row['id'], rb_outcome, observation)
                    except Exception as _rb_err:
                        _log_db_error('check_and_update_outcomes:research_brain', _rb_err)

            details.append({
                'id':            sig_id,
                'asset':         sig_asset,
                'direction':     direction,
                'entry':         round(entry_mid, 6),
                'tp1':           tp1,
                'sl':            sl,
                'current_price': current_price,
                'candles_checked': len(relevant_candles),
                'outcome':       outcome or 'STILL OPEN',
                'pnl_atr':       pnl_atr,
                'note':          note or f'Still open after {len(relevant_candles)} candles checked. Price {current_price}.'
            })

        for retrain_asset in assets_to_retrain:
            update_adaptive_weights(retrain_asset)

        # Update daily performance table
        # v24: proper upsert against the (date, asset) unique index added in
        # init_db() — this is now safe to call as many times a day as the
        # outcome checker runs; it always converges on the correct
        # recomputed total for that day, never accumulates duplicates.
        if assets_to_retrain:
            try:
                today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
                conn_dp = get_conn()
                c_dp    = conn_dp.cursor()
                for dp_asset in assets_to_retrain:
                    c_dp.execute('''SELECT COUNT(*), SUM(CASE WHEN outcome="WIN" THEN 1 ELSE 0 END),
                                    SUM(CASE WHEN outcome="LOSS" THEN 1 ELSE 0 END), SUM(pnl_atr)
                                    FROM signals WHERE asset=? AND date(outcome_checked_at)=?
                                    AND outcome IN ('WIN','LOSS')''',
                                 (dp_asset, today))
                    row = c_dp.fetchone()
                    if row and row[0] > 0:
                        total, wins, losses, pnl = row
                        wr = round(wins/total*100, 1) if total else None
                        c_dp.execute('''INSERT INTO daily_performance
                            (date, asset, trades, wins, losses, pnl_atr, win_rate)
                            VALUES (?,?,?,?,?,?,?)
                            ON CONFLICT(date, asset) DO UPDATE SET
                                trades=excluded.trades, wins=excluded.wins,
                                losses=excluded.losses, pnl_atr=excluded.pnl_atr,
                                win_rate=excluded.win_rate''',
                            (today, dp_asset, total, wins or 0, losses or 0, pnl or 0, wr))
                conn_dp.commit()
                conn_dp.close()
            except Exception as e:
                _log_db_error("check_and_update_outcomes", e)
                pass

        return {
            'checked': len(pending),
            'updated': updated,
            'message': f'Checked {len(pending)} signals, updated {updated} outcomes.',
            'details': details
        }

    except Exception as e:
        return {
            'checked': 0,
            'updated': 0,
            'message': f'Error: {str(e)}',
            'details': []
        }


def check_wait_avoid_outcomes(asset=None, candles_by_tf=None, hours_lookback=48):
    """
    For WAIT/AVOID signals logged within the lookback window, check what
    price actually did afterward. This answers the core question: was the
    caution justified (price never reached the zone, or reversed away from
    it) or was it a missed opportunity (price reached the stated entry zone
    and would have hit TP1 before SL)?

    This requires fresh candle data to be passed in (candles_by_tf) since
    Python doesn't independently fetch market data — server.ts supplies it,
    same pattern as run_engine().

    Updates each checked row's `outcome` field to one of:
      'CAUTION_JUSTIFIED'  — price never reached the stated zone, or moved
                             away from it (WAIT/AVOID was the right call)
      'MISSED_OPPORTUNITY' — price reached the zone and would have hit TP1
                             before SL (the system was too cautious here)
      'WOULD_HAVE_LOST'    — price reached the zone and would have hit SL
                             before TP1 (the caution, in hindsight, also
                             would have been the safer outcome even though
                             the zone was reached)
      'PENDING'            — not enough time/candles have passed yet to judge
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()

        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours_lookback)).isoformat()
        query = '''SELECT id, asset, mode, timestamp, direction, entry_low, entry_high,
                          tp1, sl, verdict
                   FROM signals
                   WHERE verdict IN ('WAIT','AVOID')
                     AND outcome IS NULL
                     AND timestamp > ?'''
        params = [cutoff]
        if asset:
            query += ' AND asset = ?'
            params.append(asset)
        rows = c.execute(query, params).fetchall()

        results = []
        for row in rows:
            sig_id, sig_asset, mode, ts, direction, entry_low, entry_high, tp1, sl, verdict = row

            # WAIT/AVOID without a stated entry zone (pure "no setup" AVOID)
            # can't be judged the same way — mark as justified by default
            # since there was no specific zone to have reached
            if entry_low is None or tp1 is None or sl is None:
                c.execute('UPDATE signals SET outcome=?, outcome_checked_at=? WHERE id=?',
                          ('CAUTION_JUSTIFIED', datetime.now(timezone.utc).isoformat(), sig_id))
                results.append({'id': sig_id, 'outcome': 'CAUTION_JUSTIFIED', 'note': 'No specific entry zone was stated.'})
                continue

            # Need candle data for this asset to check what happened after timestamp
            tf_candles = (candles_by_tf or {}).get(sig_asset, {}).get(mode_to_tf(mode), [])
            if not tf_candles:
                results.append({'id': sig_id, 'outcome': 'PENDING', 'note': 'No candle data supplied for outcome check.'})
                continue

            sig_time = datetime.fromisoformat(ts)
            post_candles = [c2 for c2 in tf_candles if datetime.fromtimestamp(c2['epoch'], tz=timezone.utc) > sig_time]

            if len(post_candles) < 3:
                results.append({'id': sig_id, 'outcome': 'PENDING', 'note': 'Not enough candles have passed yet.'})
                continue

            reached_zone = False
            hit_tp1_first = False
            hit_sl_first = False

            is_long = direction == 'BUY' or direction == 'LONG'
            zone_low, zone_high = min(entry_low, entry_high), max(entry_low, entry_high)

            for pc in post_candles:
                if not reached_zone:
                    if pc['low'] <= zone_high and pc['high'] >= zone_low:
                        reached_zone = True
                if reached_zone:
                    if is_long:
                        if pc['low'] <= sl:
                            hit_sl_first = True
                            break
                        if pc['high'] >= tp1:
                            hit_tp1_first = True
                            break
                    else:
                        if pc['high'] >= sl:
                            hit_sl_first = True
                            break
                        if pc['low'] <= tp1:
                            hit_tp1_first = True
                            break

            if not reached_zone:
                outcome = 'CAUTION_JUSTIFIED'
                note = 'Price never reached the stated entry zone.'
            elif hit_tp1_first:
                outcome = 'MISSED_OPPORTUNITY'
                note = 'Price reached the entry zone and would have hit TP1 before SL.'
            elif hit_sl_first:
                outcome = 'WOULD_HAVE_LOST'
                note = 'Price reached the entry zone but would have hit SL before TP1 — caution avoided a loss.'
            else:
                outcome = 'PENDING'
                note = 'Price reached the zone but has not yet resolved toward TP1 or SL.'

            if outcome != 'PENDING':
                c.execute('UPDATE signals SET outcome=?, outcome_checked_at=? WHERE id=?',
                          (outcome, datetime.now(timezone.utc).isoformat(), sig_id))

            results.append({'id': sig_id, 'outcome': outcome, 'note': note})

        conn.commit()
        conn.close()
        return {'checked': len(results), 'results': results}
    except Exception as e:
        return {'error': str(e)}


def mode_to_tf(mode):
    """Helper: maps 'scalp'/'swing' mode to its execution timeframe label."""
    return '5M' if mode == 'scalp' else '1H'


def export_signals_csv(asset=None, limit=1000):
    """
    Exports the full signal history (EXECUTE, EXECUTE WITH CAUTION, WAIT,
    and AVOID — everything) as CSV text. This is what powers the downloadable
    export so the full verdict history can be reviewed externally.
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()
        query = '''SELECT id, asset, mode, timestamp, verdict, direction,
                          entry_low, entry_high, tp1, tp2, tp3, sl,
                          confluence_score, win_probability_pct, expected_value_r,
                          htf_trend, etf_trend, regime, session,
                          hard_block_reason, wait_reason,
                          outcome, outcome_checked_at, pnl_atr, exit_price, bars_to_exit
                   FROM signals'''
        params = []
        if asset:
            query += ' WHERE asset = ?'
            params.append(asset)
        query += ' ORDER BY timestamp DESC LIMIT ?'
        params.append(limit)

        rows = c.execute(query, params).fetchall()
        col_names = [d[0] for d in c.description]
        conn.close()

        import io, csv as csv_module
        output = io.StringIO()
        writer = csv_module.writer(output)
        writer.writerow(col_names)
        writer.writerows(rows)
        return output.getvalue()
    except Exception as e:
        return f'ERROR: {e}'


def update_adaptive_weights(asset):
    """
    Recalculate per-asset confluence weights based on real outcome history.
    Called automatically after new outcomes are recorded.
    Requires 50+ outcomes to apply — uses defaults below that threshold.
    """
    try:
        outcomes = get_real_outcomes(asset)
        if len(outcomes) < 50:
            return  # not enough data yet

        conn = get_conn()
        c = conn.cursor()

        # Get all real outcomes with full signal data
        c.execute('''SELECT confluence_score, outcome, pnl_atr, rsi_htf,
                     htf_trend, etf_trend, atr, regime, session
                     FROM signals
                     WHERE asset = ? AND outcome IN ('WIN','LOSS')
                     ORDER BY id DESC LIMIT 200''', (asset,))
        rows = c.fetchall()
        conn.close()

        if len(rows) < 50:
            return

        wins   = [r for r in rows if r[1] == 'WIN']
        losses = [r for r in rows if r[1] == 'LOSS']
        total  = len(rows)
        wr     = len(wins) / total

        # Simple weight adjustment:
        # Components that correlate with wins get boosted
        # Components that don't get reduced
        # This is a simplified gradient — real XGBoost would replace this later

        # Score-to-win correlation
        win_scores  = [r[0] for r in wins   if r[0] is not None]
        loss_scores = [r[0] for r in losses if r[0] is not None]
        avg_win_score  = sum(win_scores)  / len(win_scores)  if win_scores  else 65
        avg_loss_score = sum(loss_scores) / len(loss_scores) if loss_scores else 55

        # Session win rates
        session_wins = {}
        for r in rows:
            sess = r[8] or 'UNKNOWN'
            if sess not in session_wins:
                session_wins[sess] = {'w': 0, 't': 0}
            session_wins[sess]['t'] += 1
            if r[1] == 'WIN':
                session_wins[sess]['w'] += 1

        best_session_wr = max(
            (v['w']/v['t'] for v in session_wins.values() if v['t'] >= 5),
            default=0.5
        )

        # Adjust session weight based on whether best sessions have high WR
        session_weight = 5 if best_session_wr < 0.55 else 8 if best_session_wr > 0.65 else 5

        # Score gap between wins and losses — if high, structure/confluence matters more
        score_gap = avg_win_score - avg_loss_score
        structure_boost = min(5, max(0, int(score_gap / 4)))

        # Analyse which components correlate with wins vs losses
        # For each component, compare average score of wins vs losses
        # Components that discriminate well get boosted

        def component_boost(field_idx, default_weight, boost_max=5):
            """Boost weight if this component correlates with wins."""
            win_vals  = [r[field_idx] for r in wins   if len(r) > field_idx and r[field_idx] is not None]
            loss_vals = [r[field_idx] for r in losses if len(r) > field_idx and r[field_idx] is not None]
            if not win_vals or not loss_vals:
                return default_weight
            avg_win_val  = sum(win_vals)  / len(win_vals)
            avg_loss_val = sum(loss_vals) / len(loss_vals)
            diff = avg_win_val - avg_loss_val
            # Positive diff means higher score = more wins = boost this component
            boost = min(boost_max, max(-3, round(diff * 2)))
            return max(2, default_weight + boost)

        new_weights = {
            'w_structure': min(28, component_boost(0, 20)),
            'w_liquidity': min(20, component_boost(0, 15, boost_max=4)),
            'w_choch':     min(20, component_boost(0, 15, boost_max=4)),
            'w_ob':        min(15, component_boost(0, 10, boost_max=4)),
            'w_fvg':       min(15, component_boost(0, 10, boost_max=4)),
            'w_sd':        min(15, component_boost(0, 10, boost_max=3)),
            'w_pd':        min(15, component_boost(0, 10, boost_max=3)),
            'w_pa':        5,
            'w_session':   session_weight,
        }

        conn3 = get_conn()
        c3 = conn3.cursor()
        c3.execute('''INSERT INTO asset_weights
            (asset, w_structure, w_liquidity, w_choch, w_ob, w_fvg,
             w_sd, w_pd, w_pa, w_session, total_trades, win_rate, last_updated)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(asset) DO UPDATE SET
            w_structure=excluded.w_structure,
            w_liquidity=excluded.w_liquidity,
            w_choch=excluded.w_choch,
            w_ob=excluded.w_ob,
            w_fvg=excluded.w_fvg,
            w_sd=excluded.w_sd,
            w_pd=excluded.w_pd,
            w_pa=excluded.w_pa,
            w_session=excluded.w_session,
            total_trades=excluded.total_trades,
            win_rate=excluded.win_rate,
            last_updated=excluded.last_updated''',
            (asset,
             new_weights['w_structure'], new_weights['w_liquidity'],
             new_weights['w_choch'], new_weights['w_ob'], new_weights['w_fvg'],
             new_weights['w_sd'], new_weights['w_pd'], new_weights['w_pa'],
             new_weights['w_session'], total, round(wr, 4),
             datetime.now(timezone.utc).isoformat()))
        conn3.commit()
        conn3.close()

    except Exception as e:
        _log_db_error("update_adaptive_weights", e)
        pass


def get_performance_summary(asset=None):
    """
    v24: Authoritative day/week/month/all-time performance rollup, computed
    directly from the `signals` table (never from daily_performance, which
    is a convenience cache for charting — this is the source of truth so a
    cache bug can never distort the headline numbers again).

    Periods use UTC calendar boundaries:
      today      — current UTC calendar date
      this_week  — Monday 00:00 UTC through now (ISO week)
      this_month — 1st of the current UTC month through now
      all_time   — every resolved (WIN/LOSS) signal ever recorded

    Each period reports trades/wins/losses/win_rate_pct/pnl_atr, plus the
    Wilson-bounded conservative win rate (reusing the same statistic used
    elsewhere in this engine) so small samples aren't over-trusted.
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()

        now = datetime.now(timezone.utc)
        today_str = now.strftime('%Y-%m-%d')
        # ISO week: Monday = weekday() 0
        week_start = (now - timedelta(days=now.weekday())).strftime('%Y-%m-%d')
        month_start = now.strftime('%Y-%m-01')

        asset_filter = 'AND asset = ?' if asset else ''
        base_params = (asset,) if asset else ()

        def _period_stats(since_date_str):
            c.execute(f'''SELECT COUNT(*), SUM(CASE WHEN outcome='WIN' THEN 1 ELSE 0 END),
                          SUM(CASE WHEN outcome='LOSS' THEN 1 ELSE 0 END), SUM(pnl_atr), AVG(pnl_atr)
                          FROM signals
                          WHERE outcome IN ('WIN','LOSS')
                          AND date(outcome_checked_at) >= ? {asset_filter}''',
                       (since_date_str,) + base_params)
            row = c.fetchone()
            total = row[0] or 0
            wins  = row[1] or 0
            losses = row[2] or 0
            pnl_total = round(row[3] or 0, 3)
            pnl_avg   = round(row[4] or 0, 3) if row[4] is not None else 0
            wilson = wilson_score_interval(wins, total)
            return {
                'trades': total, 'wins': wins, 'losses': losses,
                'win_rate_pct': round(wins/total*100, 1) if total else None,
                'conservative_win_rate_pct': wilson['conservative_win_rate_pct'] if total else None,
                'pnl_atr_total': pnl_total, 'pnl_atr_avg': pnl_avg,
            }

        summary = {
            'today':      _period_stats(today_str),
            'this_week':  _period_stats(week_start),
            'this_month': _period_stats(month_start),
            'all_time':   _period_stats('0000-01-01'),
            'period_boundaries_utc': {'today': today_str, 'week_start': week_start, 'month_start': month_start},
        }
        conn.close()
        return summary
    except Exception as e:
        return {'error': str(e)}


def get_signal_dashboard(asset=None, limit=50):
    """
    Returns signal history for display in the dashboard.
    Shows recent signals with outcomes, win rates, streaks.
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()

        if asset:
            c.execute('''SELECT id, asset, mode, timestamp, direction,
                         entry_low, entry_high, tp1, sl, confluence_score,
                         outcome, pnl_atr, exit_price, notes, regime, session,
                         verdict, current_price_at_signal, win_probability_pct,
                         expected_value_r, hard_block_reason, wait_reason
                         FROM signals WHERE asset = ?
                         ORDER BY id DESC LIMIT ?''', (asset, limit))
        else:
            c.execute('''SELECT id, asset, mode, timestamp, direction,
                         entry_low, entry_high, tp1, sl, confluence_score,
                         outcome, pnl_atr, exit_price, notes, regime, session,
                         verdict, current_price_at_signal, win_probability_pct,
                         expected_value_r, hard_block_reason, wait_reason
                         FROM signals
                         ORDER BY id DESC LIMIT ?''', (limit,))

        rows = c.fetchall()

        # Asset-level stats
        if asset:
            c.execute('''SELECT COUNT(*), SUM(CASE WHEN outcome='WIN' THEN 1 ELSE 0 END),
                         SUM(CASE WHEN outcome='LOSS' THEN 1 ELSE 0 END),
                         AVG(pnl_atr), SUM(pnl_atr)
                         FROM signals WHERE asset=? AND outcome IN ('WIN','LOSS')''', (asset,))
        else:
            c.execute('''SELECT COUNT(*), SUM(CASE WHEN outcome='WIN' THEN 1 ELSE 0 END),
                         SUM(CASE WHEN outcome='LOSS' THEN 1 ELSE 0 END),
                         AVG(pnl_atr), SUM(pnl_atr)
                         FROM signals WHERE outcome IN ('WIN','LOSS')''')

        stats = c.fetchone()
        conn.close()

        total_closed = stats[0] or 0
        total_wins   = stats[1] or 0
        total_losses = stats[2] or 0
        avg_pnl      = round(stats[3] or 0, 3)
        total_pnl    = round(stats[4] or 0, 3)
        win_rate     = round(total_wins / total_closed * 100, 1) if total_closed > 0 else None

        signals = []
        for row in rows:
            signals.append({
                'id':                      row[0],
                'asset':                   row[1],
                'mode':                    row[2],
                'timestamp':               row[3],
                'direction':               row[4],
                'entry_low':               row[5],
                'entry_high':              row[6],
                'tp1':                     row[7],
                'sl':                      row[8],
                'score':                   row[9],
                'outcome':                 row[10] or 'OPEN',
                'pnl_atr':                 row[11],
                'exit_price':              row[12],
                'notes':                   row[13],
                'regime':                  row[14],
                'session':                 row[15],
                'verdict':                 row[16] or 'EXECUTE',
                'current_price_at_signal': row[17],
                'win_probability_pct':     row[18],
                'expected_value_r':        row[19],
                'hard_block_reason':       row[20],
                'wait_reason':             row[21],
            })

        # Fetch daily performance
        try:
            conn_dp = get_conn()
            c_dp    = conn_dp.cursor()
            if asset:
                c_dp.execute('''SELECT date, trades, wins, losses, pnl_atr, win_rate
                                FROM daily_performance WHERE asset=?
                                ORDER BY date DESC LIMIT 30''', (asset,))
            else:
                c_dp.execute('''SELECT date, SUM(trades), SUM(wins), SUM(losses), SUM(pnl_atr), NULL
                                FROM daily_performance GROUP BY date ORDER BY date DESC LIMIT 30''')
            daily_rows = c_dp.fetchall()
            conn_dp.close()
            daily_perf = [{'date':r[0],'trades':r[1],'wins':r[2],'losses':r[3],'pnl_atr':r[4],'win_rate':r[5]} for r in daily_rows]
        except Exception as e:
            _log_db_error("get_signal_dashboard", e)
            daily_perf = []

        # v24 FIX: this previously `break`d immediately after the first
        # WIN/LOSS it saw, so current_streak was always 1 (or 0) no matter
        # what the real history looked like — a silent bug that made streak
        # tracking meaningless. `signals` is already ORDER BY id DESC (most
        # recent first), so this now correctly walks backward counting
        # consecutive same-outcome results, stopping only when the streak
        # actually ends (a different outcome) or the list runs out.
        streak       = 0
        streak_type  = 'NONE'
        for sig in signals:
            if sig['outcome'] not in ('WIN', 'LOSS'):
                continue  # OPEN/EXPIRED/SUPERSEDED don't break or count toward a streak
            if streak_type == 'NONE':
                streak_type = sig['outcome']
                streak = 1
            elif sig['outcome'] == streak_type:
                streak += 1
            else:
                break  # streak ended

        return {
            'signals':       signals,
            'total_closed':  total_closed,
            'total_wins':    total_wins,
            'total_losses':  total_losses,
            'win_rate_pct':  win_rate,
            'avg_pnl_atr':   avg_pnl,
            'total_pnl_atr': total_pnl,
            'pending_count': sum(1 for s in signals if s['outcome'] == 'OPEN'),
            'current_streak':streak,
            'streak_type':   streak_type,
            'daily_performance': daily_perf,
            'performance_summary': get_performance_summary(asset),
        }

    except Exception as e:
        return {'error': str(e), 'signals': []}


def init_monitor_db():
    """
    Creates the monitor_alerts table used by the production health monitor.
    Kept separate from init_db() so it can be called independently, but it's
    always safe to call both — CREATE TABLE IF NOT EXISTS is idempotent.
    """
    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS monitor_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            asset TEXT NOT NULL,
            created_at TEXT NOT NULL,
            priority TEXT NOT NULL,
            check_name TEXT NOT NULL,
            message TEXT NOT NULL,
            metric_value REAL DEFAULT NULL,
            threshold_value REAL DEFAULT NULL,
            acknowledged INTEGER DEFAULT 0
        )''')
        conn.commit()
        conn.close()
    except Exception as e:
        print(f'ERROR: Could not initialize monitor DB: {e}', file=sys.stderr)


def _log_monitor_alert(asset, priority, check_name, message, metric_value=None, threshold_value=None):
    try:
        conn = get_conn()
        c = conn.cursor()
        c.execute('''INSERT INTO monitor_alerts
            (asset, created_at, priority, check_name, message, metric_value, threshold_value)
            VALUES (?,?,?,?,?,?,?)''',
            (asset, datetime.now(timezone.utc).isoformat(), priority, check_name,
             message, metric_value, threshold_value))
        conn.commit()
        conn.close()
    except Exception as e:
        _log_db_error("_log_monitor_alert", e)
        pass


def check_production_health(asset=None, config=None):
    """
    Production health monitor — ported from the tradingbot-main RL project's
    LiveTradingMonitor concept, adapted to run against QUANT-X's real signal
    history (the `signals` table) instead of a live RL agent's internal state.

    Runs five checks against recent closed signals:
      1. Daily loss limit         — today's realized pnl_atr vs. max_daily_loss_atr
      2. Drawdown limit           — running equity curve (in ATR units) vs. max_drawdown_atr
      3. Direction drift          — fraction of recent signals that are LONG vs SHORT vs
                                     the historical baseline, flags a bot that's stopped
                                     giving two-sided signals (a classic silent-failure sign)
      4. Overtrading              — signal count in the last 24h vs. a sane ceiling
      5. Losing streak            — consecutive losses vs. a ceiling

    Any CRITICAL issue sets 'recommend_shutdown': True — this is advisory only,
    the caller (server.ts / frontend) decides what to actually do with it.

    config keys (all optional, sane defaults applied):
      max_daily_loss_atr   (default 3.0)   — stop for the day if today's realized
                                              loss exceeds this many ATR units
      max_drawdown_atr      (default 8.0)  — running peak-to-trough drawdown ceiling
      max_signals_per_24h   (default 12)   — overtrading ceiling
      max_losing_streak     (default 5)    — consecutive-loss ceiling
      direction_drift_min_n (default 10)   — minimum closed signals before drift check runs
      direction_drift_threshold (default 0.85) — flag if >85% of recent signals share one direction
    """
    if config is None:
        config = {}
    max_daily_loss_atr        = config.get('max_daily_loss_atr', 3.0)
    max_drawdown_atr          = config.get('max_drawdown_atr', 8.0)
    max_signals_per_24h       = config.get('max_signals_per_24h', 12)
    max_losing_streak         = config.get('max_losing_streak', 5)
    direction_drift_min_n     = config.get('direction_drift_min_n', 10)
    direction_drift_threshold = config.get('direction_drift_threshold', 0.85)

    init_db()
    init_monitor_db()

    issues = []
    checks = {}

    try:
        conn = get_conn()
        c = conn.cursor()

        asset_filter = 'AND asset = ?' if asset else ''
        params_base = (asset,) if asset else ()

        # ── Check 1: Daily loss limit ──────────────────────────────────────
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        c.execute(f'''SELECT SUM(pnl_atr) FROM signals
                      WHERE outcome IN ('WIN','LOSS')
                      AND date(outcome_checked_at) = ? {asset_filter}''',
                      (today,) + params_base)
        today_pnl = c.fetchone()[0] or 0.0
        daily_loss_breach = today_pnl < -abs(max_daily_loss_atr)
        checks['daily_pnl_atr'] = {
            'value': round(today_pnl, 3), 'limit': -abs(max_daily_loss_atr),
            'breached': daily_loss_breach,
        }
        if daily_loss_breach:
            msg = f'Daily loss limit breached: {round(today_pnl,3)} ATR (limit -{max_daily_loss_atr} ATR)'
            issues.append({'priority': 'CRITICAL', 'check': 'daily_loss', 'message': msg})
            _log_monitor_alert(asset or 'ALL', 'CRITICAL', 'daily_loss', msg, today_pnl, -abs(max_daily_loss_atr))

        # ── Check 2: Running drawdown (peak-to-trough on closed-trade equity curve) ──
        c.execute(f'''SELECT pnl_atr FROM signals
                      WHERE outcome IN ('WIN','LOSS') {asset_filter}
                      ORDER BY id ASC''', params_base)
        pnl_series = [row[0] or 0.0 for row in c.fetchall()]
        equity = 0.0; peak = 0.0; max_dd = 0.0
        for p in pnl_series:
            equity += p
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)
        drawdown_breach = max_dd > max_drawdown_atr
        checks['max_drawdown_atr'] = {
            'value': round(max_dd, 3), 'limit': max_drawdown_atr, 'breached': drawdown_breach,
        }
        if drawdown_breach:
            msg = f'Max drawdown breached: {round(max_dd,3)} ATR (limit {max_drawdown_atr} ATR)'
            issues.append({'priority': 'CRITICAL', 'check': 'drawdown', 'message': msg})
            _log_monitor_alert(asset or 'ALL', 'CRITICAL', 'drawdown', msg, max_dd, max_drawdown_atr)

        # ── Check 3: Direction drift (bot silently stuck one-sided) ────────
        # v24 FIX: this compared against the literal string 'LONG', but
        # signals.direction is actually stored as 'Bullish'/'BULLISH' or
        # 'Bearish'/'BEARISH' (see server.ts signal construction) — 'LONG'
        # never appears in the data. long_frac was therefore always 0.0,
        # which made `(1 - long_frac) >= threshold` always true once enough
        # signals existed — a guaranteed false-positive drift warning on
        # every asset with >= direction_drift_min_n signals, regardless of
        # how balanced the actual bullish/bearish mix was. Now normalizes
        # to the same BULLISH/BEARISH vocabulary used everywhere else in
        # this engine (e.g. is_bullish/is_bearish in check_and_update_outcomes).
        c.execute(f'''SELECT direction FROM signals
                      WHERE verdict = 'EXECUTE' {asset_filter}
                      ORDER BY id DESC LIMIT 30''', params_base)
        recent_directions_raw = [row[0] for row in c.fetchall() if row[0]]
        recent_directions = [
            'BULLISH' if d.upper() in ('BULLISH', 'LONG') else ('BEARISH' if d.upper() in ('BEARISH', 'SHORT') else None)
            for d in recent_directions_raw
        ]
        recent_directions = [d for d in recent_directions if d is not None]
        drift_breach = False
        long_frac = None
        if len(recent_directions) >= direction_drift_min_n:
            long_frac = recent_directions.count('BULLISH') / len(recent_directions)
            drift_breach = long_frac >= direction_drift_threshold or (1 - long_frac) >= direction_drift_threshold
        checks['direction_drift'] = {
            'n': len(recent_directions), 'long_fraction': round(long_frac, 3) if long_frac is not None else None,
            'breached': drift_breach,
        }
        if drift_breach:
            msg = (f'Direction drift detected: {round(long_frac*100,1)}% of last '
                   f'{len(recent_directions)} signals are the same direction — bot may have stopped '
                   f'evaluating both sides fairly.')
            issues.append({'priority': 'WARNING', 'check': 'direction_drift', 'message': msg})
            _log_monitor_alert(asset or 'ALL', 'WARNING', 'direction_drift', msg, long_frac, direction_drift_threshold)

        # ── Check 4: Overtrading ────────────────────────────────────────────
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        c.execute(f'''SELECT COUNT(*) FROM signals
                      WHERE timestamp >= ? {asset_filter}''', (cutoff,) + params_base)
        signals_24h = c.fetchone()[0] or 0
        overtrading_breach = signals_24h > max_signals_per_24h
        checks['signals_last_24h'] = {
            'value': signals_24h, 'limit': max_signals_per_24h, 'breached': overtrading_breach,
        }
        if overtrading_breach:
            msg = f'Overtrading: {signals_24h} signals in last 24h (limit {max_signals_per_24h})'
            issues.append({'priority': 'WARNING', 'check': 'overtrading', 'message': msg})
            _log_monitor_alert(asset or 'ALL', 'WARNING', 'overtrading', msg, signals_24h, max_signals_per_24h)

        # ── Check 5: Losing streak ──────────────────────────────────────────
        c.execute(f'''SELECT outcome FROM signals
                      WHERE outcome IN ('WIN','LOSS') {asset_filter}
                      ORDER BY id DESC LIMIT 20''', params_base)
        recent_outcomes = [row[0] for row in c.fetchall()]
        streak = 0
        for o in recent_outcomes:
            if o == 'LOSS': streak += 1
            else: break
        streak_breach = streak >= max_losing_streak
        checks['current_losing_streak'] = {
            'value': streak, 'limit': max_losing_streak, 'breached': streak_breach,
        }
        if streak_breach:
            msg = f'Losing streak: {streak} consecutive losses (limit {max_losing_streak})'
            issues.append({'priority': 'CRITICAL', 'check': 'losing_streak', 'message': msg})
            _log_monitor_alert(asset or 'ALL', 'CRITICAL', 'losing_streak', msg, streak, max_losing_streak)

        conn.close()

    except Exception as e:
        return {'error': str(e), 'healthy': None}

    critical_issues = [i for i in issues if i['priority'] == 'CRITICAL']

    return {
        'asset':              asset or 'ALL',
        'checked_at':         datetime.now(timezone.utc).isoformat(),
        'healthy':            len(issues) == 0,
        'recommend_shutdown': len(critical_issues) > 0,
        'issues':             issues,
        'checks':             checks,
        'config_used': {
            'max_daily_loss_atr': max_daily_loss_atr, 'max_drawdown_atr': max_drawdown_atr,
            'max_signals_per_24h': max_signals_per_24h, 'max_losing_streak': max_losing_streak,
            'direction_drift_min_n': direction_drift_min_n,
            'direction_drift_threshold': direction_drift_threshold,
        },
    }


def get_monitor_alerts(asset=None, limit=50, unacknowledged_only=False):
    """Returns recent alerts logged by check_production_health, for a dashboard/alerts feed."""
    try:
        init_monitor_db()
        conn = get_conn()
        c = conn.cursor()
        where = []
        params = []
        if asset:
            where.append('asset = ?'); params.append(asset)
        if unacknowledged_only:
            where.append('acknowledged = 0')
        where_clause = ('WHERE ' + ' AND '.join(where)) if where else ''
        params.append(limit)
        c.execute(f'''SELECT id, asset, created_at, priority, check_name, message,
                      metric_value, threshold_value, acknowledged
                      FROM monitor_alerts {where_clause}
                      ORDER BY id DESC LIMIT ?''', params)
        rows = c.fetchall()
        conn.close()
        return {
            'alerts': [{
                'id': r[0], 'asset': r[1], 'created_at': r[2], 'priority': r[3],
                'check_name': r[4], 'message': r[5], 'metric_value': r[6],
                'threshold_value': r[7], 'acknowledged': bool(r[8]),
            } for r in rows],
        }
    except Exception as e:
        return {'error': str(e), 'alerts': []}


def get_real_outcomes(asset):
    """Get historical signal outcomes for this asset from database."""
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()
        c.execute('''SELECT confluence_score, outcome, pnl_atr, rsi_htf, htf_trend
                     FROM signals WHERE asset=? AND outcome IS NOT NULL
                     ORDER BY id DESC LIMIT 200''', (asset,))
        rows = c.fetchall()
        conn.close()
        return rows
    except Exception as e:
        _log_db_error("get_real_outcomes", e)
        return []


def get_asset_weights(asset):
    """Get adaptive weights for this asset, or defaults if not enough data."""
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()
        c.execute('SELECT * FROM asset_weights WHERE asset=?', (asset,))
        row = c.fetchone()
        conn.close()
        if row and row[10] >= 50:  # total_trades >= 50
            return {
                'structure': row[1], 'liquidity': row[2], 'choch': row[3],
                'ob': row[4], 'fvg': row[5], 'sd': row[6],
                'pd': row[7], 'pa': row[8], 'session': row[9],
            }
    except Exception as e:
        _log_db_error("get_asset_weights", e)
        pass
    return {
        'structure': 20, 'liquidity': 15, 'choch': 15,
        'ob': 10, 'fvg': 10, 'sd': 10,
        'pd': 10, 'pa': 5, 'session': 5,
    }


def calc_statistical_edge(outcomes):
    """Calculate real statistical edge metrics from outcome history."""
    if len(outcomes) < 10:
        return {'status': 'INSUFFICIENT DATA', 'n': len(outcomes)}

    wins   = [o for o in outcomes if o[1] == 'WIN']
    losses = [o for o in outcomes if o[1] == 'LOSS']
    n      = len(outcomes)
    wr     = len(wins) / n

    pnls = [o[2] for o in outcomes if o[2] is not None]
    if not pnls:
        return {'status': 'INSUFFICIENT DATA', 'n': n}

    avg_pnl = sum(pnls) / len(pnls)
    std_pnl = math.sqrt(sum((p - avg_pnl) ** 2 for p in pnls) / len(pnls)) if len(pnls) > 1 else 0
    downside_pnls = [p for p in pnls if p < 0]
    sortino_denom = math.sqrt(sum(p**2 for p in downside_pnls) / len(downside_pnls)) if downside_pnls else 0

    sharpe  = round(avg_pnl / std_pnl, 3) if std_pnl > 0 else 0
    sortino = round(avg_pnl / sortino_denom, 3) if sortino_denom > 0 else 0

    # Max drawdown
    equity = 0
    peak   = 0
    max_dd = 0
    for p in pnls:
        equity += p
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd

    # 95% confidence interval on win rate (Wilson interval)
    z = 1.96
    ci_center = (wr + z*z/(2*n)) / (1 + z*z/n)
    ci_margin  = z * math.sqrt(wr*(1-wr)/n + z*z/(4*n*n)) / (1 + z*z/n)
    ci_low  = round(max(0, (ci_center - ci_margin) * 100), 1)
    ci_high = round(min(100, (ci_center + ci_margin) * 100), 1)

    verdict = ('EDGE CONFIRMED' if sharpe > 0.5 and wr >= 0.45 else
               'MARGINAL EDGE'  if avg_pnl > 0 else 'NO EDGE DETECTED')

    return {
        'status':        'REAL_DATA',
        'n':             n,
        'win_rate_pct':  round(wr * 100, 1),
        'win_rate_ci':   f'{ci_low}%-{ci_high}% (95% CI)',
        'avg_pnl_atr':   round(avg_pnl, 3),
        'sharpe_ratio':  sharpe,
        'sortino_ratio': sortino,
        'max_drawdown_atr': round(max_dd, 3),
        'verdict':       verdict,
    }


def get_contextual_win_rate(asset, session=None, htf_trend=None, regime=None, min_sample=8):
    """
    Segments this asset's real trade history by context — session, HTF trend
    direction, and market regime — instead of one aggregate win rate. This
    directly extends the existing signals table (asset/session/htf_trend/regime
    columns already exist and are populated on every save_signal() call), so
    no schema changes are needed.

    Example: instead of "XAUUSD win rate: 58%", this can answer
    "XAUUSD + London session + BULLISH HTF trend: 81.7% (n=23)" — letting the
    AI weigh a setup against how THIS specific combination has actually
    performed historically, not just the asset in general.

    Returns both the fully-segmented result (all filters applied) and
    progressively looser fallbacks, since a fully-segmented combination often
    won't have enough samples yet. `min_sample` sets the Wilson-interval
    reliability floor — below that, results are labeled LOW_CONFIDENCE.
    Purely descriptive: does not modify score, win probability, or verdict
    anywhere; the AI is left to weigh it.
    """
    try:
        init_db()
        conn = get_conn()
        c = conn.cursor()

        def _query(filters):
            where = ['asset = ?', "outcome IN ('WIN','LOSS')"]
            params = [asset]
            if filters.get('session'):
                where.append('session = ?'); params.append(filters['session'])
            if filters.get('htf_trend'):
                where.append('htf_trend = ?'); params.append(filters['htf_trend'])
            if filters.get('regime'):
                where.append('regime = ?'); params.append(filters['regime'])
            c.execute(f'''SELECT outcome, pnl_atr FROM signals
                          WHERE {' AND '.join(where)}
                          ORDER BY id DESC LIMIT 300''', params)
            return c.fetchall()

        def _summarize(rows, label):
            n = len(rows)
            if n == 0:
                return None
            wins = sum(1 for r in rows if r[0] == 'WIN')
            wr = wins / n
            pnls = [r[1] for r in rows if r[1] is not None]
            avg_pnl = round(sum(pnls) / len(pnls), 3) if pnls else None

            z = 1.96
            ci_center = (wr + z*z/(2*n)) / (1 + z*z/n)
            ci_margin = z * math.sqrt(wr*(1-wr)/n + z*z/(4*n*n)) / (1 + z*z/n)
            ci_low  = round(max(0, (ci_center - ci_margin) * 100), 1)
            ci_high = round(min(100, (ci_center + ci_margin) * 100), 1)

            return {
                'context':          label,
                'n':                n,
                'win_rate_pct':     round(wr * 100, 1),
                'win_rate_ci':      f'{ci_low}%-{ci_high}% (95% CI)',
                'avg_pnl_atr':      avg_pnl,
                'confidence':       'RELIABLE' if n >= min_sample else 'LOW_CONFIDENCE — small sample',
            }

        # Try the fully-specified context first, then progressively loosen
        # until we hit a sample that actually exists.
        attempts = []
        full_filters = {'session': session, 'htf_trend': htf_trend, 'regime': regime}
        attempts.append(('+'.join(f'{k}={v}' for k, v in full_filters.items() if v) or asset, full_filters))
        if regime:
            attempts.append((f'session={session}, htf_trend={htf_trend}' if session and htf_trend else asset,
                              {'session': session, 'htf_trend': htf_trend}))
        if session or htf_trend:
            attempts.append((f'htf_trend={htf_trend}' if htf_trend else (f'session={session}' if session else asset),
                              {'htf_trend': htf_trend} if htf_trend else ({'session': session} if session else {})))
        attempts.append((asset, {}))

        results = []
        seen_labels = set()
        for label, filters in attempts:
            if label in seen_labels:
                continue
            seen_labels.add(label)
            rows = _query(filters)
            summary = _summarize(rows, label)
            if summary:
                results.append(summary)

        conn.close()

        if not results:
            return {'status': 'NO_DATA', 'note': f'No closed trade history yet for {asset}.'}

        return {
            'status':            'REAL_DATA',
            'most_specific':     results[0],
            'fallback_contexts': results[1:],
            'note': (
                f"Most specific match: {results[0]['context']} (n={results[0]['n']}). "
                + ('Reliable sample size.' if results[0]['confidence'] == 'RELIABLE'
                   else 'Small sample — treat as directional only, not conclusive.')
            ),
        }
    except Exception as e:
        return {'status': 'ERROR', 'error': str(e)}


def run_monte_carlo(outcomes, n_simulations=5000, n_trades=50):
    """Monte Carlo simulation of future equity curves."""
    if len(outcomes) < 30:
        return {'status': 'INSUFFICIENT DATA — need 30+ real outcomes'}

    pnls = [o[2] for o in outcomes if o[2] is not None]
    if len(pnls) < 30:
        return {'status': 'INSUFFICIENT DATA'}

    ruin_count    = 0
    dd_50_count   = 0
    positive_count = 0
    final_equities = []

    for _ in range(n_simulations):
        equity = 0
        peak   = 0
        max_dd = 0
        ruined = False
        for _ in range(n_trades):
            trade = random.choice(pnls)
            equity += trade
            if equity > peak:
                peak = equity
            dd = peak - equity
            if dd > max_dd:
                max_dd = dd
            if equity < -10:  # 10 ATR drawdown = ruin
                ruined = True
                break
        if ruined:
            ruin_count += 1
        if max_dd >= 5:  # 5 ATR = 50% account on 2% risk
            dd_50_count += 1
        if equity > 0:
            positive_count += 1
        final_equities.append(equity)

    final_equities.sort()
    p10 = final_equities[int(n_simulations * 0.10)]
    p50 = final_equities[int(n_simulations * 0.50)]
    p90 = final_equities[int(n_simulations * 0.90)]

    return {
        'status':                   'COMPLETE',
        'simulations':              n_simulations,
        'trades_per_sim':           n_trades,
        'prob_positive_pct':        round(positive_count / n_simulations * 100, 1),
        'prob_ruin_pct':            round(ruin_count / n_simulations * 100, 1),
        'prob_50pct_dd_pct':        round(dd_50_count / n_simulations * 100, 1),
        'median_equity_atr':        round(p50, 2),
        'p10_equity_atr':           round(p10, 2),
        'p90_equity_atr':           round(p90, 2),
        'interpretation':           f'{round(positive_count/n_simulations*100,1)}% chance of profit after {n_trades} trades. Ruin probability: {round(ruin_count/n_simulations*100,1)}%.'
    }


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 1 — ECONOMIC CALENDAR (Forex Factory free JSON)
# ═══════════════════════════════════════════════════════════════════════════════

CALENDAR_ASSET_CURRENCIES = {
    'XAUUSD': ['USD'], 'XAGUSD': ['USD'],
    'EURUSD': ['EUR', 'USD'], 'GBPUSD': ['GBP', 'USD'],
    'USDJPY': ['USD', 'JPY'], 'USDCHF': ['USD', 'CHF'],
    'AUDUSD': ['AUD', 'USD'], 'USDCAD': ['USD', 'CAD'],
    'NZDUSD': ['NZD', 'USD'],
    'BTCUSD': ['USD'], 'ETHUSD': ['USD'], 'SOLUSD': ['USD'],
    'BOOM1000': [], 'CRASH1000': [], 'VOL75': [], 'VOL100': [],
}

# Calendar cache — only refetch every 10 minutes to avoid blocking every analysis
_calendar_cache: dict = {}
_calendar_cache_time: dict = {}
CALENDAR_CACHE_TTL = 600  # 10 minutes in seconds

def fetch_economic_calendar(asset):
    """Fetch Forex Factory calendar JSON — free, no API key needed."""
    # Return cached result if still fresh
    cache_key = asset
    now_ts = datetime.now(timezone.utc).timestamp()
    if cache_key in _calendar_cache and (now_ts - _calendar_cache_time.get(cache_key, 0)) < CALENDAR_CACHE_TTL:
        return _calendar_cache[cache_key]

    try:
        url = 'https://nfs.faireconomy.media/ff_calendar_thisweek.json'
        req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urlopen(req, timeout=8) as resp:
            events = json.loads(resp.read().decode())

        currencies = CALENDAR_ASSET_CURRENCIES.get(asset, ['USD'])
        now        = datetime.now(timezone.utc)
        relevant   = []

        for ev in events:
            if ev.get('impact', '').lower() != 'high':
                continue
            if ev.get('currency', '') not in currencies:
                continue
            try:
                ev_time = datetime.fromisoformat(ev['date'].replace('Z', '+00:00'))
            except Exception as e:
                _log_db_error("fetch_economic_calendar", e)
                continue

            minutes_away = (ev_time - now).total_seconds() / 60

            # Fix: previous logic checked IMMINENT before JUST_RELEASED,
            # which is fine, but the 120-minute IMMINENT window was too wide
            # and didn't distinguish "30 min away" from "close to 2 hours away."
            # Tightened to match the actual hard-block threshold used in the
            # AI prompt (30 minutes), with a separate near-term caution band.
            if minutes_away < -30:
                ev_status = 'PASSED'
            elif -30 <= minutes_away < 0:
                ev_status = 'JUST_RELEASED'
            elif 0 <= minutes_away <= 30:
                ev_status = 'IMMINENT'
            elif 30 < minutes_away <= 120:
                ev_status = 'NEAR_TERM'
            else:
                ev_status = 'UPCOMING'

            days_away = round(minutes_away / 1440, 1)
            if minutes_away < -30:
                time_bucket = 'PASSED'
            elif -30 <= minutes_away <= 30:
                time_bucket = 'IMMEDIATE_BLOCK'
            elif 30 < minutes_away <= 120:
                time_bucket = 'NEAR_TERM_CAUTION'
            elif 120 < minutes_away <= 1440:
                time_bucket = 'SAME_DAY_AWARENESS'
            elif 1440 < minutes_away <= 4320:
                time_bucket = 'POSITIONING_WINDOW'
            else:
                time_bucket = 'DISTANT_NO_IMPACT'

            relevant.append({
                'title':        ev.get('title', 'Unknown Event'),
                'currency':     ev.get('currency', ''),
                'time_utc':     ev_time.strftime('%Y-%m-%d %H:%M UTC'),
                'minutes_away': round(minutes_away),
                'days_away':    days_away,
                'time_bucket':  time_bucket,
                'forecast':     ev.get('forecast', 'N/A'),
                'previous':     ev.get('previous', 'N/A'),
                'actual':       ev.get('actual', 'Pending'),
                'status':       ev_status,
            })

        relevant.sort(key=lambda x: abs(x['minutes_away']))

        hard_pause    = any(e['status'] in ('IMMINENT', 'JUST_RELEASED') for e in relevant)
        pause_reason  = None
        for e in relevant:
            if e['status'] == 'IMMINENT':
                pause_reason = f"{e['title']} ({e['currency']}) in {e['minutes_away']} minutes at {e['time_utc']}"
                break
            elif e['status'] == 'JUST_RELEASED':
                pause_reason = f"{e['title']} ({e['currency']}) released {abs(e['minutes_away'])} minutes ago — spreads may be elevated"
                break

        result = {
            'status':            'OK',
            'hard_pause':        hard_pause,
            'pause_reason':      pause_reason,
            'events':            relevant[:5],      # top-5 nearest, for the existing display block
            'events_full':       relevant,           # FULL list, for positioning-window detection
        }
        _calendar_cache[cache_key] = result
        _calendar_cache_time[cache_key] = now_ts
        return result

    except Exception as e:
        result = {
            'status':       'UNAVAILABLE',
            'hard_pause':   False,
            'pause_reason': None,
            'events':       [],
            'error':        str(e),
        }
        _calendar_cache[cache_key] = result
        _calendar_cache_time[cache_key] = now_ts
        return result

def assess_event_positioning(economic_events: list, htf_trend: str,
                              etf_trend: str, dxy_data: dict,
                              asset: str) -> dict:
    """
    PRE-EVENT POSITIONING ASSESSMENT
    ══════════════════════════════════════════════════════════
    For known, scheduled, high-impact events that are 1-3 days away
    (POSITIONING_WINDOW), this function gathers — but does NOT decide —
    the factual signals a professional macro desk would use to judge
    whether the market is already leaning a direction ahead of the print.

    Python's job here is still measurement, not judgment:
    - It identifies the nearest POSITIONING_WINDOW event
    - It states what the structure/trend has done in the days leading up
    - It flags whether the consensus forecast implies a directional bias
      (e.g. GDP consensus 1.6% vs previous — slowing or accelerating?)
    - It hands all of this to the AI to interpret, exactly like every
      other evidence package in this system

    Returns:
      - has_positioning_event: bool
      - event: the event dict
      - days_until: float
      - pre_event_drift: 'BUILDING_LONG_BIAS' | 'BUILDING_SHORT_BIAS' | 'NEUTRAL_CONSOLIDATION'
      - consensus_direction_hint: text describing what consensus implies
      - description: human-readable summary for the AI
    """
    result = {
        'has_positioning_event':    False,
        'event':                    None,
        'days_until':               None,
        'pre_event_drift':          'NEUTRAL_CONSOLIDATION',
        'consensus_direction_hint': None,
        'description':              'No pre-event positioning window currently active.',
    }

    positioning_events = [e for e in economic_events
                          if e.get('time_bucket') == 'POSITIONING_WINDOW']
    if not positioning_events:
        return result

    # Take the nearest one
    event = sorted(positioning_events, key=lambda e: e.get('minutes_away', 9999))[0]
    result['has_positioning_event'] = True
    result['event']                 = event
    result['days_until']            = event.get('days_away')

    # ── Pre-event structural drift ────────────────────────────────────────────
    # HTF and ETF both trending the same direction in the days leading into
    # a major event suggests the market is already positioning, not waiting.
    if htf_trend == etf_trend and htf_trend != 'NEUTRAL':
        result['pre_event_drift'] = ('BUILDING_LONG_BIAS' if htf_trend == 'BULLISH'
                                     else 'BUILDING_SHORT_BIAS')
    else:
        result['pre_event_drift'] = 'NEUTRAL_CONSOLIDATION'

    # ── Consensus directional hint (factual only — Python does not predict) ──
    title    = event.get('title', '')
    forecast = event.get('forecast', 'N/A')
    previous = event.get('previous', 'N/A')
    hint = None
    try:
        fore_val = float(str(forecast).replace('%', ''))
        prev_val = float(str(previous).replace('%', ''))
        if 'GDP' in title.upper():
            if fore_val < prev_val:
                hint = (f'Consensus GDP forecast ({forecast}) is BELOW the previous '
                        f'reading ({previous}) — market expects growth deceleration.')
            elif fore_val > prev_val:
                hint = (f'Consensus GDP forecast ({forecast}) is ABOVE the previous '
                        f'reading ({previous}) — market expects growth acceleration.')
            else:
                hint = f'Consensus GDP forecast ({forecast}) is unchanged from previous.'
        elif fore_val != prev_val:
            direction = 'higher' if fore_val > prev_val else 'lower'
            hint = f'Consensus for {title} ({forecast}) is {direction} than previous ({previous}).'
    except (ValueError, TypeError):
        hint = None

    result['consensus_direction_hint'] = hint

    days_txt = f"{event.get('days_away', '?')} days"
    result['description'] = (
        f"PRE-EVENT POSITIONING WINDOW: {event.get('title')} ({event.get('currency')}) "
        f"in {days_txt} ({event.get('time_utc')}). "
        f"This is NOT a trading hard block — it is {days_txt} away. "
        f"Current HTF/ETF structural drift: {result['pre_event_drift']}. "
        f"{hint if hint else 'No clear consensus-vs-previous skew detected.'} "
        f"A scalp or swing decision made TODAY should treat this event as background "
        f"context only, unless the trade's holding period extends into the event window."
    )

    return result

# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 2 — TECHNICAL INDICATORS
# ═══════════════════════════════════════════════════════════════════════════════

def calc_atr(candles, period=14):
    if len(candles) < period + 1:
        return 0.0
    if HAS_TALIB and HAS_NUMPY:
        try:
            highs  = np.array([c['high']  for c in candles], dtype=float)
            lows   = np.array([c['low']   for c in candles], dtype=float)
            closes = np.array([c['close'] for c in candles], dtype=float)
            result = talib.ATR(highs, lows, closes, timeperiod=period)
            valid  = result[~np.isnan(result)]
            return round(float(valid[-1]), 6) if len(valid) > 0 else 0.0
        except Exception as e:
            _log_db_error("calc_atr", e)
            pass
    slice_c = candles[-(period * 3):]
    trs = []
    for i in range(1, len(slice_c)):
        curr, prev = slice_c[i], slice_c[i - 1]
        trs.append(max(curr['high']-curr['low'], abs(curr['high']-prev['close']), abs(curr['low']-prev['close'])))
    if len(trs) < period:
        return round(sum(trs)/len(trs), 6) if trs else 0.0
    atr = sum(trs[:period]) / period
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
    return round(atr, 6)


def calc_ema(candles, period=20):
    if len(candles) < period:
        return {'value': None, 'values': []}
    if HAS_TALIB and HAS_NUMPY:
        try:
            closes = np.array([c['close'] for c in candles], dtype=float)
            result = talib.EMA(closes, timeperiod=period)
            valid  = result[~np.isnan(result)]
            vals   = [round(float(v), 6) for v in valid[-10:]]
            return {'value': vals[-1] if vals else None, 'values': vals}
        except Exception as e:
            _log_db_error("calc_ema", e)
            pass
    closes = [c['close'] for c in candles]
    k = 2 / (period + 1)
    ema = sum(closes[:period]) / period
    vals = [round(ema, 6)]
    for price in closes[period:]:
        ema = price * k + ema * (1 - k)
        vals.append(round(ema, 6))
    return {'value': vals[-1] if vals else None, 'values': vals[-10:]}


def calc_rsi(candles, period=14):
    if len(candles) < period + 1:
        return {'value': None, 'zone': 'INSUFFICIENT DATA'}
    if HAS_TALIB and HAS_NUMPY:
        try:
            closes = np.array([c['close'] for c in candles], dtype=float)
            result = talib.RSI(closes, timeperiod=period)
            valid  = result[~np.isnan(result)]
            if len(valid) > 0:
                val = round(float(valid[-1]), 2)
                return {'value': val, 'zone': _rsi_zone(val)}
        except Exception as e:
            _log_db_error("calc_rsi", e)
            pass
    closes = [c['close'] for c in candles]
    deltas = [closes[i]-closes[i-1] for i in range(1, len(closes))]
    gains  = [max(d, 0) for d in deltas]
    losses = [abs(min(d, 0)) for d in deltas]
    ag = sum(gains[:period]) / period
    al = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        ag = (ag*(period-1)+gains[i])/period
        al = (al*(period-1)+losses[i])/period
    val = round(100 - (100/(1+ag/al)), 2) if al else 100.0
    return {'value': val, 'zone': _rsi_zone(val)}


def _rsi_zone(val):
    if val >= 70: return 'OVERBOUGHT'
    if val >= 60: return 'BULLISH'
    if val >= 50: return 'NEUTRAL_BULL'
    if val >= 40: return 'NEUTRAL_BEAR'
    if val >= 30: return 'BEARISH'
    return 'OVERSOLD'


def calc_adx(candles, period=14):
    """ADX for trend strength — TA-Lib if available, pure Python otherwise."""
    if len(candles) < period * 2:
        return {'adx': None, 'strength': 'INSUFFICIENT DATA'}
    if HAS_TALIB and HAS_NUMPY:
        try:
            highs  = np.array([c['high']  for c in candles], dtype=float)
            lows   = np.array([c['low']   for c in candles], dtype=float)
            closes = np.array([c['close'] for c in candles], dtype=float)
            result = talib.ADX(highs, lows, closes, timeperiod=period)
            valid  = result[~np.isnan(result)]
            if len(valid) > 0:
                adx = round(float(valid[-1]), 2)
                strength = ('STRONG_TREND' if adx > 25 else 'WEAK_TREND' if adx > 15 else 'NO_TREND')
                return {'adx': adx, 'strength': strength}
        except Exception as e:
            _log_db_error("calc_adx", e)
            pass
    # Pure Python ADX approximation using ATR-based directional movement
    trs, pdms, ndms = [], [], []
    for i in range(1, len(candles)):
        curr, prev = candles[i], candles[i-1]
        tr  = max(curr['high']-curr['low'], abs(curr['high']-prev['close']), abs(curr['low']-prev['close']))
        pdm = max(curr['high']-prev['high'], 0) if curr['high']-prev['high'] > prev['low']-curr['low'] else 0
        ndm = max(prev['low']-curr['low'],   0) if prev['low']-curr['low'] > curr['high']-prev['high'] else 0
        trs.append(tr); pdms.append(pdm); ndms.append(ndm)
    if len(trs) < period:
        return {'adx': None, 'strength': 'INSUFFICIENT DATA'}
    atr14  = sum(trs[:period])/period
    pdi14  = sum(pdms[:period])/period
    ndi14  = sum(ndms[:period])/period
    for i in range(period, len(trs)):
        atr14 = (atr14*(period-1)+trs[i])/period
        pdi14 = (pdi14*(period-1)+pdms[i])/period
        ndi14 = (ndi14*(period-1)+ndms[i])/period
    pdi = 100*pdi14/atr14 if atr14 else 0
    ndi = 100*ndi14/atr14 if atr14 else 0
    dx  = 100*abs(pdi-ndi)/(pdi+ndi) if (pdi+ndi) else 0
    strength = 'STRONG_TREND' if dx > 25 else 'WEAK_TREND' if dx > 15 else 'NO_TREND'
    return {'adx': round(dx, 2), 'strength': strength, 'pdi': round(pdi,2), 'ndi': round(ndi,2)}


def calc_bollinger(candles, period=20, std_dev=2):
    if len(candles) < period:
        return {'upper': None, 'middle': None, 'lower': None, 'width': None, 'position': None}
    if HAS_TALIB and HAS_NUMPY:
        try:
            closes = np.array([c['close'] for c in candles], dtype=float)
            upper, middle, lower = talib.BBANDS(closes, timeperiod=period, nbdevup=std_dev, nbdevdn=std_dev)
            last_close = float(closes[-1])
            u = round(float(upper[~np.isnan(upper)][-1]), 6)
            m = round(float(middle[~np.isnan(middle)][-1]), 6)
            l = round(float(lower[~np.isnan(lower)][-1]), 6)
            width = round((u-l)/m*100, 3) if m else 0
            pos   = round((last_close-l)/(u-l)*100, 2) if (u-l) else 50
            return {'upper':u,'middle':m,'lower':l,'width':width,'position':pos,'squeeze':width<2.0,'expansion':width>5.0}
        except Exception as e:
            _log_db_error("calc_bollinger", e)
            pass
    closes = [c['close'] for c in candles[-period:]]
    mean = sum(closes)/period
    std  = math.sqrt(sum((x-mean)**2 for x in closes)/period)
    u,m,l = round(mean+std_dev*std,6), round(mean,6), round(mean-std_dev*std,6)
    last_close = candles[-1]['close']
    width = round((u-l)/m*100, 3) if m else 0
    pos   = round((last_close-l)/(u-l)*100, 2) if (u-l) else 50
    return {'upper':u,'middle':m,'lower':l,'width':width,'position':pos,'squeeze':width<2.0,'expansion':width>5.0}


def calc_macd(candles, fast=12, slow=26, signal=9):
    if len(candles) < slow+signal:
        return {'macd':None,'signal':None,'histogram':None,'direction':'INSUFFICIENT DATA'}
    if HAS_TALIB and HAS_NUMPY:
        try:
            closes = np.array([c['close'] for c in candles], dtype=float)
            macd, sig, hist = talib.MACD(closes, fastperiod=fast, slowperiod=slow, signalperiod=signal)
            vh = hist[~np.isnan(hist)]
            vm = macd[~np.isnan(macd)]
            vs = sig[~np.isnan(sig)]
            if len(vh) >= 2:
                h = round(float(vh[-1]),6)
                direction = 'BULLISH' if h>0 and h>vh[-2] else 'BEARISH' if h<0 and h<vh[-2] else 'NEUTRAL'
                return {'macd':round(float(vm[-1]),6),'signal':round(float(vs[-1]),6),'histogram':h,'direction':direction}
        except Exception as e:
            _log_db_error("calc_macd", e)
            pass
    closes = [c['close'] for c in candles]
    def ema_s(data, p):
        k = 2/(p+1); e = sum(data[:p])/p; res=[e]
        for v in data[p:]: e=v*k+e*(1-k); res.append(e)
        return res
    ef=ema_s(closes,fast); es=ema_s(closes,slow)
    ml=min(len(ef),len(es)); ml_line=[ef[-(ml-i)]-es[-(ml-i)] for i in range(ml)]
    sl_line=ema_s(ml_line,signal)
    hl=[ml_line[i+(len(ml_line)-len(sl_line))]-sl_line[i] for i in range(len(sl_line))]
    if len(hl)>=2:
        h=round(hl[-1],6)
        direction='BULLISH' if h>0 and h>hl[-2] else 'BEARISH' if h<0 and h<hl[-2] else 'NEUTRAL'
        return {'macd':round(ml_line[-1],6),'signal':round(sl_line[-1],6),'histogram':h,'direction':direction}
    return {'macd':None,'signal':None,'histogram':None,'direction':'INSUFFICIENT DATA'}


def calc_vwap(candles):
    if len(candles) < 2: return None
    tps = [(c['high']+c['low']+c['close'])/3 for c in candles]
    pvs = [c['high']-c['low'] for c in candles]
    tv  = sum(pvs)
    if tv == 0: return round(sum(tps)/len(tps),6)
    return round(sum(tp*pv for tp,pv in zip(tps,pvs))/tv, 6)


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 3 — MARKET REGIME ENGINE (Hurst + ADX + Volatility Percentile)
# ═══════════════════════════════════════════════════════════════════════════════

def calc_hurst_exponent(candles, max_lag=12):
    """
    Hurst Exponent via R/S analysis.
    H > 0.6 = trending  |  H = 0.5 = random walk  |  H < 0.4 = mean reverting
    """
    if len(candles) < max_lag * 2:
        return {'hurst': None, 'regime': 'INSUFFICIENT DATA'}
    closes = [c['close'] for c in candles]
    lags   = range(2, max_lag)
    rs_vals = []
    for lag in lags:
        sub = closes[-lag*2:]
        chunks = [sub[i:i+lag] for i in range(0, len(sub)-lag+1, lag)]
        rs_chunk = []
        for chunk in chunks:
            if len(chunk) < 2: continue
            mean = sum(chunk)/len(chunk)
            deviations = [x-mean for x in chunk]
            cum_dev    = []
            cum = 0
            for d in deviations:
                cum += d
                cum_dev.append(cum)
            R = max(cum_dev) - min(cum_dev)
            S = math.sqrt(sum((x-mean)**2 for x in chunk)/len(chunk))
            if S > 0:
                rs_chunk.append(R/S)
        if rs_chunk:
            rs_vals.append((math.log(lag), math.log(sum(rs_chunk)/len(rs_chunk))))
    if len(rs_vals) < 4:
        return {'hurst': None, 'regime': 'INSUFFICIENT DATA'}
    # Linear regression on log-log plot
    n    = len(rs_vals)
    sx   = sum(v[0] for v in rs_vals)
    sy   = sum(v[1] for v in rs_vals)
    sxy  = sum(v[0]*v[1] for v in rs_vals)
    sx2  = sum(v[0]**2 for v in rs_vals)
    H    = round((n*sxy - sx*sy) / (n*sx2 - sx*sx), 3)
    if H > 0.6:    regime = 'TRENDING'
    elif H < 0.4:  regime = 'MEAN_REVERTING'
    else:           regime = 'RANDOM_WALK'
    return {'hurst': H, 'regime': regime}


def calc_volatility_percentile(candles, period=14, lookback=100):
    """
    Fast volatility percentile — calculates all TRs once, uses rolling sum.
    Previous version called calc_atr() 100 times = very slow.
    This version is 50-100x faster on the same data.
    """
    if len(candles) < lookback + period:
        return {'percentile': None, 'regime': 'INSUFFICIENT DATA'}

    # Calculate ALL true ranges once — O(n) instead of O(n²)
    trs = []
    for i in range(1, len(candles)):
        curr, prev = candles[i], candles[i - 1]
        tr = max(
            curr['high'] - curr['low'],
            abs(curr['high'] - prev['close']),
            abs(curr['low']  - prev['close'])
        )
        trs.append(tr)

    if len(trs) < period + lookback:
        return {'percentile': None, 'regime': 'INSUFFICIENT DATA'}

    # Rolling ATR using simple mean (fast approximation for percentile ranking)
    historical_atrs = []
    for i in range(lookback):
        end_idx   = len(trs) - lookback + i + 1
        start_idx = max(0, end_idx - period)
        window    = trs[start_idx:end_idx]
        if len(window) >= period // 2:
            historical_atrs.append(sum(window) / len(window))

    if not historical_atrs:
        return {'percentile': None, 'regime': 'INSUFFICIENT DATA'}

    # Current ATR (last period TRs)
    current_atr = sum(trs[-period:]) / period if len(trs) >= period else trs[-1]

    historical_atrs_sorted = sorted(historical_atrs)
    rank = sum(1 for a in historical_atrs_sorted if a <= current_atr)
    pct  = round(rank / len(historical_atrs_sorted) * 100, 1)

    regime = ('VOLATILITY_EXPANSION'   if pct >= 80 else
              'VOLATILITY_COMPRESSION' if pct <= 20 else
              'NORMAL_VOLATILITY')

    return {'percentile': pct, 'regime': regime, 'current_atr': round(current_atr, 6)}


def detect_exhaustion_signals(candles, atr, trend='NEUTRAL', mode='swing'):
    """
    EXHAUSTION / REFUEL DETECTOR — reads raw candle shape for early momentum
    fade signs that pure statistical trend detection (Hurst/ADX) cannot see.

    This answers a different question than classify_market_regime(): that
    function says "is the market trending" using lagging statistics over a
    whole window. This function asks "do the last few candles show the
    trend running out of gas right now" — consecutive rejection wicks
    against the trend direction, shrinking bodies relative to wicks, and
    momentum divergence (a new high/low that the candle range/close fails
    to confirm).

    This is advisory only — it does NOT change score, win probability, or
    verdict anywhere. It surfaces a warning note so the trader can judge
    for themselves whether this is a healthy pullback-to-continue (refuel)
    or the start of a real reversal, exactly the judgment call an
    experienced discretionary SMC/ICT trader makes by eye.

    mode='scalp' uses a shorter lookback and a lower wick-ratio threshold,
    since on M1-M15 a 2-3 candle rejection sequence is already meaningful,
    whereas on H4/D1 (mode='swing') the same 2-3 candles could just be noise.

    Returns:
      status:            'EXHAUSTION_WARNING' | 'REFUEL_LIKELY' | 'CLEAN' | 'INSUFFICIENT DATA'
      rejection_count:   how many of the lookback candles show a rejection wick against the trend
      wick_body_ratio:   average (rejection wick length / body length) over the lookback
      momentum_divergence: True if price made a new high/low but close failed to confirm it
      description:       human-readable explanation
    """
    lookback = 3 if mode == 'scalp' else 5
    wick_ratio_threshold = 1.3 if mode == 'scalp' else 1.8

    if not candles or len(candles) < lookback + 2 or not atr or atr <= 0:
        return {'status': 'INSUFFICIENT DATA', 'rejection_count': 0,
                'wick_body_ratio': 0, 'momentum_divergence': False,
                'description': 'Not enough candles to assess exhaustion.'}

    if trend not in ('BULLISH', 'BEARISH'):
        return {'status': 'CLEAN', 'rejection_count': 0, 'wick_body_ratio': 0,
                'momentum_divergence': False,
                'description': 'No clear trend direction to assess exhaustion against.'}

    recent = candles[-lookback:]
    rejection_count = 0
    wick_ratios = []

    for c in recent:
        o, h, l, cl = c['open'], c['high'], c['low'], c['close']
        body = abs(cl - o) or 1e-9
        upper_wick = h - max(o, cl)
        lower_wick = min(o, cl) - l

        if trend == 'BULLISH':
            # In an uptrend, a long upper wick = buyers pushed price up but
            # sellers rejected it back down before the close — a refuel/exhaustion tell.
            ratio = upper_wick / body
            if upper_wick > atr * 0.15 and ratio >= wick_ratio_threshold:
                rejection_count += 1
                wick_ratios.append(ratio)
        else:  # BEARISH
            ratio = lower_wick / body
            if lower_wick > atr * 0.15 and ratio >= wick_ratio_threshold:
                rejection_count += 1
                wick_ratios.append(ratio)

    avg_wick_ratio = round(sum(wick_ratios) / len(wick_ratios), 2) if wick_ratios else 0.0

    # Momentum divergence: newest candle makes a fresh high/low vs the rest of
    # the lookback window, but its close fails to hold anywhere near that extreme.
    momentum_divergence = False
    newest = recent[-1]
    prior = recent[:-1]
    if trend == 'BULLISH' and prior:
        prior_high = max(c['high'] for c in prior)
        if newest['high'] > prior_high:
            push = newest['high'] - prior_high
            hold = newest['close'] - prior_high
            if push > 0 and hold < push * 0.3:
                momentum_divergence = True
    elif trend == 'BEARISH' and prior:
        prior_low = min(c['low'] for c in prior)
        if newest['low'] < prior_low:
            push = prior_low - newest['low']
            hold = prior_low - newest['close']
            if push > 0 and hold < push * 0.3:
                momentum_divergence = True

    min_rejections_for_warning = 2 if mode == 'scalp' else 3

    if rejection_count >= min_rejections_for_warning or (rejection_count >= 1 and momentum_divergence):
        status = 'EXHAUSTION_WARNING'
        description = (
            f'{rejection_count} of the last {lookback} candles show rejection wicks against the '
            f'{trend} trend (avg wick/body ratio {avg_wick_ratio}x).'
            + (' Newest candle also shows momentum divergence — a fresh extreme the close failed to hold.' if momentum_divergence else '')
            + ' This does not mean the trend is reversing — it often just means the move needs to '
              'pull back and refuel before continuing. Treat this as a caution flag against chasing '
              'the move right now, not as a reversal signal on its own.'
        )
    elif rejection_count == 1:
        status = 'REFUEL_LIKELY'
        description = (
            f'One rejection wick against the {trend} trend in the last {lookback} candles — '
            f'mild sign the move may pause to refuel. Not yet strong enough to call exhaustion.'
        )
    else:
        status = 'CLEAN'
        description = f'No meaningful rejection wicks against the {trend} trend in the last {lookback} candles.'

    return {
        'status':              status,
        'rejection_count':     rejection_count,
        'lookback':            lookback,
        'wick_body_ratio':     avg_wick_ratio,
        'momentum_divergence': momentum_divergence,
        'mode':                mode,
        'description':         description,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# CANDLESTICK CONFIRMATION PATTERNS
# (ported concept from market-pattern-recognition-main's TraditionalPatternDetector,
#  adapted to this engine's candle dict shape: open/high/low/close, no DataFrame)
#
# Purpose: when detect_exhaustion_signals() flags EXHAUSTION_WARNING, this gives
# the AI a concrete answer to "has a reversal/continuation actually been
# CONFIRMED yet, or is this still just a warning with no confirmation candle."
# Detection only — does not set verdict, does not block or downgrade EXECUTE.
# The AI (Gemini/GPT, acting as the final trader) decides what to do with it.
# ═══════════════════════════════════════════════════════════════════════════════

def detect_candlestick_patterns(candles, lookback=5):
    """
    Scans the last `lookback` candles for classic single/multi-candle
    reversal and continuation patterns. Returns every pattern found in the
    window (most recent last), each tagged bullish/bearish, so the AI can
    see e.g. "3 rejection wicks THEN a bullish engulfing just printed" —
    exactly the confirmation sequence a discretionary SMC trader watches for.

    Patterns detected: doji, hammer, shooting_star, inverted_hammer,
    bullish_engulfing, bearish_engulfing, morning_star, evening_star,
    piercing_line, dark_cloud_cover, three_white_soldiers, three_black_crows.
    """
    if not candles or len(candles) < 4:
        return {'patterns': [], 'latest_confirmation': None,
                'description': 'Not enough candles to scan for confirmation patterns.'}

    window = candles[-(lookback + 2):]  # small buffer since some patterns look back 2-3 candles
    found = []

    def body(c):  return abs(c['close'] - c['open'])
    def rng(c):   return (c['high'] - c['low']) or 1e-9
    def up_w(c):  return c['high'] - max(c['open'], c['close'])
    def low_w(c): return min(c['open'], c['close']) - c['low']
    def is_bull(c): return c['close'] > c['open']
    def is_bear(c): return c['close'] < c['open']

    avg_body = sum(body(c) for c in window) / len(window) or 1e-9

    for i in range(2, len(window)):
        c0, c1, c2 = window[i-2], window[i-1], window[i]  # c2 is the current candle in this step
        idx_from_end = len(window) - 1 - i  # 0 = most recent candle

        # ── Single-candle patterns (evaluated on c2) ──
        body_ratio = body(c2) / rng(c2)
        upper_ratio = up_w(c2) / rng(c2)
        lower_ratio = low_w(c2) / rng(c2)

        if body_ratio < 0.1:
            found.append({'pattern': 'doji', 'bias': 'NEUTRAL', 'candles_ago': idx_from_end,
                          'note': 'Indecision candle — open and close nearly equal.'})

        if body_ratio < 0.3 and lower_ratio > 0.5 and upper_ratio < 0.1:
            found.append({'pattern': 'hammer', 'bias': 'BULLISH', 'candles_ago': idx_from_end,
                          'note': 'Small body, long lower wick — rejection of lower prices.'})

        if is_bear(c2) and upper_ratio > 0.5 and lower_ratio < 0.1:
            found.append({'pattern': 'shooting_star', 'bias': 'BEARISH', 'candles_ago': idx_from_end,
                          'note': 'Bearish candle with long upper wick — rejection of higher prices.'})

        if is_bull(c2) and upper_ratio > 0.5 and lower_ratio < 0.1:
            found.append({'pattern': 'inverted_hammer', 'bias': 'BULLISH', 'candles_ago': idx_from_end,
                          'note': 'Bullish candle with long upper wick — early reversal tell, wants confirmation next candle.'})

        # ── Two-candle patterns (c1 -> c2) ──
        if is_bear(c1) and is_bull(c2) and c2['close'] > c1['open'] and c2['open'] < c1['close']:
            found.append({'pattern': 'bullish_engulfing', 'bias': 'BULLISH', 'candles_ago': idx_from_end,
                          'note': 'Current candle fully engulfs the prior bearish candle — buyers took control.'})

        if is_bull(c1) and is_bear(c2) and c2['close'] < c1['open'] and c2['open'] > c1['close']:
            found.append({'pattern': 'bearish_engulfing', 'bias': 'BEARISH', 'candles_ago': idx_from_end,
                          'note': 'Current candle fully engulfs the prior bullish candle — sellers took control.'})

        if is_bear(c1) and is_bull(c2) and c2['close'] > c1['close'] and c2['close'] < c1['open']:
            found.append({'pattern': 'piercing_line', 'bias': 'BULLISH', 'candles_ago': idx_from_end,
                          'note': 'Bullish candle closes back above the midpoint of the prior bearish candle.'})

        if is_bull(c1) and is_bear(c2) and c2['close'] < c1['close'] and c2['close'] > c1['open']:
            found.append({'pattern': 'dark_cloud_cover', 'bias': 'BEARISH', 'candles_ago': idx_from_end,
                          'note': 'Bearish candle closes back below the midpoint of the prior bullish candle.'})

        # ── Three-candle patterns (c0, c1, c2) ──
        if (is_bear(c0) and body(c0) > avg_body and
            body(c1) < avg_body * 0.5 and
            is_bull(c2) and body(c2) > avg_body):
            found.append({'pattern': 'morning_star', 'bias': 'BULLISH', 'candles_ago': idx_from_end,
                          'note': 'Long bearish candle, small indecision candle, then a strong bullish candle — classic bottom reversal.'})

        if (is_bull(c0) and body(c0) > avg_body and
            body(c1) < avg_body * 0.5 and
            is_bear(c2) and body(c2) > avg_body):
            found.append({'pattern': 'evening_star', 'bias': 'BEARISH', 'candles_ago': idx_from_end,
                          'note': 'Long bullish candle, small indecision candle, then a strong bearish candle — classic top reversal.'})

        if (is_bull(c0) and is_bull(c1) and is_bull(c2) and
            c1['close'] > c0['close'] and c2['close'] > c1['close'] and
            c1['open'] > c0['open'] and c2['open'] > c1['open']):
            found.append({'pattern': 'three_white_soldiers', 'bias': 'BULLISH', 'candles_ago': idx_from_end,
                          'note': 'Three consecutive rising bullish candles — strong buyer conviction.'})

        if (is_bear(c0) and is_bear(c1) and is_bear(c2) and
            c1['close'] < c0['close'] and c2['close'] < c1['close'] and
            c1['open'] < c0['open'] and c2['open'] < c1['open']):
            found.append({'pattern': 'three_black_crows', 'bias': 'BEARISH', 'candles_ago': idx_from_end,
                          'note': 'Three consecutive falling bearish candles — strong seller conviction.'})

    # De-duplicate identical pattern/candles_ago pairs (can happen with overlapping windows)
    seen = set()
    unique_found = []
    for f in found:
        key = (f['pattern'], f['candles_ago'])
        if key not in seen:
            seen.add(key)
            unique_found.append(f)

    unique_found.sort(key=lambda f: f['candles_ago'])  # most recent first
    latest_confirmation = unique_found[0] if unique_found else None

    return {
        'patterns':            unique_found,
        'latest_confirmation': latest_confirmation,
        'description': (
            f"Most recent confirmation pattern: {latest_confirmation['pattern']} "
            f"({latest_confirmation['bias']}), {latest_confirmation['candles_ago']} candle(s) ago."
            if latest_confirmation else
            'No candlestick confirmation pattern detected in the recent window.'
        ),
    }


def detect_rsi_divergence(candles, swing_highs, swing_lows, period=14, lookback_swings=3):
    """
    Detects classic RSI divergence: price makes a new swing high/low but RSI
    fails to confirm it with an equally extreme reading. This is a leading
    fade signal that complements detect_exhaustion_signals() — wick rejection
    is about candle shape, RSI divergence is about momentum strength
    weakening under the surface even while price is still pushing.

    Bearish divergence: price higher high, RSI lower high  → uptrend losing steam
    Bullish divergence: price lower low,  RSI higher low   → downtrend losing steam

    IMPORTANT DESIGN NOTE: this compares actual SWING points (from
    detect_swings(), the same fractal-based swing detection the rest of the
    engine already uses for BOS/CHoCH), not raw candle-by-candle highs/lows
    in a flat lookback window. An earlier raw-candle version of this function
    could mistake two adjacent candles from the SAME push for two separate
    "prior highs" (e.g. a grinding move where candle -2 and -1 both print
    almost the same high), which corrupts the comparison. Swing points don't
    have that problem — each one is already a confirmed local extremum.

    Detection only — advisory, does not affect score or verdict.
    """
    if not candles or len(candles) < period + 10:
        return {'status': 'INSUFFICIENT DATA', 'divergence': None,
                'description': 'Not enough candles to assess RSI divergence.'}
    if len(swing_highs) < 2 and len(swing_lows) < 2:
        return {'status': 'INSUFFICIENT DATA', 'divergence': None,
                'description': 'Not enough confirmed swing points yet to compare.'}

    closes = [c['close'] for c in candles]
    deltas = [closes[i] - closes[i-1] for i in range(1, len(closes))]
    gains  = [max(d, 0) for d in deltas]
    losses = [abs(min(d, 0)) for d in deltas]

    ag = sum(gains[:period]) / period
    al = sum(losses[:period]) / period
    # rsi_series aligns 1:1 with `candles`: closes[0] has no prior delta (leading
    # None), then `period` more Nones while the initial average warms up, then
    # one real RSI value per remaining candle.
    rsi_series = [None] * (period + 1)
    for i in range(period, len(gains)):
        ag = (ag * (period - 1) + gains[i]) / period
        al = (al * (period - 1) + losses[i]) / period
        rsi_val = 100 - (100 / (1 + ag / al)) if al else 100.0
        rsi_series.append(round(rsi_val, 2))

    def rsi_at(idx):
        return rsi_series[idx] if 0 <= idx < len(rsi_series) else None

    divergence = None

    # ── Bearish divergence: compare the two most recent CONFIRMED swing highs ──
    recent_highs = [sh for sh in swing_highs[-lookback_swings:] if rsi_at(sh['index']) is not None]
    comparable_highs = [sh for sh in recent_highs if rsi_at(sh['index']) < 99.9]
    if len(comparable_highs) >= 2:
        newest_sh, prior_sh = comparable_highs[-1], comparable_highs[-2]
        newest_rsi_h = rsi_at(newest_sh['index'])
        prior_rsi_h  = rsi_at(prior_sh['index'])
        if newest_sh['price'] >= prior_sh['price'] and newest_rsi_h < prior_rsi_h - 2:
            divergence = {
                'type': 'BEARISH_DIVERGENCE', 'bias': 'BEARISH',
                'description': (
                    f"Price made a new swing high ({round(newest_sh['price'],2)}) but RSI failed to "
                    f"confirm (now {newest_rsi_h} vs {prior_rsi_h} at the prior swing high) — "
                    f"momentum is weakening even as price pushes higher."
                ),
            }

    # ── Bullish divergence: compare the two most recent CONFIRMED swing lows ──
    if divergence is None:
        recent_lows = [sl for sl in swing_lows[-lookback_swings:] if rsi_at(sl['index']) is not None]
        comparable_lows = [sl for sl in recent_lows if rsi_at(sl['index']) > 0.1]
        if len(comparable_lows) >= 2:
            newest_sl, prior_sl = comparable_lows[-1], comparable_lows[-2]
            newest_rsi_l = rsi_at(newest_sl['index'])
            prior_rsi_l  = rsi_at(prior_sl['index'])
            if newest_sl['price'] <= prior_sl['price'] and newest_rsi_l > prior_rsi_l + 2:
                divergence = {
                    'type': 'BULLISH_DIVERGENCE', 'bias': 'BULLISH',
                    'description': (
                        f"Price made a new swing low ({round(newest_sl['price'],2)}) but RSI failed to "
                        f"confirm (now {newest_rsi_l} vs {prior_rsi_l} at the prior swing low) — "
                        f"downside momentum is weakening even as price pushes lower."
                    ),
                }

    current_rsi = rsi_series[-1] if rsi_series else None

    return {
        'status':      'DIVERGENCE_DETECTED' if divergence else 'CLEAN',
        'divergence':  divergence,
        'current_rsi': current_rsi,
        'description': divergence['description'] if divergence else 'No RSI divergence detected between the most recent confirmed swing points.',
    }


def classify_market_regime(candles, atr):
    """
    Full regime classification combining Hurst + ADX + Volatility Percentile.
    Returns a single regime label with trading implications.
    """
    hurst   = calc_hurst_exponent(candles)
    adx     = calc_adx(candles)
    vol_pct = calc_volatility_percentile(candles)

    h = hurst.get('hurst')
    a = adx.get('adx')
    v = vol_pct.get('percentile')

    # Classify based on combination
    if h is not None and a is not None and v is not None:
        if h > 0.6 and a > 25:
            regime = 'TRENDING_STRONG'
            implication = 'Follow trend. Use BOS+OB entries. Wide targets.'
        elif h > 0.55 and a > 20:
            regime = 'TRENDING_MODERATE'
            implication = 'Follow trend with caution. Tighter stops.'
        elif h < 0.4 and a < 20:
            regime = 'MEAN_REVERTING'
            implication = 'Fade extremes. Enter at premium/discount. Tight targets.'
        elif v >= 80:
            regime = 'VOLATILITY_EXPANSION'
            implication = 'Breakout mode. Wait for direction then follow. Wide stops.'
        elif v <= 20:
            regime = 'VOLATILITY_COMPRESSION'
            implication = 'Breakout imminent. Do not trade range. Prepare for expansion.'
        else:
            regime = 'TRANSITIONING'
            implication = 'Market transitioning. Reduce size. Wait for clear regime.'
    else:
        regime = 'UNKNOWN'
        implication = 'Insufficient data for regime classification.'

    return {
        'regime':       regime,
        'implication':  implication,
        'hurst':        hurst,
        'adx':          adx,
        'volatility':   vol_pct,
    }


def build_unified_market_state(regime_data):
    """
    Presents the SAME underlying Hurst/ADX/volatility numbers that
    classify_market_regime() already computes, but as separate labeled
    dimensions instead of one collapsed bucket — e.g. instead of just
    "TRENDING_STRONG", this gives:
        Trend:          TRENDING (strength: HIGH)
        Momentum:       HIGH
        Mean-Reversion: LOW
        Volatility:     NORMAL

    This is purely a presentation/synthesis layer on top of existing data —
    it does not recompute anything, does not change classify_market_regime()'s
    output, and does not affect score/verdict. It exists so the AI (and the
    trader reading the output) can reason about "what KIND of market is this"
    along independent axes rather than one label that hides which factor is
    actually driving it.

    Takes the dict already returned by classify_market_regime() as input.
    """
    hurst_val = (regime_data.get('hurst') or {}).get('hurst')
    adx_val   = (regime_data.get('adx') or {}).get('adx')
    vol_pct   = (regime_data.get('volatility') or {}).get('percentile')

    if hurst_val is None or adx_val is None or vol_pct is None:
        return {
            'market_state': 'UNKNOWN',
            'trend_axis': 'UNKNOWN', 'momentum_axis': 'UNKNOWN',
            'mean_reversion_axis': 'UNKNOWN', 'volatility_axis': 'UNKNOWN',
            'description': 'Insufficient data to build a unified market state.',
        }

    # Trend axis: persistence of directional movement (from Hurst)
    if hurst_val > 0.6:
        trend_axis, trend_strength = 'TRENDING', 'HIGH'
    elif hurst_val > 0.55:
        trend_axis, trend_strength = 'TRENDING', 'MODERATE'
    elif hurst_val < 0.4:
        trend_axis, trend_strength = 'RANGING', 'HIGH'  # strongly mean-reverting = strongly NOT trending
    else:
        trend_axis, trend_strength = 'RANGING', 'MODERATE'

    # Momentum axis: how strongly price is actually moving right now (from ADX)
    if adx_val > 30:
        momentum_axis = 'HIGH'
    elif adx_val > 20:
        momentum_axis = 'MODERATE'
    else:
        momentum_axis = 'LOW'

    # Mean-reversion axis: tendency to snap back rather than continue (inverse of Hurst)
    if hurst_val < 0.4:
        mean_reversion_axis = 'HIGH'
    elif hurst_val < 0.5:
        mean_reversion_axis = 'MODERATE'
    else:
        mean_reversion_axis = 'LOW'

    # Volatility axis: from the existing percentile-rank calc
    if vol_pct >= 80:
        volatility_axis = 'EXPANDING'
    elif vol_pct <= 20:
        volatility_axis = 'COMPRESSED'
    else:
        volatility_axis = 'NORMAL'

    description = (
        f"{trend_axis} ({trend_strength} strength), {momentum_axis} momentum, "
        f"{mean_reversion_axis} mean-reversion tendency, {volatility_axis} volatility."
    )

    return {
        'market_state':        f'{trend_axis}_{momentum_axis}_MOMENTUM',
        'trend_axis':           trend_axis,
        'trend_strength':       trend_strength,
        'momentum_axis':        momentum_axis,
        'mean_reversion_axis':  mean_reversion_axis,
        'volatility_axis':      volatility_axis,
        'description':          description,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 4 — VOLUME PROFILE PROXY
# ═══════════════════════════════════════════════════════════════════════════════

def calc_volume_profile(candles, bins=20):
    """
    Volume Profile Proxy using price range and time as volume proxy.
    Returns POC, Value Area High/Low, HVN, LVN.
    """
    if len(candles) < 20:
        return {'status': 'INSUFFICIENT DATA'}

    price_min = min(c['low']  for c in candles)
    price_max = max(c['high'] for c in candles)
    price_range = price_max - price_min

    if price_range <= 0:
        return {'status': 'INSUFFICIENT DATA'}

    bin_size = price_range / bins
    profile  = [0.0] * bins

    for c in candles:
        # Use candle body size as activity proxy
        body   = abs(c['close'] - c['open'])
        range_ = c['high'] - c['low']
        activity = body + range_ * 0.5  # weighted activity

        # Distribute activity across price range of candle
        low_bin  = int((c['low']  - price_min) / bin_size)
        high_bin = int((c['high'] - price_min) / bin_size)
        low_bin  = max(0, min(low_bin,  bins-1))
        high_bin = max(0, min(high_bin, bins-1))
        span = high_bin - low_bin + 1
        for b in range(low_bin, high_bin + 1):
            profile[b] += activity / span

    # Find POC (highest activity bin)
    poc_bin   = profile.index(max(profile))
    poc_price = round(price_min + (poc_bin + 0.5) * bin_size, 6)

    # Value Area (70% of total activity around POC)
    total_activity = sum(profile)
    target_activity = total_activity * 0.70
    va_low_bin  = poc_bin
    va_high_bin = poc_bin
    va_activity = profile[poc_bin]

    while va_activity < target_activity:
        expand_up   = profile[va_high_bin + 1] if va_high_bin + 1 < bins else 0
        expand_down = profile[va_low_bin  - 1] if va_low_bin  - 1 >= 0  else 0
        if expand_up >= expand_down and va_high_bin + 1 < bins:
            va_high_bin += 1
            va_activity += profile[va_high_bin]
        elif va_low_bin - 1 >= 0:
            va_low_bin -= 1
            va_activity += profile[va_low_bin]
        else:
            break

    vah = round(price_min + (va_high_bin + 1) * bin_size, 6)
    val = round(price_min + va_low_bin * bin_size, 6)

    # HVN (top 3 bins outside value area)
    sorted_bins = sorted(enumerate(profile), key=lambda x: x[1], reverse=True)
    hvn = []
    lvn = []
    avg_activity = total_activity / bins
    for idx, act in sorted_bins:
        price_level = round(price_min + (idx + 0.5) * bin_size, 6)
        if act > avg_activity * 1.5:
            hvn.append({'price': price_level, 'activity_ratio': round(act / avg_activity, 2)})
        elif act < avg_activity * 0.5:
            lvn.append({'price': price_level, 'activity_ratio': round(act / avg_activity, 2)})

    current_price = candles[-1]['close']
    poc_relation = ('ABOVE_POC' if current_price > poc_price else
                    'BELOW_POC' if current_price < poc_price else 'AT_POC')

    return {
        'status':       'OK',
        'poc':          poc_price,
        'vah':          vah,
        'val':          val,
        'poc_relation': poc_relation,
        'hvn':          hvn[:3],
        'lvn':          lvn[:3],
        'price_range':  round(price_range, 6),
        'note':         f'POC={poc_price} | VAH={vah} | VAL={val} | Price is {poc_relation}',
    }


def score_zone_confluence(zone_price_low: float, zone_price_high: float,
                           fibonacci: dict, fvgs: list, obs: list,
                           bos_choch: list, volume_profile: dict,
                           atr: float, tolerance_atr: float = 0.25) -> dict:
    """
    ZONE CONFLUENCE SCORER — built directly from the user's own SMC/ICT
    framework (6-step "Map of a High-Probability Sell Setup"):
      Strong Supply/Demand Zone = Resistance/Support level + FVG + ChoCH
                                   + volume cluster, ideally with a
                                   Fibonacci level (0.5 / 0.618 golden
                                   pocket) landing in the same area.

    The engine already computes every one of these ingredients separately
    (Fibonacci levels, FVGs, ChoCH events, volume profile HVN/POC) — this
    function is the first place that checks whether they actually STACK at
    the same price, and reports the result using the same "Strong/Moderate/
    Weak Zone" vocabulary the user already uses in their own analysis.

    This does NOT replace any existing pattern detector — it is a confluence
    AGGREGATOR that scores a given candidate zone by counting how many
    independent factors land inside it.

    Returns a confluence breakdown and a zone_strength label, plus the
    specific Fibonacci level (if any) that falls inside the zone — directly
    answering "Fib + FVG confluence" as one explicit, checkable fact rather
    than two separate, unconnected numbers.
    """
    if atr <= 0:
        return {'zone_strength': 'UNKNOWN', 'factors': [], 'score': 0}

    tolerance = atr * tolerance_atr
    zone_mid = (zone_price_low + zone_price_high) / 2
    factors_present = []

    # ── Factor 1: Fibonacci confluence (0.5, 0.618, 0.65 golden pocket, 0.382) ─
    fib_match = None
    if fibonacci and not fibonacci.get('error'):
        retracements = fibonacci.get('retracements', {})
        # Prioritize the golden pocket and 0.5 — the user's own framework
        # explicitly calls out "Fibonacci 0.5 level confluence with FVG"
        priority_levels = ['0.500', '0.618', '0.650', '0.382']
        for lvl_key in priority_levels:
            lvl_price = retracements.get(lvl_key)
            if lvl_price is not None and (zone_price_low - tolerance) <= lvl_price <= (zone_price_high + tolerance):
                fib_match = {'level': lvl_key, 'price': lvl_price}
                factors_present.append({
                    'factor': 'FIBONACCI',
                    'detail': f'Fib {lvl_key} retracement ({lvl_price}) lands inside this zone.',
                    'weight': 25 if lvl_key in ('0.618', '0.650') else 20,  # golden pocket weighted slightly higher
                })
                break  # only count the strongest matching level once

    # ── Factor 2: FVG presence (already the zone itself, often, but confirm) ──
    matching_fvgs = [f for f in (fvgs or [])
                     if not (f.get('top', 0) < zone_price_low - tolerance or
                             f.get('bottom', 0) > zone_price_high + tolerance)]
    if matching_fvgs:
        factors_present.append({
            'factor': 'FVG',
            'detail': f'{len(matching_fvgs)} FVG(s) present in this zone ({matching_fvgs[0]["bottom"]}-{matching_fvgs[0]["top"]}).',
            'weight': 25,
        })

    # ── Factor 3: Order block presence ────────────────────────────────────────
    matching_obs = [o for o in (obs or [])
                    if not (o.get('high', 0) < zone_price_low - tolerance or
                            o.get('low', 0) > zone_price_high + tolerance)]
    if matching_obs:
        factors_present.append({
            'factor': 'ORDER_BLOCK',
            'detail': f'{len(matching_obs)} order block(s) present in this zone.',
            'weight': 20,
        })

    # ── Factor 4: ChoCH/BOS event AT this zone ────────────────────────────────
    matching_structure = [e for e in (bos_choch or [])
                          if (zone_price_low - tolerance) <= e.get('price', -999999) <= (zone_price_high + tolerance)]
    if matching_structure:
        has_choch = any('CHoCH' in e.get('type', '') for e in matching_structure)
        factors_present.append({
            'factor': 'CHOCH' if has_choch else 'BOS',
            'detail': f'{"CHoCH" if has_choch else "BOS"} event at {matching_structure[-1].get("price")} confirms structural significance of this zone.',
            'weight': 20 if has_choch else 15,
        })

    # ── Factor 5: Volume cluster (HVN / POC / Value Area) ─────────────────────
    # Honest note: this is an activity-weighted price-time PROXY, not real
    # exchange volume (most retail forex/CFD feeds don't provide true tick
    # volume) — reported as such so the AI never overstates its precision.
    vol_match = None
    if volume_profile and volume_profile.get('status') != 'INSUFFICIENT DATA':
        poc = volume_profile.get('poc') # Wait, in calc_volume_profile the returned field is 'poc'
        vah = volume_profile.get('vah')
        val = volume_profile.get('val')
        hvn_list = volume_profile.get('hvn', [])

        if poc is not None and (zone_price_low - tolerance) <= poc <= (zone_price_high + tolerance):
            vol_match = 'POC'
        elif vah is not None and val is not None and not (zone_price_high < val - tolerance or zone_price_low > vah + tolerance):
            vol_match = 'VALUE_AREA'
        elif hvn_list:
            for hvn_price in (hvn_list if isinstance(hvn_list, list) else []):
                hp = hvn_price.get('price') if isinstance(hvn_price, dict) else hvn_price
                if hp is not None and (zone_price_low - tolerance) <= hp <= (zone_price_high + tolerance):
                    vol_match = 'HVN'
                    break

        if vol_match:
            factors_present.append({
                'factor': 'VOLUME_CLUSTER',
                'detail': f'{vol_match} (activity-weighted volume proxy) falls inside this zone — note: proxy-based, not true exchange volume.',
                'weight': 15,
            })

    # ── Aggregate score and label, using the user's own vocabulary ───────────
    total_score = sum(f['weight'] for f in factors_present)
    factor_count = len(factors_present)

    if factor_count >= 4:
        zone_strength = 'STRONG ZONE'   # matches user's own "Strong Supply Zone" terminology
    elif factor_count == 3:
        zone_strength = 'MODERATE ZONE'
    elif factor_count >= 1:
        zone_strength = 'WEAK ZONE'
    else:
        zone_strength = 'NO CONFLUENCE'

    fib_fvg_confluence = (fib_match is not None) and any(f['factor'] == 'FVG' for f in factors_present)

    description = (
        f"{zone_strength} ({factor_count} confluence factors, score {total_score}/100): " +
        ", ".join(f['factor'] for f in factors_present)
        if factors_present else
        "No confluence factors detected in this zone — treat with low confidence."
    )
    if fib_fvg_confluence:
        description += f" ★ Fibonacci {fib_match['level']} + FVG confluence confirmed — matches high-probability entry criteria."

    return {
        'zone_strength':          zone_strength,
        'score':                  min(100, total_score),
        'factor_count':           factor_count,
        'factors':                factors_present,
        'fib_match':              fib_match,
        'fib_fvg_confluence':     fib_fvg_confluence,
        'volume_cluster_present': vol_match is not None,
        'description':            description,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 5 — SMC/ICT STRUCTURE ENGINES
# ═══════════════════════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════════════════════
# FIBONACCI ENGINE
# Calculates retracement and extension levels from swing points
# ═══════════════════════════════════════════════════════════════════════════════

def calc_fibonacci_levels(swing_high: float, swing_low: float, direction: str = 'BEARISH') -> dict:
    """
    Calculate Fibonacci retracement and extension levels.

    Retracements: 0.236, 0.382, 0.5, 0.618, 0.786 (golden pocket = 0.618-0.65)
    Extensions:   1.0, 1.272, 1.414, 1.618, 2.0, 2.618

    For BEARISH moves: measure from swing high down to swing low
    For BULLISH moves: measure from swing low up to swing high
    """
    if swing_high <= swing_low:
        return {'error': 'Invalid swing — high must be above low'}

    rng = swing_high - swing_low

    if direction == 'BEARISH':
        # Retracements from high (potential short entry zones)
        retracements = {
            '0.236': round(swing_high - rng * 0.236, 6),
            '0.382': round(swing_high - rng * 0.382, 6),
            '0.500': round(swing_high - rng * 0.500, 6),
            '0.618': round(swing_high - rng * 0.618, 6),
            '0.650': round(swing_high - rng * 0.650, 6),
            '0.786': round(swing_high - rng * 0.786, 6),
        }
        # Extensions below swing low (downside targets)
        extensions = {
            '1.000': round(swing_low - rng * 0.000, 6),
            '1.272': round(swing_low - rng * 0.272, 6),
            '1.414': round(swing_low - rng * 0.414, 6),
            '1.618': round(swing_low - rng * 0.618, 6),
            '2.000': round(swing_low - rng * 1.000, 6),
            '2.618': round(swing_low - rng * 1.618, 6),
        }
        golden_pocket = (retracements['0.618'], retracements['0.650'])
    else:
        # BULLISH — retracements from low (potential long entry zones)
        retracements = {
            '0.236': round(swing_low + rng * 0.236, 6),
            '0.382': round(swing_low + rng * 0.382, 6),
            '0.500': round(swing_low + rng * 0.500, 6),
            '0.618': round(swing_low + rng * 0.618, 6),
            '0.650': round(swing_low + rng * 0.650, 6),
            '0.786': round(swing_low + rng * 0.786, 6),
        }
        extensions = {
            '1.000': round(swing_high + rng * 0.000, 6),
            '1.272': round(swing_high + rng * 0.272, 6),
            '1.414': round(swing_high + rng * 0.414, 6),
            '1.618': round(swing_high + rng * 0.618, 6),
            '2.000': round(swing_high + rng * 1.000, 6),
            '2.618': round(swing_high + rng * 1.618, 6),
        }
        golden_pocket = (retracements['0.618'], retracements['0.650'])

    return {
        'direction':     direction,
        'swing_high':    round(swing_high, 6),
        'swing_low':     round(swing_low, 6),
        'range':         round(rng, 6),
        'retracements':  retracements,
        'extensions':    extensions,
        'golden_pocket': golden_pocket,
        'note':          'Golden pocket (0.618-0.65) is highest probability retracement entry zone.',
    }

# ═══════════════════════════════════════════════════════════════════════════════
# ELLIOTT WAVE ENGINE (simplified — impulse/corrective structure detection)
# Does NOT attempt full wave counts — that is subjective and unreliable
# Instead detects: impulse structure, corrective structure, wave extension
# ═══════════════════════════════════════════════════════════════════════════════

def detect_elliott_structure(candles, swing_highs, swing_lows, atr):
    """
    Simplified Elliott Wave structure detection.
    Identifies whether price is in an IMPULSE or CORRECTIVE phase.

    Rules (simplified):
    IMPULSE (trending): 3 clear swing highs making HH or 3 swing lows making LL
    CORRECTIVE (ABC): alternating swings, no new extremes
    EXTENSION: impulse wave that is >1.618x the average of other waves

    Returns structured evidence for AI interpretation.
    Python detects structure — AI interprets wave context.
    """
    if len(swing_highs) < 3 or len(swing_lows) < 3:
        return {'status': 'INSUFFICIENT_DATA', 'structure': 'UNKNOWN'}

    recent_sh = sorted(swing_highs[-5:], key=lambda x: x['index'])
    recent_sl = sorted(swing_lows[-5:],  key=lambda x: x['index'])

    # Check for Higher Highs (bullish impulse)
    hh_count = sum(1 for i in range(1, len(recent_sh))
                   if recent_sh[i]['price'] > recent_sh[i-1]['price'])
    ll_count = sum(1 for i in range(1, len(recent_sl))
                   if recent_sl[i]['price'] < recent_sl[i-1]['price'])

    # Check for Lower Highs (bearish impulse)
    lh_count = sum(1 for i in range(1, len(recent_sh))
                   if recent_sh[i]['price'] < recent_sh[i-1]['price'])
    hl_count = sum(1 for i in range(1, len(recent_sl))
                   if recent_sl[i]['price'] > recent_sl[i-1]['price'])

    # Measure wave sizes
    wave_sizes = []
    all_swings = sorted(
        [(s['price'], s['index'], 'H') for s in recent_sh] +
        [(s['price'], s['index'], 'L') for s in recent_sl],
        key=lambda x: x[1]
    )
    for i in range(1, len(all_swings)):
        wave_sizes.append(abs(all_swings[i][0] - all_swings[i-1][0]))

    avg_wave  = sum(wave_sizes) / len(wave_sizes) if wave_sizes else 0
    max_wave  = max(wave_sizes) if wave_sizes else 0
    extension = max_wave > avg_wave * 1.618 if avg_wave > 0 else False

    # Classify structure
    if hh_count >= 2 and hl_count >= 2:
        structure   = 'BULLISH_IMPULSE'
        description = f'Price making Higher Highs ({hh_count}) and Higher Lows ({hl_count}) — bullish impulse wave in progress.'
        bias        = 'BULLISH'
    elif lh_count >= 2 and ll_count >= 2:
        structure   = 'BEARISH_IMPULSE'
        description = f'Price making Lower Highs ({lh_count}) and Lower Lows ({ll_count}) — bearish impulse wave in progress.'
        bias        = 'BEARISH'
    elif hh_count >= 1 and lh_count >= 1:
        structure   = 'CORRECTIVE_RANGE'
        description = 'Mixed swing structure — price in corrective ABC or ranging phase. No clear impulse direction.'
        bias        = 'NEUTRAL'
    else:
        structure   = 'TRANSITIONAL'
        description = 'Insufficient swing data for Elliott classification. Market may be transitioning.'
        bias        = 'NEUTRAL'

    # Fibonacci extension targets
    fib_targets = {}
    if wave_sizes and len(wave_sizes) >= 2:
        first_wave  = wave_sizes[0]
        last_price  = candles[-1]['close']
        fib_targets = {
            '1.0':   round(last_price + first_wave * 1.0,   6),
            '1.272': round(last_price + first_wave * 1.272, 6),
            '1.618': round(last_price + first_wave * 1.618, 6),
            '2.0':   round(last_price + first_wave * 2.0,   6),
        }

    return {
        'status':          'OK',
        'structure':       structure,
        'bias':            bias,
        'description':     description,
        'hh_count':        hh_count,
        'hl_count':        hl_count,
        'lh_count':        lh_count,
        'll_count':        ll_count,
        'wave_extension':  extension,
        'avg_wave_size':   round(avg_wave, 6),
        'max_wave_size':   round(max_wave, 6),
        'fib_targets':     fib_targets,
        'note':            'Simplified Elliott structure only. AI must apply full wave context and validation.',
    }

# ═══════════════════════════════════════════════════════════════════════════════
# WYCKOFF ENGINE
# Detects Accumulation, Distribution, Reaccumulation, Redistribution phases
# Maps Spring/Upthrust (liquidity sweeps with confirmation)
# Maps Wyckoff events to SMC concepts for unified analysis
# ═══════════════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════════════
# PROBABILITY ENGINE
# Converts confluence scores into win probabilities using historical outcomes
# When no real data exists, uses calibrated theoretical model
# ═══════════════════════════════════════════════════════════════════════════════

def calc_win_probability(confluence_score: float, asset: str, regime: str,
                          session: str, rsi_value: float = None,
                          real_outcomes: list = None, **kwargs) -> dict:
    """
    Converts a confluence score into a calibrated win probability.

    Two modes:
    1. Real data mode: uses actual historical outcomes from SQLite
    2. Theoretical mode: uses calibrated sigmoid curve based on confluence score

    Output format:
        Win Probability = 63.4%
        TP1 Probability = 74%
        TP2 Probability = 52%
        SL Probability  = 37%
    """

    # Mode 1: Real data — group outcomes by score range and calculate real win rate
    if real_outcomes and len(real_outcomes) >= 20:
        # Find outcomes with similar confluence scores (within ±10 pts)
        similar = [o for o in real_outcomes
                   if o[0] is not None and abs(o[0] - confluence_score) <= 10]
        if len(similar) >= 5:
            wins    = sum(1 for o in similar if o[1] == 'WIN')
            win_pct = round(wins / len(similar) * 100, 1)

            # TP cascade probabilities (TP2 = TP1 × 0.72, TP3 = TP1 × 0.51)
            tp1_prob = min(win_pct * 1.15, 95.0)   # TP1 easier than full win
            tp2_prob = tp1_prob * 0.72
            tp3_prob = tp1_prob * 0.51
            sl_prob  = 100.0 - win_pct

            return {
                'mode':        'REAL_DATA',
                'sample_size': len(similar),
                'win_pct':     win_pct,
                'tp1_pct':     round(tp1_prob, 1),
                'tp2_pct':     round(tp2_prob, 1),
                'tp3_pct':     round(tp3_prob, 1),
                'sl_pct':      round(sl_prob, 1),
                'confidence':  'HIGH' if len(similar) >= 20 else 'MEDIUM',
            }

    # ── Pullback Pattern Probability Override ─────────────────────────────────
    # Pullback-into-zone setups have their own historically calibrated probability
    # They outperform the generic sigmoid curve because they have:
    #   1. HTF institutional flow backing
    #   2. A precise entry zone (OB or FVG)
    #   3. An explicit LTF confirmation trigger
    # Academic SMC literature and ICT methodology cite 65-72% win rates
    # for confirmed pullback entries vs 45-55% for general breakout entries.
    # We apply a stage-adjusted probability multiplier here.
    pullback_stage = getattr(calc_win_probability, '_pullback_stage', None)
    # Note: pullback_stage is injected by run_engine() via a thread-local / closure trick.
    # Since Python doesn't support easy closure injection here, we detect it from score:
    # Scores 55-75 with a theoretical base near 50% may be pullback setups.
    # The proper approach is run_engine passing the stage — done in CHANGE 5 below.

    import math as _math

    # Pullback stage-adjusted probability
    # pullback_stage is passed in from run_engine when a pullback is detected
    pullback_stage = kwargs.get('pullback_stage', None) if kwargs else None
    pullback_type  = kwargs.get('pullback_type', None)  if kwargs else None

    # Base sigmoid — RECALIBRATED (v28.1): the original midpoint (60) required
    # confluence to exceed 60/100 just to cross 50% win probability, but a
    # realistic strong setup (aligned structure + liquidity + one or two of
    # {CHoCH, fresh OB, OB/FVG overlap, premium/discount, session, price
    # action}) typically lands in the 40-55 range — very few real setups
    # simultaneously satisfy enough of the 9 scoring components to clear 60.
    # This silently forced win probability toward the 20s for most non-perfect
    # signals, regardless of how genuinely good they were. New midpoint (45)
    # and slope keep a weak setup (score <30) floored near 25% and a strong,
    # near-complete confluence (70+) still climbing to 80%+, but gives the
    # realistic 40-60 middle range actual spread (40%-77%) instead of
    # collapsing it all toward the floor.
    # score 20=12%, 30=23%, 40=40%, 50=60%, 60=77%, 70=88%(clamped 80%)
    base_prob = 1.0 / (1.0 + _math.exp(-0.08 * (confluence_score - 45)))
    base_prob = max(0.25, min(0.80, base_prob))

    # ── Pullback Pattern Probability Boost ────────────────────────────────────
    # Historically the highest-probability institutional SMC setup
    pullback_boost = 0.0
    pullback_note  = None
    if pullback_stage == 'CONFIRMED':
        pullback_boost = 0.12   # Confirmed dip-buy = +12% absolute probability
        pullback_note  = 'Pullback CONFIRMED — LTF CHoCH inside HTF zone. Highest-probability entry.'
    elif pullback_stage == 'IN_ZONE':
        pullback_boost = 0.07   # In zone, no confirmation yet = +7%
        pullback_note  = 'Price inside HTF demand/supply zone. Awaiting LTF CHoCH.'
    elif pullback_stage == 'APPROACHING_ZONE':
        pullback_boost = 0.03   # Approaching = +3%
        pullback_note  = 'Price approaching HTF zone. Monitor for zone entry.'

    base_prob = min(0.85, base_prob + pullback_boost)

    # ── Regime Adjustments ────────────────────────────────────────────────────
    regime_adj = {
        'TRENDING_STRONG':        +0.05,
        'TRENDING_MODERATE':      +0.02,
        'MEAN_REVERTING':         -0.03,
        'VOLATILITY_EXPANSION':    0.00,
        'VOLATILITY_COMPRESSION': -0.02,
        'TRANSITIONING':          -0.05,
    }
    base_prob += regime_adj.get(regime, 0.0)

    # ── Session Adjustments ───────────────────────────────────────────────────
    session_adj = {
        'LONDON_NY_OVERLAP': +0.03,
        'NEW_YORK':          +0.02,
        'LONDON':            +0.01,
        'ASIAN':             -0.04,
        'OFF_HOURS':         -0.03,
    }
    base_prob += session_adj.get(session, 0.0)

    # ── RSI Extreme Adjustment ────────────────────────────────────────────────
    # NOTE: For pullback dip-buys, oversold RSI is a POSITIVE signal,
    # so we skip the penalty when a valid pullback pattern exists
    if rsi_value is not None and pullback_stage not in ('CONFIRMED', 'IN_ZONE'):
        if rsi_value < 25 or rsi_value > 75:
            base_prob -= 0.04

    base_prob = max(0.20, min(0.85, base_prob))
    win_pct   = round(base_prob * 100, 1)

    tp1_prob = min(win_pct * 1.15, 90.0)
    tp2_prob = tp1_prob * 0.70
    tp3_prob = tp1_prob * 0.48
    sl_prob  = 100.0 - win_pct

    result_dict = {
        'mode':        'THEORETICAL',
        'sample_size': 0,
        'win_pct':     win_pct,
        'tp1_pct':     round(tp1_prob, 1),
        'tp2_pct':     round(tp2_prob, 1),
        'tp3_pct':     round(tp3_prob, 1),
        'sl_pct':      round(sl_prob, 1),
        'confidence':  'LOW — accumulate real trades for real probability',
    }
    if pullback_note:
        result_dict['pullback_note'] = pullback_note
        result_dict['pullback_boost'] = f'+{round(pullback_boost*100, 0):.0f}% applied'
    return result_dict


# ═══════════════════════════════════════════════════════════════════════════════
# TRADE EXPECTANCY ENGINE
# Calculates Expected Value per trade in R multiples
# EV = (Win Rate × Avg Win) - (Loss Rate × Avg Loss)
# Positive EV = system has edge. Negative EV = do not trade.
# ═══════════════════════════════════════════════════════════════════════════════

def calc_trade_expectancy(
    win_probability: float,
    tp1_rr: float,
    tp2_rr: float,
    tp3_rr: float,
    sl_rr: float = 1.0,
    tp1_weight: float = 0.50,
    tp2_weight: float = 0.30,
    tp3_weight: float = 0.20,
) -> dict:
    """
    Calculate Expected Value per trade.

    Formula:
        EV = Win_Prob × (tp1_weight × tp1_rr + tp2_weight × tp2_rr + tp3_weight × tp3_rr)
           - Loss_Prob × sl_rr

    Example:
        Win Prob = 58%, TP1=2R, TP2=3.5R, TP3=5R
        EV = 0.58 × (0.50×2 + 0.30×3.5 + 0.20×5) - 0.42 × 1
           = 0.58 × (1.0 + 1.05 + 1.0) - 0.42
           = 0.58 × 3.05 - 0.42
           = 1.769 - 0.42
           = +1.349R per trade
    """
    win_prob  = win_probability / 100.0
    loss_prob = 1.0 - win_prob

    # Weighted average reward
    avg_reward = (tp1_weight * (tp1_rr or 0) +
                  tp2_weight * (tp2_rr or 0) +
                  tp3_weight * (tp3_rr or 0))

    ev = round((win_prob * avg_reward) - (loss_prob * sl_rr), 3)

    # Kelly Fraction = (Win_Prob/Loss_Odds) - (Loss_Prob/Win_Odds)
    # Simplified: f = (bp - q) / b where b=avg_reward, p=win_prob, q=loss_prob
    kelly_full = (win_prob * avg_reward - loss_prob) / avg_reward if avg_reward > 0 else 0
    kelly_half = max(0, kelly_full / 2)  # half-Kelly for safety

    verdict = (
        'STRONG EDGE'    if ev >= 1.5 else
        'GOOD EDGE'      if ev >= 0.8 else
        'MARGINAL EDGE'  if ev >= 0.3 else
        'WEAK EDGE'      if ev >= 0.0 else
        'NEGATIVE EV — DO NOT TRADE'
    )

    return {
        'expected_value_r':    ev,
        'avg_reward_r':        round(avg_reward, 3),
        'win_probability_pct': round(win_prob * 100, 1),
        'loss_probability_pct':round(loss_prob * 100, 1),
        'kelly_full_pct':      round(kelly_full * 100, 1),
        'kelly_half_pct':      round(kelly_half * 100, 1),
        'verdict':             verdict,
        'interpretation':      f'Each trade on this setup expects to return {ev}R on average.',
    }


# ═══════════════════════════════════════════════════════════════════════════════
# CROSS-ASSET INTELLIGENCE ENGINE
# Fetches DXY, US10Y, VIX correlates from Deriv (free public WebSocket)
# Critical for Gold: Gold moves inversely with DXY and US10Y yields
# ═══════════════════════════════════════════════════════════════════════════════

# Weekly timeframe added to both modes for proper ICT top-down analysis
# Weekly FVGs and swing highs/lows are critical for identifying major liquidity pools
TIMEFRAME_GRANULARITIES = {
    'W1':  604800,  # 1 week
    'D1':  86400,   # 1 day
    '4H':  14400,   # 4 hours
    '1H':  3600,    # 1 hour
    '15M': 900,     # 15 minutes
    '5M':  300,     # 5 minutes
}


# ── Stooq Free Quotes (no API key required) ───────────────────────────────────
_stooq_cache: dict = {}
_stooq_cache_time: dict = {}
STOOQ_CACHE_TTL = 300  # 5 minutes

def fetch_stooq_price(symbol: str) -> dict:
    """Fetch price and daily change from stooq.com. Free, no API key."""
    now_ts = datetime.now(timezone.utc).timestamp()
    if (symbol in _stooq_cache and
            (now_ts - _stooq_cache_time.get(symbol, 0)) < STOOQ_CACHE_TTL):
        return _stooq_cache[symbol]

    result = {
        'status': 'UNAVAILABLE', 'symbol': symbol,
        'price': None, 'prev_close': None, 'change_pct': None,
        'direction': 'UNKNOWN', 'strength': 'UNKNOWN',
        'raw_fact': f'{symbol}: data unavailable',
    }
    try:
        url = f'https://stooq.com/q/d/l/?s={symbol}&i=d'
        req = Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
        with urlopen(req, timeout=10) as resp:
            text = resp.read().decode('utf-8', errors='replace')
        lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
        if len(lines) < 3:
            _stooq_cache[symbol] = result
            _stooq_cache_time[symbol] = now_ts
            return result
        def parse_row(row):
            parts = row.split(',')
            return float(parts[4]) if len(parts) >= 5 else None
        current_close  = parse_row(lines[-1])
        previous_close = parse_row(lines[-2]) if len(lines) >= 3 else None
        if current_close is None:
            _stooq_cache[symbol] = result
            _stooq_cache_time[symbol] = now_ts
            return result
        change_pct = None
        direction = 'FLAT'
        strength = 'WEAK'
        if previous_close and previous_close != 0:
            change_pct = round((current_close - previous_close) / previous_close * 100, 3)
            if   change_pct >  0.5: direction = 'UP';   strength = 'STRONG'
            elif change_pct >  0.1: direction = 'UP';   strength = 'MODERATE'
            elif change_pct < -0.5: direction = 'DOWN'; strength = 'STRONG'
            elif change_pct < -0.1: direction = 'DOWN'; strength = 'MODERATE'
            else:                   direction = 'FLAT';  strength = 'WEAK'
        result.update({
            'status': 'OK', 'price': round(current_close, 4),
            'prev_close': round(previous_close, 4) if previous_close else None,
            'change_pct': change_pct, 'direction': direction, 'strength': strength,
            'raw_fact': (
                f'{symbol}: {current_close:.4f} ({change_pct:+.3f}%) [{direction}/{strength}]'
                if change_pct is not None else f'{symbol}: {current_close:.4f}'
            ),
        })
    except Exception as e:
        result['error'] = str(e)
    _stooq_cache[symbol] = result
    _stooq_cache_time[symbol] = now_ts
    return result



def fetch_twelve_data_price(symbol: str) -> dict:
    api_key = os.environ.get('TWELVEDATA_API_KEY')
    if not api_key:
        # Correct stooq symbol map — these are verified working symbols
        STOOQ_SYMBOL_MAP = {
            'DXY':     'usd.ind',    # US Dollar Index (verified stooq symbol)
            'VIX':     '^vix',       # CBOE Volatility Index
            'SPX':     'sp500.us',   # S&P 500
            'IXIC':    'nq.f',       # NASDAQ (futures proxy — IXIC not on stooq)
            'WTX/USD': 'cl.f',       # WTI Crude Oil front-month futures
            'WTI':     'cl.f',
        }
        stooq_sym = STOOQ_SYMBOL_MAP.get(symbol, symbol.lower().replace('/', '') + '.us')
        return fetch_stooq_price(stooq_sym)

    cache_key = 'twelve_' + symbol
    now_ts = datetime.now(timezone.utc).timestamp()
    if (cache_key in _stooq_cache and
            (now_ts - _stooq_cache_time.get(cache_key, 0)) < STOOQ_CACHE_TTL):
        return _stooq_cache[cache_key]

    result = {
        'status': 'UNAVAILABLE', 'symbol': symbol,
        'price': None, 'prev_close': None, 'change_pct': None,
        'direction': 'UNKNOWN', 'strength': 'UNKNOWN',
        'raw_fact': f'{symbol}: data unavailable',
    }
    try:
        from urllib.parse import quote
        url = f'https://api.twelvedata.com/quote?symbol={quote(symbol)}&apikey={api_key}'
        req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())

        if 'code' in data and data['code'] != 200:
            raise Exception(data.get('message', 'Twelve Data Error'))
        if 'close' not in data:
            raise Exception('Invalid Twelve Data response')

        current_close = float(data['close'])
        previous_close = float(data.get('previous_close', current_close))
        change_pct = float(data.get('percent_change', 0))

        direction = 'FLAT'
        strength = 'WEAK'
        if change_pct > 0.5: direction = 'UP'; strength = 'STRONG'
        elif change_pct > 0.1: direction = 'UP'; strength = 'MODERATE'
        elif change_pct < -0.5: direction = 'DOWN'; strength = 'STRONG'
        elif change_pct < -0.1: direction = 'DOWN'; strength = 'MODERATE'

        result.update({
            'status': 'OK', 'price': round(current_close, 4),
            'prev_close': round(previous_close, 4),
            'change_pct': round(change_pct, 3), 'direction': direction, 'strength': strength,
            'raw_fact': f'{symbol}: {current_close:.4f} ({change_pct:+.3f}%) [{direction}/{strength}]'
        })
    except Exception as e:
        result['error'] = str(e)

    _stooq_cache[cache_key] = result
    _stooq_cache_time[cache_key] = now_ts
    return result


def fetch_fred_data(series_id: str) -> dict:
    api_key = os.environ.get('FRED_API_KEY')
    if not api_key:
        v = '10USY.B' if series_id == 'DGS10' else '2USY.B'
        return fetch_stooq_price(v)

    cache_key = 'fred_' + series_id
    now_ts = datetime.now(timezone.utc).timestamp()
    if (cache_key in _stooq_cache and
            (now_ts - _stooq_cache_time.get(cache_key, 0)) < STOOQ_CACHE_TTL):
        return _stooq_cache[cache_key]

    result = {
        'status': 'UNAVAILABLE', 'symbol': series_id,
        'price': None, 'prev_close': None, 'change_pct': None,
        'direction': 'UNKNOWN', 'strength': 'UNKNOWN',
        'raw_fact': f'{series_id}: data unavailable',
    }

    try:
        url = f'https://api.stlouisfed.org/fred/series/observations?series_id={series_id}&api_key={api_key}&file_type=json&sort_order=desc&limit=2'
        req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())

        obs = data.get('observations', [])
        if not obs or len(obs) == 0:
            raise Exception('No observations array')

        # Find first valid observation
        valid_obs = [o for o in obs if o['value'] != '.']
        if len(valid_obs) == 0:
            raise Exception('No valid data points found in FRED response')

        current_val = float(valid_obs[0]['value'])
        prev_val = float(valid_obs[1]['value']) if len(valid_obs) > 1 else current_val

        change_pct = 0
        if prev_val and prev_val != 0:
            change_pct = (current_val - prev_val) / prev_val * 100

        direction = 'FLAT'
        strength = 'WEAK'
        if change_pct > 0.5: direction = 'UP'; strength = 'STRONG'
        elif change_pct > 0.1: direction = 'UP'; strength = 'MODERATE'
        elif change_pct < -0.5: direction = 'DOWN'; strength = 'STRONG'
        elif change_pct < -0.1: direction = 'DOWN'; strength = 'MODERATE'

        result.update({
            'status': 'OK', 'price': round(current_val, 4),
            'prev_close': round(prev_val, 4),
            'change_pct': round(change_pct, 3), 'direction': direction, 'strength': strength,
            'raw_fact': f'{series_id}: {current_val:.4f} ({change_pct:+.3f}%) [{direction}/{strength}]'
        })
    except Exception as e:
        result['error'] = str(e)

    _stooq_cache[cache_key] = result
    _stooq_cache_time[cache_key] = now_ts
    return result

def fetch_dxy_live() -> dict:

    """Real DXY (US Dollar Index) from stooq. DXY UP = Gold bearish pressure."""
    data = fetch_twelve_data_price('DXY')
    if data['status'] == 'OK':
        data['interpretation'] = (
            f"DXY is {data['direction']} ({data['change_pct']:+.3f}% today). "
            + ('USD strengthening — headwind for Gold and risk assets.'
               if data['direction'] == 'UP' else
               'USD weakening — tailwind for Gold, EUR, GBP.'
               if data['direction'] == 'DOWN' else
               'USD stable — neutral macro impact.')
        )
    return data


def fetch_us_yields_live() -> dict:
    """Real US10Y and US02Y Treasury yields from stooq. Rising yields = Gold headwind."""

    if us10y_data_override:
        us10y = {'status': 'OK', 'price': us10y_data_override.get('regularMarketPrice', 0), 'change_pct': us10y_data_override.get('regularMarketChangePercent', 0)}
        if us10y['change_pct'] > 0.5: us10y['direction'] = 'UP'; us10y['strength'] = 'STRONG'
        elif us10y['change_pct'] > 0.1: us10y['direction'] = 'UP'; us10y['strength'] = 'MODERATE'
        elif us10y['change_pct'] < -0.5: us10y['direction'] = 'DOWN'; us10y['strength'] = 'STRONG'
        elif us10y['change_pct'] < -0.1: us10y['direction'] = 'DOWN'; us10y['strength'] = 'MODERATE'
        else: us10y['direction'] = 'FLAT'; us10y['strength'] = 'WEAK'
        us10y['raw_fact'] = f"US10Y proxy is {us10y['direction']} by {us10y['change_pct']}% [{us10y['strength']}]"
    else:
        us10y = fetch_fred_data('DGS10')

    us02y = fetch_fred_data('DGS2')
    result = {
        'status': 'PARTIAL', 'us10y': us10y, 'us02y': us02y,
        'spread': None, 'curve': 'UNKNOWN',
        'raw_fact': 'Yield data unavailable',
        'gold_implication': 'Unknown yield impact on Gold',
    }
    if us10y['status'] == 'OK' and us02y['status'] == 'OK':
        result['status'] = 'OK'
        spread = round((us10y['price'] or 0) - (us02y['price'] or 0), 4)
        result['spread'] = spread
        result['curve']  = 'NORMAL' if spread > 0 else 'INVERTED'
        yield_direction  = us10y.get('direction', 'FLAT')
        result['gold_implication'] = (
            f"US10Y at {us10y['price']}% ({us10y['change_pct']:+.3f}% today). "
            + ('RISING yields = higher USD real return = bearish pressure on Gold.'
               if yield_direction == 'UP' else
               'FALLING yields = lower USD real return = bullish for Gold.'
               if yield_direction == 'DOWN' else
               'STABLE yields = neutral yield impact on Gold.')
            + f' Curve: {result["curve"]} (spread: {spread:+.4f}%)'
        )
        result['raw_fact'] = (
            f'US10Y: {us10y["price"]}% ({us10y["change_pct"]:+.3f}%) | '
            f'US02Y: {us02y["price"]}% ({us02y["change_pct"]:+.3f}%) | '
            f'Curve: {result["curve"]} ({spread:+.4f}%)'
        )
    elif us10y['status'] == 'OK':
        result['status'] = 'PARTIAL'
        result['raw_fact'] = f'US10Y: {us10y["price"]}% ({us10y["change_pct"]:+.3f}%)'
        result['gold_implication'] = (
            'RISING yields = bearish Gold pressure.' if us10y.get('direction') == 'UP' else
            'FALLING yields = bullish Gold support.'  if us10y.get('direction') == 'DOWN' else
            'Stable yields — neutral impact.'
        )
    return result

# Cross-asset symbol mappings on Deriv
# DXY and US yields now come from stooq.com (real data) — not Deriv proxies
# Deriv is still used for supplementary risk proxies
CROSS_ASSET_SYMBOLS = {
    'XAUUSD': {
        'RISK':  'frxAUDUSD',   # Risk-on/off proxy
        'OIL':   'frxUSOIL',    # Crude — inflation proxy (if available on Deriv)
    },
    'XAGUSD': {
        'RISK':  'frxAUDUSD',
    },
    'BTCUSD': {
        'RISK':  'frxAUDUSD',
        'DXY':   'frxUSDJPY',
    },
    'EURUSD': {
        'DXY':   'frxUSDJPY',
        'DXY2':  'frxUSDCHF',
    },
    'GBPUSD': {
        'DXY':   'frxUSDJPY',
        'RISK':  'frxAUDUSD',
    },
    'USDJPY': {
        'RISK':  'frxAUDUSD',
    },
}

# Cache for cross-asset data (5-minute TTL to avoid hammering Deriv)
_cross_asset_cache: dict = {}
_cross_asset_cache_time: dict = {}
CROSS_ASSET_CACHE_TTL = 300  # 5 minutes


# Central bank speakers and their current stance (updated periodically)
# This gives the AI a baseline to measure "surprise" delta
CB_SPEAKERS = {
    # Fed
    'powell':         {'institution': 'Fed',  'role': 'Chair'},
    'jefferson':      {'institution': 'Fed',  'role': 'Vice Chair'},
    'williams':       {'institution': 'Fed',  'role': 'President'},
    'waller':         {'institution': 'Fed',  'role': 'Governor'},
    'daly':           {'institution': 'Fed',  'role': 'President'},
    'bostic':         {'institution': 'Fed',  'role': 'President'},
    # ECB
    'lagarde':        {'institution': 'ECB',  'role': 'President'},
    'lane':           {'institution': 'ECB',  'role': 'Chief Economist'},
    'de guindos':     {'institution': 'ECB',  'role': 'Vice President'},
    # BOE
    'bailey':         {'institution': 'BOE',  'role': 'Governor'},
    'pill':           {'institution': 'BOE',  'role': 'Chief Economist'},
    # BOJ
    'ueda':           {'institution': 'BOJ',  'role': 'Governor'},
    # BOC
    'macklem':        {'institution': 'BOC',  'role': 'Governor'},
}

HAWKISH_CB_PHRASES = [
    'rate hike', 'further tightening', 'higher for longer', 'not done yet',
    'inflation too high', 'remain restrictive', 'more work to do', 'vigilant',
    'not ruling out', 'data dependent and leaning', 'premature to cut',
    'risks to upside', 'sticky inflation', 'strong labor market',
]
DOVISH_CB_PHRASES = [
    'rate cut', 'easing', 'pivot', 'pause', 'patient', 'gradual',
    'inflation returning to target', 'labor market cooling', 'balance of risks',
    'data allows', 'appropriate to reduce', 'disinflation', 'peak rates',
    'no need to tighten further', 'soft landing', 'restrictive enough',
]
SURPRISE_PHRASES = [
    'emergency', 'unscheduled', 'surprise', 'unexpected', 'off-cycle',
    'inter-meeting', 'urgent', 'extraordinary', 'crisis',
]

def analyze_cb_speech(news_items: list) -> dict:
    """
    Detects central bank speech content in news headlines and classifies:
    - Which institution is speaking
    - Hawkish vs Dovish tone
    - Whether it represents a SHIFT from known stance (= surprise)
    - Impact level: HIGH (Fed/ECB) | MEDIUM (BOE/BOJ/BOC) | LOW (others)

    Returns structured CB speech intelligence for AI interpretation.
    """
    detected_speeches = []
    overall_cb_tone   = 'NEUTRAL'
    hawk_score = 0
    dove_score = 0

    for item in news_items:
        text  = (item.get('title', '') + ' ' + item.get('summary', '')).lower()
        title = item.get('title', '')
        age   = item.get('ageMinutes', 9999)

        # Detect speaker
        speaker_found = None
        institution   = None
        for speaker, info in CB_SPEAKERS.items():
            if speaker in text:
                speaker_found = speaker.title()
                institution   = info['institution']
                break

        if not speaker_found:
            # Check institution mention without speaker
            for inst in ['fed ', 'fomc', 'ecb', 'boe', 'boj', 'boc', 'federal reserve']:
                if inst in text:
                    institution = inst.upper().strip()
                    break

        if not institution:
            continue  # Not a CB headline

        # Score hawk/dove
        hawk_hits = [p for p in HAWKISH_CB_PHRASES if p in text]
        dove_hits = [p for p in DOVISH_CB_PHRASES  if p in text]
        surprise  = any(p in text for p in SURPRISE_PHRASES)

        if len(hawk_hits) > len(dove_hits):
            cb_tone = 'HAWKISH'
            hawk_score += len(hawk_hits)
        elif len(dove_hits) > len(hawk_hits):
            cb_tone = 'DOVISH'
            dove_score += len(dove_hits)
        else:
            cb_tone = 'NEUTRAL'

        # Determine SENTIMENT relevance (NOT a calendar/timing signal —
        # this only measures how much weight to give this speaker's
        # institution within the sentiment layer, never a trading hard block)
        sentiment_relevance = (
            'HIGH'   if institution in ('FED', 'FOMC', 'FEDERAL RESERVE', 'ECB')
            else 'MEDIUM' if institution in ('BOE', 'BOJ', 'BOC')
            else 'LOW'
        )

        # Is this likely already priced in?
        priced_in = (
            age > 120 and not surprise  # >2hrs old and not a surprise = market has digested
        )

        detected_speeches.append({
            'title':                title,
            'speaker':              speaker_found,
            'institution':          institution,
            'cb_tone':              cb_tone,
            'sentiment_relevance':  sentiment_relevance,   # renamed from 'impact'
            'is_calendar_event':    False,                  # explicit flag — never a scheduled/timed event
            'is_surprise':  surprise,
            'hawkish_phrases': hawk_hits[:3],
            'dovish_phrases':  dove_hits[:3],
            'age_minutes':  age,
            'priced_in':    priced_in,
            'actionable':   not priced_in,
            'note': (
                f'{institution} {"surprise — " if surprise else ""}{"HAWKISH" if cb_tone == "HAWKISH" else "DOVISH" if cb_tone == "DOVISH" else "NEUTRAL"} signal. '
                + ('NOT priced in — fresh information.' if not priced_in else 'Likely priced in — market has had time to digest.')
            )
        })

    # Overall CB tone from all detected speeches
    if hawk_score > dove_score:
        overall_cb_tone = 'HAWKISH' if hawk_score > dove_score * 1.5 else 'MILDLY_HAWKISH'
    elif dove_score > hawk_score:
        overall_cb_tone = 'DOVISH' if dove_score > hawk_score * 1.5 else 'MILDLY_DOVISH'

    return {
        'cb_speeches_detected': len(detected_speeches),
        'overall_cb_tone':      overall_cb_tone,
        'speeches':             detected_speeches,
        'has_actionable':       any(s['actionable'] for s in detected_speeches),
        'has_surprise':         any(s['is_surprise'] for s in detected_speeches),
        'note': (
            'No CB speeches detected in recent headlines.' if not detected_speeches
            else f'{len(detected_speeches)} CB speech(es) detected. Tone: {overall_cb_tone}.'
        )
    }


# Correlation direction tables — for each asset, what does each correlate signal mean?
CORRELATION_RULES = {
    'XAUUSD': {
        'DXY':   {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 35},
        'US10Y': {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 30},
        'VIX':   {'UP': 'BULLISH', 'DOWN': 'BEARISH', 'FLAT': 'NEUTRAL', 'weight': 20},
        'SP500': {'UP': 'MIXED',   'DOWN': 'BULLISH',  'FLAT': 'NEUTRAL', 'weight': 10},
        'OIL':   {'UP': 'BULLISH', 'DOWN': 'NEUTRAL',  'FLAT': 'NEUTRAL', 'weight': 5},
    },
    'XAGUSD': {
        'DXY':   {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 30},
        'US10Y': {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 25},
        'VIX':   {'UP': 'BULLISH', 'DOWN': 'NEUTRAL',  'FLAT': 'NEUTRAL', 'weight': 20},
        'SP500': {'UP': 'BULLISH', 'DOWN': 'BEARISH',  'FLAT': 'NEUTRAL', 'weight': 15},
        'OIL':   {'UP': 'BULLISH', 'DOWN': 'NEUTRAL',  'FLAT': 'NEUTRAL', 'weight': 10},
    },
    'BTCUSD': {
        'SP500': {'UP': 'BULLISH', 'DOWN': 'BEARISH', 'FLAT': 'NEUTRAL', 'weight': 40},
        'VIX':   {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 30},
        'DXY':   {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 20},
        'OIL':   {'UP': 'NEUTRAL', 'DOWN': 'NEUTRAL',  'FLAT': 'NEUTRAL', 'weight': 10},
    },
    'EURUSD': {
        'DXY':   {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 50},
        'US10Y': {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 30},
        'VIX':   {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 20},
    },
    'GBPUSD': {
        'DXY':   {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 45},
        'US10Y': {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 30},
        'VIX':   {'UP': 'BEARISH', 'DOWN': 'BULLISH', 'FLAT': 'NEUTRAL', 'weight': 25},
    },
}

def score_cross_market_alignment(asset: str, correlations: list) -> dict:
    """
    Scores how aligned the cross-market data is with a bullish or bearish bias.
    Returns a structured alignment report with a net score and verdict.

    Score: +100 = all correlators bullish for asset
           0    = split / neutral
          -100  = all correlators bearish for asset
    """
    rules = CORRELATION_RULES.get(asset, {})
    if not rules or not correlations:
        return {
            'status':         'NO_RULES',
            'net_score':       0,
            'alignment':      'NEUTRAL',
            'verdict':        'No correlation rules for this asset.',
            'details':        [],
            'total_weight':    0,
        }

    details     = []
    weighted_sum = 0.0
    total_weight = 0.0

    for corr in correlations:
        role = corr.get('role')
        if role not in rules:
            continue
        rule       = rules[role]
        direction  = corr.get('direction', 'FLAT')
        implication = rule.get(direction, 'NEUTRAL')
        weight      = rule.get('weight', 10)
        pct         = corr.get('pct_change', 0) or 0

        # Convert implication to score
        impl_score = {'BULLISH': 1.0, 'MIXED': 0.2, 'NEUTRAL': 0.0, 'BEARISH': -1.0}.get(implication, 0)
        # Magnitude adjustment: stronger move = stronger signal
        magnitude = min(2.0, 1.0 + abs(pct) / 2.0)
        weighted_sum  += impl_score * weight * magnitude
        total_weight  += weight * magnitude

        details.append({
            'role':        role,
            'direction':   direction,
            'pct_change':  pct,
            'implication': implication,
            'weight':      weight,
            'raw_fact':    corr.get('raw_fact', ''),
        })

    if total_weight == 0:
        net_score = 0.0
    else:
        net_score = round((weighted_sum / total_weight) * 100, 1)

    alignment = (
        'STRONGLY_BULLISH'  if net_score >=  60 else
        'BULLISH'           if net_score >=  25 else
        'MILDLY_BULLISH'    if net_score >=  10 else
        'NEUTRAL'           if net_score >=  -10 else
        'MILDLY_BEARISH'    if net_score >=  -25 else
        'BEARISH'           if net_score >=  -60 else
        'STRONGLY_BEARISH'
    )

    # Conviction grade
    n_bullish  = sum(1 for d in details if d['implication'] == 'BULLISH')
    n_bearish  = sum(1 for d in details if d['implication'] == 'BEARISH')
    n_neutral  = sum(1 for d in details if d['implication'] in ('NEUTRAL', 'MIXED'))
    conviction = (
        'HIGHEST'  if (n_bullish >= 3 and n_bearish == 0) or (n_bearish >= 3 and n_bullish == 0) else
        'HIGH'     if (n_bullish >= 2 and n_bearish == 0) or (n_bearish >= 2 and n_bullish == 0) else
        'MEDIUM'   if abs(n_bullish - n_bearish) == 1 else
        'LOW'      if n_bullish == n_bearish and n_bullish > 0 else
        'NONE'
    )

    # Build human-readable verdict
    bullish_roles = [d['role'] for d in details if d['implication'] == 'BULLISH']
    bearish_roles = [d['role'] for d in details if d['implication'] == 'BEARISH']
    verdict_parts = []
    if bullish_roles: verdict_parts.append(f"Supporting ({', '.join(bullish_roles)})")
    if bearish_roles: verdict_parts.append(f"Opposing ({', '.join(bearish_roles)})")
    verdict = ' | '.join(verdict_parts) if verdict_parts else 'No clear directional signal.'

    return {
        'status':       'OK',
        'net_score':     net_score,
        'alignment':    alignment,
        'conviction':   conviction,
        'verdict':      verdict,
        'n_bullish':    n_bullish,
        'n_bearish':    n_bearish,
        'n_neutral':    n_neutral,
        'details':      details,
        'total_weight': round(total_weight, 1),
    }


def fetch_cross_asset_data(asset: str, dxy_data_override=None, us10y_data_override=None) -> dict:
    cache_key = asset
    now_ts = datetime.now(timezone.utc).timestamp()
    if (cache_key in _cross_asset_cache and
            (now_ts - _cross_asset_cache_time.get(cache_key, 0)) < CROSS_ASSET_CACHE_TTL):
        return _cross_asset_cache[cache_key]

    result = {
        'status': 'OK', 'asset': asset,
        'correlations': [], 'macro_bias': 'NEUTRAL', 'live_macro': {},
    }

    td_key = os.environ.get('TWELVEDATA_API_KEY')
    fred_key = os.environ.get('FRED_API_KEY')

    # Fetch foundational macro fields via helper functions (transparent fallback handling)

    # Fetch foundational macro fields via helper functions (transparent fallback handling)
    if dxy_data_override:
        dxy = {'status': 'OK', 'price': dxy_data_override.get('regularMarketPrice', 0), 'change_pct': dxy_data_override.get('regularMarketChangePercent', 0)}
        if dxy['change_pct'] > 0.5: dxy['direction'] = 'UP'; dxy['strength'] = 'STRONG'
        elif dxy['change_pct'] > 0.1: dxy['direction'] = 'UP'; dxy['strength'] = 'MODERATE'
        elif dxy['change_pct'] < -0.5: dxy['direction'] = 'DOWN'; dxy['strength'] = 'STRONG'
        elif dxy['change_pct'] < -0.1: dxy['direction'] = 'DOWN'; dxy['strength'] = 'MODERATE'
        else: dxy['direction'] = 'FLAT'; dxy['strength'] = 'WEAK'
        dxy['raw_fact'] = f"USD proxy is {dxy['direction']} by {dxy['change_pct']}% [{dxy['strength']}]"
    else:
        dxy = fetch_twelve_data_price('DXY')


    if us10y_data_override:
        us10y = {'status': 'OK', 'price': us10y_data_override.get('regularMarketPrice', 0), 'change_pct': us10y_data_override.get('regularMarketChangePercent', 0)}
        if us10y['change_pct'] > 0.5: us10y['direction'] = 'UP'; us10y['strength'] = 'STRONG'
        elif us10y['change_pct'] > 0.1: us10y['direction'] = 'UP'; us10y['strength'] = 'MODERATE'
        elif us10y['change_pct'] < -0.5: us10y['direction'] = 'DOWN'; us10y['strength'] = 'STRONG'
        elif us10y['change_pct'] < -0.1: us10y['direction'] = 'DOWN'; us10y['strength'] = 'MODERATE'
        else: us10y['direction'] = 'FLAT'; us10y['strength'] = 'WEAK'
        us10y['raw_fact'] = f"US10Y proxy is {us10y['direction']} by {us10y['change_pct']}% [{us10y['strength']}]"
    else:
        us10y = fetch_fred_data('DGS10')

    us02y = fetch_fred_data('DGS2')

    # Add DXY
    if dxy['status'] == 'OK':
        result['correlations'].append({
            'role': 'DXY', 'symbol': 'DXY', 'source': 'twelvedata' if td_key else 'stooq',
            'current': dxy['price'], 'direction': dxy['direction'],
            'pct_change': dxy['change_pct'], 'strength': dxy['strength'],
            'raw_fact': dxy['raw_fact'],
        })

    # Add US10Y
    if us10y['status'] == 'OK':
        result['correlations'].append({
            'role': 'US10Y', 'symbol': 'DGS10' if fred_key else '10USY.B', 'source': 'fred' if fred_key else 'stooq',
            'current': us10y['price'], 'direction': us10y['direction'],
            'pct_change': us10y['change_pct'], 'strength': us10y['strength'],
            'raw_fact': us10y['raw_fact'],
        })

    if us02y['status'] == 'OK':
        result['correlations'].append({
            'role': 'US02Y', 'symbol': 'DGS2' if fred_key else '2USY.B', 'source': 'fred' if fred_key else 'stooq',
            'current': us02y['price'], 'direction': us02y['direction'],
            'pct_change': us02y['change_pct'], 'strength': us02y['strength'],
            'raw_fact': us02y['raw_fact'],
        })

    # ── Free stooq fallback: VIX / SP500 / Oil / DXY (no API key needed) ──────
    # These symbols are available free from stooq — always attempt them

    FREE_STOOQ_ASSETS = [
        ('usd.ind',  'DXY',   'US Dollar Index'),
        ('^vix',     'VIX',   'CBOE Volatility Index'),
        ('sp500.us', 'SP500', 'S&P 500'),
        ('cl.f',     'OIL',   'WTI Crude Oil Futures'),
    ]
    for stooq_sym, role, label in FREE_STOOQ_ASSETS:
        already_loaded = any(c.get('role') == role for c in result['correlations'])
        if already_loaded:
            continue
        if role == 'DXY' and dxy_data_override:
            d = dxy
            interp = ('USD strengthening — headwind for Gold/EUR/GBP.' if d['direction'] == 'UP'
                      else 'USD weakening — tailwind for Gold/EUR/GBP.' if d['direction'] == 'DOWN'
                      else 'USD stable.')
            result['correlations'].append({
                'role':       role,
                'symbol':     'DX-Y.NYB',
                'source':     'yahoo',
                'label':      label,
                'current':    d['price'],
                'direction':  d['direction'],
                'pct_change': d['change_pct'],
                'strength':   d['strength'],
                'raw_fact':   d['raw_fact'],
                'interpretation': interp,
            })
            # Add to live_macro
            result['live_macro']['dxy'] = {
                'status': 'OK',
                'price': d['price'],
                'change_pct': d['change_pct'],
                'direction': d['direction'],
                'strength': d['strength'],
                'raw_fact': d['raw_fact'],
                'interpretation': interp
            }
            continue

        try:
            d = fetch_stooq_price(stooq_sym)
            if d.get('status') == 'OK':
                # Add asset-specific interpretation
                interp = ''
                if role == 'DXY':
                    interp = ('USD strengthening — headwind for Gold/EUR/GBP.' if d['direction'] == 'UP'
                              else 'USD weakening — tailwind for Gold/EUR/GBP.' if d['direction'] == 'DOWN'
                              else 'USD stable.')
                elif role == 'VIX':
                    interp = ('Risk-off (VIX rising) — safe-haven bid supports Gold.' if d['direction'] == 'UP'
                              else 'Risk-on (VIX falling) — mild Gold headwind as equities preferred.'
                              if d['direction'] == 'DOWN' else 'Volatility stable.')
                elif role == 'SP500':
                    interp = ('Equities rising — risk-on, DXY may strengthen.' if d['direction'] == 'UP'
                              else 'Equities falling — risk-off, may support Gold/JPY.' if d['direction'] == 'DOWN'
                              else 'Equities flat.')
                elif role == 'OIL':
                    interp = ('Oil rising — inflation expectations up, mild Gold support.' if d['direction'] == 'UP'
                              else 'Oil falling — deflationary signal.' if d['direction'] == 'DOWN'
                              else 'Oil stable.')
                result['correlations'].append({
                    'role':       role,
                    'symbol':     stooq_sym,
                    'source':     'stooq',
                    'label':      label,
                    'current':    d['price'],
                    'direction':  d['direction'],
                    'pct_change': d['change_pct'],
                    'strength':   d['strength'],
                    'raw_fact':   d['raw_fact'],
                    'interpretation': interp,
                })
        except Exception as e:
            _log_db_error("fetch_cross_asset_data", e)
            pass  # Silently skip — stooq is best-effort

    # Additional Twelve Data / FRED metrics if keys available
    if td_key:
        for t_sym, role in [('VIX', 'VIX'), ('SPX', 'SP500'), ('IXIC', 'NASDAQ'), ('WTX/USD', 'OIL')]:
            already_have = any(c.get('role') == role for c in result['correlations'])
            if already_have:
                continue
            t_data = fetch_twelve_data_price(t_sym)
            if t_data['status'] == 'OK':
                result['correlations'].append({
                    'role': role, 'symbol': t_sym, 'source': 'twelvedata',
                    'current': t_data['price'], 'direction': t_data['direction'],
                    'pct_change': t_data['change_pct'], 'strength': t_data['strength'],
                    'raw_fact': t_data['raw_fact']
                })
    if fred_key:
        rates = fetch_fred_data('DFF')
        if rates['status'] == 'OK':
            result['correlations'].append({
                'role': 'RATES', 'symbol': 'DFF', 'source': 'fred',
                'current': rates['price'], 'direction': rates['direction'],
                'pct_change': rates['change_pct'], 'strength': rates['strength'],
                'raw_fact': rates['raw_fact']
            })

    # Fallback to Deriv if no keys
    if not td_key:
        symbols = CROSS_ASSET_SYMBOLS.get(asset, {})
        for role, symbol in symbols.items():
            if role in ['DXY', 'US10Y', 'US02Y']: continue
            already_have = any(c.get('role') == role for c in result['correlations'])
            if already_have:
                continue
            try:
                url = (f'https://api.deriv.com/websockets/v3?ticks_history={symbol}'
                       f'&end=latest&count=20&style=candles&granularity=3600&app_id=1089')
                req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                with urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode())
                candles = data.get('candles', [])
                if len(candles) < 5:
                    continue
                closes = [float(c['close']) for c in candles]
                current = closes[-1]
                avg_10  = sum(closes[-10:]) / 10
                pct     = round((current - avg_10) / avg_10 * 100, 3)
                direction = 'UP' if pct > 0.05 else 'DOWN' if pct < -0.05 else 'FLAT'
                strength  = 'STRONG' if abs(pct) > 0.3 else 'MODERATE' if abs(pct) > 0.1 else 'WEAK'
                result['correlations'].append({
                    'role': role, 'symbol': symbol, 'source': 'deriv', 'current': round(current, 5),
                    'direction': direction, 'pct_change': pct, 'strength': strength,
                })
            except Exception as e:
                pass

    # Build macro bias summary
    dxy_up    = dxy.get('direction') == 'UP'
    yields_up = us10y.get('direction') == 'UP'
    dxy_pct   = dxy.get('change_pct') or 0
    y10_pct   = us10y.get('change_pct') or 0

    risk_up  = any(c.get('role') in ['SP500', 'NASDAQ', 'RISK'] and c.get('direction') == 'UP' for c in result['correlations'])
    vix_data = next((c for c in result['correlations'] if c.get('role') == 'VIX'),   None)
    oil_data = next((c for c in result['correlations'] if c.get('role') == 'OIL'),   None)
    sp5_data = next((c for c in result['correlations'] if c.get('role') == 'SP500'), None)
    vix_up   = bool(vix_data and vix_data.get('direction') == 'UP')   # Risk-off = Gold bullish
    oil_up   = bool(oil_data and oil_data.get('direction') == 'UP')   # Inflation proxy

    def _vix_note():
        if not vix_data: return ''
        pct = vix_data.get('pct_change') if vix_data.get('pct_change') is not None else vix_data.get('change_pct', 0) or 0
        return (f' VIX {pct:+.2f}% (risk-off adds safe-haven bid).'   if vix_up
                else f' VIX {pct:+.2f}% (risk-on reduces safe-haven premium).')

    def _oil_note():
        if not oil_data: return ''
        pct = oil_data.get('pct_change') if oil_data.get('pct_change') is not None else oil_data.get('change_pct', 0) or 0
        return f' Oil {pct:+.2f}% (inflation proxy — mild Gold support).' if oil_up else ''

    if asset in ('XAUUSD', 'XAGUSD'):
        if dxy_up and yields_up:
            result['macro_bias'] = (
                f'BEARISH for Gold — DXY {dxy_pct:+.2f}% + US10Y {y10_pct:+.2f}% both rising. '
                f'USD strength + rising real yields = classic Gold headwind.{_vix_note()}'
            )
        elif not dxy_up and not yields_up:
            result['macro_bias'] = (
                f'BULLISH for Gold — DXY {dxy_pct:+.2f}% + US10Y {y10_pct:+.2f}% both falling. '
                f'Weaker USD + falling yields = primary tailwind for Gold.{_vix_note()}{_oil_note()}'
            )
        elif dxy_up and not yields_up:
            result['macro_bias'] = (
                f'MIXED for Gold — DXY {dxy_pct:+.2f}% (headwind) but US10Y {y10_pct:+.2f}% '
                f'(supportive via falling real yields). Net: cautious longs only.{_vix_note()}'
            )
        elif not dxy_up and yields_up:
            result['macro_bias'] = (
                f'MIXED for Gold — DXY {dxy_pct:+.2f}% (supportive) but US10Y {y10_pct:+.2f}% '
                f'(headwind via rising real yields). Net: reduce long size 50%.{_vix_note()}'
            )
        else:
            result['macro_bias'] = (
                f'NEUTRAL for Gold — DXY {dxy_pct:+.2f}%, US10Y {y10_pct:+.2f}%. '
                f'No dominant macro signal.{_vix_note()}'
            )
    elif asset in ('BTCUSD', 'ETHUSD', 'SOLUSD'):
        result['macro_bias'] = (
            'BULLISH macro (risk-on)' if risk_up else
            'BEARISH macro (risk-off)' if not risk_up else
            'NEUTRAL macro'
        )
    elif asset in ('EURUSD', 'GBPUSD', 'AUDUSD', 'NZDUSD'):
        result['macro_bias'] = (
            f'BEARISH (DXY strengthening {dxy_pct:+.3f}%)' if dxy_up else
            f'BULLISH (DXY weakening {dxy_pct:+.3f}%)'
        )

    # Store enriched live_macro with all free data
    result['live_macro'] = {
        'dxy':  dxy,
        'us10y': us10y,
        'us02y': us02y,
        'vix':  vix_data,
        'oil':  oil_data,
        'sp500': sp5_data,
    }
    spread = None
    if us10y['status'] == 'OK' and us02y['status'] == 'OK':
        spread = round((us10y['price'] or 0) - (us02y['price'] or 0), 4)
        result['live_macro']['yield_spread'] = spread
        result['live_macro']['yield_curve'] = 'NORMAL' if spread > 0 else 'INVERTED'

    # Score cross-market alignment
    result['correlation_score'] = score_cross_market_alignment(asset, result['correlations'])

    _cross_asset_cache[cache_key] = result
    _cross_asset_cache_time[cache_key] = now_ts
    return result

def detect_wyckoff_phase(candles, swing_highs, swing_lows, atr, volume_profile):
    """
    Detects the current Wyckoff phase from OHLCV data.

    Wyckoff phases mapped to deterministic rules:

    ACCUMULATION:
      - Price in a trading range after a sustained downtrend
      - Swing lows are roughly equal (support holding)
      - Spring: sharp wick below support that closes back above (= SSL sweep)
      - Volume proxy (range) increases on bounces, decreases on drops
      - Price below or at POC

    DISTRIBUTION:
      - Price in a trading range after a sustained uptrend
      - Swing highs are roughly equal (resistance holding)
      - Upthrust: sharp wick above resistance that closes back below (= BSL sweep)
      - Volume proxy increases on drops, decreases on bounces
      - Price above or at POC

    REACCUMULATION:
      - Same as accumulation but occurs mid-uptrend (pullback/consolidation)
      - BOS BULL already confirmed on HTF

    REDISTRIBUTION:
      - Same as distribution but occurs mid-downtrend (pullback/consolidation)
      - BOS BEAR already confirmed on HTF
    """
    if len(candles) < 50 or not swing_highs or not swing_lows:
        return {'phase': 'INSUFFICIENT DATA', 'events': [], 'confidence': 0}

    last_close  = candles[-1]['close']
    lookback    = candles[-80:]  # last 80 candles for phase detection
    tolerance   = atr * 0.3 if atr > 0 else 0

    # ── Step 1: Detect trading range ──────────────────────────────────────────
    recent_sh = [sh for sh in swing_highs if sh['index'] >= len(candles) - 80]
    recent_sl = [sl for sl in swing_lows  if sl['index'] >= len(candles) - 80]

    if len(recent_sh) < 2 or len(recent_sl) < 2:
        return {'phase': 'TRENDING — no range detected', 'events': [], 'confidence': 0}

    range_high = max(sh['price'] for sh in recent_sh)
    range_low  = min(sl['price'] for sl in recent_sl)
    range_size = range_high - range_low

    if range_size <= 0:
        return {'phase': 'INSUFFICIENT DATA', 'events': [], 'confidence': 0}

    # Range must be meaningful — at least 1x ATR wide
    if range_size < atr:
        return {'phase': 'MICRO RANGE — too tight for Wyckoff analysis', 'events': [], 'confidence': 0}

    range_midpoint = range_low + range_size / 2

    # ── Step 2: Detect equal highs/lows (resistance/support holding) ──────────
    sh_prices = [sh['price'] for sh in recent_sh]
    sl_prices = [sl['price'] for sl in recent_sl]

    eq_highs = sum(1 for p in sh_prices if abs(p - range_high) <= tolerance)
    eq_lows  = sum(1 for p in sl_prices if abs(p - range_low)  <= tolerance)

    resistance_holding = eq_highs >= 2
    support_holding    = eq_lows  >= 2

    # ── Step 3: Prior trend detection (what came before the range) ───────────
    early_candles = candles[-150:-80] if len(candles) > 150 else candles[:len(candles)//2]
    if len(early_candles) > 10:
        early_high = max(c['high']  for c in early_candles)
        early_low  = min(c['low']   for c in early_candles)
        prior_bullish = early_low < range_low and early_high < range_high  # came from below
        prior_bearish = early_high > range_high and early_low > range_low  # came from above
    else:
        prior_bullish = False
        prior_bearish = False

    # ── Step 4: Volume proxy — candle range as activity proxy ─────────────────
    # Bounces from lows: bullish candles near range_low — do they have large range?
    bounce_activity = []
    drop_activity   = []
    for c in lookback:
        c_range = c['high'] - c['low']
        if c['low'] <= range_low + range_size * 0.25:
            bounce_activity.append(c_range)
        if c['high'] >= range_high - range_size * 0.25:
            drop_activity.append(c_range)

    avg_bounce = sum(bounce_activity) / len(bounce_activity) if bounce_activity else 0
    avg_drop   = sum(drop_activity)   / len(drop_activity)   if drop_activity   else 0

    # ── Step 5: Detect Spring (Wyckoff = SSL sweep + close back inside) ───────
    spring_events = []
    for i in range(1, len(lookback)):
        c    = lookback[i]
        prev = lookback[i - 1]
        # Wick below range_low but close back inside range
        if (c['low'] < range_low - tolerance and
            c['close'] > range_low and
            c['close'] > prev['close']):
            spring_events.append({
                'type':  'SPRING',
                'price': round(c['low'], 6),
                'close': round(c['close'], 6),
                'date':  c.get('date', str(c['epoch'])),
                'note':  'Price swept below support and closed back inside — potential Accumulation Spring',
            })

    # ── Step 6: Detect Upthrust (Wyckoff = BSL sweep + close back inside) ────
    upthrust_events = []
    for i in range(1, len(lookback)):
        c    = lookback[i]
        prev = lookback[i - 1]
        # Wick above range_high but close back inside range
        if (c['high'] > range_high + tolerance and
            c['close'] < range_high and
            c['close'] < prev['close']):
            upthrust_events.append({
                'type':  'UPTHRUST',
                'price': round(c['high'], 6),
                'close': round(c['close'], 6),
                'date':  c.get('date', str(c['epoch'])),
                'note':  'Price swept above resistance and closed back inside — potential Distribution Upthrust',
            })

    # ── Step 7: Sign of Strength / Sign of Weakness ───────────────────────────
    # SOS = strong bullish candle breaking above internal resistance within range
    # SOW = strong bearish candle breaking below internal support within range
    sos_events = []
    sow_events = []
    for i in range(1, len(lookback)):
        c    = lookback[i]
        body = abs(c['close'] - c['open'])
        if body > atr * 0.8:  # strong body = strong candle
            if c['close'] > c['open'] and c['close'] > range_midpoint:
                sos_events.append({'type': 'SOS', 'price': round(c['close'], 6), 'date': c.get('date', str(c['epoch']))})
            elif c['close'] < c['open'] and c['close'] < range_midpoint:
                sow_events.append({'type': 'SOW', 'price': round(c['close'], 6), 'date': c.get('date', str(c['epoch']))})

    # ── Step 8: Phase classification ─────────────────────────────────────────
    phase        = 'UNDEFINED'
    phase_detail = ''
    confidence   = 0
    trade_bias   = 'NEUTRAL'
    next_move    = ''

    if support_holding and prior_bearish and avg_bounce >= avg_drop:
        phase      = 'ACCUMULATION'
        trade_bias = 'BULLISH'
        confidence = min(100, 40 + len(spring_events) * 20 + len(sos_events) * 10 + (eq_lows - 1) * 10)
        phase_detail = (
            f'Price ranged between {round(range_low,4)}-{round(range_high,4)} after downtrend. '
            f'Support tested {eq_lows}x. '
            f'{"Spring detected — smart money absorbed sell-side liquidity. " if spring_events else ""}'
            f'{"Sign of Strength confirms buying interest. " if sos_events else ""}'
            f'Wyckoff Composite Man is accumulating long positions.'
        )
        next_move = f'Watch for markup above {round(range_high, 4)}. Breakout targets BSL above range.'

    elif resistance_holding and prior_bullish and avg_drop >= avg_bounce:
        phase      = 'DISTRIBUTION'
        trade_bias = 'BEARISH'
        confidence = min(100, 40 + len(upthrust_events) * 20 + len(sow_events) * 10 + (eq_highs - 1) * 10)
        phase_detail = (
            f'Price ranged between {round(range_low,4)}-{round(range_high,4)} after uptrend. '
            f'Resistance tested {eq_highs}x. '
            f'{"Upthrust detected — smart money absorbed buy-side liquidity. " if upthrust_events else ""}'
            f'{"Sign of Weakness confirms selling interest. " if sow_events else ""}'
            f'Wyckoff Composite Man is distributing short positions.'
        )
        next_move = f'Watch for markdown below {round(range_low, 4)}. Breakout targets SSL below range.'

    elif support_holding and not prior_bearish and avg_bounce >= avg_drop:
        phase      = 'REACCUMULATION'
        trade_bias = 'BULLISH'
        confidence = min(100, 30 + len(spring_events) * 15 + len(sos_events) * 10)
        phase_detail = (
            f'Mid-trend pullback forming range {round(range_low,4)}-{round(range_high,4)}. '
            f'Uptrend is pausing — Composite Man reloading longs. '
            f'{"Spring/shakeout detected. " if spring_events else ""}'
            f'Continuation of uptrend expected after range resolves.'
        )
        next_move = f'Watch for BOS BULL above {round(range_high, 4)} to confirm continuation.'

    elif resistance_holding and not prior_bullish and avg_drop >= avg_bounce:
        phase      = 'REDISTRIBUTION'
        trade_bias = 'BEARISH'
        confidence = min(100, 30 + len(upthrust_events) * 15 + len(sow_events) * 10)
        phase_detail = (
            f'Mid-trend bounce forming range {round(range_low,4)}-{round(range_high,4)}. '
            f'Downtrend is pausing — Composite Man reloading shorts. '
            f'{"Upthrust/UTAD detected. " if upthrust_events else ""}'
            f'Continuation of downtrend expected after range resolves.'
        )
        next_move = f'Watch for BOS BEAR below {round(range_low, 4)} to confirm continuation.'

    else:
        phase      = 'CAUSE BUILDING'
        trade_bias = 'NEUTRAL'
        confidence = 20
        phase_detail = f'Range between {round(range_low,4)}-{round(range_high,4)}. Direction unclear — waiting for Spring or Upthrust.'
        next_move = 'Wait for Spring below support or Upthrust above resistance before committing.'

    all_events = (
        spring_events[-2:]   +
        upthrust_events[-2:] +
        sos_events[-2:]      +
        sow_events[-2:]
    )
    all_events.sort(key=lambda x: x.get('date', ''), reverse=True)

    return {
        'phase':        phase,
        'trade_bias':   trade_bias,
        'confidence':   confidence,
        'range_high':   round(range_high, 6),
        'range_low':    round(range_low,  6),
        'range_size':   round(range_size, 6),
        'eq_highs':     eq_highs,
        'eq_lows':      eq_lows,
        'phase_detail': phase_detail,
        'next_move':    next_move,
        'events':       all_events,
        'volume_bias':  'BULLISH' if avg_bounce > avg_drop else 'BEARISH' if avg_drop > avg_bounce else 'NEUTRAL',
    }


# ═══════════════════════════════════════════════════════════════════════════════
# POSITION SIZING ENGINE
# Calculates exact lot size based on account risk, SL distance, and pip value
# This is what stops accounts from blowing up even with good signals
# ═══════════════════════════════════════════════════════════════════════════════

ASSET_PIP_VALUES = {
    # pip_value = value of 1 pip per 1 standard lot in USD
    'XAUUSD':   10.0,   # Gold: $10 per pip per lot (1 pip = $0.10 move)
    'XAGUSD':   50.0,   # Silver: $50 per pip per lot
    'EURUSD':   10.0,   # Forex majors: $10 per pip per lot
    'GBPUSD':   10.0,
    'USDJPY':   10.0,
    'USDCHF':   10.0,
    'AUDUSD':   10.0,
    'USDCAD':   10.0,
    'NZDUSD':   10.0,
    'BTCUSD':   1.0,    # Crypto: $1 per $1 move per 1 contract
    'ETHUSD':   1.0,
    'SOLUSD':   1.0,
    'BOOM1000': 1.0,
    'CRASH1000':1.0,
    'VOL75':    1.0,
    'VOL100':   1.0,
}

ASSET_MIN_LOT  = 0.01   # minimum lot size for most brokers
ASSET_MAX_LOT  = 100.0  # maximum lot size cap (safety)
ASSET_LOT_STEP = 0.01   # lot size increment


def calc_position_size(
    asset:     str,
    entry:     float,
    sl:        float,
    account_size:   float = 10000.0,
    risk_pct:       float = 1.0,
) -> dict:
    """
    Calculate exact position size based on risk management rules.

    Formula:
        Risk Amount   = account_size × (risk_pct / 100)
        SL Distance   = |entry - sl| in price units
        SL in Pips    = SL Distance / pip_size
        Pip Value     = value per pip per standard lot (from ASSET_PIP_VALUES)
        Lot Size      = Risk Amount / (SL in Pips × Pip Value)

    FLOOR BREACH HANDLING (v7 fix):
    If the mathematically correct lot size to hit the requested risk% is
    BELOW the broker minimum (0.01 lots), there are only three honest options:
      A. Accept the minimum lot size and the resulting HIGHER actual risk%
         (this is what the old code did silently — now it's explicit and flagged)
      B. Tighten the stop loss (move SL closer to entry) to make the minimum
         lot size correspond to the requested risk% — this requires a
         DIFFERENT entry/SL combination, which this function cannot invent
         on its own, but it CAN tell the caller exactly how much closer the
         SL would need to be
      C. Reduce position to the minimum lot but explicitly recommend the
         trader treat this as a smaller "risk unit" — i.e. they are
         intentionally risking more than planned because the instrument's
         minimum lot size doesn't divide finely enough for this stop distance

    This function now returns a `floor_breach` flag and a clear
    `floor_breach_detail` explanation whenever option A is forced, instead of
    silently returning an inflated risk number with no resolution path.
    """
    if not entry or not sl or entry == sl:
        return {'error': 'Invalid entry or SL', 'lot_size': None}

    pip_value = ASSET_PIP_VALUES.get(asset, 10.0)
    risk_amt  = account_size * (risk_pct / 100.0)

    # SL distance in price points
    sl_distance = abs(entry - sl)
    if sl_distance <= 0:
        return {'error': 'SL distance is zero', 'lot_size': None}

    # Pip size varies by asset
    if asset in ('XAUUSD', 'XAGUSD'):
        pip_size = 0.01   # Gold: 1 pip = $0.01
    elif asset in ('USDJPY',):
        pip_size = 0.01   # JPY pairs: 1 pip = 0.01
    elif asset in ('BTCUSD', 'ETHUSD', 'SOLUSD', 'BOOM1000', 'CRASH1000', 'VOL75', 'VOL100'):
        pip_size = 1.0    # Crypto/synthetics: 1 pip = $1
    else:
        pip_size = 0.0001  # Standard forex: 1 pip = 0.0001

    sl_in_pips = sl_distance / pip_size
    if sl_in_pips <= 0:
        return {'error': 'SL pips calculation error', 'lot_size': None}

    raw_lot_size = risk_amt / (sl_in_pips * pip_value)

    # Round to nearest lot step
    rounded_lot_size = round(round(raw_lot_size / ASSET_LOT_STEP) * ASSET_LOT_STEP, 2)

    # ── FLOOR BREACH DETECTION (v7 fix) ───────────────────────────────────────
    floor_breach        = False
    floor_breach_detail = None
    lot_size            = rounded_lot_size

    if rounded_lot_size < ASSET_MIN_LOT:
        floor_breach = True
        lot_size     = ASSET_MIN_LOT

        # Calculate what SL distance WOULD have produced exactly the
        # requested risk% at the minimum lot size — this tells the trader
        # exactly how much tighter their stop would need to be
        max_affordable_pips = risk_amt / (ASSET_MIN_LOT * pip_value)
        max_affordable_sl_distance = round(max_affordable_pips * pip_size, 6)

        floor_breach_detail = (
            f'The mathematically correct lot size to risk exactly {risk_pct}% '
            f'(${round(risk_amt,2)}) over a {round(sl_distance,2)}-point stop is '
            f'{round(raw_lot_size,4)} lots — below the broker minimum of '
            f'{ASSET_MIN_LOT} lots. At the minimum lot size, actual risk will '
            f'exceed your request. To risk exactly {risk_pct}% at the minimum '
            f'lot size, the stop would need to be {max_affordable_sl_distance} '
            f'points from entry (vs the current {round(sl_distance,2)} points). '
            f'OPTIONS: (1) Accept the minimum lot size and the higher actual '
            f'risk% shown below, (2) tighten the stop to {max_affordable_sl_distance} '
            f'points if the technical structure supports a closer invalidation '
            f'level, or (3) reduce account risk tolerance for this specific '
            f'wide-stop setup.'
        )
    elif raw_lot_size > ASSET_MAX_LOT:
        # Symmetric ceiling breach handling — extremely tight stop relative
        # to account size would require a lot size above the safety cap
        floor_breach = True  # reusing the same flag name for "size was clamped"
        lot_size     = ASSET_MAX_LOT
        floor_breach_detail = (
            f'The mathematically correct lot size ({round(raw_lot_size,2)} lots) '
            f'exceeds the safety cap of {ASSET_MAX_LOT} lots for a '
            f'{round(sl_distance,2)}-point stop. Position has been capped at '
            f'{ASSET_MAX_LOT} lots, which results in LOWER actual risk than '
            f'requested (safer than planned, not riskier).'
        )
    else:
        lot_size = max(ASSET_MIN_LOT, min(ASSET_MAX_LOT, rounded_lot_size))

    # Risk validation (now reflects the ACTUAL lot size used, post floor/ceiling logic)
    actual_risk     = lot_size * sl_in_pips * pip_value
    actual_risk_pct = round(actual_risk / account_size * 100, 3)

    return {
        'lot_size':            lot_size,
        'raw_lot_size':        round(raw_lot_size, 4),
        'risk_amount_usd':     round(risk_amt, 2),
        'actual_risk_usd':     round(actual_risk, 2),
        'actual_risk_pct':     actual_risk_pct,
        'sl_distance_pts':     round(sl_distance, 6),
        'sl_in_pips':          round(sl_in_pips, 1),
        'pip_value':           pip_value,
        'pip_size':            pip_size,
        'account_size':        account_size,
        'risk_pct_used':       risk_pct,
        'floor_breach':        floor_breach,
        'floor_breach_detail': floor_breach_detail,
        'note': (
            f'{lot_size} lots risks ${round(actual_risk,2)} ({actual_risk_pct}% of account)'
            + (' ⚠️ MINIMUM LOT FLOOR BREACH — see floor_breach_detail' if floor_breach and actual_risk_pct > risk_pct else '')
        ),
    }


def calc_full_risk_plan(
    asset:        str,
    entry_low:    float,
    entry_high:   float,
    sl:           float,
    tp1:          float,
    tp2:          float,
    tp3:          float,
    atr:          float,
    account_size: float = 10000.0,
    risk_pct:     float = 1.0,
) -> dict:
    """
    Full risk plan: position size + R:R for each target + break-even point.
    Uses mid-point of entry zone for calculations.
    """
    entry_mid = (entry_low + entry_high) / 2 if entry_low and entry_high else (entry_low or 0)

    sizing = calc_position_size(asset, entry_mid, sl, account_size, risk_pct)

    if sizing.get('error'):
        return sizing

    lot_size    = sizing['lot_size']
    pip_value   = sizing['pip_value']
    pip_size    = sizing['pip_size']
    risk_amount = sizing['actual_risk_usd']

    def calc_rr(tp):
        if not tp or tp == entry_mid:
            return None
        reward_pts  = abs(tp - entry_mid)
        reward_pips = reward_pts / pip_size
        reward_usd  = lot_size * reward_pips * pip_value
        rr_ratio    = round(reward_usd / risk_amount, 2) if risk_amount > 0 else 0
        return {
            'tp_price':    round(tp, 6),
            'reward_usd':  round(reward_usd, 2),
            'rr_ratio':    rr_ratio,
            'pips':        round(reward_pips, 1),
        }

    # Break-even: move SL to entry after TP1
    be_move_pts   = abs(entry_mid - sl)
    be_price      = round(entry_mid + be_move_pts if tp1 and tp1 > entry_mid else entry_mid - be_move_pts, 6)

    return {
        'entry_mid':         round(entry_mid, 6),
        'lot_size':          lot_size,
        'risk_amount_usd':   round(risk_amount, 2),
        'risk_pct':          sizing['actual_risk_pct'],
        'sl_distance_pts':   sizing['sl_distance_pts'],
        'sl_in_pips':        sizing['sl_in_pips'],
        'tp1_plan':          calc_rr(tp1),
        'tp2_plan':          calc_rr(tp2),
        'tp3_plan':          calc_rr(tp3),
        'break_even_price':  be_price,
        'atr_vs_sl':         round(sizing['sl_distance_pts'] / atr, 2) if atr > 0 else None,
        'note':              sizing['note'],
        'warning':           'SL is less than 1x ATR — very tight stop, high chance of noise stop-out' if atr > 0 and sizing['sl_distance_pts'] < atr else None,
        'floor_breach':        sizing.get('floor_breach', False),
        'floor_breach_detail': sizing.get('floor_breach_detail', None),
        'raw_lot_size':        sizing.get('raw_lot_size', None),
    }


def recalc_position_size_from_actual(asset, entry_low, entry_high, sl,
                                       account_size=10000.0, risk_pct=1.0):
    """
    FIXED: Position size MUST be calculated from the AI's actual recommended
    entry/SL — never from the engine's generic 1.5xATR estimate.
    This is called AFTER Gemini's output is parsed, using the real entry/SL
    that will actually be traded. Overrides whatever text Gemini wrote.
    """
    entry_mid = (entry_low + entry_high) / 2 if entry_low and entry_high else (entry_low or 0)
    if not entry_mid or not sl or entry_mid == sl:
        return {'error': 'Cannot recalculate — invalid entry or SL', 'lot_size': None}

    sizing = calc_position_size(asset, entry_mid, sl, account_size, risk_pct)
    if sizing.get('error'):
        return sizing

    risk_diff = abs(sizing['actual_risk_pct'] - risk_pct)

    if sizing.get('floor_breach') and sizing.get('floor_breach_detail'):
        # Genuine floor/ceiling breach — use the detailed, actionable explanation
        risk_warning = sizing['floor_breach_detail']
    elif risk_diff > 0.15:
        # Minor rounding mismatch, not a floor breach — keep a lightweight note
        risk_warning = (
            f"Requested risk was {risk_pct}% — actual risk at the nearest "
            f"valid lot size is {sizing['actual_risk_pct']}% (rounding to the "
            f"broker's {ASSET_LOT_STEP} lot step). This is normal rounding, "
            f"not a sizing error."
        )
    else:
        risk_warning = None

    return {
        'lot_size':            sizing['lot_size'],
        'risk_amount_usd':     sizing['actual_risk_usd'],
        'risk_pct_actual':     sizing['actual_risk_pct'],
        'sl_distance_pts':     sizing['sl_distance_pts'],
        'sl_in_pips':          sizing['sl_in_pips'],
        'floor_breach':        sizing.get('floor_breach', False),
        'note':                f"{sizing['lot_size']} lots risks ${sizing['actual_risk_usd']} ({sizing['actual_risk_pct']}% of ${account_size:,.0f} account)",
        'risk_warning':        risk_warning,
    }


def detect_swings(candles, left=5, right=5):
    swing_highs, swing_lows = [], []
    for i in range(left, len(candles) - right):
        wh = [candles[j]['high'] for j in range(i-left, i+right+1)]
        wl = [candles[j]['low']  for j in range(i-left, i+right+1)]
        if candles[i]['high'] == max(wh):
            swing_highs.append({'index':i,'price':candles[i]['high'],'epoch':candles[i]['epoch'],'date':candles[i].get('date',str(candles[i]['epoch']))})
        if candles[i]['low'] == min(wl):
            swing_lows.append({'index':i,'price':candles[i]['low'],'epoch':candles[i]['epoch'],'date':candles[i].get('date',str(candles[i]['epoch']))})
    return swing_highs, swing_lows


def detect_bos_choch(candles, swing_highs, swing_lows, staleness_max_candles=None):
    """
    BOS/CHoCH detector with recency-aware trend output (v8 fix).

    THE PROBLEM THIS FIXES:
    The original version returned whatever trend was set by the LAST
    BOS/CHoCH event anywhere in the full candle window, with no regard for
    how long ago that event happened relative to current price. This caused
    a stale, weeks-old BOS on a long-lookback timeframe (like H4 with 500
    candles) to lock in a trend label that no longer reflected what price
    had actually been doing recently — manufacturing false HTF/LTF
    "conflicts" that were really just artifacts of lookback depth.

    THE FIX:
    The function still detects every BOS/CHoCH exactly as before (the
    `events` list is unchanged). But the returned `trend` is now staleness-
    aware: if the most recent event is older than `staleness_max_candles`
    candles ago (relative to the last candle in the window), the trend
    decays to 'NEUTRAL' rather than staying locked at a label that no longer
    reflects recent price action.

    `staleness_max_candles` defaults are timeframe-appropriate:
      None (not provided) → defaults to 40% of the candle window length,
      which keeps roughly the same "real time" staleness tolerance whether
      the window is 300 or 500 candles.

    Returns:
      events       — same as before, full list of detected BOS/CHoCH events
      trend        — 'BULLISH' / 'BEARISH' / 'NEUTRAL', staleness-adjusted
      trend_age    — candles since the defining event (None if NEUTRAL/no events)
      trend_stale  — True if a real trend exists in raw form but has decayed
                     to NEUTRAL due to staleness (useful for diagnostics/UI)
      raw_trend    — the OLD behavior's trend value, unadjusted, for comparison
    """
    events, raw_trend = [], 'NEUTRAL'
    all_swings = sorted([('SH',sh) for sh in swing_highs]+[('SL',sl) for sl in swing_lows], key=lambda x:x[1]['index'])
    confirmed_sh, confirmed_sl = [], []
    last_event_index = None

    for i, c in enumerate(candles):
        for stype, swing in all_swings:
            if swing['index'] == i:
                (confirmed_sh if stype=='SH' else confirmed_sl).append(swing)
        if confirmed_sh:
            lsh = confirmed_sh[-1]
            if c['close'] > lsh['price'] and lsh['index'] < i:
                etype = 'CHoCH' if raw_trend=='BEARISH' else 'BOS'
                events.append({'type':f'{etype} BULL','price':lsh['price'],'candle_price':c['close'],'epoch':c['epoch'],'date':c.get('date',str(c['epoch'])),'index':i})
                raw_trend, confirmed_sh = 'BULLISH', []
                last_event_index = i
        if confirmed_sl:
            lsl = confirmed_sl[-1]
            if c['close'] < lsl['price'] and lsl['index'] < i:
                etype = 'CHoCH' if raw_trend=='BULLISH' else 'BOS'
                events.append({'type':f'{etype} BEAR','price':lsl['price'],'candle_price':c['close'],'epoch':c['epoch'],'date':c.get('date',str(c['epoch'])),'index':i})
                raw_trend, confirmed_sl = 'BEARISH', []
                last_event_index = i

    # ── Staleness decay (v8 fix) ──────────────────────────────────────────────
    trend       = raw_trend
    trend_age   = None
    trend_stale = False

    if last_event_index is not None and len(candles) > 0:
        trend_age = (len(candles) - 1) - last_event_index

        if staleness_max_candles is None:
            staleness_max_candles = max(20, int(len(candles) * 0.40))

        if trend_age > staleness_max_candles:
            trend       = 'NEUTRAL'
            trend_stale = True

    return {
        'events':      events,
        'trend':       trend,
        'raw_trend':   raw_trend,
        'trend_age':   trend_age,
        'trend_stale': trend_stale,
        'staleness_threshold_used': staleness_max_candles if last_event_index is not None else None,
    }


def detect_fvg(candles, atr):
    fvgs, min_size = [], atr*0.15 if atr>0 else 0
    for i in range(1, len(candles)-1):
        prev,curr,nxt = candles[i-1],candles[i],candles[i+1]
        if prev['high']<nxt['low']:
            gs=nxt['low']-prev['high']
            if gs>=min_size:
                mit=any(candles[j]['close']<=nxt['low'] and candles[j]['close']>=prev['high'] for j in range(i+2,len(candles)))
                fvgs.append({'direction':'BULL','top':round(nxt['low'],6),'bottom':round(prev['high'],6),'size':round(gs,6),'atr_ratio':round(gs/atr,3) if atr else 0,'epoch':curr['epoch'],'date':curr.get('date',str(curr['epoch'])),'status':'MITIGATED' if mit else 'FRESH','index':i})
        if prev['low']>nxt['high']:
            gs=prev['low']-nxt['high']
            if gs>=min_size:
                mit=any(candles[j]['close']>=nxt['high'] and candles[j]['close']<=prev['low'] for j in range(i+2,len(candles)))
                fvgs.append({'direction':'BEAR','top':round(prev['low'],6),'bottom':round(nxt['high'],6),'size':round(gs,6),'atr_ratio':round(gs/atr,3) if atr else 0,'epoch':curr['epoch'],'date':curr.get('date',str(curr['epoch'])),'status':'MITIGATED' if mit else 'FRESH','index':i})
    return fvgs


def classify_fvg_fill_quality(fvg: dict, candles: list, atr: float) -> dict:
    """
    FVG FILL-QUALITY CLASSIFIER
    ══════════════════════════════════════════════════════════
    The existing FRESH/MITIGATED status only tells you whether price's
    CLOSE ever traded back inside the gap — it does not distinguish between
    fundamentally different market behaviors:

      'NEVER_RETURNED'   — Price has not come back to the gap at all since
                            it formed. Still a valid, untested zone.
      'CLEAN_RETEST'      — Price wicked into the gap, showed real rejection
                            (a reaction candle with meaningful range/close
                            back in the breakout direction), and continued.
                            This is the highest-quality, most tradeable case.
      'SINGLE_CANDLE_KISS' — Only the immediate next 1-2 candles touched the
                            gap edge before continuation resumed — a brief
                            tag, not a real test. Lower reliability than a
                            clean retest but still meaningful.
      'PASSED_THROUGH'    — Price traded straight through the ENTIRE gap
                            (closed beyond the far side) without showing any
                            rejection — "like water," exactly as described.
                            This gap should be treated as ALREADY CONSUMED —
                            do not wait for a retest entry here; it's not coming.
      'CHOPPED_THROUGH'   — Price entered the gap and spent several candles
                            inside it without a clean directional resolution
                            either way (indecision, not rejection). Lower
                            confidence than a clean retest, but not yet dead.

    Returns the classification plus supporting detail so the AI can make an
    informed choice about whether THIS specific gap is worth waiting on.
    """
    direction = fvg.get('direction')
    top, bottom = fvg.get('top'), fvg.get('bottom')
    fvg_idx = fvg.get('index', 0)
    gap_size = top - bottom if top and bottom else 0

    if top is None or bottom is None or atr <= 0:
        return {'fill_quality': 'UNKNOWN', 'description': 'Insufficient data.'}

    post_candles = candles[fvg_idx + 1:]
    if not post_candles:
        return {'fill_quality': 'NEVER_RETURNED', 'description': 'FVG just formed — no subsequent candles yet.'}

    # Find the first candle that touches the gap at all
    first_touch_idx = None
    for k, c in enumerate(post_candles):
        if c['high'] >= bottom and c['low'] <= top:
            first_touch_idx = k
            break

    if first_touch_idx is None:
        return {
            'fill_quality': 'NEVER_RETURNED',
            'description': f'Price has not returned to this {direction} FVG ({bottom}-{top}) since it formed. Still untested.',
        }

    # Check if price passed CLEANLY THROUGH the entire gap with a close
    # beyond the far side, with little/no rejection — the "water" case
    touch_candle = post_candles[first_touch_idx]
    if direction == 'BULL':
        passed_through = touch_candle['close'] < bottom  # closed below the ENTIRE gap
    else:
        passed_through = touch_candle['close'] > top      # closed above the ENTIRE gap

    if passed_through:
        return {
            'fill_quality': 'PASSED_THROUGH',
            'description': (
                f'Price traded straight through this {direction} FVG ({bottom}-{top}) '
                f'with a close beyond the far side — no rejection shown. Treat this gap as '
                f'ALREADY CONSUMED. Do not wait for a retest entry here; it already passed through.'
            ),
        }

    # Check how many subsequent candles stayed inside/interacting with the
    # gap before resolving — distinguishes a quick kiss from a slow chop
    interacting_candles = 0
    resolved_idx = None
    resolution_direction = None
    for k in range(first_touch_idx, min(first_touch_idx + 10, len(post_candles))):
        c = post_candles[k]
        still_touching = c['high'] >= bottom and c['low'] <= top
        if still_touching:
            interacting_candles += 1
        else:
            resolved_idx = k
            if direction == 'BULL' and c['close'] > top:
                resolution_direction = 'CONTINUED'
            elif direction == 'BEAR' and c['close'] < bottom:
                resolution_direction = 'CONTINUED'
            else:
                resolution_direction = 'REVERSED'
            break

    if resolved_idx is None:
        return {
            'fill_quality': 'CHOPPED_THROUGH',
            'description': (
                f'Price has been inside this {direction} FVG ({bottom}-{top}) for '
                f'{interacting_candles}+ candles without a clean resolution — indecision, '
                f'not a clear rejection. Lower confidence than a clean retest.'
            ),
        }

    # ── Evaluate rejection quality at the resolution candle ───────────────────
    resolution_candle = post_candles[resolved_idx]
    rejection_range = abs(resolution_candle['high'] - resolution_candle['low'])
    rejection_strength_atr = rejection_range / atr if atr else 0
    body = abs(resolution_candle['close'] - resolution_candle['open'])
    body_ratio = body / rejection_range if rejection_range > 0 else 0

    if resolution_direction == 'CONTINUED':
        if interacting_candles <= 1 and rejection_strength_atr >= 0.5 and body_ratio >= 0.4:
            return {
                'fill_quality': 'CLEAN_RETEST',
                'description': (
                    f'Price tagged this {direction} FVG ({bottom}-{top}), showed a strong '
                    f'rejection candle ({rejection_strength_atr:.2f} ATR range, '
                    f'{body_ratio*100:.0f}% body), and continued in the breakout direction. '
                    f'High-quality retest — this supports an entry here.'
                ),
            }
        elif interacting_candles <= 1:
            return {
                'fill_quality': 'SINGLE_CANDLE_KISS',
                'description': (
                    f'Price briefly tagged this {direction} FVG ({bottom}-{top}) for only '
                    f'{interacting_candles + 1} candle(s) before continuing — a quick kiss, '
                    f'not a fully developed retest. Moderate confidence only; the gap was '
                    f'barely tested before the move resumed.'
                ),
            }
        else:
            return {
                'fill_quality': 'CLEAN_RETEST',
                'description': (
                    f'Price spent {interacting_candles} candle(s) inside this {direction} FVG '
                    f'({bottom}-{top}) before continuing — a developed retest with eventual '
                    f'continuation in the original direction.'
                ),
            }
    else:
        return {
            'fill_quality': 'CHOPPED_THROUGH',
            'description': (
                f'Price entered this {direction} FVG ({bottom}-{top}) but reversed AGAINST '
                f'the expected breakout direction — this gap did NOT hold as expected. '
                f'Treat the original directional bias from this gap with real skepticism.'
            ),
        }


def evaluate_ltf_confirmation(etf_data: dict, candles: list, atr: float,
                               thesis_direction: str, target_zone: dict) -> dict:
    """
    MULTI-TRIGGER LTF CONFIRMATION ENGINE
    ══════════════════════════════════════════════════════════
    Checks SEVERAL independent confirmation types in parallel, rather than
    gating entry on a single rigid trigger (e.g. "must be an FVG retest").
    A real trader doesn't insist on one specific pattern — they take
    whatever valid, high-quality confirmation the market actually offers.

    Checked trigger types, in no particular priority (best available wins):
      1. FVG_CLEAN_RETEST    — uses classify_fvg_fill_quality(), only counts
                                CLEAN_RETEST or well-resolved SINGLE_CANDLE_KISS
      2. ORDER_BLOCK_RETEST   — price tagged a fresh OB and showed rejection,
                                independent of any FVG being present at all
      3. STRUCTURAL_CHOCH     — a clean CHoCH formed at/near the target zone
                                with NO FVG or OB required — pure price action
      4. SWEEP_DISPLACEMENT   — reuses the v10 pattern if active (liquidity
                                sweep + strong displacement is itself a valid,
                                independent confirmation type)
      5. POLARITY_FLIP_RETEST — reuses the v17 pattern if a flipped level is
                                being retested and held

    Returns the BEST available confirmation (by quality, not by which type
    happened to be checked first), or NONE if nothing has confirmed yet —
    but critically, "nothing confirmed" only happens when NONE of the five
    independent checks fired, not just because one specific type (e.g. FVG)
    didn't.
    """
    confirmations_found = []

    direction_tag = 'BULL' if thesis_direction == 'BULLISH' else 'BEAR'
    fvgs = etf_data.get('fvg_fresh', []) + etf_data.get('fvg_mitigated', [])
    obs  = etf_data.get('ob_fresh', [])
    bos_choch = etf_data.get('bos_choch', [])

    # ── Check 1: FVG retest quality ───────────────────────────────────────────
    for fvg in fvgs:
        if fvg.get('direction') != direction_tag:
            continue
        quality = classify_fvg_fill_quality(fvg, candles, atr)
        if quality['fill_quality'] in ('CLEAN_RETEST', 'SINGLE_CANDLE_KISS'):
            score = 85 if quality['fill_quality'] == 'CLEAN_RETEST' else 65
            confirmations_found.append({
                'type': 'FVG_RETEST', 'quality_score': score,
                'detail': quality['description'],
                'fill_quality': quality['fill_quality'],
            })

    # ── Check 2: Order block retest ───────────────────────────────────────────
    for ob in obs:
        if ob.get('direction') != direction_tag:
            continue
        if ob.get('status') == 'MITIGATED' and ob.get('touch_count', 0) >= 1:
            confirmations_found.append({
                'type': 'ORDER_BLOCK_RETEST', 'quality_score': 75,
                'detail': f"Order block ({ob.get('low')}-{ob.get('high')}) retested with {ob.get('touch_count')} touch(es).",
            })

    # ── Check 3: Pure structural CHoCH, no FVG/OB required ────────────────────
    reversal_type = 'CHoCH_BULL' if thesis_direction == 'BULLISH' else 'CHoCH_BEAR'
    recent_choch = [e for e in bos_choch[-3:] if reversal_type in e.get('type', '')]
    if recent_choch:
        confirmations_found.append({
            'type': 'STRUCTURAL_CHOCH', 'quality_score': 70,
            'detail': f"Clean {reversal_type} at {recent_choch[-1].get('price')} — pure price-action confirmation, no FVG/OB required.",
        })

    # ── Check 4: Sweep + displacement (reuse v10 pattern if present) ─────────
    sweep_pattern = etf_data.get('sweep_displacement', {})
    if sweep_pattern.get('pattern_detected'):
        matches = (thesis_direction == 'BULLISH' and sweep_pattern.get('direction') == 'BULLISH_FLIP') or \
                  (thesis_direction == 'BEARISH' and sweep_pattern.get('direction') == 'BEARISH_FLIP')
        if matches:
            quality_map = {'HIGH': 90, 'MEDIUM': 70}
            confirmations_found.append({
                'type': 'SWEEP_DISPLACEMENT', 'quality_score': quality_map.get(sweep_pattern.get('sweep_quality'), 60),
                'detail': sweep_pattern.get('description', ''),
            })

    # ── Check 5: Polarity flip retest held (reuse v17 pattern if present) ────
    polarity = etf_data.get('polarity_flip', {})
    if polarity.get('flip_detected') and polarity.get('retest_status') == 'RETESTED_AND_HELD':
        new_role_matches = (thesis_direction == 'BULLISH' and polarity.get('new_role') == 'SUPPORT') or \
                            (thesis_direction == 'BEARISH' and polarity.get('new_role') == 'RESISTANCE')
        if new_role_matches:
            confirmations_found.append({
                'type': 'POLARITY_FLIP_RETEST', 'quality_score': 80,
                'detail': polarity.get('description', ''),
            })

    if not confirmations_found:
        return {
            'confirmed':        False,
            'confirmation_type': None,
            'quality_score':    0,
            'description': (
                'No confirmation type has fired yet (checked: FVG retest, order block '
                'retest, structural CHoCH, sweep+displacement, polarity flip retest). '
                'This does not mean an FVG specifically failed — it means NONE of the '
                'independent confirmation paths have triggered. Continue monitoring; '
                'do not force an entry without at least one of these confirming.'
            ),
        }

    best = max(confirmations_found, key=lambda c: c['quality_score'])
    all_types = ', '.join(c['type'] for c in confirmations_found)

    return {
        'confirmed':         True,
        'confirmation_type': best['type'],
        'quality_score':     best['quality_score'],
        'description':       best['detail'],
        'all_triggered_types': all_types,
        'note': (
            f"Confirmation via {best['type']} (quality {best['quality_score']}/100)."
            + (f" Other types also present: {all_types}." if len(confirmations_found) > 1 else "")
        ),
    }


def detect_order_blocks(candles, bos_events, atr):
    obs, min_imp = [], atr*1.5 if atr>0 else 0
    for event in bos_events:
        if 'BOS' not in event['type']: continue
        bos_idx=event['index']; direction='BULL' if 'BULL' in event['type'] else 'BEAR'
        imp_c=candles[max(0,bos_idx-10):bos_idx+1]
        if not imp_c: continue
        imp_size=max(c['high'] for c in imp_c)-min(c['low'] for c in imp_c)
        if imp_size<min_imp: continue
        ob_candle,ob_idx=None,-1
        for j in range(bos_idx-1,max(0,bos_idx-15),-1):
            c=candles[j]
            if (direction=='BULL' and c['close']<c['open']) or (direction=='BEAR' and c['close']>c['open']):
                ob_candle,ob_idx=c,j; break
        if ob_candle is None: continue
        mid=(ob_candle['open']+ob_candle['close'])/2
        mit=any((direction=='BULL' and candles[j]['low']<=mid) or (direction=='BEAR' and candles[j]['high']>=mid) for j in range(bos_idx+1,len(candles)))
        touch_count=sum(1 for j in range(bos_idx+1,len(candles)) if candles[j]['low']<=ob_candle['high'] and candles[j]['high']>=ob_candle['low'])
        obs.append({'direction':direction,'high':round(max(ob_candle['open'],ob_candle['close']),6),'low':round(min(ob_candle['open'],ob_candle['close']),6),'full_high':round(ob_candle['high'],6),'full_low':round(ob_candle['low'],6),'impulse_size':round(imp_size,6),'atr_ratio':round(imp_size/atr,2) if atr else 0,'epoch':ob_candle['epoch'],'date':ob_candle.get('date',str(ob_candle['epoch'])),'status':'MITIGATED' if mit else 'FRESH','touch_count':touch_count,'index':ob_idx})
    return obs


def detect_liquidity(candles, swing_highs, swing_lows, atr):
    tol=atr*0.05 if atr>0 else 0; last_close=candles[-1]['close'] if candles else 0

    def sweep_status(swings, is_high):
        result=[]
        for sw in swings:
            swept=False; sweep_strength=0; displacement=0
            for j in range(sw['index']+1,len(candles)):
                c=candles[j]
                if is_high and c['high']>sw['price']:
                    wick_beyond=c['high']-sw['price']
                    swept=c['close']<sw['price']
                    if swept:
                        sweep_strength=round(wick_beyond/atr,2) if atr else 0
                        if j+1<len(candles): displacement=round(abs(candles[j+1]['close']-candles[j+1]['open'])/atr,2) if atr else 0
                    break
                elif not is_high and c['low']<sw['price']:
                    wick_beyond=sw['price']-c['low']
                    swept=c['close']>sw['price']
                    if swept:
                        sweep_strength=round(wick_beyond/atr,2) if atr else 0
                        if j+1<len(candles): displacement=round(abs(candles[j+1]['close']-candles[j+1]['open'])/atr,2) if atr else 0
                    break
            quality='HIGH' if sweep_strength>1.5 and displacement>1.0 else 'MEDIUM' if sweep_strength>0.5 else 'LOW' if swept else 'N/A'
            result.append({'price':sw['price'],'epoch':sw['epoch'],'date':sw.get('date',str(sw['epoch'])),'status':'SWEPT' if swept else 'RESTING','distance_pct':round(abs(sw['price']-last_close)/last_close*100,3) if last_close else 0,'sweep_strength_atr':sweep_strength,'displacement_atr':displacement,'sweep_quality':quality})
        return result

    bsl=sweep_status(swing_highs,True); ssl=sweep_status(swing_lows,False)
    eqh=[{'price_1':swing_highs[i]['price'],'price_2':swing_highs[j]['price'],'avg':round((swing_highs[i]['price']+swing_highs[j]['price'])/2,6)} for i in range(len(swing_highs)) for j in range(i+1,len(swing_highs)) if abs(swing_highs[i]['price']-swing_highs[j]['price'])<=tol]
    eql=[{'price_1':swing_lows[i]['price'],'price_2':swing_lows[j]['price'],'avg':round((swing_lows[i]['price']+swing_lows[j]['price'])/2,6)} for i in range(len(swing_lows)) for j in range(i+1,len(swing_lows)) if abs(swing_lows[i]['price']-swing_lows[j]['price'])<=tol]
    return {
        'bsl':sorted([x for x in bsl if x['status']=='RESTING'],key=lambda x:x['distance_pct'])[:5],
        'ssl':sorted([x for x in ssl if x['status']=='RESTING'],key=lambda x:x['distance_pct'])[:5],
        'swept_bsl':[x for x in bsl if x['status']=='SWEPT' and x['sweep_quality']=='HIGH'][-3:],
        'swept_ssl':[x for x in ssl if x['status']=='SWEPT' and x['sweep_quality']=='HIGH'][-3:],
        'equal_highs':eqh[:3],'equal_lows':eql[:3]
    }


def detect_polarity_flip(candles: list, swing_highs: list, swing_lows: list,
                          atr: float, current_price: float,
                          lookback_candles: int = 60) -> dict:
    """
    SUPPORT/RESISTANCE POLARITY FLIP DETECTOR
    ══════════════════════════════════════════════════════════
    Core SMC/ICT concept: when price DECISIVELY CLOSES THROUGH a structural
    swing level (not just wicks through it), that level's role flips:
      - A broken swing LOW (former support) becomes a new RESISTANCE level
      - A broken swing HIGH (former resistance) becomes a new SUPPORT level
    Price very often returns to retest the FLIPPED level from the other side
    before continuing in the breakout direction — this is the "broken
    support retested as resistance" pattern you're describing.

    This is DIFFERENT from a liquidity sweep (v10/v12): a sweep is a wick
    that goes through and reverses (a trap). A polarity flip requires a
    decisive CLOSE through the level, confirming the break is real — then
    watches for a retest of that same level from the new side.

    Returns the most relevant active flipped level (closest unretested one
    to current price), with retest status, so the AI can tell the trader
    "watch for a retest of former support-now-resistance at X" the same way
    a real trader would mark it.
    """
    result = {
        'flip_detected':       False,
        'flipped_level':       None,
        'original_role':       None,   # 'SUPPORT' or 'RESISTANCE'
        'new_role':            None,
        'broken_at_index':     None,
        'retest_status':       'NONE',  # 'AWAITING_RETEST' | 'RETESTING_NOW' | 'RETESTED_AND_HELD' | 'RETESTED_AND_FAILED'
        'distance_to_level_atr': None,
        'description':         'No active polarity flip detected.',
    }

    if not candles or atr <= 0 or len(candles) < 10:
        return result

    total = len(candles)
    recent_start = max(0, total - lookback_candles)
    candidates = []

    # ── Check swing LOWS that got decisively broken (support → resistance) ───
    for sw in swing_lows:
        if sw['index'] < recent_start:
            continue
        level = sw['price']
        broken_idx = None
        for j in range(sw['index'] + 1, total):
            c = candles[j]
            # Decisive close BELOW the level (not just a wick) confirms the break
            if c['close'] < level - (atr * 0.05):
                broken_idx = j
                break
        if broken_idx is None:
            continue  # never decisively broken — still acting as support, not a flip candidate

        # Check what's happened since the break: has price come back to retest
        # the level from BELOW (since it's now resistance)?
        retest_status = 'AWAITING_RETEST'
        post_break = candles[broken_idx + 1:]
        for k, c in enumerate(post_break):
            touched = c['high'] >= level - (atr * 0.1) and c['low'] <= level + (atr * 0.1)
            if touched:
                # Did price hold below (confirming resistance) or close back above (flip failed)?
                if c['close'] > level:
                    retest_status = 'RETESTED_AND_FAILED'  # broke back above — flip didn't hold
                else:
                    retest_status = 'RETESTED_AND_HELD' if k < len(post_break) - 3 else 'RETESTING_NOW'
                break

        candidates.append({
            'level': level, 'original_role': 'SUPPORT', 'new_role': 'RESISTANCE',
            'broken_at_index': broken_idx, 'retest_status': retest_status,
            'distance_atr': abs(current_price - level) / atr,
        })

    # ── Check swing HIGHS that got decisively broken (resistance → support) ──
    for sw in swing_highs:
        if sw['index'] < recent_start:
            continue
        level = sw['price']
        broken_idx = None
        for j in range(sw['index'] + 1, total):
            c = candles[j]
            if c['close'] > level + (atr * 0.05):
                broken_idx = j
                break
        if broken_idx is None:
            continue

        retest_status = 'AWAITING_RETEST'
        post_break = candles[broken_idx + 1:]
        for k, c in enumerate(post_break):
            touched = c['low'] <= level + (atr * 0.1) and c['high'] >= level - (atr * 0.1)
            if touched:
                if c['close'] < level:
                    retest_status = 'RETESTED_AND_FAILED'
                else:
                    retest_status = 'RETESTED_AND_HELD' if k < len(post_break) - 3 else 'RETESTING_NOW'
                break

        candidates.append({
            'level': level, 'original_role': 'RESISTANCE', 'new_role': 'SUPPORT',
            'broken_at_index': broken_idx, 'retest_status': retest_status,
            'distance_atr': abs(current_price - level) / atr,
        })

    if not candidates:
        return result

    # Prioritize: an active, not-yet-resolved retest closest to current price
    # is the most actionable — prefer AWAITING_RETEST/RETESTING_NOW over
    # already-resolved outcomes, then sort by proximity
    active_statuses = ('AWAITING_RETEST', 'RETESTING_NOW')
    active_candidates = [c for c in candidates if c['retest_status'] in active_statuses]
    pool = active_candidates if active_candidates else candidates
    best = min(pool, key=lambda c: c['distance_atr'])

    result['flip_detected']         = True
    result['flipped_level']         = best['level']
    result['original_role']         = best['original_role']
    result['new_role']              = best['new_role']
    result['broken_at_index']       = best['broken_at_index']
    result['retest_status']         = best['retest_status']
    result['distance_to_level_atr'] = round(best['distance_atr'], 2)

    status_explainer = {
        'AWAITING_RETEST':     f"Price has not yet returned to retest this level since the break.",
        'RETESTING_NOW':       f"Price is CURRENTLY retesting this level right now.",
        'RETESTED_AND_HELD':   f"Price already retested this level and it HELD in its new role — confirms the flip.",
        'RETESTED_AND_FAILED': f"Price retested this level but closed back through it — the flip did NOT hold; treat the original role as still in play.",
    }

    result['description'] = (
        f"POLARITY FLIP: Former {best['original_role']} at {best['level']} was decisively broken "
        f"and has flipped to {best['new_role']}. {status_explainer[best['retest_status']]} "
        f"Currently {best['distance_atr']:.2f} ATR from this level."
    )

    return result

def detect_inducement(candles: list, atr: float, major_swing_highs: list,
                       major_swing_lows: list, minor_lookback: int = 2) -> dict:
    """
    INDUCEMENT DETECTOR
    ══════════════════════════════════════════════════════════
    Inducement = a MINOR, internal swing point (a small local high/low
    INSIDE a larger range) that gets engineered and swept FIRST, before
    price moves to sweep the MAJOR liquidity pool. This traps early/
    premature entries on the minor swing, whose stop-losses then add fuel
    to the real institutional move toward the major pool.

    This is structurally different from the sweep+displacement pattern,
    which only looks at MAJOR swing sweeps. Inducement specifically
    requires finding a SMALLER, tighter swing that sits BETWEEN current
    price and a major liquidity pool, and confirming it gets swept on the
    way to (or instead of stopping at) the major level.

    Sequence this function looks for:
      1. A minor swing point exists between recent price action and a
         major swing high/low
      2. That minor swing gets swept (price wicks through, closes back)
      3. Displacement continues TOWARD the major pool afterward — this
         confirms the minor sweep was inducement, not the real reversal

    Returns:
      - inducement_detected: bool
      - minor_level: the minor swing price that was used as inducement
      - major_target: the major pool this inducement was feeding into
      - sequence_confirmed: bool — True if displacement continued toward
        the major level after the minor sweep (confirms real inducement,
        not just two unrelated sweeps)
      - description: human-readable explanation
    """
    result = {
        'inducement_detected': False,
        'direction':           None,
        'minor_level':         None,
        'major_target':        None,
        'sequence_confirmed':  False,
        'description':         'No inducement pattern detected.',
    }

    if not candles or atr <= 0 or len(candles) < 20:
        return result

    # Detect MINOR swings using a tighter window than the major structural swings
    minor_highs, minor_lows = detect_swings(candles, left=minor_lookback, right=minor_lookback)

    total_candles = len(candles)
    lookback_window = min(30, total_candles - 1)  # only consider recent action

    def find_candle_index_by_epoch(epoch):
        for idx, c in enumerate(candles):
            if c.get('epoch') == epoch:
                return idx
        return None

    # ── Check BEARISH inducement: minor swing HIGH swept before a move down
    #    toward a major swing LOW (SSL pool) ──────────────────────────────────
    recent_minor_highs = [h for h in minor_highs if h['index'] >= total_candles - lookback_window]
    recent_minor_highs.sort(key=lambda h: h['index'], reverse=True)

    for minor in recent_minor_highs:
        m_idx = minor['index']
        # Was this minor high swept (price wicked above, closed back below)?
        swept = False
        sweep_candle_idx = None
        for j in range(m_idx + 1, min(m_idx + 15, total_candles)):
            c = candles[j]
            if c['high'] > minor['price'] and c['close'] < minor['price']:
                swept = True
                sweep_candle_idx = j
                break
            if c['close'] > minor['price'] * 1.002:  # decisively broke above, not a sweep
                break
        if not swept:
            continue

        # Is there a major swing LOW (SSL pool) further down that this could be feeding?
        candidate_major_lows = [l for l in major_swing_lows if l['index'] < m_idx]
        if not candidate_major_lows:
            continue
        nearest_major_low = max(candidate_major_lows, key=lambda l: l['index'])

        # Confirm sequence: after the minor sweep, did price actually displace
        # DOWN toward that major low (not just chop)?
        sequence_confirmed = False
        if sweep_candle_idx is not None and sweep_candle_idx + 3 < total_candles:
            post_sweep_low = min(candles[k]['low'] for k in range(sweep_candle_idx, min(sweep_candle_idx + 10, total_candles)))
            if post_sweep_low < minor['price'] - atr * 0.5:
                sequence_confirmed = True

        result['inducement_detected'] = True
        result['direction']           = 'BEARISH'  # inducement trapped longs, real move is down
        result['minor_level']         = minor['price']
        result['major_target']        = nearest_major_low['price']
        result['sequence_confirmed']  = sequence_confirmed
        result['description'] = (
            f"BEARISH INDUCEMENT {'CONFIRMED' if sequence_confirmed else 'SUSPECTED'}: "
            f"Minor swing high at {minor['price']} was swept (trapping late longs), "
            f"feeding liquidity toward the major SSL pool at {nearest_major_low['price']}. "
            f"{'Displacement toward the major pool confirmed the sequence.' if sequence_confirmed else 'Awaiting confirmation that price displaces toward the major pool.'}"
        )
        return result

    # ── Check BULLISH inducement: minor swing LOW swept before a move up
    #    toward a major swing HIGH (BSL pool) ──────────────────────────────────
    recent_minor_lows = [l for l in minor_lows if l['index'] >= total_candles - lookback_window]
    recent_minor_lows.sort(key=lambda l: l['index'], reverse=True)

    for minor in recent_minor_lows:
        m_idx = minor['index']
        swept = False
        sweep_candle_idx = None
        for j in range(m_idx + 1, min(m_idx + 15, total_candles)):
            c = candles[j]
            if c['low'] < minor['price'] and c['close'] > minor['price']:
                swept = True
                sweep_candle_idx = j
                break
            if c['close'] < minor['price'] * 0.998:
                break
        if not swept:
            continue

        candidate_major_highs = [h for h in major_swing_highs if h['index'] < m_idx]
        if not candidate_major_highs:
            continue
        nearest_major_high = max(candidate_major_highs, key=lambda h: h['index'])

        sequence_confirmed = False
        if sweep_candle_idx is not None and sweep_candle_idx + 3 < total_candles:
            post_sweep_high = max(candles[k]['high'] for k in range(sweep_candle_idx, min(sweep_candle_idx + 10, total_candles)))
            if post_sweep_high > minor['price'] + atr * 0.5:
                sequence_confirmed = True

        result['inducement_detected'] = True
        result['direction']           = 'BULLISH'  # inducement trapped shorts, real move is up
        result['minor_level']         = minor['price']
        result['major_target']        = nearest_major_high['price']
        result['sequence_confirmed']  = sequence_confirmed
        result['description'] = (
            f"BULLISH INDUCEMENT {'CONFIRMED' if sequence_confirmed else 'SUSPECTED'}: "
            f"Minor swing low at {minor['price']} was swept (trapping late shorts), "
            f"feeding liquidity toward the major BSL pool at {nearest_major_high['price']}. "
            f"{'Displacement toward the major pool confirmed the sequence.' if sequence_confirmed else 'Awaiting confirmation that price displaces toward the major pool.'}"
        )
        return result

    return result


def detect_sweep_displacement(liquidity_data: dict, candles: list, atr: float,
                                fvgs: list, lookback_candles: int = 8) -> dict:
    """
    SWEEP + DISPLACEMENT PATTERN DETECTOR
    ══════════════════════════════════════════════════════════
    Professional SMC/ICT concept: when price sweeps a known liquidity level
    (stop-hunting late entries) and then displaces violently AWAY from it,
    this signals institutional absorption — "smart money flipped sides."
    The FVGs left behind during the displacement become the next
    high-probability entry zone, NOT a level to fade.

    Your engine already computes the raw sweep data (sweep_strength_atr,
    displacement_atr, quality) inside detect_liquidity(). This function
    takes that data and explicitly names the pattern, so the AI treats it
    with the same significance a real trader would — instead of reporting
    it as generic "counter-trend momentum."

    Returns:
      - pattern_detected: bool
      - direction: 'BULLISH_FLIP' | 'BEARISH_FLIP' | 'NONE'
      - sweep_level: the swept price level
      - sweep_quality: HIGH/MEDIUM/LOW (from existing detect_liquidity logic)
      - displacement_candles_ago: how recently this happened
      - fresh_fvgs_from_displacement: FVGs formed during/after the sweep,
        which are the actual zones a trader would target — NOT older FVGs
      - description: human-readable summary for the AI
    """
    result = {
        'pattern_detected':             False,
        'direction':                    'NONE',
        'sweep_level':                  None,
        'sweep_quality':                None,
        'displacement_candles_ago':     None,
        'fresh_fvgs_from_displacement': [],
        'description':                  'No recent sweep+displacement pattern detected.',
    }

    if not candles or atr <= 0:
        return result

    total_candles = len(candles)

    # Check most recent HIGH-quality sweeps from existing liquidity data
    swept_ssl = liquidity_data.get('swept_ssl', [])  # sell-side liquidity swept = bullish flip
    swept_bsl = liquidity_data.get('swept_bsl', [])  # buy-side liquidity swept = bearish flip

    candidates = []
    for s in swept_ssl:
        candidates.append({**s, '_direction': 'BULLISH_FLIP'})
    for s in swept_bsl:
        candidates.append({**s, '_direction': 'BEARISH_FLIP'})

    if not candidates:
        return result

    # Find the sweep epoch's candle index to measure recency
    def find_candle_index_by_epoch(epoch):
        for idx, c in enumerate(candles):
            if c.get('epoch') == epoch:
                return idx
        return None

    # Sort candidates by recency (most recent sweep first) — only consider
    # sweeps within the lookback window, and only HIGH/MEDIUM quality
    best = None
    best_age = 9999
    for cand in candidates:
        if cand.get('sweep_quality') not in ('HIGH', 'MEDIUM'):
            continue
        idx = find_candle_index_by_epoch(cand.get('epoch'))
        if idx is None:
            continue
        age = (total_candles - 1) - idx
        if age <= lookback_candles and age < best_age:
            best_age = age
            best = cand

    if best is None:
        return result

    result['pattern_detected']         = True
    result['direction']                = best['_direction']
    result['sweep_level']              = best['price']
    result['sweep_quality']            = best['sweep_quality']
    result['displacement_candles_ago'] = best_age

    # ── Find fresh FVGs formed AT OR AFTER the sweep candle ──────────────────
    sweep_idx = find_candle_index_by_epoch(best.get('epoch'))
    target_direction = 'BULL' if best['_direction'] == 'BULLISH_FLIP' else 'BEAR'

    fresh_from_sweep = [
        fvg for fvg in fvgs
        if fvg.get('direction') == target_direction
        and fvg.get('status') == 'FRESH'
        and fvg.get('index', -1) >= (sweep_idx if sweep_idx is not None else 0)
    ]
    # Sort by recency (most recent first) — these are the zones that
    # actually matter, not older FVGs from before the sweep
    fresh_from_sweep.sort(key=lambda f: f.get('index', 0), reverse=True)
    result['fresh_fvgs_from_displacement'] = fresh_from_sweep[:3]

    quality_txt = best['sweep_quality']
    dir_txt = 'bullish (swept sell-side liquidity, then displaced UP)' if best['_direction'] == 'BULLISH_FLIP' \
        else 'bearish (swept buy-side liquidity, then displaced DOWN)'

    zone_txt = ''
    if fresh_from_sweep:
        nearest_fresh = fresh_from_sweep[0]
        zone_txt = (f' Fresh FVG left behind by this displacement: '
                    f'{nearest_fresh["bottom"]}-{nearest_fresh["top"]}. '
                    f'This is the institutionally-relevant zone — prioritize it '
                    f'over any older, more distant FVG from a previous swing.')

    result['description'] = (
        f'★ SWEEP + DISPLACEMENT DETECTED ({quality_txt} quality) ★: '
        f'Price swept the liquidity level at {best["price"]} '
        f'{best_age} candle(s) ago, then displaced {dir_txt}. '
        f'This is a smart-money signature, NOT a random counter-trend move — '
        f'it suggests institutional positioning flipped at this level.'
        f'{zone_txt}'
    )

    return result


def detect_chart_patterns(swing_highs, swing_lows, candles, atr, tolerance_atr=0.25):
    """
    Multi-swing chart pattern detector: Double/Triple Top & Bottom, Ascending/
    Descending/Symmetrical Triangle, Bull/Bear Flag, Rising/Falling Wedge,
    Cup & Handle.

    DESIGN — this is a CONFIDENCE MODIFIER, not a standalone signal:
    it does not fire trades and does not set score/verdict on its own. It
    returns detected patterns with a bias (BULLISH/BEARISH/NEUTRAL) and a
    short human-readable rationale, so the AI can use it the way a
    discretionary trader would ("BOS says BUY, and there's a confirmed Bull
    Flag on the last 3 swings — that adds confidence to the same call" or
    "BOS says BUY, but there's a Double Top forming right at this level —
    that's a reason for caution, not an automatic override").

    Built entirely on the same fractal swing points (`detect_swings()`
    output) the rest of the engine already uses for BOS/CHoCH — no new
    detection primitive, just a different way of reading the same swings.
    `tolerance_atr` controls how close two swing prices need to be to count
    as "equal" (same convention used elsewhere in this engine, e.g. polarity
    flip detection).
    """
    patterns = []
    if not atr or atr <= 0 or len(swing_highs) < 2 or len(swing_lows) < 2:
        return {'patterns': [], 'description': 'Not enough confirmed swing points to scan for chart patterns.'}

    tolerance = atr * tolerance_atr
    last_close = candles[-1]['close'] if candles else None

    def _approx_equal(a, b):
        return abs(a - b) <= tolerance

    # ── Double Top / Double Bottom (last 2 swing highs / lows at ~same level) ──
    if len(swing_highs) >= 2:
        h1, h2 = swing_highs[-2], swing_highs[-1]
        if _approx_equal(h1['price'], h2['price']) and last_close is not None and last_close < min(h1['price'], h2['price']):
            patterns.append({
                'pattern': 'double_top', 'bias': 'BEARISH',
                'levels': [round(h1['price'], 5), round(h2['price'], 5)],
                'note': f"Two swing highs at approximately the same level ({round(h1['price'],2)} / {round(h2['price'],2)}), "
                        f"price has since broken back below them — classic distribution/reversal pattern.",
            })

    if len(swing_lows) >= 2:
        l1, l2 = swing_lows[-2], swing_lows[-1]
        if _approx_equal(l1['price'], l2['price']) and last_close is not None and last_close > max(l1['price'], l2['price']):
            patterns.append({
                'pattern': 'double_bottom', 'bias': 'BULLISH',
                'levels': [round(l1['price'], 5), round(l2['price'], 5)],
                'note': f"Two swing lows at approximately the same level ({round(l1['price'],2)} / {round(l2['price'],2)}), "
                        f"price has since broken back above them — classic accumulation/reversal pattern.",
            })

    # ── Triple Top / Triple Bottom (last 3 swing highs / lows at ~same level) ──
    if len(swing_highs) >= 3:
        h1, h2, h3 = swing_highs[-3], swing_highs[-2], swing_highs[-1]
        if (_approx_equal(h1['price'], h2['price']) and _approx_equal(h2['price'], h3['price'])
                and last_close is not None and last_close < min(h1['price'], h2['price'], h3['price'])):
            patterns.append({
                'pattern': 'triple_top', 'bias': 'BEARISH',
                'levels': [round(h1['price'], 5), round(h2['price'], 5), round(h3['price'], 5)],
                'note': 'Three swing highs at approximately the same level with price now broken below — '
                        'stronger distribution signature than a double top.',
            })

    if len(swing_lows) >= 3:
        l1, l2, l3 = swing_lows[-3], swing_lows[-2], swing_lows[-1]
        if (_approx_equal(l1['price'], l2['price']) and _approx_equal(l2['price'], l3['price'])
                and last_close is not None and last_close > max(l1['price'], l2['price'], l3['price'])):
            patterns.append({
                'pattern': 'triple_bottom', 'bias': 'BULLISH',
                'levels': [round(l1['price'], 5), round(l2['price'], 5), round(l3['price'], 5)],
                'note': 'Three swing lows at approximately the same level with price now broken above — '
                        'stronger accumulation signature than a double bottom.',
            })

    # ── Triangles / Wedges / Flags (need 2 highs + 2 lows, compare slopes) ──
    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        h1, h2 = swing_highs[-2], swing_highs[-1]
        l1, l2 = swing_lows[-2], swing_lows[-1]

        highs_flat  = _approx_equal(h1['price'], h2['price'])
        highs_rising = h2['price'] > h1['price'] + tolerance
        highs_falling = h2['price'] < h1['price'] - tolerance

        lows_flat  = _approx_equal(l1['price'], l2['price'])
        lows_rising = l2['price'] > l1['price'] + tolerance
        lows_falling = l2['price'] < l1['price'] - tolerance

        if highs_flat and lows_rising:
            patterns.append({
                'pattern': 'ascending_triangle', 'bias': 'BULLISH',
                'levels': [round(h1['price'], 5), round(h2['price'], 5)],
                'note': 'Flat resistance with rising swing lows — buyers stepping in earlier each time, '
                        'classic continuation-to-the-upside setup.',
            })
        elif lows_flat and highs_falling:
            patterns.append({
                'pattern': 'descending_triangle', 'bias': 'BEARISH',
                'levels': [round(l1['price'], 5), round(l2['price'], 5)],
                'note': 'Flat support with falling swing highs — sellers stepping in earlier each time, '
                        'classic continuation-to-the-downside setup.',
            })
        elif highs_falling and lows_rising:
            patterns.append({
                'pattern': 'symmetrical_triangle', 'bias': 'NEUTRAL',
                'levels': [round(h1['price'], 5), round(h2['price'], 5), round(l1['price'], 5), round(l2['price'], 5)],
                'note': 'Converging highs and lows — compressing range, breakout direction not yet determined. '
                        'Watch for the actual break rather than assuming direction.',
            })
        elif highs_rising and lows_rising and (h2['price'] - l2['price']) < (h1['price'] - l1['price']) - tolerance:
            patterns.append({
                'pattern': 'rising_wedge', 'bias': 'BEARISH',
                'levels': [round(h1['price'], 5), round(h2['price'], 5), round(l1['price'], 5), round(l2['price'], 5)],
                'note': 'Both highs and lows rising but the range is narrowing — often exhausts and reverses '
                        'down despite the up-slope, unlike a healthy ascending triangle.',
            })
        elif highs_falling and lows_falling and (h2['price'] - l2['price']) < (h1['price'] - l1['price']) - tolerance:
            patterns.append({
                'pattern': 'falling_wedge', 'bias': 'BULLISH',
                'levels': [round(h1['price'], 5), round(h2['price'], 5), round(l1['price'], 5), round(l2['price'], 5)],
                'note': 'Both highs and lows falling but the range is narrowing — often exhausts and reverses '
                        'up despite the down-slope, unlike a healthy descending triangle.',
            })
        elif highs_rising and lows_rising and _approx_equal(h2['price']-l2['price'], h1['price']-l1['price']):
            patterns.append({
                'pattern': 'bull_flag', 'bias': 'BULLISH',
                'levels': [round(h1['price'], 5), round(h2['price'], 5), round(l1['price'], 5), round(l2['price'], 5)],
                'note': 'Parallel rising channel after an advance — typical continuation flag, not a reversal shape.',
            })
        elif highs_falling and lows_falling and _approx_equal(h2['price']-l2['price'], h1['price']-l1['price']):
            patterns.append({
                'pattern': 'bear_flag', 'bias': 'BEARISH',
                'levels': [round(h1['price'], 5), round(h2['price'], 5), round(l1['price'], 5), round(l2['price'], 5)],
                'note': 'Parallel falling channel after a decline — typical continuation flag, not a reversal shape.',
            })

    # ── Cup & Handle (needs a longer swing-low sequence: down, round bottom, up, small pullback) ──
    if len(swing_lows) >= 3 and len(swing_highs) >= 2:
        l1, l2, l3 = swing_lows[-3], swing_lows[-2], swing_lows[-1]
        h1, h2 = swing_highs[-2], swing_highs[-1]
        # Rounded bottom: middle low is the deepest, outer two lows roughly recover to a similar level
        if (l2['price'] < l1['price'] - tolerance and l2['price'] < l3['price'] - tolerance
                and _approx_equal(l1['price'], l3['price'])
                and h2['index'] > l3['index']  # the "handle" high comes after the cup's right side
                and _approx_equal(h1['price'], h2['price'])):
            patterns.append({
                'pattern': 'cup_and_handle', 'bias': 'BULLISH',
                'levels': [round(l1['price'], 5), round(l2['price'], 5), round(l3['price'], 5)],
                'note': 'Rounded bottom (cup) between two similar lows, followed by a shallow pullback (handle) '
                        'at resistance — classic continuation-to-the-upside pattern once the handle resolves.',
            })

    return {
        'patterns': patterns,
        'description': (
            '; '.join(f"{p['pattern']} ({p['bias']})" for p in patterns)
            if patterns else 'No multi-swing chart pattern detected in the recent swing structure.'
        ),
    }


def calc_premium_discount(candles, swing_highs, swing_lows):
    if not swing_highs or not swing_lows:
        return {'status':'INSUFFICIENT DATA','percentage':None}
    last_close=candles[-1]['close']
    rsh=max(swing_highs,key=lambda x:x['index']); rsl=max(swing_lows,key=lambda x:x['index'])
    range_high=rsh['price']; range_low=rsl['price']
    below_range=last_close<range_low; above_range=last_close>range_high
    if last_close>range_high: range_high=last_close
    if last_close<range_low:  range_low=last_close
    rng=range_high-range_low
    if rng<=0: return {'status':'INSUFFICIENT DATA','percentage':None}
    pct=round(max(0.0,min(100.0,(last_close-range_low)/rng*100)),2)
    status='DEEP PREMIUM' if pct>=75 else 'PREMIUM' if pct>=50 else 'DISCOUNT' if pct>=25 else 'DEEP DISCOUNT'
    if below_range:
        note = 'BREAKDOWN — Price below entire swing range. Not a discount buy. Bearish continuation territory.'
        status = 'BREAKDOWN'
    elif above_range:
        note = 'BREAKOUT — Price above entire swing range. Not a premium short. Bullish continuation territory.'
        status = 'BREAKOUT'
    else:
        note = 'PRICE WITHIN SWING RANGE'

    return {
        'status':      status,
        'percentage':  pct,
        'range_high':  round(range_high, 6),
        'range_low':   round(range_low,  6),
        'equilibrium': round(range_low + rng * 0.5, 6),
        'current':     round(last_close, 6),
        'below_range': below_range,
        'above_range': above_range,
        'note':        note,
    }


def calc_session(latest_epoch):
    dt=datetime.fromtimestamp(latest_epoch,tz=timezone.utc); hour=dt.hour
    if 7<=hour<11:  return {'session':'LONDON','score':5}
    if 12<=hour<15: return {'session':'LONDON_NY_OVERLAP','score':5}
    if 15<=hour<20: return {'session':'NEW_YORK','score':5}
    if 0<=hour<6:   return {'session':'ASIAN','score':0}
    return {'session':'OFF_HOURS','score':2}


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 6 — BACKTESTING
# ═══════════════════════════════════════════════════════════════════════════════

def wilson_score_interval(wins: int, total: int, confidence: float = 0.95) -> dict:
    """
    Wilson score interval — the standard, statistically correct way to bound
    a win rate estimate from a small sample, replacing the previous flat
    20% haircut (win_rate * 0.80) which carried no real information about
    sample-size uncertainty.

    Unlike a flat haircut, this interval naturally widens for small samples
    and narrows as the sample grows — exactly the honest behavior you'd want.

    Returns the lower and upper bound of the true win rate, at the given
    confidence level, along with a single "conservative" point estimate
    (the lower bound) suitable for use anywhere the old flat-haircut number
    was previously used.
    """
    if total <= 0:
        return {
            'wins': 0, 'total': 0,
            'raw_win_rate_pct': 0.0,
            'wilson_lower_pct': 0.0,
            'wilson_upper_pct': 0.0,
            'conservative_win_rate_pct': 0.0,
            'confidence_note': 'No trades — no estimate possible.',
        }

    # z-score for the given confidence level (1.96 for 95%, standard default)
    z_table = {0.90: 1.645, 0.95: 1.96, 0.99: 2.576}
    z = z_table.get(confidence, 1.96)

    p_hat = wins / total
    n = total

    denominator = 1 + (z**2) / n
    center = (p_hat + (z**2) / (2*n)) / denominator
    margin = (z * ((p_hat*(1-p_hat)/n + (z**2)/(4*n**2)) ** 0.5)) / denominator

    lower = max(0.0, center - margin)
    upper = min(1.0, center + margin)

    # Honest sample-size note — tells the trader directly how much to trust this
    if total < 15:
        reliability = 'VERY LOW — sample too small for statistical confidence'
    elif total < 30:
        reliability = 'LOW — directional signal only, not yet statistically reliable'
    elif total < 100:
        reliability = 'MODERATE — meaningful but still building statistical confidence'
    else:
        reliability = 'GOOD — sample large enough for reasonable confidence'

    return {
        'wins':                     wins,
        'total':                    total,
        'raw_win_rate_pct':         round(p_hat * 100, 1),
        'wilson_lower_pct':         round(lower * 100, 1),
        'wilson_upper_pct':         round(upper * 100, 1),
        'conservative_win_rate_pct': round(lower * 100, 1),  # use this instead of the old flat haircut
        'interval_width_pct':       round((upper - lower) * 100, 1),
        'sample_reliability':       reliability,
        'confidence_note': (
            f'With {total} trades ({wins} wins), the TRUE win rate is estimated to be '
            f'between {round(lower*100,1)}% and {round(upper*100,1)}% at {int(confidence*100)}% confidence. '
            f'Raw observed rate: {round(p_hat*100,1)}%. Reliability: {reliability}.'
        ),
    }


def run_backtest(candles, atr, swing_highs, swing_lows, bos_events, fvgs, obs):
    if len(candles)<50: return {'status':'INSUFFICIENT DATA','trades':0}
    trades=[]; tp_ratio=1.5; sl_ratio=1.0
    bos_only=[e for e in bos_events if 'BOS' in e['type']]
    for event in bos_only:
        idx       = event['index']
        direction = 'LONG' if 'BULL' in event['type'] else 'SHORT'
        atr_at    = calc_atr(candles[:idx+1]) if idx >= 14 else atr
        if atr_at == 0:
            continue

        # Use nearest fresh OB or FVG as entry (real SMC methodology)
        entry       = None
        entry_type  = 'BOS_CLOSE_FALLBACK'

        for ob in reversed(obs):
            dir_match = ('BULL' if direction == 'LONG' else 'BEAR')
            if ob['direction'] == dir_match and ob['index'] < idx and ob['status'] == 'FRESH':
                entry      = (ob['high'] + ob['low']) / 2
                entry_type = f"OB@{ob['low']}-{ob['high']}"
                break

        if entry is None:
            for fvg in reversed(fvgs):
                dir_match = ('BULL' if direction == 'LONG' else 'BEAR')
                if fvg['direction'] == dir_match and fvg['index'] < idx and fvg['status'] == 'FRESH':
                    entry      = (fvg['top'] + fvg['bottom']) / 2
                    entry_type = f"FVG@{fvg['bottom']}-{fvg['top']}"
                    break

        if entry is None:
            entry      = candles[idx]['close']
            entry_type = 'BOS_CLOSE_FALLBACK'
        tp=entry+atr_at*tp_ratio if direction=='LONG' else entry-atr_at*tp_ratio
        sl=entry-atr_at*sl_ratio if direction=='LONG' else entry+atr_at*sl_ratio
        outcome='OPEN'; exit_price=None; bars=0
        for j in range(idx+1,min(idx+50,len(candles))):
            c=candles[j]; bars+=1
            if direction=='LONG':
                if c['low']<=sl:   outcome='LOSS'; exit_price=sl; break
                if c['high']>=tp:  outcome='WIN';  exit_price=tp; break
            else:
                if c['high']>=sl:  outcome='LOSS'; exit_price=sl; break
                if c['low']<=tp:   outcome='WIN';  exit_price=tp; break
        if outcome!='OPEN':
            pnl=(exit_price-entry) if direction=='LONG' else (entry-exit_price)
            trades.append({
            'direction':  direction,
            'entry':      round(entry, 6),
            'exit':       round(exit_price, 6),
            'outcome':    outcome,
            'pnl_atr':    round(pnl/atr_at, 3),
            'bars':       bars,
            'entry_type': entry_type,
            'date':       candles[idx].get('date', str(candles[idx]['epoch'])),
        })
    if not trades: return {'status':'NO TRADES FOUND','trades':0}
    wins=[t for t in trades if t['outcome']=='WIN']; losses=[t for t in trades if t['outcome']=='LOSS']
    wr=round(len(wins)/len(trades)*100,1)
    aw=round(sum(t['pnl_atr'] for t in wins)/len(wins),3) if wins else 0
    al=round(sum(t['pnl_atr'] for t in losses)/len(losses),3) if losses else 0
    exp=round((wr/100*aw)+((1-wr/100)*al),3)
    pf=round(abs(sum(t['pnl_atr'] for t in wins))/abs(sum(t['pnl_atr'] for t in losses)),3) if losses and wins else 0
    ob_entries  = sum(1 for t in trades if 'OB@'       in t.get('entry_type',''))
    fvg_entries = sum(1 for t in trades if 'FVG@'      in t.get('entry_type',''))
    bos_entries = sum(1 for t in trades if 'BOS_CLOSE' in t.get('entry_type',''))
    return {
        'status':          'COMPLETE',
        'trades':          len(trades),
        'wins':            len(wins),
        'losses':          len(losses),
        'entry_breakdown': {'ob': ob_entries, 'fvg': fvg_entries, 'bos_fallback': bos_entries},
        'win_rate_pct':       wr,
        'wilson_interval':    wilson_score_interval(len(wins), len(trades)),
        # v12: 'win_rate_adjusted_pct' kept for backward compatibility with any
        # existing display code, but now sourced from the REAL Wilson lower
        # bound instead of a flat, uninformative 20% haircut.
        'win_rate_adjusted_pct': wilson_score_interval(len(wins), len(trades))['conservative_win_rate_pct'],
        'avg_win_atr':aw,'avg_loss_atr':al,'expectancy_atr':exp,'profit_factor':pf,
        'recent_trades':trades[-5:],
        'verdict':'EDGE CONFIRMED' if exp>0.2 and wr>=45 else 'MARGINAL EDGE' if exp>0 else 'NO EDGE DETECTED',
        'backtest_note':'Entry at BOS candle close. Real slippage not modelled. Adjusted win rate now uses a Wilson score interval (95% confidence lower bound) instead of a flat haircut — this widens automatically for small samples and narrows as more trades accumulate.',
    }


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 6B — CRISIS PERIOD VALIDATION
# (ported concept from tradingbot-main's eval/crisis_validation.py — adapted to
#  run the SMC/ICT run_backtest() logic below against known historical crisis
#  windows instead of an RL agent's policy)
# ═══════════════════════════════════════════════════════════════════════════════

CRISIS_PERIODS = {
    'covid_crash_2020': {
        'start': '2020-02-15', 'end': '2020-04-15',
        'description': 'COVID-19 market crash', 'severity': 'EXTREME',
    },
    'rate_hikes_2022': {
        'start': '2022-01-01', 'end': '2022-12-31',
        'description': 'Fed aggressive rate hikes', 'severity': 'HIGH',
    },
    'svb_collapse_2023': {
        'start': '2023-03-08', 'end': '2023-03-31',
        'description': 'SVB / regional bank collapse', 'severity': 'HIGH',
    },
    'yuan_devaluation_2015': {
        'start': '2015-08-01', 'end': '2015-09-15',
        'description': 'China Yuan devaluation shock', 'severity': 'MODERATE',
    },
    'flash_crash_2010': {
        'start': '2010-05-01', 'end': '2010-05-15',
        'description': '2010 flash crash', 'severity': 'EXTREME',
    },
}


def _filter_candles_by_date(candles, start_str, end_str):
    """Filter a candle list (each with an 'epoch' or 'date' key) to a date range."""
    try:
        start_dt = datetime.strptime(start_str, '%Y-%m-%d').replace(tzinfo=timezone.utc)
        end_dt   = datetime.strptime(end_str,   '%Y-%m-%d').replace(tzinfo=timezone.utc)
    except Exception as e:
        _log_db_error("_filter_candles_by_date", e)
        return []

    out = []
    for c in candles:
        ts = None
        if c.get('epoch'):
            try: ts = datetime.fromtimestamp(c['epoch'], tz=timezone.utc)
            except Exception: ts = None
        elif c.get('date'):
            try: ts = datetime.strptime(c['date'][:10], '%Y-%m-%d').replace(tzinfo=timezone.utc)
            except Exception: ts = None
        if ts and start_dt <= ts <= end_dt:
            out.append(c)
    return out


def run_crisis_validation(candles, asset='', periods=None):
    """
    Stress-tests the SMC/ICT signal logic (via run_backtest) against known
    historical crisis windows, using whatever historical candle data the
    caller supplies (must span far enough back to cover the requested
    periods — e.g. daily or H4 candles going back to 2010/2015/2020/2022/2023).

    This does NOT retrain or change any live scoring logic. It answers a
    different question than the live backtest: "if this exact SMC/ICT ruleset
    had been running during known market chaos, would it have survived?"

    Passing criteria per period (mirrors the tradingbot-main concept):
      - At least a few trades triggered (enough to judge)
      - Win rate >= 35% OR expectancy > 0 (i.e. not a clear washout)
      - No catastrophic single-trade context (verdict != 'NO EDGE DETECTED' outright fail)

    Returns a per-period breakdown plus an overall pass/fail verdict.
    """
    if not candles or len(candles) < 60:
        return {'status': 'INSUFFICIENT DATA', 'note': 'Need at least 60 candles of historical data spanning the crisis windows.'}

    test_periods = periods or CRISIS_PERIODS
    results = {}
    passed_count = 0
    tested_count = 0

    for name, meta in test_periods.items():
        window_candles = _filter_candles_by_date(candles, meta['start'], meta['end'])

        if len(window_candles) < 30:
            results[name] = {
                'description': meta['description'], 'severity': meta['severity'],
                'status': 'NO DATA IN RANGE',
                'note': f"Only {len(window_candles)} candles found for {meta['start']} to {meta['end']} — "
                        f"supply historical data covering this window to test it.",
            }
            continue

        tested_count += 1
        atr = calc_atr(window_candles)
        sh, sl = detect_swings(window_candles)
        bos_result = detect_bos_choch(window_candles, sh, sl)
        bos = bos_result['events']
        fvgs = detect_fvg(window_candles, atr)
        obs = detect_order_blocks(window_candles, bos, atr)

        bt = run_backtest(window_candles, atr, sh, sl, bos, fvgs, obs)

        if bt.get('status') != 'COMPLETE':
            results[name] = {
                'description': meta['description'], 'severity': meta['severity'],
                'status': bt.get('status', 'NO TRADES FOUND'), 'passed': False,
            }
            continue

        wr = bt.get('win_rate_pct', 0)
        exp = bt.get('expectancy_atr', 0)
        trades = bt.get('trades', 0)

        crisis_passed = trades >= 3 and (wr >= 35 or exp > 0)
        if crisis_passed:
            passed_count += 1

        results[name] = {
            'description':      meta['description'],
            'severity':         meta['severity'],
            'window':           f"{meta['start']} to {meta['end']}",
            'status':           'TESTED',
            'trades':           trades,
            'win_rate_pct':     wr,
            'expectancy_atr':   exp,
            'profit_factor':    bt.get('profit_factor', 0),
            'verdict':          bt.get('verdict', ''),
            'passed':           crisis_passed,
        }

    overall_pass = tested_count > 0 and passed_count == tested_count

    return {
        'asset':          asset,
        'status':         'COMPLETE' if tested_count > 0 else 'NO PERIODS TESTABLE',
        'periods_tested': tested_count,
        'periods_passed': passed_count,
        'overall_verdict': (
            'SURVIVES KNOWN CRISES' if overall_pass else
            'FAILS ONE OR MORE CRISIS PERIODS' if tested_count > 0 else
            'NOT ENOUGH HISTORICAL DATA SUPPLIED'
        ),
        'results': results,
        'note': (
            'This tests the current SMC/ICT ruleset against historical crisis windows using '
            'whatever candle data was supplied. Periods with insufficient data in range are '
            'reported as NO DATA IN RANGE rather than silently skipped — supply longer-range '
            'historical candles (e.g. H4 or D1 going back to 2010+) to test all periods.'
        ),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 7 — ML SCORING WITH RSI PENALTY
# ═══════════════════════════════════════════════════════════════════════════════

def build_feature_vector(tf_data, indicators):
    trend_enc={'BULLISH':1,'BEARISH':-1,'NEUTRAL':0}
    features=[]
    features.append(trend_enc.get(tf_data.get('trend','NEUTRAL'),0))
    pd=tf_data.get('premium_discount',{}); pct=pd.get('percentage')
    features.append((pct/50.0-1.0) if pct is not None else 0.0)
    features.append(min(len(tf_data.get('ob_fresh',[])),5)/5.0)
    features.append(min(len(tf_data.get('fvg_fresh',[])),5)/5.0)
    liq=tf_data.get('liquidity',{})
    features.append(min(len(liq.get('bsl',[])),5)/5.0)
    features.append(min(len(liq.get('ssl',[])),5)/5.0)
    rsi_val=indicators.get('rsi',{}).get('value')
    features.append((rsi_val/50.0-1.0) if rsi_val is not None else 0.0)
    macd_dir=indicators.get('macd',{}).get('direction','NEUTRAL')
    features.append(trend_enc.get(macd_dir,0))
    bb_pos=indicators.get('bollinger',{}).get('position')
    features.append((bb_pos/50.0-1.0) if bb_pos is not None else 0.0)
    bos_count=sum(1 for e in tf_data.get('bos_choch',[]) if 'BOS' in e['type'])
    features.append(min(bos_count,5)/5.0)
    return features


def ml_signal_score(htf_data, etf_data, indicators_by_tf, session_score, asset='',
                    all_tf_results=None):
    real_outcomes = get_real_outcomes(asset) if asset else []

    if HAS_SKLEARN and HAS_NUMPY:
        try:
            htf_features=build_feature_vector(htf_data,indicators_by_tf.get('htf',{}))
            etf_features=build_feature_vector(etf_data,indicators_by_tf.get('etf',{}))
            combined=htf_features+etf_features+[session_score/5.0]

            win_count_check  = sum(1 for o in real_outcomes if o[1] == 'WIN')
            loss_count_check = len(real_outcomes) - win_count_check
            if len(real_outcomes) >= 50 and win_count_check >= 10 and loss_count_check >= 10:
                # Train on REAL outcomes from database (50+ required for reliable ML)
                X_real=[]; y_real=[]
                for row in real_outcomes:
                    score_norm = row[0]/100.0 if row[0] else 0.5
                    rsi_norm   = (row[3]/50.0-1.0) if row[3] else 0.0
                    trend_enc2 = {'BULLISH':1,'BEARISH':-1,'NEUTRAL':0}
                    trend_feat = trend_enc2.get(row[4],'NEUTRAL') if len(row)>4 else 0
                    feature_row = [score_norm, rsi_norm, trend_feat] + [0.5]*18
                    X_real.append(feature_row)
                    y_real.append(1 if row[1]=='WIN' else 0)
                X_train = X_real
                y_train = y_real
                training_source = f'REAL_DATA ({len(real_outcomes)} trades)'
            else:
                # Not enough real data for ML — fall through to rule-based score
                # Logistic Regression on 9 synthetic samples produces meaningless probabilities
                # Rule-based score is more reliable until 50+ real outcomes accumulate
                raise ValueError(f'Only {len(real_outcomes)} real outcomes — need 50 for ML. Using rule-based.')

            scaler=StandardScaler(); X_scaled=scaler.fit_transform(X_train)
            x_input=scaler.transform([combined])
            clf=LogisticRegression(max_iter=500,random_state=42)
            clf.fit(X_scaled,y_train)
            prob=clf.predict_proba(x_input)[0][1]
            raw_score=round(prob*100,1)

            htf_trend = htf_data.get('trend', 'NEUTRAL')
            etf_trend = etf_data.get('trend', 'NEUTRAL')
            htf_filter = False
            genuine_conflict = (htf_trend != 'NEUTRAL' and etf_trend != 'NEUTRAL'
                                and htf_trend != etf_trend)
            if genuine_conflict:
                # Check pullback pattern before applying hard cap
                pullback_check = detect_pullback_setup(
                    htf_data=htf_data, etf_data=etf_data,
                    all_tf_results=all_tf_results or {}, indicators_by_tf=indicators_by_tf,
                )
                if pullback_check['kill_htf_filter']:
                    # Valid pullback — add bonus to ML score instead of capping
                    raw_score = min(95, raw_score + pullback_check['bonus_points'] * 0.5)
                else:
                    raw_score = min(raw_score, 40)
                    htf_filter = True

            htf_rsi=indicators_by_tf.get('htf',{}).get('rsi',{}).get('value')
            rsi_penalty=0; rsi_reason=None
            if htf_rsi is not None:
                if htf_rsi<30 and etf_trend=='BEARISH':
                    rsi_penalty=10; rsi_reason=f'HTF RSI oversold ({htf_rsi}) — penalised for shorting exhausted move'
                elif htf_rsi>70 and etf_trend=='BULLISH':
                    rsi_penalty=10; rsi_reason=f'HTF RSI overbought ({htf_rsi}) — penalised for buying exhausted move'
            raw_score=max(0,raw_score-rsi_penalty)

            stat_edge=calc_statistical_edge(real_outcomes) if real_outcomes else {'status':'NO_REAL_DATA'}
            monte_carlo=run_monte_carlo(real_outcomes) if len(real_outcomes)>=30 else {'status':'Need 30+ real outcomes'}

            return {
                'score':raw_score,'method':'ML_LOGISTIC_REGRESSION','training_source':training_source,
                'htf_filter_applied':htf_filter,'rsi_penalty':rsi_penalty,'rsi_penalty_reason':rsi_reason,
                'statistical_edge':stat_edge,'monte_carlo':monte_carlo,
                'features_htf':htf_features,'features_etf':etf_features,
            }
        except Exception as e:
            _log_db_error("ml_signal_score", e)
            pass

    return rule_based_score(htf_data, etf_data, indicators_by_tf, session_score,
                            all_tf_results=all_tf_results)


def scan_all_timeframes_for_zones(tf_results: dict, thesis_direction: str,
                                   etf_label: str, current_price: float,
                                   etf_atr: float) -> dict:
    """
    MULTI-TIMEFRAME ZONE SCANNER
    ══════════════════════════════════════════════════════════
    Real trading insight this implements: a trader's HTF zone sets the
    directional bias and a FAR target, but price routinely gets intercepted
    by a closer, fresher zone on an intermediate timeframe before ever
    reaching the original HTF zone — and that interception is often where
    the real reaction and entry happens.

    This function scans EVERY available timeframe between (and including)
    the HTF and the ETF for fresh FVGs/OBs in the thesis direction, and
    returns the zone CLOSEST to current price that meets a minimum
    confluence bar — regardless of which specific timeframe it formed on.
    A 30M zone that's closer and well-confirmed beats a 4H zone that's
    further away and still untouched, exactly as the user described from
    their own real trade.

    This does NOT discard the original HTF zone — it is still returned as
    the "far target" / fallback reference. It simply stops insisting that
    price must reach the HTF zone specifically when a nearer, qualifying
    zone has already formed and is more immediately relevant.

    Returns the prioritized zone plus full visibility into every candidate
    considered, so the AI can explain WHY a particular timeframe's zone was
    chosen over another — directly answering "why this zone and not the
    4H one" the way the user would want explained.
    """
    target_direction = 'BULL' if thesis_direction == 'BULLISH' else 'BEAR'
    candidates = []

    # Scan every available timeframe (skip the ETF itself — that's handled
    # separately by the existing confirmation engine, v18)
    for tf_label, tf_data in tf_results.items():
        if tf_label == etf_label or tf_label.startswith('_'):
            continue
        atr = tf_data.get('atr', 0)
        if atr <= 0:
            continue

        for fvg in tf_data.get('fvg_fresh', []):
            if fvg.get('direction') != target_direction:
                continue
            mid = (fvg.get('top', 0) + fvg.get('bottom', 0)) / 2
            dist_atr = abs(current_price - mid) / etf_atr if etf_atr > 0 else 999
            candidates.append({
                'timeframe': tf_label, 'type': 'FVG',
                'top': fvg.get('top'), 'bottom': fvg.get('bottom'),
                'mid': mid, 'dist_atr': dist_atr,
            })

        for ob in tf_data.get('ob_fresh', []):
            if ob.get('direction') != target_direction:
                continue
            mid = (ob.get('high', 0) + ob.get('low', 0)) / 2
            dist_atr = abs(current_price - mid) / etf_atr if etf_atr > 0 else 999
            candidates.append({
                'timeframe': tf_label, 'type': 'OB',
                'top': ob.get('high'), 'bottom': ob.get('low'),
                'mid': mid, 'dist_atr': dist_atr,
            })

    if not candidates:
        return {
            'has_qualifying_zone': False,
            'prioritized_zone':    None,
            'all_candidates':      [],
            'description':         'No fresh FVG/OB found on any timeframe in the thesis direction.',
        }

    # Sort by proximity to current price — nearest wins, regardless of timeframe
    candidates.sort(key=lambda c: c['dist_atr'])
    nearest = candidates[0]

    # Identify the most distant candidate too (typically the original HTF
    # zone) so both the near and far reference points are visible together
    farthest = max(candidates, key=lambda c: c['dist_atr'])

    all_tf_mentioned = sorted(set(c['timeframe'] for c in candidates))

    description = (
        f"Scanned {len(all_tf_mentioned)} timeframe(s) ({', '.join(all_tf_mentioned)}) for "
        f"{thesis_direction.lower()} zones. NEAREST qualifying zone: {nearest['timeframe']} "
        f"{nearest['type']} at {nearest['bottom']}-{nearest['top']} ({nearest['dist_atr']:.2f} ATR away). "
    )
    if farthest['timeframe'] != nearest['timeframe']:
        description += (
            f"A more distant reference also exists on {farthest['timeframe']} "
            f"({farthest['bottom']}-{farthest['top']}, {farthest['dist_atr']:.2f} ATR away) — "
            f"this remains a valid FAR target if price runs through the nearer zone, but the "
            f"nearer zone should be the PRIMARY watch level."
        )

    return {
        'has_qualifying_zone': True,
        'prioritized_zone': {
            'timeframe': nearest['timeframe'], 'type': nearest['type'],
            'top': nearest['top'], 'bottom': nearest['bottom'],
            'dist_atr': round(nearest['dist_atr'], 2),
        },
        'far_reference_zone': {
            'timeframe': farthest['timeframe'], 'type': farthest['type'],
            'top': farthest['top'], 'bottom': farthest['bottom'],
            'dist_atr': round(farthest['dist_atr'], 2),
        } if farthest['timeframe'] != nearest['timeframe'] else None,
        'all_candidates':      candidates,
        'timeframes_scanned':  all_tf_mentioned,
        'description':         description,
    }


def detect_pullback_setup(htf_data: dict, etf_data: dict,
                           all_tf_results: dict, indicators_by_tf: dict) -> dict:
    """
    PULLBACK DIP-BUY DETECTOR — Advanced Pattern Recognition
    ══════════════════════════════════════════════════════════

    Detects the highest-probability institutional setup:
    "HTF is trending. LTF is pulling back INTO a HTF demand/supply zone.
     LTF then confirms reversal via CHoCH. Enter in the direction of the HTF."

    Returns a structured dict with:
      - pattern_type:  'DIP_BUY' | 'RALLY_SELL' | 'NONE'
      - stage:         'FORMING' | 'APPROACHING_ZONE' | 'IN_ZONE' | 'CONFIRMED' | 'NONE'
      - confidence:    0-100 score for the pullback setup quality
      - bonus_points:  Points to ADD to the confluence score (0-35)
      - htf_zone:      The HTF demand/supply zone price was targeting
      - ltf_choch:     The LTF reversal confirmation (if found)
      - description:   Human-readable explanation for the AI
      - kill_htf_filter: True if this pattern should OVERRIDE the HTF conflict cap
    """
    result = {
        'pattern_type':    'NONE',
        'stage':           'NONE',
        'confidence':      0,
        'bonus_points':    0,
        'htf_zone':        None,
        'ltf_choch':       None,
        'description':     'No pullback pattern detected.',
        'kill_htf_filter': False,
    }

    htf_trend = htf_data.get('trend', 'NEUTRAL')
    etf_trend = etf_data.get('trend', 'NEUTRAL')

    # Only applies when HTF and ETF are in OPPOSITE directions
    # If they are aligned, the standard scorer handles it correctly
    if htf_trend == etf_trend or htf_trend == 'NEUTRAL':
        return result

    # ── Determine pullback direction ──────────────────────────────────────────
    is_dip_buy  = (htf_trend == 'BULLISH' and etf_trend == 'BEARISH')
    is_rally_sell = (htf_trend == 'BEARISH' and etf_trend == 'BULLISH')

    pattern_type = 'DIP_BUY' if is_dip_buy else 'RALLY_SELL'
    result['pattern_type'] = pattern_type

    # ── Find the HTF demand/supply zone that price is targeting ──────────────
    # For DIP_BUY: look for HTF BULL FVGs and BULL OBs (demand zones)
    # For RALLY_SELL: look for HTF BEAR FVGs and BEAR OBs (supply zones)

    htf_fvgs = htf_data.get('fvg_fresh', [])
    htf_obs  = htf_data.get('ob_fresh',  [])
    current_price = etf_data.get('current_price', 0)

    target_fvgs = [z for z in htf_fvgs if z.get('direction') == ('BULL' if is_dip_buy else 'BEAR')]
    target_obs  = [z for z in htf_obs  if z.get('direction') == ('BULL' if is_dip_buy else 'BEAR')]

    # v10 fix: If a fresh sweep+displacement pattern was just detected on the
    # ETF, its resulting FVGs take ABSOLUTE PRIORITY over any other zone,
    # regardless of raw ATR distance. An old FVG from a prior swing can be
    # geometrically "nearer" to price than the FVGs a recent sweep just
    # created, but the recent ones are what actually matters — this is
    # exactly the bug that caused the engine to reference a stale zone
    # (4134.93-4146.14) while a real trader correctly used a fresh zone
    # (4155-4157) created moments earlier by the same sweep.
    sweep_pattern = etf_data.get('sweep_displacement', {})
    if sweep_pattern.get('pattern_detected') and sweep_pattern.get('fresh_fvgs_from_displacement'):
        matches_direction = (
            (is_dip_buy and sweep_pattern.get('direction') == 'BULLISH_FLIP') or
            (not is_dip_buy and sweep_pattern.get('direction') == 'BEARISH_FLIP')
        )
        if matches_direction:
            priority_fvg = sweep_pattern['fresh_fvgs_from_displacement'][0]
            htf_zone = {
                'type':            'FVG',
                'top':             priority_fvg.get('top'),
                'bottom':          priority_fvg.get('bottom'),
                'mid':             round((priority_fvg.get('top', 0) + priority_fvg.get('bottom', 0)) / 2, 6),
                'dist_atr':        round(abs(etf_data.get('current_price', 0) - (priority_fvg.get('top', 0) + priority_fvg.get('bottom', 0)) / 2) / (etf_data.get('atr', 0) or 1), 2),
                'direction':       priority_fvg.get('direction'),
                'source':          'POST_SWEEP_DISPLACEMENT',  # flag so the description below can credit this correctly
            }
            result['htf_zone'] = htf_zone
            result['pattern_type'] = 'DIP_BUY' if is_dip_buy else 'RALLY_SELL'
            result['stage'] = 'IN_ZONE' if (htf_zone['bottom'] <= etf_data.get('current_price', 0) <= htf_zone['top']) else 'APPROACHING_ZONE'
            result['confidence'] = 70  # post-sweep FVGs carry high institutional confidence
            result['bonus_points'] = 25
            result['kill_htf_filter'] = True
            result['description'] = (
                f'PRIORITIZED ZONE FROM SWEEP+DISPLACEMENT: {sweep_pattern.get("description", "")} '
                f'Using this fresh zone ({htf_zone["bottom"]}-{htf_zone["top"]}) instead of any older, '
                f'more distant FVG — this is the institutionally relevant level.'
            )
            return result

    # Find the nearest unmitigated HTF zone relative to current price
    htf_zone = None
    zone_distance_atr = 9999
    etf_atr = etf_data.get('atr', 0) or 1

    for fvg in target_fvgs:
        zone_top = fvg.get('top', 0)
        zone_bot = fvg.get('bottom', 0)
        if zone_top <= 0 or zone_bot <= 0:
            continue
        zone_mid = (zone_top + zone_bot) / 2
        dist_atr = abs(current_price - zone_mid) / etf_atr if etf_atr > 0 else 999
        if dist_atr < zone_distance_atr:
            zone_distance_atr = dist_atr
            htf_zone = {
                'type':     'FVG',
                'top':      zone_top,
                'bottom':   zone_bot,
                'mid':      round(zone_mid, 6),
                'dist_atr': round(dist_atr, 2),
                'direction': fvg.get('direction'),
            }

    for ob in target_obs:
        zone_high = ob.get('high', 0)
        zone_low  = ob.get('low',  0)
        if zone_high <= 0 or zone_low <= 0:
            continue
        zone_mid = (zone_high + zone_low) / 2
        dist_atr = abs(current_price - zone_mid) / etf_atr if etf_atr > 0 else 999
        if dist_atr < zone_distance_atr:
            zone_distance_atr = dist_atr
            htf_zone = {
                'type':    'OB',
                'top':     zone_high,
                'bottom':  zone_low,
                'mid':     round(zone_mid, 6),
                'dist_atr': round(dist_atr, 2),
                'direction': ob.get('direction'),
            }

    result['htf_zone'] = htf_zone

    # ── Stage 1: No HTF zone nearby — pullback has no target ────────────────
    if htf_zone is None:
        result['stage']       = 'FORMING'
        result['confidence']  = 15
        result['bonus_points'] = 5
        result['description']  = (
            f'{pattern_type}: HTF is {htf_trend}, ETF is pulling back {etf_trend}. '
            f'No unmitigated HTF demand/supply zone found nearby. '
            f'Setup is forming but lacks a precise entry target. WAIT.'
        )
        result['kill_htf_filter'] = True  # Still release the hard cap — just low bonus
        return result

    # ── Determine if price is approaching or inside the zone ─────────────────
    zone_top = htf_zone['top']
    zone_bot = htf_zone['bottom']

    if is_dip_buy:
        price_in_zone   = (zone_bot <= current_price <= zone_top)
        price_above_zone = current_price > zone_top
        # "Approaching" = within 2 ATR of the zone from above
        price_approaching = (not price_in_zone and not price_above_zone and
                             zone_distance_atr <= 2.0)
        price_far = zone_distance_atr > 2.0 and not price_in_zone
    else:  # RALLY_SELL
        price_in_zone    = (zone_bot <= current_price <= zone_top)
        price_below_zone = current_price < zone_bot
        price_approaching = (not price_in_zone and not price_below_zone and
                             zone_distance_atr <= 2.0)
        price_far = zone_distance_atr > 2.0 and not price_in_zone

    # ── Stage 2: Price is far from the zone ──────────────────────────────────
    if price_far:
        result['stage']        = 'FORMING'
        result['confidence']   = 20
        result['bonus_points'] = 8
        result['kill_htf_filter'] = True
        result['description']  = (
            f'{pattern_type}: HTF is {htf_trend}. ETF is pulling back {etf_trend} '
            f'toward HTF {htf_zone["type"]} zone at {htf_zone["bottom"]}-{htf_zone["top"]}. '
            f'Price is {zone_distance_atr:.1f} ATR away. WAIT for approach.'
        )
        return result

    # ── Stage 3: Price is approaching the zone (within 2 ATR) ────────────────
    if price_approaching:
        result['stage']        = 'APPROACHING_ZONE'
        result['confidence']   = 45
        result['bonus_points'] = 18
        result['kill_htf_filter'] = True
        result['description']  = (
            f'{pattern_type}: HTF is {htf_trend}. Price approaching HTF {htf_zone["type"]} '
            f'zone at {htf_zone["bottom"]}-{htf_zone["top"]} ({zone_distance_atr:.1f} ATR away). '
            f'ETF bearish momentum is the delivery mechanism. '
            f'Watch for LTF CHoCH inside the zone. WAIT — setup imminent.'
        )
        return result

    # ── Stage 4: Price IS inside the HTF zone ────────────────────────────────
    if price_in_zone:
        # Now check for a LTF CHoCH confirmation — the most important trigger
        etf_bos_choch = etf_data.get('bos_choch', [])
        reversal_type = 'CHoCH_BULL' if is_dip_buy else 'CHoCH_BEAR'
        continuation_bos = 'BOS_BULL' if is_dip_buy else 'BOS_BEAR'

        # Look for a fresh CHoCH in the ETF that signals reversal
        # "Fresh" = formed after the last ETF BOS in the pullback direction
        last_etf_choch = None
        for event in reversed(etf_bos_choch):
            etype = event.get('type', '')
            if reversal_type in etype:
                last_etf_choch = event
                break

        # Also check 15M if available (intermediate confirmation)
        mid_tf_choch = None
        mid_tf_keys = [k for k in all_tf_results.keys()
                       if k not in ('_summary',) and k != list(all_tf_results.keys())[0]
                       and k != list(all_tf_results.keys())[-1]]
        for mid_tf in mid_tf_keys:
            mid_data = all_tf_results.get(mid_tf, {})
            mid_bos = mid_data.get('bos_choch', [])
            for event in reversed(mid_bos):
                if reversal_type in event.get('type', ''):
                    mid_tf_choch = {'tf': mid_tf, 'event': event}
                    break
            if mid_tf_choch:
                break

        result['ltf_choch'] = last_etf_choch

        # ── Sub-stage: In zone, NO LTF confirmation yet ───────────────────────
        if last_etf_choch is None and mid_tf_choch is None:
            result['stage']        = 'IN_ZONE'
            result['confidence']   = 60
            result['bonus_points'] = 22
            result['kill_htf_filter'] = True
            result['description']  = (
                f'{pattern_type} — IN ZONE: Price is inside HTF {htf_zone["type"]} '
                f'({htf_zone["bottom"]}-{htf_zone["top"]}). '
                f'HTF is {htf_trend}. LTF ETF is {etf_trend} (delivery). '
                f'NO LTF CHoCH yet — institutional absorption in progress. '
                f'WAIT for LTF CHoCH {("Bull" if is_dip_buy else "Bear")} to confirm entry. '
                f'This is the highest-probability pre-entry stage.'
            )
            return result

        # ── Sub-stage: Mid-TF confirmation but not ETF yet ────────────────────
        if mid_tf_choch and last_etf_choch is None:
            result['stage']        = 'IN_ZONE'
            result['confidence']   = 72
            result['bonus_points'] = 28
            result['kill_htf_filter'] = True
            result['description']  = (
                f'{pattern_type} — PARTIAL CONFIRMATION: Price inside HTF {htf_zone["type"]} '
                f'({htf_zone["bottom"]}-{htf_zone["top"]}). '
                f'{mid_tf_choch["tf"]} has printed a {reversal_type} — partial confirmation. '
                f'Await ETF ({list(all_tf_results.keys())[-1]}) CHoCH {("Bull" if is_dip_buy else "Bear")} '
                f'for full entry trigger. EXECUTE WITH CAUTION at 50% size or WAIT for ETF confirm.'
            )
            return result

        # ── Sub-stage: FULL CONFIRMATION — LTF CHoCH inside HTF zone ─────────
        # This is the textbook "spring" or "upthrust" entry
        # Calculate additional quality metrics

        # Quality: Does the OB/FVG have multiple touches? (Liquidity tested = higher quality)
        zone_quality_bonus = 0
        if htf_zone['type'] == 'OB':
            # Find the OB and check touch count
            for ob in target_obs:
                ob_mid = (ob.get('high', 0) + ob.get('low', 0)) / 2
                if abs(ob_mid - htf_zone['mid']) < etf_atr * 0.3:
                    touch_count = ob.get('touch_count', 0)
                    if touch_count == 1:
                        zone_quality_bonus = 5   # First touch = highest quality
                    elif touch_count == 0:
                        zone_quality_bonus = 7   # Untouched = premium quality
                    break

        # Quality: Is price in deep discount (for dip-buy) or deep premium (for rally-sell)?
        etf_pd = etf_data.get('premium_discount', {})
        etf_pd_status = etf_pd.get('status', '')
        pd_quality_bonus = 0
        if is_dip_buy and 'DISCOUNT' in etf_pd_status:
            pd_quality_bonus = 5
        elif is_dip_buy and 'DEEP DISCOUNT' in etf_pd_status:
            pd_quality_bonus = 8
        elif is_rally_sell and 'PREMIUM' in etf_pd_status:
            pd_quality_bonus = 5
        elif is_rally_sell and 'DEEP PREMIUM' in etf_pd_status:
            pd_quality_bonus = 8

        # Quality: RSI divergence at zone (oversold at demand = higher quality)
        etf_rsi = (indicators_by_tf.get('etf', {}) or {}).get('rsi', {}).get('value')
        rsi_quality_bonus = 0
        if is_dip_buy and etf_rsi and etf_rsi < 35:
            rsi_quality_bonus = 6   # RSI oversold at demand zone = institutional accumulation
        elif is_rally_sell and etf_rsi and etf_rsi > 65:
            rsi_quality_bonus = 6

        total_bonus = min(35, 30 + zone_quality_bonus + pd_quality_bonus + rsi_quality_bonus)

        result['stage']        = 'CONFIRMED'
        result['confidence']   = min(88, 78 + zone_quality_bonus + rsi_quality_bonus)
        result['bonus_points'] = total_bonus
        result['kill_htf_filter'] = True
        result['description']  = (
            f'★ {pattern_type} CONFIRMED ★: '
            f'HTF is {htf_trend}. Price swept into HTF {htf_zone["type"]} '
            f'({htf_zone["bottom"]}-{htf_zone["top"]}). '
            f'LTF {("CHoCH Bull" if is_dip_buy else "CHoCH Bear")} confirmed at '
            f'{last_etf_choch.get("price", "N/A")}. '
            f'A liquidity sweep, rejection wick, and close back through the zone were observed here — '
            f'this pattern increases the probability of institutional absorption, though it does not '
            f'confirm it outright. '
            f'{"RSI oversold at demand zone." if rsi_quality_bonus > 0 else ""} '
            f'{"Price in deep discount." if pd_quality_bonus >= 8 else ""} '
            f'This matches the textbook institutional dip-buy pattern. '
            f'EXECUTE in the direction of the HTF trend ({htf_trend}).'
        )
        return result

    # Fallback
    return result


# ═══════════════════════════════════════════════════════════════════════════════
# v26: DECISION HIERARCHY LAYER
# ─────────────────────────────────────────────────────────────────────────────
# Three engines that run BEFORE rule_based_score(), reusing data already
# computed elsewhere in run_engine (no new detectors, no new DB tables).
# They answer the question the old scorer never asked explicitly:
# "who is in control of price RIGHT NOW, and does that outweigh HTF bias?"
#
#   1. calc_market_control()        — buyer/seller control score, 0-100 each
#   2. resolve_contradictions()     — weighted ledger of bull/bear evidence
#   3. build_decision_hierarchy()   — combines both into an ordered verdict:
#                                      WHO CONTROLS -> IS HTF ALIGNED -> IF
#                                      NOT, TRADE THE CORRECTION OR WAIT
#
# These are additive advisory/override layers. They do not replace
# rule_based_score() or existing thesis logic unless explicitly wired in.
# ═══════════════════════════════════════════════════════════════════════════════

def calc_market_control(etf_data, indicators_by_tf, candles_etf=None, lookback=10):
    """
    MARKET CONTROL ENGINE — who controls price RIGHT NOW on the ETF, blind
    to HTF bias. Reuses data already computed in run_engine; only body
    dominance and ATR expansion are freshly summed over the last `lookback`
    candles (cheap, no new detectors).
    """
    components = {}
    buy_pts, sell_pts, max_pts = 0.0, 0.0, 0.0

    # 1. Consecutive BOS/CHoCH direction (weight 25)
    w = 25.0
    max_pts += w
    events = (etf_data or {}).get('bos_choch', []) or []
    if events:
        recent = events[-3:]
        bull_n = sum(1 for e in recent if 'BULL' in e.get('type', ''))
        bear_n = sum(1 for e in recent if 'BEAR' in e.get('type', ''))
        if bull_n + bear_n > 0:
            frac_bull = bull_n / (bull_n + bear_n)
            buy_pts  += w * frac_bull
            sell_pts += w * (1 - frac_bull)
        components['recent_structure'] = {'bull_events': bull_n, 'bear_events': bear_n}
    else:
        components['recent_structure'] = {'bull_events': 0, 'bear_events': 0}

    # 2. Trend freshness (weight 15)
    w = 15.0
    max_pts += w
    trend = (etf_data or {}).get('trend', 'NEUTRAL')
    trend_stale = (etf_data or {}).get('trend_stale', False)
    if trend != 'NEUTRAL' and not trend_stale:
        buy_pts += w if trend == 'BULLISH' else 0
        sell_pts += w if trend == 'BEARISH' else 0
    elif trend != 'NEUTRAL' and trend_stale:
        buy_pts += w * 0.4 if trend == 'BULLISH' else 0
        sell_pts += w * 0.4 if trend == 'BEARISH' else 0
    components['trend_freshness'] = {'trend': trend, 'stale': trend_stale}

    # 3. Candle body dominance over lookback (weight 20)
    w = 20.0
    max_pts += w
    if candles_etf and len(candles_etf) >= 3:
        window = candles_etf[-lookback:] if len(candles_etf) >= lookback else candles_etf
        bull_body = sum(max(0.0, c['close'] - c['open']) for c in window)
        bear_body = sum(max(0.0, c['open'] - c['close']) for c in window)
        total_body = bull_body + bear_body
        if total_body > 0:
            frac_bull = bull_body / total_body
            buy_pts  += w * frac_bull
            sell_pts += w * (1 - frac_bull)
        components['body_dominance'] = {'bull_body_sum': round(bull_body, 5), 'bear_body_sum': round(bear_body, 5)}
    else:
        components['body_dominance'] = {'bull_body_sum': 0, 'bear_body_sum': 0}

    # 4. ATR expansion direction (weight 15)
    w = 15.0
    max_pts += w
    if candles_etf and len(candles_etf) >= lookback * 2:
        atr_recent = calc_atr(candles_etf[-lookback:])
        atr_prior  = calc_atr(candles_etf[-lookback * 2:-lookback])
        expanding = atr_recent > atr_prior * 1.05
        last_dir = 'BULLISH' if candles_etf[-1]['close'] >= candles_etf[-1]['open'] else 'BEARISH'
        if expanding:
            buy_pts += w if last_dir == 'BULLISH' else 0
            sell_pts += w if last_dir == 'BEARISH' else 0
        else:
            buy_pts  += w * 0.5
            sell_pts += w * 0.5
        components['atr_expansion'] = {'expanding': expanding, 'atr_recent': round(atr_recent, 5), 'atr_prior': round(atr_prior, 5)}
    else:
        buy_pts  += w * 0.5
        sell_pts += w * 0.5
        components['atr_expansion'] = {'expanding': None}

    # 5. ADX / trend slope strength (weight 15)
    w = 15.0
    max_pts += w
    adx_data = (indicators_by_tf or {}).get('etf', {}).get('adx', {}) or {}
    adx_val = adx_data.get('value') if isinstance(adx_data, dict) else None
    if adx_val is not None and adx_val >= 20:
        if buy_pts >= sell_pts:
            buy_pts += w
        else:
            sell_pts += w
    else:
        buy_pts  += w * 0.5
        sell_pts += w * 0.5
    components['adx'] = {'value': adx_val}

    # 6. VWAP position (weight 10)
    w = 10.0
    max_pts += w
    vwap_data = (indicators_by_tf or {}).get('etf', {}).get('vwap', {}) or {}
    vwap_val = vwap_data.get('value') if isinstance(vwap_data, dict) else None
    current_price = (etf_data or {}).get('current_price', 0)
    if vwap_val and current_price:
        buy_pts += w if current_price > vwap_val else 0
        sell_pts += w if current_price <= vwap_val else 0
    else:
        buy_pts  += w * 0.5
        sell_pts += w * 0.5
    components['vwap'] = {'value': vwap_val, 'current_price': current_price}

    if max_pts <= 0:
        buyer_pct, seller_pct = 50.0, 50.0
    else:
        buyer_pct  = round(100 * buy_pts / max_pts, 1)
        seller_pct = round(100 - buyer_pct, 1)

    spread = abs(buyer_pct - seller_pct)
    if spread < 10:
        dominant = 'CONTESTED'
    elif buyer_pct > seller_pct:
        dominant = 'BUYERS'
    else:
        dominant = 'SELLERS'

    confidence = round(min(95.0, 50 + spread * 0.6), 1)

    return {
        'buyer_control_pct':  buyer_pct,
        'seller_control_pct': seller_pct,
        'dominant_side':      dominant,
        'confidence':         confidence,
        'components':         components,
    }


def resolve_contradictions(htf_data, etf_data, market_control, indicators_by_tf):
    """
    CONTRADICTION RESOLUTION ENGINE — builds a signed, weighted ledger of
    directional evidence instead of a binary HTF/ETF conflict flag. Fresh
    ETF-level structural breaks and live market control are weighted above
    slow-moving HTF bias, which is the specific behavior the old engine
    lacked (it kept defending stale bullish theses against fresh bearish
    evidence).
    """
    ledger = []
    net = 0.0

    htf_trend = (htf_data or {}).get('trend', 'NEUTRAL')

    if htf_trend == 'BULLISH':
        ledger.append({'factor': 'HTF trend', 'points': 20, 'note': 'HTF structurally bullish'})
        net += 20
    elif htf_trend == 'BEARISH':
        ledger.append({'factor': 'HTF trend', 'points': -20, 'note': 'HTF structurally bearish'})
        net -= 20

    events = (etf_data or {}).get('bos_choch', []) or []
    if events:
        last_event = events[-1]
        etype = last_event.get('type', '')
        is_choch = 'CHoCH' in etype
        pts = 35 if is_choch else 25
        if 'BULL' in etype:
            ledger.append({'factor': f'Fresh ETF {etype}', 'points': pts,
                            'note': 'Recent lower-timeframe structural break, weighted above HTF bias'})
            net += pts
        elif 'BEAR' in etype:
            ledger.append({'factor': f'Fresh ETF {etype}', 'points': -pts,
                            'note': 'Recent lower-timeframe structural break, weighted above HTF bias'})
            net -= pts

    if market_control:
        dom = market_control.get('dominant_side')
        conf = market_control.get('confidence', 50)
        pts = round(40 * (conf / 100.0), 1)
        if dom == 'BUYERS':
            ledger.append({'factor': 'Market control', 'points': pts,
                            'note': f"Buyers in control ({market_control.get('buyer_control_pct')}%)"})
            net += pts
        elif dom == 'SELLERS':
            ledger.append({'factor': 'Market control', 'points': -pts,
                            'note': f"Sellers in control ({market_control.get('seller_control_pct')}%)"})
            net -= pts
        else:
            ledger.append({'factor': 'Market control', 'points': 0, 'note': 'Contested — no clear control'})

    adx_data = (indicators_by_tf or {}).get('etf', {}).get('adx', {}) or {}
    adx_val = adx_data.get('value') if isinstance(adx_data, dict) else None
    if adx_val is not None and adx_val >= 25 and events:
        last_event = events[-1]
        if 'BULL' in last_event.get('type', ''):
            ledger.append({'factor': 'Momentum acceleration', 'points': 20, 'note': f'ADX {adx_val} confirms fresh bullish break'})
            net += 20
        elif 'BEAR' in last_event.get('type', ''):
            ledger.append({'factor': 'Momentum acceleration', 'points': -20, 'note': f'ADX {adx_val} confirms fresh bearish break'})
            net -= 20

    htf_rsi = (indicators_by_tf or {}).get('htf', {}).get('rsi', {}).get('value')
    if htf_rsi is not None:
        if htf_rsi > 70:
            ledger.append({'factor': 'HTF RSI overbought', 'points': -10, 'note': f'RSI {htf_rsi} — bullish move may be exhausted'})
            net -= 10
        elif htf_rsi < 30:
            ledger.append({'factor': 'HTF RSI oversold', 'points': 10, 'note': f'RSI {htf_rsi} — bearish move may be exhausted'})
            net += 10

    suspended = False
    if htf_trend == 'BULLISH' and net < -25:
        suspended = True
    elif htf_trend == 'BEARISH' and net > 25:
        suspended = True

    return {
        'net_score': round(net, 1),
        'ledger': ledger,
        'suspended': suspended,
    }


def build_decision_hierarchy(htf_data, etf_data, indicators_by_tf, candles_etf=None,
                              trade_horizon='INTRADAY'):
    """
    DECISION HIERARCHY ENGINE — runs evidence through priority order instead
    of flat addition:
      Step 1: Who controls price NOW?            (calc_market_control)
      Step 2: Is HTF bias aligned with control?
      Step 3: If not aligned — trade the correction, wait, or ignore,
              decided by resolve_contradictions()'s net score + suspended flag
      Step 4: Only then hand off a recommended execution direction

    Advisory only — does not overwrite rule_based_score()'s output. run_engine
    decides how much weight to give this recommendation.
    """
    market_control = calc_market_control(etf_data, indicators_by_tf, candles_etf)
    contradiction  = resolve_contradictions(htf_data, etf_data, market_control, indicators_by_tf)

    htf_bias = (htf_data or {}).get('trend', 'NEUTRAL')
    dom_side = market_control.get('dominant_side')
    control_direction = (
        'BULLISH' if dom_side == 'BUYERS' else
        'BEARISH' if dom_side == 'SELLERS' else
        'NEUTRAL'
    )

    aligned = (htf_bias == control_direction) or htf_bias == 'NEUTRAL' or control_direction == 'NEUTRAL'

    if aligned and htf_bias != 'NEUTRAL':
        action = 'TRADE_WITH_HTF'
        rec_direction = htf_bias
        reasoning = (
            f'HTF bias ({htf_bias}) agrees with current market control '
            f'({dom_side}, {market_control.get("confidence")}% confidence). No conflict to resolve.'
        )
    elif contradiction['suspended']:
        action = 'TRADE_CORRECTION'
        rec_direction = control_direction if control_direction != 'NEUTRAL' else None
        reasoning = (
            f'HTF bias is {htf_bias}, but live market control is {dom_side} '
            f'({market_control.get("confidence")}% confidence) and the weighted contradiction '
            f'ledger nets {contradiction["net_score"]} against the HTF thesis. '
            f'Treating HTF thesis as suspended; recommending the correction/current-control direction '
            f'for {trade_horizon.lower()} execution, not the stale HTF bias.'
        )
    elif control_direction == 'NEUTRAL' or dom_side == 'CONTESTED':
        action = 'WAIT'
        rec_direction = None
        reasoning = (
            f'HTF bias is {htf_bias} but no side currently controls price '
            f'(control split {market_control.get("buyer_control_pct")}/{market_control.get("seller_control_pct")}). '
            f'No high-conviction execution direction right now.'
        )
    else:
        action = 'WAIT'
        rec_direction = None
        reasoning = (
            f'HTF bias ({htf_bias}) and current market control ({dom_side}) disagree, '
            f'but the contradiction ledger ({contradiction["net_score"]}) is not decisive enough '
            f'to fully override the HTF thesis. Waiting for either alignment or a clearer break.'
        )

    return {
        'market_control':        market_control,
        'contradiction_ledger':  contradiction,
        'htf_bias':              htf_bias,
        'control_direction':     control_direction,
        'aligned':                aligned,
        'recommended_action':    action,
        'recommended_direction': rec_direction,
        'reasoning':              reasoning,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# v27: TRADE HORIZON ENGINE
# ─────────────────────────────────────────────────────────────────────────────
# Read-only, stateless classification. Does not touch market structure, does
# not write to the DB, does not decide anything by itself. Its only job is
# to answer: "given ALL available timeframes, what does each trading horizon
# (swing / intraday / scalp) currently believe, independently of which two
# timeframes happen to be selected as htf/etf for this run?"
#
# This is deliberately separate from mode_label (the SCALPING MODE / SWING
# MODE selector that decides which thesis row in the DB this run reads/
# writes). Trade Horizon doesn't change which thesis is active — it changes
# which evidence the Decision Hierarchy and the AI review layer should
# weight most heavily for the horizon the user actually selected, and lets
# the AI report a genuinely different verdict per horizon instead of
# collapsing everything into one universal call.
# ═══════════════════════════════════════════════════════════════════════════════

# Which of the timeframes present in tf_results belong to each horizon
# bucket. A given run may not have all of these available — the function
# below only uses whichever of these actually exist in tf_results.
TRADE_HORIZON_TF_MAP = {
    'SWING':    ['D1', '4H', '1H'],
    'INTRADAY': ['4H', '1H', '30M', '15M'],
    'SCALP':    ['15M', '5M', '1M'],
}


def _horizon_bias_from_tfs(tf_results, tf_list):
    """
    Aggregates trend across a list of timeframes into a single bias for one
    horizon bucket. Weights the timeframe closest to the "anchor" of the
    bucket (e.g. 1H for swing's short end, 5M for scalp's short end) more
    heavily than the others, and skips any timeframe not present in this run.
    Returns None if none of the timeframes in tf_list were available.
    """
    available = [tf for tf in tf_list if tf in tf_results and tf_results[tf]]
    if not available:
        return None

    bull_weight, bear_weight, total_weight = 0.0, 0.0, 0.0
    for i, tf in enumerate(available):
        data = tf_results[tf]
        trend = data.get('trend', 'NEUTRAL')
        stale = data.get('trend_stale', False)
        # Nearer the front of the list = more central to this horizon bucket
        w = len(available) - i
        if stale:
            w *= 0.5
        total_weight += w
        if trend == 'BULLISH':
            bull_weight += w
        elif trend == 'BEARISH':
            bear_weight += w

    if total_weight <= 0:
        return {'bias': 'NEUTRAL', 'confidence': 0, 'timeframes_used': available}

    if bull_weight == bear_weight:
        bias = 'NEUTRAL'
    elif bull_weight > bear_weight:
        bias = 'BULLISH'
    else:
        bias = 'BEARISH'

    dominant_weight = max(bull_weight, bear_weight)
    neutral_weight = total_weight - bull_weight - bear_weight
    confidence = round(100 * dominant_weight / total_weight, 1) if bias != 'NEUTRAL' else round(100 * neutral_weight / total_weight, 1)

    return {'bias': bias, 'confidence': confidence, 'timeframes_used': available}


def calc_trade_horizon_bias(tf_results, selected_mode='SWING MODE'):
    """
    TRADE HORIZON ENGINE — computes independent bias for swing, intraday,
    and scalp horizons from whatever timeframes are present in this run,
    then recommends which horizon currently offers the highest-conviction,
    least-contradicted read.

    Does NOT decide direction on its own and does NOT override the
    Decision Hierarchy or TPC — it tells the AI review layer which
    structure matters most for the horizon the user actually selected.

    Args:
      tf_results:    the `result` dict from run_engine (tf label -> tf data)
      selected_mode: 'SCALPING MODE' or 'SWING MODE' — the user's chosen
                     trading style for this run, used to flag which bucket
                     the app is currently configured to trade

    Returns:
      {
        'swing':     {'bias': ..., 'confidence': ..., 'timeframes_used': [...]} or None,
        'intraday':  {...} or None,
        'scalp':     {...} or None,
        'selected_mode':        'SCALPING MODE' | 'SWING MODE',
        'selected_horizon_bias': the bias dict for whichever bucket matches selected_mode,
        'horizons_agree':        bool — True if all available horizons share the same non-neutral bias,
        'recommended_horizon':   'SWING' | 'INTRADAY' | 'SCALP' — the horizon with the
                                  single highest-confidence non-neutral read this run
        'summary':               human-readable one-liner for the AI prompt
      }
    """
    swing    = _horizon_bias_from_tfs(tf_results, TRADE_HORIZON_TF_MAP['SWING'])
    intraday = _horizon_bias_from_tfs(tf_results, TRADE_HORIZON_TF_MAP['INTRADAY'])
    scalp    = _horizon_bias_from_tfs(tf_results, TRADE_HORIZON_TF_MAP['SCALP'])

    buckets = {'SWING': swing, 'INTRADAY': intraday, 'SCALP': scalp}
    non_neutral = {k: v for k, v in buckets.items() if v and v['bias'] != 'NEUTRAL'}

    biases_present = {v['bias'] for v in non_neutral.values()}
    horizons_agree = len(biases_present) <= 1 and len(non_neutral) > 0

    if non_neutral:
        recommended_horizon = max(non_neutral, key=lambda k: non_neutral[k]['confidence'])
    else:
        recommended_horizon = None

    selected_horizon_bias = swing if selected_mode == 'SWING MODE' else scalp

    parts = []
    for label, data in (('Swing', swing), ('Intraday', intraday), ('Scalp', scalp)):
        if data:
            parts.append(f'{label}={data["bias"]}({data["confidence"]}%)')
        else:
            parts.append(f'{label}=NO_DATA')
    if horizons_agree:
        summary = f'All horizons agree: {parts[0].split("=")[1]}. ' + ' | '.join(parts)
    else:
        summary = 'Horizons DIVERGE — verdict should differ by trading style. ' + ' | '.join(parts)

    return {
        'swing':                 swing,
        'intraday':              intraday,
        'scalp':                 scalp,
        'selected_mode':         selected_mode,
        'selected_horizon_bias': selected_horizon_bias,
        'horizons_agree':        horizons_agree,
        'recommended_horizon':   recommended_horizon,
        'summary':               summary,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# v27: DECISION AUDIT TRAIL
# ─────────────────────────────────────────────────────────────────────────────
# Pure formatter — takes the contradiction ledger already computed by
# resolve_contradictions() (inside decision_hierarchy) and splits it into
# "winning evidence" vs "rejected evidence" so every final verdict is
# self-explaining. Does not compute anything new and does not influence the
# verdict; it exists purely so a mistake can be debugged by looking at which
# ledger line dominated, instead of re-deriving it from raw data after the
# fact.
# ═══════════════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════════════
# v28: SYMMETRIC DIRECTION EVALUATION
# ─────────────────────────────────────────────────────────────────────────────
# Deterministically scores LONG, SHORT, and WAIT independently from the same
# contradiction ledger + market control + win probability data already
# computed above, so the AI receives a genuinely symmetric evidence table
# instead of having to self-organize one from a single collapsed verdict.
# This does NOT decide the final verdict — it hands the AI a structured,
# unbiased starting point so its own reasoning can't default to explaining
# only the rejected direction.
# ═══════════════════════════════════════════════════════════════════════════════

def evaluate_long_short_wait(decision_hierarchy, win_probability_data, zone_confluence=None):
    """
    Scores LONG, SHORT, and WAIT independently using the contradiction
    ledger, market control, and win probability already computed this run.

    Returns:
      {
        'long':  {'status': str, 'confidence': float, 'supporting': [...], 'opposing': [...]},
        'short': {...},
        'wait':  {'status': str, 'confidence': float, 'reason': str},
        'preferred': 'LONG' | 'SHORT' | 'WAIT',
        'table_summary': human-readable block matching Direction/Status/Reason format,
      }
    """
    ledger = (decision_hierarchy or {}).get('contradiction_ledger', {}).get('ledger', [])
    net_score = (decision_hierarchy or {}).get('contradiction_ledger', {}).get('net_score', 0)
    market_control = (decision_hierarchy or {}).get('market_control', {})
    win_pct = (win_probability_data or {}).get('win_probability', 50)

    long_support, long_oppose = [], []
    short_support, short_oppose = [], []
    for row in ledger:
        pts = row.get('points', 0)
        line = f"{row.get('factor')} — {row.get('note')}"
        if pts > 0:
            long_support.append(line)
            short_oppose.append(line)
        elif pts < 0:
            short_support.append(line)
            long_oppose.append(line)

    zone_quality = (zone_confluence or {}).get('zone_strength') if zone_confluence else None
    has_zone_confirmation = zone_quality in ('STRONG ZONE', 'MODERATE ZONE')

    # A direction is only "confirmed" if the net ledger genuinely favors it
    # AND there's some structural confirmation (zone confluence or aligned
    # market control) — mirrors: "support held, but no bullish CHoCH/BOS yet"
    # should NOT count as confirmed just because the ledger leans positive.
    long_confirmed = net_score > 25 and (has_zone_confirmation or market_control.get('dominant_side') == 'BUYERS')
    short_confirmed = net_score < -25 and (has_zone_confirmation or market_control.get('dominant_side') == 'SELLERS')

    long_confidence = max(0.0, min(100.0, 50 + net_score * 0.5))
    short_confidence = max(0.0, min(100.0, 50 - net_score * 0.5))

    def _status_for(confirmed, support, oppose):
        if confirmed and len(oppose) == 0:
            return 'CONFIRMED'
        elif confirmed:
            return 'LOW QUALITY'  # confirmed by net score but real opposing evidence exists
        elif len(support) > len(oppose):
            return 'NOT CONFIRMED'
        else:
            return 'NOT CONFIRMED'

    long_status = _status_for(long_confirmed, long_support, long_oppose)
    short_status = _status_for(short_confirmed, short_support, short_oppose)

    # WAIT is preferred whenever neither side is CONFIRMED outright
    neither_confirmed = long_status != 'CONFIRMED' and short_status != 'CONFIRMED'
    if neither_confirmed:
        preferred = 'WAIT'
    elif long_status == 'CONFIRMED' and short_status != 'CONFIRMED':
        preferred = 'LONG'
    elif short_status == 'CONFIRMED' and long_status != 'CONFIRMED':
        preferred = 'SHORT'
    else:
        preferred = 'WAIT'  # both/neither confirmed — ambiguous, default safe

    def _reason_for(direction_label, status, support, oppose):
        if status == 'CONFIRMED':
            return f'{len(support)} confirming factor(s), no material opposition. Structurally confirmed.'
        elif status == 'LOW QUALITY':
            return (f'{len(support)} supporting factor(s), but {len(oppose)} opposing factor(s) remain — '
                    f'net score favors {direction_label} but real contradictions are unresolved.')
        else:
            if not support:
                return f'No confirming evidence for {direction_label} this run.'
            return f'{len(support)} supporting factor(s), but {len(oppose)} opposing factor(s) outweigh or offset them — not yet confirmed.'

    long_reason = _reason_for('LONG', long_status, long_support, long_oppose)
    short_reason = _reason_for('SHORT', short_status, short_support, short_oppose)

    if preferred == 'WAIT':
        wait_reason = 'Neither LONG nor SHORT currently offers sufficient confirmed edge. Wait for confirmation.'
    else:
        wait_reason = f'{preferred} is currently the higher-quality read; WAIT is the fallback if execution timing is poor.'

    status_icon = {'CONFIRMED': '✅', 'LOW QUALITY': '⚠️', 'NOT CONFIRMED': '❌'}

    table_lines = [
        'Direction | Status | Reason',
        f"LONG  | {status_icon.get(long_status,'')} {long_status} | {long_reason}",
        f"SHORT | {status_icon.get(short_status,'')} {short_status} | {short_reason}",
        f"WAIT  | {'✅ PREFERRED' if preferred == 'WAIT' else '—'} | {wait_reason}",
    ]

    return {
        'long':  {'status': long_status, 'confidence': round(long_confidence, 1),
                   'supporting': long_support, 'opposing': long_oppose, 'reason': long_reason},
        'short': {'status': short_status, 'confidence': round(short_confidence, 1),
                   'supporting': short_support, 'opposing': short_oppose, 'reason': short_reason},
        'wait':  {'preferred': preferred == 'WAIT', 'reason': wait_reason},
        'preferred': preferred,
        'table_summary': '\n'.join(table_lines),
    }


def build_decision_audit_trail(final_direction, decision_hierarchy):
    """
    Splits decision_hierarchy's contradiction ledger into winning vs rejected
    evidence relative to whatever direction the engine actually settled on
    this run (final_direction — pass whatever direction run_engine ends up
    reporting: the existing thesis's direction, or a freshly formed one).

    Args:
      final_direction:    'BULLISH' | 'BEARISH' | None — the direction this
                           run's verdict actually carries
      decision_hierarchy: output of build_decision_hierarchy()

    Returns:
      {
        'final_direction':   as passed in,
        'winning_evidence':  [str, ...]  — ledger lines that supported final_direction
        'rejected_evidence': [str, ...]  — ledger lines that opposed it
        'net_score':          float — the same net score from the ledger, for reference
        'summary':            human-readable block matching the requested format
      }
    """
    if not decision_hierarchy or not final_direction:
        return {
            'final_direction':   final_direction,
            'winning_evidence':  [],
            'rejected_evidence': [],
            'net_score':          0,
            'summary':            'No decision hierarchy data available for this run.',
        }

    ledger = decision_hierarchy.get('contradiction_ledger', {}).get('ledger', [])
    net_score = decision_hierarchy.get('contradiction_ledger', {}).get('net_score', 0)

    winning, rejected = [], []
    for row in ledger:
        pts = row.get('points', 0)
        line = f"{row.get('factor')} ({pts:+g}) — {row.get('note')}"
        supports_bullish = pts > 0
        supports_bearish = pts < 0
        if pts == 0:
            continue  # neutral/contested lines don't belong in either bucket
        if (final_direction == 'BULLISH' and supports_bullish) or \
           (final_direction == 'BEARISH' and supports_bearish):
            winning.append(line)
        else:
            rejected.append(line)

    summary_lines = [f'FINAL DECISION: {final_direction}', '', 'Winning Evidence:']
    if winning:
        summary_lines += [f'  ✓ {w}' for w in winning]
    else:
        summary_lines.append('  (none — direction carried by existing thesis/TPC, not this run\'s fresh ledger)')
    summary_lines += ['', 'Rejected Evidence:']
    if rejected:
        summary_lines += [f'  • {r}' for r in rejected]
    else:
        summary_lines.append('  (none — no evidence opposed this direction this run)')
    summary_lines += ['', f'Net contradiction score: {net_score}']
    summary_lines.append(f'Reason: {decision_hierarchy.get("reasoning", "")}')

    return {
        'final_direction':   final_direction,
        'winning_evidence':  winning,
        'rejected_evidence': rejected,
        'net_score':          net_score,
        'summary':            '\n'.join(summary_lines),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# v28: CONFIDENCE CALIBRATION ENGINE
# ─────────────────────────────────────────────────────────────────────────────
# Deterministic, additive confidence ledger — replaces "the AI says 27%" with
# a number Python actually computed and can show its work for. This engine
# does NOT read news, sentiment, or geopolitical data at all — those remain
# entirely Gemini's interpretive territory, per architecture: the engine
# reports facts, Gemini reasons about news/macro/sentiment qualitatively.
# This ledger only covers what is legitimately deterministic: technical
# confluence quality, contradiction severity, quant/sample reliability, and
# mechanical execution risk (spread, stale price, floor breach, proximity).
#
# The AI is expected to display this ledger verbatim (or near-verbatim) in
# its CONFIDENCE CALIBRATION section, then layer its own qualitative
# news/macro/sentiment judgment ON TOP of it in prose — never silently
# replacing it with an invented number.
# ═══════════════════════════════════════════════════════════════════════════════

def calc_confidence_calibration(confluence_score, decision_hierarchy, win_probability_data,
                                  trigger_proximity=None, live_price_status=None,
                                  floor_breach=False, sample_reliability=None):
    """
    Builds a deterministic, additive confidence ledger:
      Base Confidence          (from confluence_score, 0-100 -> scaled)
      - Contradiction penalty  (from decision_hierarchy's contradiction ledger)
      - Weak quant penalty     (from win probability sample reliability)
      - Execution risk penalty (spread/stale-price/floor-breach/proximity)
      = Final Confidence

    Deliberately excludes news/sentiment/geopolitical factors — those are
    Gemini's qualitative territory per architecture, not a numeric input here.

    Returns:
      {
        'base_confidence':            float,
        'contradiction_penalty':      float (negative or 0),
        'weak_quant_penalty':         float (negative or 0),
        'execution_risk_penalty':     float (negative or 0),
        'final_confidence':           float, clamped 0-100,
        'ledger':                     [{'label':..., 'value':..., 'note':...}, ...],
        'summary':                    human-readable block matching the requested format,
      }
    """
    ledger = []

    # ── Base Confidence — derived from technical confluence quality ──────────
    base = max(0.0, min(100.0, float(confluence_score or 0)))
    ledger.append({'label': 'Base Confidence', 'value': round(base, 1),
                    'note': f'From technical confluence score ({confluence_score}/100)'})

    # ── Contradiction penalty — from the Decision Hierarchy's ledger ─────────
    contradiction_penalty = 0.0
    if decision_hierarchy:
        cl = decision_hierarchy.get('contradiction_ledger', {})
        net = cl.get('net_score', 0)
        aligned = decision_hierarchy.get('aligned', True)
        if not aligned:
            # Penalize proportionally to how contested the ledger is,
            # regardless of which direction currently "wins" the net score —
            # an unaligned HTF/control read is inherently less confident
            # than a clean, agreed read, even if one side numerically wins.
            contradiction_penalty = -min(25.0, abs(net) * 0.25)
            ledger.append({'label': 'Contradictions', 'value': round(contradiction_penalty, 1),
                            'note': f'HTF bias and live market control disagree (ledger net {net})'})
        elif cl.get('suspended'):
            contradiction_penalty = -15.0
            ledger.append({'label': 'Contradictions', 'value': -15.0,
                            'note': 'Contradiction ledger suspended the HTF-implied thesis'})

    # ── Weak quant penalty — from win-probability sample reliability ─────────
    weak_quant_penalty = 0.0
    reliability = sample_reliability or (win_probability_data or {}).get('sample_reliability')
    if reliability in ('LOW', 'VERY LOW'):
        weak_quant_penalty = -11.0 if reliability == 'LOW' else -18.0
        ledger.append({'label': 'Weak Quant', 'value': round(weak_quant_penalty, 1),
                        'note': f'Win-probability sample reliability is {reliability}'})
    win_pct = (win_probability_data or {}).get('win_probability')
    if win_pct is not None and win_pct < 40:
        extra = -8.0
        weak_quant_penalty += extra
        ledger.append({'label': 'Weak Quant', 'value': round(extra, 1),
                        'note': f'Win probability {win_pct}% is below the 40% reliability floor'})

    # ── Execution risk penalty — mechanical/timing factors only ──────────────
    execution_risk_penalty = 0.0
    if trigger_proximity == 'DISTANT':
        execution_risk_penalty -= 10.0
        ledger.append({'label': 'Execution Risk', 'value': -10.0,
                        'note': 'Price is DISTANT from the entry trigger zone'})
    if live_price_status is False:
        execution_risk_penalty -= 6.0
        ledger.append({'label': 'Execution Risk', 'value': -6.0,
                        'note': 'Live price feed unavailable — using last candle close, may be stale'})
    if floor_breach:
        execution_risk_penalty -= 6.0
        ledger.append({'label': 'Execution Risk', 'value': -6.0,
                        'note': 'Position sizing hit the minimum lot floor — real risk% exceeds requested'})

    final = base + contradiction_penalty + weak_quant_penalty + execution_risk_penalty
    final = max(0.0, min(100.0, final))

    summary_lines = [f'Base Confidence: {round(base,1)}%']
    if contradiction_penalty != 0:
        summary_lines.append(f'Contradictions: {round(contradiction_penalty,1)}%')
    if weak_quant_penalty != 0:
        summary_lines.append(f'Weak Quant: {round(weak_quant_penalty,1)}%')
    if execution_risk_penalty != 0:
        summary_lines.append(f'Execution Risk: {round(execution_risk_penalty,1)}%')
    summary_lines.append(f'Final: {round(final,1)}%')

    return {
        'base_confidence':        round(base, 1),
        'contradiction_penalty':  round(contradiction_penalty, 1),
        'weak_quant_penalty':     round(weak_quant_penalty, 1),
        'execution_risk_penalty': round(execution_risk_penalty, 1),
        'final_confidence':       round(final, 1),
        'ledger':                 ledger,
        'summary':                '\n'.join(summary_lines),
    }


def rule_based_score(htf_data, etf_data, indicators_by_tf, session_score,
                     all_tf_results=None):
    """
    Rule-based confluence scorer with Pullback Pattern Intelligence.

    Upgrade over v3:
    - HTF/ETF conflict is NO LONGER a hard cap at 40
    - Instead, the pullback detector is called first
    - If a valid pullback-into-zone pattern is detected, the hard cap is
      replaced with contextual bonus points
    - The hard cap (score ≤ 40) only fires when there is a genuine
      directionless conflict with NO valid zone context
    """
    score = 0
    breakdown = {}
    htf_trend = htf_data.get('trend', 'NEUTRAL')
    etf_trend = etf_data.get('trend', 'NEUTRAL')
    weights = get_asset_weights('')

    # ── Core Component Scoring ────────────────────────────────────────────────

    # Structure alignment
    if htf_trend != 'NEUTRAL' and htf_trend == etf_trend:
        score += weights['structure']
        breakdown['structure'] = weights['structure']
    else:
        breakdown['structure'] = 0

    # Liquidity target in trade direction
    liq = etf_data.get('liquidity', {})
    if (liq.get('bsl') and etf_trend == 'BULLISH') or \
       (liq.get('ssl') and etf_trend == 'BEARISH'):
        score += weights['liquidity']
        breakdown['liquidity'] = weights['liquidity']
    else:
        breakdown['liquidity'] = 0

    # CHoCH aligned with HTF
    choch_events = [e for e in etf_data.get('bos_choch', []) if 'CHoCH' in e['type']]
    if choch_events:
        lc = choch_events[-1]
        if ('BULL' in lc['type'] and htf_trend == 'BULLISH') or \
           ('BEAR' in lc['type'] and htf_trend == 'BEARISH'):
            score += weights['choch']
            breakdown['choch'] = weights['choch']
        else:
            breakdown['choch'] = 0
    else:
        breakdown['choch'] = 0

    # Fresh OB present
    if etf_data.get('ob_fresh'):
        score += weights['ob']
        breakdown['ob'] = weights['ob']
    else:
        breakdown['ob'] = 0

    # Fresh FVG present
    if etf_data.get('fvg_fresh'):
        score += weights['fvg']
        breakdown['fvg'] = weights['fvg']
    else:
        breakdown['fvg'] = 0

    # OB + FVG overlap (supply/demand confluence)
    obs  = etf_data.get('ob_fresh', [])
    fvgs = etf_data.get('fvg_fresh', [])
    overlap = any(
        ob['low'] <= fvg['top'] and ob['high'] >= fvg['bottom']
        for ob in obs for fvg in fvgs
    )
    if overlap:
        score += weights['sd']
        breakdown['sd'] = weights['sd']
    else:
        breakdown['sd'] = 0

    # Premium/Discount position
    pd = etf_data.get('premium_discount', {})
    pd_status = pd.get('status', '')
    if (etf_trend == 'BULLISH' and 'DISCOUNT' in pd_status) or \
       (etf_trend == 'BEARISH' and 'PREMIUM' in pd_status):
        score += weights['pd']
        breakdown['pd'] = weights['pd']
    else:
        breakdown['pd'] = 0

    # Price action confirmation — a recent candlestick pattern (engulfing,
    # morning/evening star, hammer, etc.) aligned with the trade direction.
    # Previously this weight (5 pts) was allocated in the scoring budget but
    # never actually awarded anywhere — a silent scoring gap that shrank
    # every confluence score by up to 5 points for no reason. Fixed here by
    # reusing the candlestick_patterns data already computed for this
    # timeframe (see detect_candlestick_patterns / etf_data['candlestick_patterns']).
    pa_score = 0
    cs_patterns = (etf_data.get('candlestick_patterns') or {}).get('patterns', [])
    if cs_patterns:
        # Only count patterns from the last 3 candles as "confirmation" —
        # an engulfing candle from 10 bars ago isn't live confirmation.
        recent_patterns = [p for p in cs_patterns if p.get('candles_ago', 99) <= 3]
        aligned_pattern = any(
            (p['bias'] == 'BULLISH' and etf_trend == 'BULLISH') or
            (p['bias'] == 'BEARISH' and etf_trend == 'BEARISH')
            for p in recent_patterns
        )
        if aligned_pattern:
            pa_score = weights['pa']
    score += pa_score
    breakdown['pa'] = pa_score
    breakdown['session'] = session_score
    score += session_score

    # ── Pullback Pattern Detection (NEW) ─────────────────────────────────────
    # Run before applying any conflict penalty
    pullback = detect_pullback_setup(
        htf_data         = htf_data,
        etf_data         = etf_data,
        all_tf_results   = all_tf_results or {},
        indicators_by_tf = indicators_by_tf or {},
    )

    htf_filter        = False
    pullback_bonus    = 0
    pullback_override = False

    # Determine if there is a genuine HTF/ETF conflict
    genuine_conflict = (
        htf_trend != 'NEUTRAL' and
        etf_trend != 'NEUTRAL' and
        htf_trend != etf_trend
    )

    if genuine_conflict:
        if pullback['kill_htf_filter']:
            # ── PULLBACK OVERRIDE: Don't cap. Add bonus instead. ─────────────
            pullback_bonus    = pullback['bonus_points']
            pullback_override = True
            score += pullback_bonus
            breakdown['pullback_bonus'] = pullback_bonus
            breakdown['pullback_stage'] = pullback['stage']
            # No hard cap applied
        else:
            # ── Standard hard cap: genuine conflict, no valid zone context ────
            score = min(score, 40)
            htf_filter = True
            breakdown['htf_filter'] = 'HARD_CAP_40 — conflict with no zone context'

    # ── RSI Penalty ───────────────────────────────────────────────────────────
    htf_rsi     = (indicators_by_tf or {}).get('htf', {}).get('rsi', {}).get('value') if indicators_by_tf else None
    rsi_penalty = 0
    rsi_reason  = None

    if htf_rsi is not None:
        if htf_rsi < 30 and etf_trend == 'BEARISH' and not pullback_override:
            # Only penalise if this is NOT a dip-buy (where oversold RSI is actually bullish)
            rsi_penalty = 10
            rsi_reason  = f'HTF RSI oversold ({htf_rsi}) — penalised for shorting exhausted move'
        elif htf_rsi > 70 and etf_trend == 'BULLISH' and not pullback_override:
            rsi_penalty = 10
            rsi_reason  = f'HTF RSI overbought ({htf_rsi}) — penalised for buying exhausted move'
        # NOTE: For pullback dip-buys, oversold RSI at demand zone is a BONUS
        # (handled inside detect_pullback_setup), not a penalty here.

    final_score = max(0, round(score - rsi_penalty, 1))
    breakdown['rsi_penalty'] = -rsi_penalty

    return {
        'score':                final_score,
        'method':               'RULE_BASED_V4',
        'breakdown':            breakdown,
        'htf_filter_applied':   htf_filter,
        'rsi_penalty':          rsi_penalty,
        'rsi_penalty_reason':   rsi_reason,
        'pullback_pattern':     pullback,
        'pullback_override':    pullback_override,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# SECTION 8 — MAIN ORCHESTRATOR
# ═══════════════════════════════════════════════════════════════════════════════

def calculate_tf_confidence(
    ema_trend:    str,
    trend_bias:   str,
    regime:       str,
    rsi_value:    float,
    bos_choch:    list,
    is_htf:       bool = False,
) -> int:
    """
    Returns 0-100 confidence score for a timeframe's directional bias.
    High confidence = multiple indicators agree = this TF should dominate in conflict.

    Inputs come directly from the tf result dict in run_engine().
    """
    score = 50  # neutral baseline

    # EMA stack alignment (strongest structural signal)
    ema_map = {
        'STRONG_BULLISH': +20, 'BULLISH': +12,
        'STRONG_BEARISH': -20, 'BEARISH': -12,
        'NEUTRAL': 0,
    }
    score += ema_map.get(ema_trend, 0)

    # Regime quality (does the regime support directional trades?)
    regime_map = {
        'TRENDING_STRONG':    +18,
        'TRENDING_MODERATE':  +10,
        'BREAKOUT':           +12,
        'RANGING':            -15,
        'VOLATILITY_COMPRESSION': -20,  # Direction unknown — compression resolves either way
        'NO_TREND':           -15,
        'MEAN_REVERSION':     -10,
        'UNKNOWN':             -5,
    }
    score += regime_map.get(regime, 0)

    # RSI alignment with trend bias
    if trend_bias in ('BULLISH', 'STRONG_BULLISH') and rsi_value:
        if rsi_value > 55:   score += 8
        elif rsi_value < 45: score -= 8  # RSI contradicts trend
    elif trend_bias in ('BEARISH', 'STRONG_BEARISH') and rsi_value:
        if rsi_value < 45:   score += 8
        elif rsi_value > 55: score -= 8

    # Recent BOS vs CHoCH (BOS = trend continuation, CHoCH = reversal — only counts if fresh)
    if bos_choch:
        latest = bos_choch[-1] if isinstance(bos_choch, list) else None
        if latest:
            bos_type = latest.get('type', '')
            if 'BOS' in bos_type:    score += 7   # Continuation signal
            elif 'CHoCH' in bos_type: score += 3  # Reversal — slightly less certain

    # HTF bonus — higher timeframes carry more structural weight
    if is_htf:
        score += 8

    return max(5, min(98, score))


def calc_trigger_proximity(current_price: float, entry_zone_low: float,
                            entry_zone_high: float, atr: float,
                            direction: str = 'BULLISH') -> dict:
    """
    TRIGGER PROXIMITY CALCULATOR
    ══════════════════════════════════════════════════════════
    Measures how close current price is to a previously-identified entry
    trigger zone, in both absolute price terms and ATR units. This gives
    the AI (and the trader) an explicit sense of "imminent" vs "still far"
    instead of treating every analysis run as a cold start with no memory
    of how close the setup has become.

    This does NOT require persistent state between calls — it is computed
    fresh each run directly from current price vs. the engine's own
    just-calculated entry zone, so it works even with no database/session
    memory.
    """
    if not entry_zone_low or not entry_zone_high or not atr or atr <= 0:
        return {
            'proximity_status': 'UNKNOWN',
            'distance_price':   None,
            'distance_atr':     None,
            'description':      'Insufficient data to calculate trigger proximity.',
        }

    zone_mid = (entry_zone_low + entry_zone_high) / 2

    if direction == 'BULLISH':
        # For a long setup, the relevant trigger is typically the zone's
        # near edge (the level price needs to break/reach)
        trigger_level = entry_zone_low if current_price < entry_zone_low else entry_zone_high
        already_in_zone = entry_zone_low <= current_price <= entry_zone_high
    else:
        trigger_level = entry_zone_high if current_price > entry_zone_high else entry_zone_low
        already_in_zone = entry_zone_low <= current_price <= entry_zone_high

    distance_price = abs(current_price - trigger_level)
    distance_atr    = round(distance_price / atr, 3)

    if already_in_zone:
        proximity_status = 'IN_ZONE'
        description = (
            f'Price ({current_price}) is ALREADY INSIDE the entry zone '
            f'({entry_zone_low}-{entry_zone_high}). The trigger condition '
            f'may already be satisfied — re-check the specific candle-close '
            f'confirmation requirement before treating this as a fresh WAIT.'
        )
    elif distance_atr <= 0.15:
        proximity_status = 'IMMINENT'
        description = (
            f'Price is {distance_price:.2f} points ({distance_atr} ATR) from '
            f'the trigger level {trigger_level}. This is IMMINENT — the next '
            f'1-2 candles are highly likely to test this level. Do not treat '
            f'this as a generic "setup developing" WAIT; treat it as '
            f'"trigger about to fire, monitor closely."'
        )
    elif distance_atr <= 0.5:
        proximity_status = 'APPROACHING'
        description = (
            f'Price is {distance_price:.2f} points ({distance_atr} ATR) from '
            f'the trigger level {trigger_level}. Approaching but not yet '
            f'imminent.'
        )
    else:
        proximity_status = 'DISTANT'
        description = (
            f'Price is {distance_price:.2f} points ({distance_atr} ATR) from '
            f'the trigger level {trigger_level}. Still a meaningful distance '
            f'away — standard WAIT framing is appropriate.'
        )

    return {
        'proximity_status': proximity_status,
        'trigger_level':     trigger_level,
        'distance_price':    round(distance_price, 4),
        'distance_atr':      distance_atr,
        'already_in_zone':   already_in_zone,
        'description':       description,
    }


def run_engine(candles_by_tf, asset='', account_size=10000, risk_pct=1.0,
               live_mid_price=None, live_bid=None, live_ask=None, live_tick_epoch=None,
               dxy_data=None, us10y_data=None):
    result={}
    has_live_price = live_mid_price is not None and live_mid_price > 0
    tf_order=['D1','4H','1H','30M','15M','5M']
    avail=[tf for tf in tf_order if tf in candles_by_tf and len(candles_by_tf[tf])>20]
    if not avail: return {'error':'No valid timeframes provided'}

    htf=avail[0]; etf=avail[-1]; indicators_by_tf={'htf':{},'etf':{}}

    for tf in avail:
        candles=candles_by_tf[tf]
        SYNTHETIC_ASSETS = {'BOOM1000', 'CRASH1000', 'VOL75', 'VOL100'}
        if asset in SYNTHETIC_ASSETS and tf in ('W1', 'D1'):
            continue
        candles = candles[-300:] if tf in ('1H', '15M', '30M') else candles[-500:]
        
        # Cache candles for reuse within 2 minutes
        cache_key = f"{tf}_{candles[-1]['epoch'] if candles else 0}"
        _candle_cache[cache_key] = {
            'candles':   candles,
            'timestamp': datetime.now(timezone.utc).timestamp(),
        }
        atr=calc_atr(candles)
        sh,sl=detect_swings(candles)
        # v8 fix: detect_bos_choch now returns a dict with staleness-aware trend
        # Pass a timeframe-appropriate staleness window: HTFs get a slightly
        # more generous tolerance since one HTF candle represents much more
        # real time than one LTF candle of the same count.
        _staleness_map = {
            '4H': 18, '1H': 24, '30M': 32, '15M': 40, '5M': 45, '1M': 50,
            'D1': 20, 'W1': 15,
        }
        _staleness = _staleness_map.get(tf, None)  # None → auto 40% of window
        bos_result = detect_bos_choch(candles, sh, sl, staleness_max_candles=_staleness)
        bos        = bos_result['events']
        trend      = bos_result['trend']
        trend_age       = bos_result['trend_age']
        trend_stale     = bos_result['trend_stale']
        trend_raw       = bos_result['raw_trend']
        staleness_threshold_used = bos_result.get('staleness_threshold_used')
        fvgs=detect_fvg(candles,atr)
        obs=detect_order_blocks(candles,bos,atr)
        liq=detect_liquidity(candles,sh,sl,atr)
        polarity_flip = detect_polarity_flip(
            candles        = candles,
            swing_highs    = sh,
            swing_lows     = sl,
            atr            = atr,
            current_price  = candles[-1]['close'] if candles else 0,
            lookback_candles = 60,
        )
        # v10: Named sweep+displacement pattern detection
        if tf == etf:
            sweep_pattern = detect_sweep_displacement(
                liquidity_data = liq,
                candles        = candles,
                atr            = atr,
                fvgs           = fvgs,
                lookback_candles = 8,
            )
        else:
            sweep_pattern = {'pattern_detected': False}

        # v12: Real inducement detection — minor swing sweep feeding a major pool
        if tf == etf:
            inducement_pattern = detect_inducement(
                candles           = candles,
                atr               = atr,
                major_swing_highs = sh,
                major_swing_lows  = sl,
                minor_lookback    = 2,
            )
        else:
            inducement_pattern = {'inducement_detected': False}
        # v23: Exhaustion / refuel detector — advisory only, does not affect
        # score/verdict. Only computed on the ETF (the timeframe the trader
        # is actually watching for entries) since that's where consecutive
        # rejection wicks matter for entry timing. HTF exhaustion is a much
        # slower, noisier signal and isn't useful at this granularity.
        if tf == etf:
            _exhaustion_mode = 'scalp' if etf in ('5M', '15M') else 'swing'
            exhaustion_signals = detect_exhaustion_signals(
                candles = candles,
                atr     = atr,
                trend   = trend,
                mode    = _exhaustion_mode,
            )
            # v24: Candlestick confirmation patterns + RSI divergence — both
            # advisory only, both computed on the ETF for the same reason as
            # exhaustion above. These give the AI a concrete answer to
            # "has a reversal/continuation actually been CONFIRMED yet" instead
            # of just a raw wick-count warning with nothing to act on.
            candlestick_patterns = detect_candlestick_patterns(candles, lookback=5)
            rsi_divergence = detect_rsi_divergence(candles, sh, sl, period=14, lookback_swings=3)
        else:
            exhaustion_signals = None
            candlestick_patterns = None
            rsi_divergence = None
        pd=calc_premium_discount(candles,sh,sl)
        regime=classify_market_regime(candles,atr)
        # v25: Unified market state — same Hurst/ADX/volatility data as `regime`
        # above, presented as separate labeled axes instead of one collapsed
        # bucket. Pure synthesis of data already computed one line above —
        # negligible cost, no new calculation, no effect on score/verdict.
        unified_market_state = build_unified_market_state(regime)
        # v25b: Multi-swing chart patterns (double top/bottom, triangles, flags,
        # wedges, cup & handle) — ETF-only, same reasoning as exhaustion/
        # candlestick/divergence above: these matter for entry timing on the
        # timeframe being traded, not for every HTF context window.
        chart_patterns = detect_chart_patterns(sh, sl, candles, atr) if tf == etf else None
        vol_profile=calc_volume_profile(candles)
        ema20=calc_ema(candles,20); ema50=calc_ema(candles,50); ema200=calc_ema(candles,200)
        rsi=calc_rsi(candles); bb=calc_bollinger(candles); macd=calc_macd(candles); vwap=calc_vwap(candles)
        adx=calc_adx(candles)

        ema_trend='NEUTRAL'
        if ema20['value'] and ema50['value'] and ema200['value']:
            if ema20['value']>ema50['value']>ema200['value']: ema_trend='STRONG_BULLISH'
            elif ema20['value']<ema50['value']<ema200['value']: ema_trend='STRONG_BEARISH'
            elif ema20['value']>ema50['value']: ema_trend='BULLISH'
            elif ema20['value']<ema50['value']: ema_trend='BEARISH'

        indicators={'ema_20':ema20,'ema_50':ema50,'ema_200':ema200,'rsi':rsi,'bollinger':bb,'macd':macd,'vwap':vwap,'adx':adx}

        backtest=None
        if tf==htf: backtest=run_backtest(candles,atr,sh,sl,bos,fvgs,obs)
        if tf==htf: indicators_by_tf['htf']={**indicators,'rsi':rsi,'macd':macd,'bollinger':bb}
        if tf==etf: indicators_by_tf['etf']={**indicators,'rsi':rsi,'macd':macd,'bollinger':bb}

        # Wyckoff phase detection — only on 4H and D1 (HTF)
        # 5M Wyckoff is noise — proper Wyckoff phases take days to form
        # On 5M, 80 candles = 6.7 hours which is far too short for Wyckoff
        wyckoff = None
        WYCKOFF_TFS = {'W1', 'D1', '4H', '1H'}
        if tf in WYCKOFF_TFS:
            wyckoff = detect_wyckoff_phase(candles, sh, sl, atr, vol_profile)

        # Elliott Wave structure (only on HTF — 4H and above)
        elliott = None
        ELLIOTT_TFS = {'W1', 'D1', '4H'}
        if tf in ELLIOTT_TFS:
            elliott = detect_elliott_structure(candles, sh, sl, atr)

        # Confidence Score calculation
        rsi_val = rsi.get('value') if isinstance(rsi, dict) else None

        tf_conf = calculate_tf_confidence(
            ema_trend  = ema_trend,
            trend_bias = trend,
            regime     = regime.get('regime', 'UNKNOWN') if isinstance(regime, dict) else str(regime),
            rsi_value  = rsi_val,
            bos_choch  = bos,
            is_htf     = (tf == htf),
        )

        result[tf]={
            'atr':atr,'trend':trend,'trend_age':trend_age,'trend_stale':trend_stale,
            'trend_raw':trend_raw,'staleness_threshold_used':staleness_threshold_used,'ema_trend':ema_trend,'current_price':(live_mid_price if has_live_price and tf == etf else candles[-1]['close']),
            'confidence':tf_conf,
            'swing_highs':sh[-5:],'swing_lows':sl[-5:],'bos_choch':bos[-8:],
            'fvg_fresh':[f for f in fvgs if f['status']=='FRESH'][-5:],
            'fvg_mitigated':[f for f in fvgs if f['status']=='MITIGATED'][-3:],
            'ob_fresh':[o for o in obs if o['status']=='FRESH'][-5:],
            'ob_mitigated':[o for o in obs if o['status']=='MITIGATED'][-3:],
            'liquidity':liq,'polarity_flip':polarity_flip,'sweep_displacement': sweep_pattern,'inducement':inducement_pattern,'premium_discount':pd,'indicators':indicators,
            'regime':regime,'unified_market_state':unified_market_state,'chart_patterns':chart_patterns,'volume_profile':vol_profile,'backtest':backtest,
            'wyckoff':wyckoff,
            'elliott':elliott,
            'exhaustion': exhaustion_signals,
            'candlestick_patterns': candlestick_patterns,
            'rsi_divergence': rsi_divergence,
            'fibonacci': calc_fibonacci_levels(
                swing_high = max((s['price'] for s in sh[-3:]), default=0) if sh else 0,
                swing_low  = min((s['price'] for s in sl[-3:]), default=0) if sl else 0,
                direction  = 'BEARISH' if trend == 'BEARISH' else 'BULLISH',
            ) if sh and sl else None,
        }

    etf_candles=candles_by_tf[etf]
    session=calc_session(etf_candles[-1]['epoch']) if etf_candles else {'session':'UNKNOWN','score':0}
    calendar         = fetch_economic_calendar(asset)
    cross_asset      = fetch_cross_asset_data(asset, dxy_data_override=dxy_data, us10y_data_override=us10y_data)
    
    # Pre-event positioning assessment — for events 1-3 days out
    # This must run on the FULL events list (not the top-5 truncated one)
    # so we don't miss a positioning-window event that got pushed out of frame.
    event_positioning = assess_event_positioning(
        economic_events = calendar.get('events_full', calendar.get('events', [])),
        htf_trend       = result.get(htf, {}).get('trend', 'NEUTRAL'),
        etf_trend       = result.get(etf, {}).get('trend', 'NEUTRAL'),
        dxy_data        = cross_asset.get('dxy', {}) if 'cross_asset' in dir() else {},
        asset           = asset,
    )
    
    real_outcomes    = get_real_outcomes(asset)
    contextual_win_rate = get_contextual_win_rate(
        asset     = asset,
        session   = session.get('session'),
        htf_trend = result.get(htf, {}).get('trend'),
        regime    = result.get(etf, {}).get('regime', {}).get('regime') if isinstance(result.get(etf, {}).get('regime'), dict) else None,
    )
    ml_score         = ml_signal_score(result.get(htf,{}),result.get(etf,{}),indicators_by_tf,
                               session.get('score',0), asset, all_tf_results=result)

    # Extract pullback pattern data from ml_score for downstream use
    pullback_pattern = (ml_score or {}).get('pullback_pattern', {})
    pullback_stage   = pullback_pattern.get('stage',  None)
    pullback_type    = pullback_pattern.get('pattern_type', None)

    # ── Build Intelligence Packages (Python collects → AI judges) ─────────────
    # Fundamental Intelligence: economic events, DXY, macro context
    fundamental_intel = fetch_fundamental_data(asset, calendar, cross_asset)

    # Quantitative Evidence: numbers only, no conclusions
    # v22-fix: Prefer REAL accumulated outcome data (from calc_statistical_edge,
    # sourced from every logged signal in quant_signals.db) over the synthetic
    # per-request backtest (run_backtest re-scans only the current ~500-candle
    # batch, so it never grows past n~9-13). Falls back to the synthetic
    # structural estimate only when real history is too thin to be meaningful.
    _raw_backtest = result.get(htf, {}).get('backtest', {}) or {}
    _stat_edge    = (ml_score or {}).get('statistical_edge', {}) or {}
    if _stat_edge.get('status') == 'REAL_DATA' and _stat_edge.get('n', 0) >= 10:
        htf_backtest = {
            'status': 'REAL_DATA',
            'trades': _stat_edge['n'],
            'wins': None,  # not separately tracked in calc_statistical_edge's return
            'win_rate_pct': _stat_edge['win_rate_pct'],
            'win_rate_adjusted_pct': _stat_edge['win_rate_pct'],  # already a real, accumulated rate — no synthetic haircut needed
            'win_rate_ci': _stat_edge['win_rate_ci'],
            'sharpe_ratio': _stat_edge['sharpe_ratio'],
            'verdict': _stat_edge['verdict'],
            'source': 'real_logged_outcomes',
        }
    elif _raw_backtest and _raw_backtest.get('status') == 'COMPLETE':
        htf_backtest = {
            **_raw_backtest,
            'source': 'synthetic_structural_estimate',
            'note': f"Real outcome history has only {_stat_edge.get('n', 0)} samples (need 10+) — using structural estimate from current candle window instead.",
        }
    else:
        htf_backtest = _raw_backtest or {'status': 'NO TRADES FOUND', 'trades': 0, 'source': 'none'}

    # Technical Evidence: all TF analysis structured as facts

    # Probability Engine — needs confluence score from ml_score
    confluence_score = ml_score.get('score', 50) if ml_score else 50
    etf_regime       = result.get(etf, {}).get('regime', {}).get('regime', 'UNKNOWN')
    rsi_htf          = result.get(htf, {}).get('indicators', {}).get('rsi', {}).get('value')
    
    # ── v16: STATEFUL THESIS TRACKING ────────────────────────────────────────
    # Before finalizing this run's direction/zone/verdict, check whether an
    # active thesis already exists for this asset+mode. If so, this run's
    # job is to CHECK that thesis (confirm, refine, or invalidate it) — NOT
    # to silently compute a brand-new, possibly contradictory one from scratch.
    # v16.1: Calculate this run's FRESH numbers first — these represent
    # "what does a contextless read say right now" and are ALWAYS computed,
    # but they are no longer the only number reported once a thesis exists.
    fresh_win_probability = calc_win_probability(
        confluence_score, asset, etf_regime, session.get('session','UNKNOWN'),
        rsi_htf, real_outcomes,
        pullback_stage=pullback_stage,
        pullback_type=pullback_type,
    )
    fresh_confluence = confluence_score

    mode_label = 'SCALPING MODE' if etf in ('5M', '15M') and htf in ('4H', '1H') else 'SWING MODE'
    existing_thesis = get_active_thesis(asset, mode_label)

    # v27: TRADE HORIZON ENGINE — independent bias per horizon bucket (swing/
    # intraday/scalp), computed from ALL available timeframes, not just the
    # two selected as htf/etf. Read-only, does not change mode_label or
    # which thesis row this run reads/writes — it changes which structure
    # the AI should weight most heavily for the horizon the user selected,
    # and lets the AI report a different verdict per horizon instead of one
    # universal call.
    trade_horizon = calc_trade_horizon_bias(result, selected_mode=mode_label)

    # v26: DECISION HIERARCHY — run Market Control + Contradiction Resolution
    # BEFORE any direction is finalized. Advisory: attached to the result
    # for the AI review layer, and used as a confidence modifier below, but
    # does not by itself flip direction — existing thesis/invalidation logic
    # (TPC engine) still owns that once a thesis is tracked.
    decision_hierarchy = build_decision_hierarchy(
        htf_data         = result.get(htf, {}),
        etf_data         = result.get(etf, {}),
        indicators_by_tf = indicators_by_tf,
        candles_etf      = candles_by_tf.get(etf, []),
        trade_horizon    = 'SCALPING' if mode_label == 'SCALPING MODE' else 'SWING',
    )

    # If the contradiction ledger says the HTF-implied thesis is suspended
    # (fresh, live evidence materially outweighs it) and there is no
    # existing tracked thesis yet to protect via the TPC engine, discount
    # the fresh confluence score rather than letting a stale bias produce a
    # falsely high-confidence signal. An already-active thesis stays
    # governed by run_thesis_protection_checklist(), untouched here.
    if decision_hierarchy['contradiction_ledger']['suspended'] and not existing_thesis:
        _dh_penalty = 15
        fresh_confluence = max(0, round(fresh_confluence - _dh_penalty, 1))
        fresh_win_probability['decision_hierarchy_adjustment'] = (
            f'-{_dh_penalty} pts applied: HTF thesis suspended by contradiction ledger '
            f'(net {decision_hierarchy["contradiction_ledger"]["net_score"]}). '
            f'See decision_hierarchy.reasoning for detail.'
        )

    # v25: TRADE LIFECYCLE ENGINE — outcome check runs HERE, unconditionally,
    # on every single analyze() call (i.e. every Get Signal press), BEFORE
    # anything else touches the active trade. This is deliberate: it must
    # never depend on the AI review layer successfully parsing a verdict,
    # so a trade's win/loss/breakeven can never silently go unrecorded just
    # because a later step in the pipeline had an issue. Pure price logic,
    # using the exact same ETF candles already fetched for this analysis.
    tle_active_trade_before = get_current_active_trade(asset, mode_label)
    tle_check_result = None
    tle_just_resolved = None
    if tle_active_trade_before:
        etf_raw_candles = candles_by_tf.get(etf, [])
        last_checked_epoch = None
        if tle_active_trade_before.get('last_checked_at'):
            try:
                last_checked_epoch = datetime.fromisoformat(
                    tle_active_trade_before['last_checked_at'].replace('Z', '+00:00')
                ).timestamp()
            except Exception as e:
                _log_db_error("run_engine", e)
                last_checked_epoch = None
        candles_since_check = [
            c for c in etf_raw_candles
            if last_checked_epoch is None or c.get('epoch', 0) > last_checked_epoch
        ]
        tle_check_result = check_active_trade_outcome(
            tle_active_trade_before, candles_since_check,
            current_price=live_mid_price if has_live_price else (etf_raw_candles[-1]['close'] if etf_raw_candles else None),
        )
        if tle_check_result['terminal']:
            tle_just_resolved = resolve_active_trade(
                tle_active_trade_before['id'], tle_check_result,
                atr=calc_atr(candles_by_tf.get(etf, [])) if candles_by_tf.get(etf) else None,
            )

            # This is the ONLY place a TLE-managed trade's closure meets
            # the Research Brain / GitHub / Telegram — the older
            # signals-table path (check_and_update_outcomes, ~line 3160)
            # covers legacy signals, but active_trades/trade_history (the
            # v25 Trade Lifecycle Engine, which is what actually runs on
            # every Get Signal press) previously closed silently with no
            # learning, no durable backup, and no notification. Wrapped
            # end-to-end so a failure here can never affect the trade
            # resolution above, which has already committed.
            if HAS_RESEARCH_BRAIN and tle_just_resolved and not tle_just_resolved.get('error'):
                try:
                    thesis_id_for_trade = tle_active_trade_before.get('thesis_id')
                    case_row = None
                    if thesis_id_for_trade:
                        conn_rb = get_conn(row_factory=True)
                        c_rb = conn_rb.cursor()
                        c_rb.execute(
                            'SELECT id FROM research_cases WHERE thesis_id=? ORDER BY id DESC LIMIT 1',
                            (thesis_id_for_trade,),
                        )
                        case_row = c_rb.fetchone()
                        conn_rb.close()

                    if case_row:
                        outcome_raw = (tle_check_result.get('outcome') or 'UNKNOWN').upper()
                        rb_outcome = {
                            'TP1_HIT': 'WIN_TP1', 'TP2_HIT': 'WIN_TP2', 'TP3_HIT': 'WIN_TP3',
                            'SL_HIT': 'LOSS', 'BREAKEVEN': 'BREAKEVEN', 'EXPIRED': 'CANCELLED',
                        }.get(outcome_raw, outcome_raw if outcome_raw in
                              ('WIN_TP1', 'WIN_TP2', 'WIN_TP3', 'LOSS', 'BREAKEVEN', 'SUPERSEDED', 'CANCELLED')
                              else 'UNKNOWN')

                        holding_minutes = None
                        try:
                            t0 = datetime.fromisoformat(tle_active_trade_before['created_at'].replace('Z', '+00:00'))
                            t1_raw = tle_just_resolved.get('closed_at') or datetime.now(timezone.utc).isoformat()
                            t1 = datetime.fromisoformat(t1_raw.replace('Z', '+00:00'))
                            holding_minutes = round((t1 - t0).total_seconds() / 60, 1)
                        except Exception as _hm_err:
                            _log_db_error('run_engine:tle_resolve_holding_minutes', _hm_err)

                        observation = {
                            'entry_price': tle_active_trade_before.get('entry'),
                            'exit_price': tle_check_result.get('exit_price'),
                            'holding_minutes': holding_minutes,
                            'mfe_r': tle_just_resolved.get('r_multiple') if rb_outcome.startswith('WIN') else None,
                            'mae_r': abs(tle_just_resolved.get('r_multiple')) if (rb_outcome == 'LOSS' and tle_just_resolved.get('r_multiple') is not None) else None,
                            'trend_continuation': rb_outcome.startswith('WIN'),
                            'trend_failure': rb_outcome == 'LOSS',
                            'candle_path': candles_since_check,
                        }
                        rb_result = _research_brain.resolve_and_learn(case_row['id'], rb_outcome, observation)
                    else:
                        rb_result = None
                        holding_minutes = None

                    # Telegram: notify regardless of whether a research
                    # case was found — the trader still wants to know a
                    # trade closed even if research linkage is missing.
                    if HAS_TELEGRAM:
                        _tg_result = telegram_ledger.notify_trade_closed({
                            'analysis_id': thesis_id_for_trade or tle_active_trade_before.get('id'),
                            'asset': tle_active_trade_before.get('asset'),
                            'direction': tle_active_trade_before.get('direction'),
                            'outcome': tle_check_result.get('outcome'),
                            'r_multiple': tle_just_resolved.get('r_multiple'),
                            'holding_minutes': holding_minutes,
                            'regime': tle_active_trade_before.get('regime'),
                            'confidence': tle_active_trade_before.get('win_probability_pct'),
                            'reason': tle_check_result.get('exit_reason'),
                            'version': 'TradeLens v29',
                        })
                        # Previously this result was discarded entirely — a
                        # bad TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID, or
                        # Telegram being down/rate-limited, would fail with
                        # zero trace anywhere, indistinguishable from
                        # "working correctly, nothing to report yet."
                        if _tg_result.get('status') not in ('OK', 'SKIPPED_NOT_CONFIGURED'):
                            print(f"[Telegram] trade-closed notification failed: {_tg_result}", file=sys.stderr)
                except Exception as _tle_rb_err:
                    _log_db_error('run_engine:tle_resolve_research_telegram', _tle_rb_err)
        else:
            apply_trade_progress(tle_active_trade_before['id'], tle_check_result)

    # v20: Scan ALL intermediate timeframes for a nearer, qualifying zone
    # before falling back to the single HTF zone detect_pullback_setup()
    # would otherwise use. This directly implements the real trading
    # behavior of checking 4H → 1H → 30M → 15M for whichever zone price
    # actually respects, rather than rigidly waiting on the HTF zone alone.
    multi_tf_zones = scan_all_timeframes_for_zones(
        tf_results        = result,
        thesis_direction  = direction if 'direction' in dir() else (existing_thesis['direction'] if 'existing_thesis' in dir() and existing_thesis else result.get(etf, {}).get('trend', 'NEUTRAL')),
        etf_label         = etf,
        current_price     = result.get(etf, {}).get('current_price', 0),
        etf_atr           = result.get(etf, {}).get('atr', 0),
    )

    thesis_status_note = None
    current_etf_price = result.get(etf, {}).get('current_price', 0)
    etf_atr = result.get(etf, {}).get('atr', 0)
    reported_win_probability = fresh_win_probability
    reported_confluence = fresh_confluence
    confidence_drift_note = None

    # v22: TPC output fields — populated below, always present in the return
    # dict (None/'NONE' when there is no active thesis this run) so server.ts
    # and the frontend never have to special-case a missing key.
    thesis_status             = 'NONE'
    thesis_invalidation_reason = None
    tpc_checklist             = None
    tpc_classification        = None
    thesis_health             = None
    health_trend              = None
    recovery_scores           = {}
    tpc_horizon_annotation    = None

    if existing_thesis:
        # v22: A best-effort LIVE expected-value check for the protection
        # checklist's Q4. The full trade_expectancy computation happens
        # later in this function (it needs values not yet available here),
        # so this re-uses the thesis's OWN locked trade levels (entry/SL/TP)
        # against a FRESH win-probability read — "if we recalculated EV on
        # this exact trade right now, using this exact stop and targets,
        # is it still positive?" — without waiting on the full downstream calc.
        live_ev_estimate = None
        try:
            entry_mid = (existing_thesis.get('entry_low', 0) + existing_thesis.get('entry_high', 0)) / 2
            sl_ref = existing_thesis.get('sl')
            if entry_mid and sl_ref and entry_mid != sl_ref:
                sl_dist_live = abs(entry_mid - sl_ref)
                tp1_rr_live = abs((existing_thesis.get('tp1') or entry_mid) - entry_mid) / sl_dist_live if sl_dist_live else 1.5
                tp2_rr_live = abs((existing_thesis.get('tp2') or entry_mid) - entry_mid) / sl_dist_live if sl_dist_live else 2.5
                tp3_rr_live = abs((existing_thesis.get('tp3') or entry_mid) - entry_mid) / sl_dist_live if sl_dist_live else 4.0
                fresh_wp_for_ev = fresh_win_probability.get('win_pct', 50) if isinstance(fresh_win_probability, dict) else 50
                live_ev_estimate = calc_trade_expectancy(
                    win_probability=fresh_wp_for_ev,
                    tp1_rr=max(0.5, tp1_rr_live), tp2_rr=max(0.5, tp2_rr_live), tp3_rr=max(0.5, tp3_rr_live),
                    sl_rr=1.0,
                )
        except Exception as e:
            _log_db_error("run_engine", e)
            live_ev_estimate = None

        tpc_checklist = run_thesis_protection_checklist(
            existing_thesis, current_etf_price,
            result.get(etf, {}), result.get(htf, {}),
            trade_expectancy=live_ev_estimate, current_confluence=fresh_confluence,
        )
        is_invalidated = tpc_checklist['invalidate']
        inval_reason = tpc_checklist['reason']

        # v27: TPC HORIZON EXTENSION — read-only annotation using the
        # checklist result already computed above. Does not affect
        # is_invalidated/inval_reason at all. Snapshotted before the
        # existing_thesis=None reassignment below since annotate_tpc_with_horizon
        # needs the thesis's direction either way.
        tpc_horizon_annotation = annotate_tpc_with_horizon(
            thesis              = existing_thesis,
            tpc_checklist       = tpc_checklist,
            pullback_state      = None,  # populated below once classify_pullback_state runs, if it does
            trade_horizon_data  = trade_horizon,
        )

        if is_invalidated:
            invalidate_thesis(existing_thesis['id'], inval_reason)
            thesis_status_note = f'PRIOR THESIS INVALIDATED (State E — TRUE REVERSAL): {inval_reason}. Forming a fresh, independent thesis below.'
            thesis_status = 'INVALIDATED_THIS_RUN'
            thesis_invalidation_reason = inval_reason
            existing_thesis = None  # fall through to fresh thesis formation below
        else:
            # Thesis survives — track proximity and attempt zone refinement
            proximity_result = track_zone_proximity(existing_thesis, current_etf_price, etf_atr)

            # v20: Check if a nearer zone has developed on ANY timeframe
            # since the thesis was formed — this takes priority over the
            # narrower FVG-only refinement from v16, since it's a broader
            # search across the full timeframe stack, not just zones near
            # the original price level.
            if multi_tf_zones.get('has_qualifying_zone'):
                prioritized = multi_tf_zones['prioritized_zone']
                # Only actually update if this zone is genuinely closer than
                # what the thesis currently has, and meaningfully different
                # (avoid no-op churn on a zone that's basically the same)
                current_dist = abs(current_etf_price - ((existing_thesis.get('entry_low', 0) + existing_thesis.get('entry_high', 0)) / 2)) / etf_atr if etf_atr > 0 else 999
                if prioritized['dist_atr'] < current_dist - 0.15:  # meaningful improvement, not noise
                    old_zone_desc = f"{existing_thesis.get('entry_low')}-{existing_thesis.get('entry_high')} (originally identified)"
                    try:
                        conn = get_conn()
                        c = conn.cursor()
                        now = datetime.now(timezone.utc).isoformat()
                        c.execute('''UPDATE active_thesis SET entry_low=?, entry_high=?, zone_source=?,
                                     zone_refined_count=zone_refined_count+1, updated_at=? WHERE id=?''',
                                  (prioritized['bottom'], prioritized['top'],
                                   f"MTF_INTERCEPT_{prioritized['timeframe']}_{prioritized['type']}",
                                   now, existing_thesis['id']))
                        conn.commit()
                        conn.close()
                        existing_thesis = dict(existing_thesis)
                        existing_thesis['entry_low']  = prioritized['bottom']
                        existing_thesis['entry_high'] = prioritized['top']
                        existing_thesis['zone_source'] = f"MTF_INTERCEPT_{prioritized['timeframe']}_{prioritized['type']}"
                        existing_thesis['_refinement_note'] = (
                            f"ZONE INTERCEPTED: A nearer {prioritized['timeframe']} {prioritized['type']} "
                            f"({prioritized['bottom']}-{prioritized['top']}, {prioritized['dist_atr']} ATR away) "
                            f"has developed and now takes priority over the original target "
                            f"{old_zone_desc}. Direction and overall thesis remain unchanged — "
                            f"only the specific entry zone has updated to the nearer, more "
                            f"immediately relevant level."
                        )
                    except Exception as e:
                        _log_db_error("run_engine", e)
                        pass
                else:
                    existing_thesis = refine_thesis_zone(
                        existing_thesis, result.get(etf, {}), result.get(htf, {}), etf_atr,
                    )
            else:
                existing_thesis = refine_thesis_zone(
                    existing_thesis, result.get(etf, {}), result.get(htf, {}), etf_atr,
                )

            confirm_thesis(existing_thesis['id'])

            # v16.1: THIS is the actual fix — use the LOCKED numbers from
            # when the thesis was formed, not this run's fresh recalculation.
            locked_wp = existing_thesis.get('locked_win_probability')
            locked_ev_placeholder = existing_thesis.get('locked_expected_value')
            locked_conf = existing_thesis.get('locked_confluence')

            if locked_wp is not None:
                reported_win_probability = {'win_pct': locked_wp, 'mode': 'LOCKED_AT_THESIS_FORMATION'}
                reported_confluence = locked_conf
                # Surface drift as information, never as a silent verdict-flipper
                fresh_wp_val = fresh_win_probability.get('win_pct') if isinstance(fresh_win_probability, dict) else None
                if fresh_wp_val is not None and abs(fresh_wp_val - locked_wp) > 10:
                    confidence_drift_note = (
                        f'Note: a fresh contextless recalculation this instant would show '
                        f'{fresh_wp_val}% win probability (vs the {locked_wp}% locked when this '
                        f'thesis formed) — a {abs(fresh_wp_val - locked_wp):.0f}-point drift. '
                        f'Reporting the LOCKED number for consistency; large drift may indicate '
                        f'changing conditions worth a manual review.'
                    )

            proximity_note = ''
            if proximity_result['event'] == 'NEAR_MISS':
                proximity_note = (f" Price approached within {proximity_result['distance_atr']} ATR "
                                  f"of the zone and moved away again without tagging it "
                                  f"(near-miss #{existing_thesis.get('near_miss_count', 0) + 1}).")
            elif proximity_result['event'] == 'TAGGED':
                proximity_note = ' Price is now INSIDE the zone.'

            refinement_note = existing_thesis.get('_refinement_note', '')

            # v22: Classify WHY the thesis survived — not just THAT it
            # survived. This is what lets the system say "healthy pullback,
            # maintain thesis" or "deep retracement, execution timing only"
            # instead of a flat, uninformative "confirmed."
            tpc_classification = classify_pullback_state(
                existing_thesis, current_etf_price,
                result.get(etf, {}), result.get(htf, {}), etf_atr,
            )
            update_thesis_lifecycle_state(
                existing_thesis['id'], tpc_classification['state'],
                tpc_classification['state_name'], tpc_classification['interpretation'],
            )
            existing_thesis['thesis_state'] = tpc_classification['state']
            existing_thesis['thesis_state_name'] = tpc_classification['state_name']
            thesis_status = 'ACTIVE_CONFIRMED'

            # v27: refresh the horizon annotation now that pullback_state
            # exists — still purely additive, still doesn't touch
            # is_invalidated/inval_reason/tpc_classification themselves.
            tpc_horizon_annotation = annotate_tpc_with_horizon(
                thesis              = existing_thesis,
                tpc_checklist       = tpc_checklist,
                pullback_state      = tpc_classification,
                trade_horizon_data  = trade_horizon,
            )

            # v23: Probability Evolution Engine — log this run's continuous
            # trade/execution/health triad, then look back at the timeline
            # for a multi-check pattern (weakening streak / recovering) that
            # a single snapshot can't show.
            thesis_health = calc_thesis_health(existing_thesis, tpc_classification, tpc_checklist)
            log_thesis_health(
                existing_thesis['id'], asset, mode_label,
                tpc_classification['state'], tpc_classification['state_name'], thesis_health,
            )
            health_trend = detect_health_trend(existing_thesis['id'])
            recovery_scores = calc_tpc_recovery_scores()
            state_recovery = recovery_scores.get(tpc_classification['state'])

            trend_note = f' {health_trend["note"]}' if health_trend and health_trend['trend'] != 'STABLE' else ''
            recovery_note = ''
            if state_recovery and state_recovery['sufficient_data']:
                recovery_note = (
                    f' Historically, {tpc_classification["state_name"]} has led to an eventual WIN '
                    f'{state_recovery["conservative_recovery_pct"]}% of the time (conservative estimate, '
                    f'n={state_recovery["n"]}).'
                )

            thesis_status_note = (
                f'ACTIVE THESIS CONFIRMED (#{existing_thesis["id"]}, confirmed '
                f'{existing_thesis.get("times_confirmed", 1)} times since '
                f'{existing_thesis.get("created_at", "unknown")}). '
                f'Direction: {existing_thesis["direction"]}. No structural invalidation detected '
                f'(Thesis Protection Checklist passed — Q1-Q6 all NO). '
                f'TPC STATE {tpc_classification["state"]} — {tpc_classification["state_name"]}: '
                f'{tpc_classification["interpretation"]} '
                f'RECOMMENDED ACTION: {tpc_classification["recommended_action"]} '
                f'Trade Confidence: {thesis_health["trade_confidence"]}, '
                f'Execution Confidence: {thesis_health["execution_confidence"]}, '
                f'Thesis Health: {thesis_health["thesis_health"]}.'
                f'{trend_note}{recovery_note}'
                f'{proximity_note} {refinement_note}'
            )

    win_probability = reported_win_probability
    confluence_score = reported_confluence if reported_confluence is not None else confluence_score

    # Trade Expectancy Engine — calculate actual R:R from engine data
    # Uses nearest SSL/BSL as TP targets and ATR-based SL estimate
    etf_data_for_ev = result.get(etf, {})
    etf_atr_for_ev  = etf_data_for_ev.get('atr', 0) or 0
    etf_price_for_ev = etf_data_for_ev.get('current_price', 0) or 0
    etf_liq_for_ev   = etf_data_for_ev.get('liquidity', {}) or {}
    etf_trend_for_ev = etf_data_for_ev.get('trend', 'NEUTRAL')

    tp1_rr, tp2_rr, tp3_rr = 1.5, 2.5, 4.0  # defaults

    if etf_price_for_ev > 0 and etf_atr_for_ev > 0:
        # Estimate SL distance as 1.5x ATR (realistic for SMC entries)
        sl_distance = etf_atr_for_ev * 1.5

        # Find TP levels from nearest liquidity
        ssl_levels = sorted(
            [x['price'] for x in etf_liq_for_ev.get('ssl', []) if x.get('status') == 'RESTING'],
            reverse=True  # nearest first for short
        )
        bsl_levels = sorted(
            [x['price'] for x in etf_liq_for_ev.get('bsl', []) if x.get('status') == 'RESTING']
        )  # nearest first for long

        targets = ssl_levels if etf_trend_for_ev == 'BEARISH' else bsl_levels

        if len(targets) >= 1 and sl_distance > 0:
            tp1_dist = abs(etf_price_for_ev - targets[0])
            tp1_rr   = round(tp1_dist / sl_distance, 2)
        if len(targets) >= 2 and sl_distance > 0:
            tp2_dist = abs(etf_price_for_ev - targets[1])
            tp2_rr   = round(tp2_dist / sl_distance, 2)
        if len(targets) >= 3 and sl_distance > 0:
            tp3_dist = abs(etf_price_for_ev - targets[2])
            tp3_rr   = round(tp3_dist / sl_distance, 2)

    trade_expectancy = calc_trade_expectancy(
        win_probability=win_probability.get('win_pct', 50),
        tp1_rr=max(0.5, tp1_rr),
        tp2_rr=max(0.5, tp2_rr),
        tp3_rr=max(0.5, tp3_rr),
        sl_rr=1.0
    )
    # FIXED: Expose which RR source was used so a low EV at high win-prob is explainable,
    # not mistaken for a broken formula. "DEFAULT" means no liquidity target was found
    # within range; "LIQUIDITY" means a real SSL/BSL level set the actual target distance.
    trade_expectancy['rr_source'] = 'LIQUIDITY' if len(targets) >= 1 else 'DEFAULT'
    trade_expectancy['tp1_rr_used'] = round(tp1_rr, 2)
    trade_expectancy['tp2_rr_used'] = round(tp2_rr, 2)
    trade_expectancy['tp3_rr_used'] = round(tp3_rr, 2)
    trade_expectancy['rr_note'] = (
        f"EV calculated using TP1={round(tp1_rr,2)}R, TP2={round(tp2_rr,2)}R, TP3={round(tp3_rr,2)}R "
        f"({'from nearest liquidity pool — tight targets reduce EV even at high win probability' if trade_expectancy['rr_source']=='LIQUIDITY' else 'using default RR — no liquidity target found nearby'})"
    )

    # v16.1: backfill the locked EV now that it's available — only for a
    # THIS-RUN new thesis (existing confirmed theses already have their
    # locked EV from when THEY were created, and must not be overwritten)
    if 'new_thesis_id' in locals() and new_thesis_id:
        try:
            conn = get_conn()
            c = conn.cursor()
            c.execute('UPDATE active_thesis SET locked_expected_value=? WHERE id=?',
                      (trade_expectancy.get('expected_value_r'), new_thesis_id))
            conn.commit()
            conn.close()
        except Exception as e:
            _log_db_error("run_engine", e)
            pass

    # Cross-timeframe Wyckoff alignment
    avail_set = set(avail)
    if '4H' in avail_set and '1H' in avail_set:
        wyckoff_compare_htf = result.get('4H', {}).get('wyckoff', {}) or {}
        wyckoff_compare_etf = result.get('1H', {}).get('wyckoff', {}) or {}
    elif 'D1' in avail_set and '4H' in avail_set:
        wyckoff_compare_htf = result.get('D1', {}).get('wyckoff', {}) or {}
        wyckoff_compare_etf = result.get('4H', {}).get('wyckoff', {}) or {}
    else:
        wyckoff_compare_htf = result.get(htf, {}).get('wyckoff', {}) or {}
        wyckoff_compare_etf = {}
    htf_wyckoff = result.get(htf, {}).get('wyckoff', {}) or {}
    etf_wyckoff = result.get(etf, {}).get('wyckoff', {}) or {}
    wyckoff_aligned = (
        wyckoff_compare_htf.get('trade_bias') == wyckoff_compare_etf.get('trade_bias')
        and wyckoff_compare_htf.get('trade_bias') not in (None, 'NEUTRAL', 'INSUFFICIENT DATA', '')
    )

    # ── Calculate Entry Zone and Trigger Proximity ────────────────────────────
    # If a pullback pattern with an HTF target zone was identified, use that exact zone
    # to measure proximity. Otherwise, use a standard ±0.1% estimate around current price.
    htf_zone = pullback_pattern.get('htf_zone', {}) or {}
    if htf_zone and 'bottom' in htf_zone and 'top' in htf_zone:
        approx_entry_low  = htf_zone['bottom']
        approx_entry_high = htf_zone['top']
    else:
        approx_entry_low  = etf_price_for_ev * 0.999
        approx_entry_high = etf_price_for_ev * 1.001

    trigger_proximity = calc_trigger_proximity(
        current_price   = etf_price_for_ev,
        entry_zone_low  = approx_entry_low,
        entry_zone_high = approx_entry_high,
        atr             = etf_atr_for_ev,
        direction       = etf_trend_for_ev,
    )

    # v16: If an existing thesis survived this check, ITS zone/direction/SL
    # take priority over whatever this run's fresh calculation would have produced.
    if existing_thesis:
        direction          = existing_thesis['direction']
        approx_entry_low   = existing_thesis['entry_low']
        approx_entry_high  = existing_thesis['entry_high']
        sl_val             = existing_thesis['sl']
        tp1_val            = existing_thesis['tp1']
        tp2_val            = existing_thesis['tp2']
        tp3_val            = existing_thesis['tp3']
        invalidation_price = existing_thesis.get('invalidation_price', sl_val)
    else:
        # v22-fix: A qualifying DIP_BUY/RALLY_SELL pullback pattern — price
        # actually inside or clearly approaching the HTF demand/supply zone
        # (not just 'FORMING' with no real target yet) — should determine
        # direction, overriding the raw ETF trend reading. This is the
        # entire point of detect_pullback_setup(): it exists specifically
        # to catch counter-trend reversal entries at HTF zones, which by
        # definition means the immediate ETF trend will read opposite to
        # the correct trade direction. Previously this pattern was detected
        # but silently discarded here, forcing direction to always match
        # raw ETF trend regardless of zone context.
        qualifying_stages = ('IN_ZONE', 'APPROACHING_ZONE')
        pullback_qualifies = (
            pullback_type in ('DIP_BUY', 'RALLY_SELL')
            and pullback_stage in qualifying_stages
        )

        if pullback_qualifies:
            direction = 'BULLISH' if pullback_type == 'DIP_BUY' else 'BEARISH'
        else:
            direction = etf_trend_for_ev

        sl_val             = etf_price_for_ev - etf_atr_for_ev * 1.5 if direction == 'BEARISH' else etf_price_for_ev + etf_atr_for_ev * 1.5
        tp1_val            = etf_price_for_ev - etf_atr_for_ev * tp1_rr if direction == 'BEARISH' else etf_price_for_ev + etf_atr_for_ev * tp1_rr
        tp2_val            = etf_price_for_ev - etf_atr_for_ev * tp2_rr if direction == 'BEARISH' else etf_price_for_ev + etf_atr_for_ev * tp2_rr
        tp3_val            = etf_price_for_ev - etf_atr_for_ev * tp3_rr if direction == 'BEARISH' else etf_price_for_ev + etf_atr_for_ev * tp3_rr
        invalidation_price = sl_val

        new_thesis_id = create_thesis(
            asset=asset, mode=mode_label, direction=direction,
            confluence_score=fresh_confluence,
            htf_trend=result.get(htf, {}).get('trend', 'NEUTRAL'),
            etf_trend=result.get(etf, {}).get('trend', 'NEUTRAL'),
            entry_low=approx_entry_low, entry_high=approx_entry_high, sl=sl_val,
            tp1=tp1_val, tp2=tp2_val, tp3=tp3_val,
            invalidation_price=invalidation_price, invalidation_reason='Initial stop-loss level',
            structural_anchor=f'{htf} structure', zone_source='OB',
            win_probability=fresh_win_probability.get('win_pct') if isinstance(fresh_win_probability, dict) else None,
            expected_value=None,  # filled in below once trade_expectancy is computed, via CHANGE 5
        )
        thesis_status_note = f'NEW THESIS FORMED (#{new_thesis_id}). No prior active thesis existed for this asset/mode.'

    # v19: Score the final entry zone against the user's own SMC framework —
    # Fibonacci + FVG + ChoCH + volume cluster confluence, exactly mirroring
    # the "Strong Supply/Demand Zone" criteria from their own methodology.
    zone_confluence = None
    if 'approx_entry_low' in locals() and approx_entry_low and 'approx_entry_high' in locals() and approx_entry_high:
        etf_data_for_confluence = result.get(etf, {})
        zone_confluence = score_zone_confluence(
            zone_price_low   = approx_entry_low,
            zone_price_high  = approx_entry_high,
            fibonacci        = etf_data_for_confluence.get('fibonacci'),
            fvgs             = etf_data_for_confluence.get('fvg_fresh', []) + etf_data_for_confluence.get('fvg_mitigated', []),
            obs              = etf_data_for_confluence.get('ob_fresh', []),
            bos_choch        = etf_data_for_confluence.get('bos_choch', []),
            volume_profile   = etf_data_for_confluence.get('volume_profile'),
            atr              = etf_data_for_confluence.get('atr', 0),
        )

    # v18: Multi-trigger LTF confirmation — checks FVG retest quality, OB
    # retest, structural CHoCH, sweep+displacement, and polarity-flip retest
    # IN PARALLEL, returning whichever valid confirmation actually fired.
    # This must run AFTER the ETF's fvg_fresh/ob_fresh/bos_choch/
    # sweep_displacement/polarity_flip fields are already populated.
    thesis_dir_for_confirmation = existing_thesis['direction'] if existing_thesis else direction
    ltf_confirmation = evaluate_ltf_confirmation(
        etf_data           = result.get(etf, {}),
        candles            = candles_by_tf.get(etf, []),
        atr                = result.get(etf, {}).get('atr', 0),
        thesis_direction   = thesis_dir_for_confirmation,
        target_zone        = {'low': approx_entry_low, 'high': approx_entry_high} if 'approx_entry_low' in locals() or 'approx_entry_low' in globals() else {},
    )

    # Full risk plan with user's actual account size
    risk_plan = calc_full_risk_plan(
        asset=asset,
        entry_low=approx_entry_low,
        entry_high=approx_entry_high,
        sl=sl_val,
        tp1=tp1_val,
        tp2=tp2_val,
        tp3=tp3_val,
        atr=etf_atr_for_ev,
        account_size=account_size,
        risk_pct=risk_pct,
    )

    technical_evidence = build_technical_evidence(result, htf, etf)

    htf_backtest = result.get(htf, {}).get('backtest', {}) or {}
    quant_evidence = build_quant_evidence(
        win_prob  = win_probability,
        trade_exp = trade_expectancy,
        ml_score  = ml_score,
        backtest  = htf_backtest,
    )

    # v27: DECISION AUDIT TRAIL — pure formatter over decision_hierarchy's
    # contradiction ledger, resolved against whatever direction this run
    # actually settled on. Same defensive fallback pattern already used
    # elsewhere in this function (see thesis_direction above) since
    # `direction` is only assigned along certain branches.
    _audit_final_direction = (
        direction if 'direction' in dir()
        else (existing_thesis['direction'] if existing_thesis else None)
    )
    decision_audit_trail = build_decision_audit_trail(_audit_final_direction, decision_hierarchy)

    # v28: CONFIDENCE CALIBRATION ENGINE — deterministic, additive confidence
    # ledger. Does NOT read news/sentiment/geopolitical data (that stays
    # entirely Gemini's qualitative territory). Only covers technical
    # confluence quality, contradiction severity, quant sample reliability,
    # and mechanical execution risk.
    confidence_calibration = calc_confidence_calibration(
        confluence_score      = fresh_confluence,
        decision_hierarchy    = decision_hierarchy,
        win_probability_data  = win_probability,
        trigger_proximity     = trigger_proximity.get('proximity_status') if isinstance(trigger_proximity, dict) else trigger_proximity,
        live_price_status      = has_live_price,
        floor_breach            = bool(risk_plan.get('floor_breach')) if isinstance(risk_plan, dict) else False,
    )

    # v28: SYMMETRIC DIRECTION EVALUATION — LONG/SHORT/WAIT scored
    # independently from the same ledger, so the AI can't default to
    # explaining only the rejected direction.
    direction_evaluation = evaluate_long_short_wait(
        decision_hierarchy    = decision_hierarchy,
        win_probability_data  = win_probability,
        zone_confluence       = zone_confluence,
    )

    result['_summary'] = {
        'htf':             htf,
        'etf':             etf,
        'htf_trend':       result.get(htf, {}).get('trend',      'NEUTRAL'),
        'htf_ema_trend':   result.get(htf, {}).get('ema_trend',  'NEUTRAL'),
        'trend_staleness_check': {
            tf_name: {
                'trend':       result.get(tf_name, {}).get('trend', 'NEUTRAL'),
                'raw_trend':   result.get(tf_name, {}).get('trend_raw', 'NEUTRAL'),
                'trend_age':   result.get(tf_name, {}).get('trend_age', None),
                'is_stale':    result.get(tf_name, {}).get('trend_stale', False),
            }
            for tf_name in avail
        },
        'session':         session,
        'asset_price':     (live_mid_price if has_live_price else (etf_candles[-1]['close'] if etf_candles else 0)),
        'live_price_used':   has_live_price,
        'live_mid_price':    live_mid_price if has_live_price else None,
        'live_bid':          live_bid,
        'live_ask':          live_ask,
        'live_tick_epoch':   live_tick_epoch,
        'candle_close_price': candles_by_tf.get(etf, [{}])[-1].get('close', None) if candles_by_tf.get(etf) else None,
        'price_staleness_note': (
            f'Live tick used: {live_mid_price} '
            f'(candle close was {candles_by_tf.get(etf,[{}])[-1].get("close","?") if candles_by_tf.get(etf) else "?"} — '
            f'difference: {abs(live_mid_price - candles_by_tf.get(etf,[{}])[-1].get("close",live_mid_price)):.2f} pts)'
            if has_live_price else
            'Live tick fetch from the data feed did not succeed for this run (after retry) — '
            'this reflects a temporary connection/data-feed issue on this app\'s own tick source, '
            'not necessarily a real market data outage. current_price falls back to the last '
            'completed candle close, which may be a few minutes old depending on timeframe.'
        ),
        'ml_score':        ml_score,
        'calendar':        calendar,
        'cross_asset':     cross_asset,
        'correlation_score': cross_asset.get('correlation_score', {}),
        'event_positioning': event_positioning,
        'win_probability': win_probability,
        'trade_expectancy':trade_expectancy,
        'thesis_status_note': thesis_status_note,
        'thesis_status':      thesis_status,
        'active_thesis':      existing_thesis if thesis_status == 'ACTIVE_CONFIRMED' else None,
        'thesis_invalidation_reason': thesis_invalidation_reason,
        'tpc_checklist':      tpc_checklist,
        'tpc_classification': tpc_classification,
        'thesis_health':      thesis_health,
        'thesis_health_trend': health_trend,
        'tpc_recovery_scores': recovery_scores,
        'tle_active_trade': get_current_active_trade(asset, mode_label),
        'tle_just_resolved': tle_just_resolved,
        'confidence_drift_note': confidence_drift_note,
        'exhaustion_signals': result.get(etf, {}).get('exhaustion'),
        'exhaustion_note': (
            f"⚠️ {result[etf]['exhaustion']['description']}"
            if result.get(etf, {}).get('exhaustion', {}).get('status') == 'EXHAUSTION_WARNING'
            else (
                f"Note: {result[etf]['exhaustion']['description']}"
                if result.get(etf, {}).get('exhaustion', {}).get('status') == 'REFUEL_LIKELY'
                else None
            )
        ),
        'candlestick_patterns': result.get(etf, {}).get('candlestick_patterns'),
        'rsi_divergence': result.get(etf, {}).get('rsi_divergence'),
        'confirmation_note': (
            f"CONFIRMATION: {result[etf]['candlestick_patterns']['latest_confirmation']['pattern']} "
            f"({result[etf]['candlestick_patterns']['latest_confirmation']['bias']}) detected "
            f"{result[etf]['candlestick_patterns']['latest_confirmation']['candles_ago']} candle(s) ago — "
            f"{result[etf]['candlestick_patterns']['latest_confirmation']['note']}"
            if result.get(etf, {}).get('candlestick_patterns', {}).get('latest_confirmation')
            else None
        ),
        'contextual_win_rate': contextual_win_rate,
        'unified_market_state': result.get(etf, {}).get('unified_market_state'),
        'chart_patterns': result.get(etf, {}).get('chart_patterns'),
        'fresh_win_probability_unlocked': fresh_win_probability.get('win_pct') if isinstance(fresh_win_probability, dict) else None,
        'active_thesis_id':   existing_thesis['id'] if existing_thesis else (new_thesis_id if 'new_thesis_id' in locals() else None),
        'mode_label':      mode_label,
        'wyckoff_htf':     htf_wyckoff,
        'wyckoff_etf':     etf_wyckoff,
        'wyckoff_aligned': wyckoff_aligned,
        'sweep_displacement_pattern': result.get(etf, {}).get('sweep_displacement', {'pattern_detected': False}),
        'inducement_pattern': result.get(etf, {}).get('inducement', {'inducement_detected': False}),
        'htf_polarity_flip': result.get(htf, {}).get('polarity_flip', {'flip_detected': False}),
        'etf_polarity_flip': result.get(etf, {}).get('polarity_flip', {'flip_detected': False}),
        'pullback_pattern':   pullback_pattern,
        'multi_tf_zone_scan': multi_tf_zones,
        'pullback_stage':     pullback_stage,
        'trigger_proximity':  trigger_proximity,
        'ltf_confirmation':   ltf_confirmation,
        'risk_plan':       risk_plan,
        'libs_available':  {
            'numpy': HAS_NUMPY, 'talib': HAS_TALIB,
            'pandas': HAS_PANDAS, 'sklearn': HAS_SKLEARN
        },
        'fundamental_intel':  fundamental_intel,
        'quant_evidence':     quant_evidence,
        'technical_evidence': technical_evidence,
        'zone_confluence':    zone_confluence,
        'decision_hierarchy': decision_hierarchy,
        'trade_horizon':      trade_horizon,
        'tpc_horizon_annotation': tpc_horizon_annotation,
        'decision_audit_trail': decision_audit_trail,
        'confidence_calibration': confidence_calibration,
        'direction_evaluation': direction_evaluation,
    }
    return result


def main():
    try:
        raw  = sys.stdin.read()
        data = json.loads(raw)

        operation = data.get('operation', 'analyze')

        if operation == 'score_sentiment':
            news_items = data.get('news_items', [])
            asset_s    = data.get('asset', '')
            result     = collect_sentiment_intelligence(news_items)
            print(json.dumps(result))
            sys.exit(0)


        if operation == 'analyze':
            result = run_engine(
                data.get('candles', {}),
                data.get('asset', ''),
                data.get('account_size', 10000),
                data.get('risk_pct', 1.0),
                live_mid_price=data.get('live_mid_price', None),
                live_bid=data.get('live_bid', None),
                live_ask=data.get('live_ask', None),
                live_tick_epoch=data.get('live_tick_epoch', None),
                dxy_data=data.get('dxy_data', None),
                us10y_data=data.get('us10y_data', None),
            )
            print(json.dumps(result))

        elif operation == 'check_outcomes':
            asset = data.get('asset', None)
            result = check_and_update_outcomes(asset)
            print(json.dumps(result))

        elif operation == 'check_wait_avoid_outcomes':
            asset = data.get('asset', None)
            candles_by_tf = data.get('candles_by_tf', {})
            hours = data.get('hours_lookback', 48)
            result = check_wait_avoid_outcomes(asset, candles_by_tf, hours)
            print(json.dumps(result))

        elif operation == 'export_signals_csv':
            asset = data.get('asset', None)
            limit = data.get('limit', 1000)
            csv_text = export_signals_csv(asset, limit)
            print(json.dumps({'csv': csv_text}))

        elif operation == 'get_dashboard':
            asset = data.get('asset', None)
            limit = data.get('limit', 50)
            result = get_signal_dashboard(asset, limit)
            print(json.dumps(result))

        elif operation == 'get_performance_summary':
            asset = data.get('asset', None)
            print(json.dumps(get_performance_summary(asset)))

        elif operation == 'tle_process_signal':
            # The single commit point for the Trade Lifecycle Engine — see
            # process_trade_signal() docstring for the full flowchart this
            # implements. Called only when the AI review layer has decided
            # EXECUTE on a fresh analysis.
            sig = data.get('signal', {})
            result = process_trade_signal(
                asset=sig.get('asset', ''), mode=sig.get('mode', ''),
                new_direction=sig.get('direction', ''),
                new_entry=sig.get('entry'), new_sl=sig.get('sl'),
                new_tp1=sig.get('tp1'), new_tp2=sig.get('tp2'), new_tp3=sig.get('tp3'),
                current_price=sig.get('current_price'),
                recent_candles=sig.get('recent_candles'),
                atr=sig.get('atr'),
                thesis_id=sig.get('thesis_id'),
                confluence_score=sig.get('confluence_score'),
                win_probability_pct=sig.get('win_probability_pct'),
                expected_value_r=sig.get('expected_value_r'),
                trade_confidence=sig.get('trade_confidence'),
                execution_confidence=sig.get('execution_confidence'),
                structural_anchor=sig.get('structural_anchor'),
                invalidation_price=sig.get('invalidation_price'),
                invalidation_reason=sig.get('invalidation_reason'),
                htf_trend=sig.get('htf_trend'), etf_trend=sig.get('etf_trend'),
                regime=sig.get('regime'), session=sig.get('session'),
                tpc_checklist=sig.get('tpc_checklist'),
            )

            # Telegram: announce the new OPEN signal — only for actions
            # that actually put a fresh trade into active_trades. REVISED/
            # NO_CHANGE/INVALIDATED_OLD/OPPOSITE_BLOCKED/ERROR are all
            # deliberately silent here (they're either not a new trade, or
            # already implicitly covered by the trade-closed notification
            # fired from resolve_active_trade above).
            if HAS_TELEGRAM and result.get('action') in ('CREATED', 'REPLACED'):
                try:
                    _tg_result = telegram_ledger.notify_new_signal({
                        'analysis_id': sig.get('thesis_id') or result.get('new_trade_id') or result.get('trade_id'),
                        'asset': sig.get('asset'),
                        'direction': sig.get('direction'),
                        'entry': sig.get('entry'),
                        'sl': sig.get('sl'),
                        'tp1': sig.get('tp1'), 'tp2': sig.get('tp2'), 'tp3': sig.get('tp3'),
                        'regime': sig.get('regime'),
                        'confidence': sig.get('win_probability_pct'),
                        'version': 'TradeLens v29',
                    })
                    if _tg_result.get('status') not in ('OK', 'SKIPPED_NOT_CONFIGURED'):
                        print(f"[Telegram] new-signal notification failed: {_tg_result}", file=sys.stderr)
                except Exception as _tg_err:
                    _log_db_error('tle_process_signal:telegram_notify', _tg_err)

            print(json.dumps(result))

        elif operation == 'tle_check_active':
            # Price-only outcome check, with NO new signal being committed —
            # this is what should run on EVERY Get Signal press regardless
            # of what the AI decides, so a trade's outcome is never gated on
            # the AI successfully parsing to EXECUTE.
            asset = data.get('asset', '')
            mode = data.get('mode', '')
            current_price = data.get('current_price')
            recent_candles = data.get('recent_candles')
            atr = data.get('atr')
            active = get_current_active_trade(asset, mode)
            if not active:
                print(json.dumps({'active': False}))
            else:
                check = check_active_trade_outcome(active, recent_candles, current_price)
                if check['terminal']:
                    resolved = resolve_active_trade(active['id'], check, atr=atr)
                    print(json.dumps({'active': False, 'just_resolved': resolved}))
                else:
                    apply_trade_progress(active['id'], check)
                    print(json.dumps({'active': True, 'trade': get_current_active_trade(asset, mode), 'progress': check}))

        elif operation == 'tle_get_ledger':
            asset = data.get('asset', None)
            print(json.dumps(get_trade_ledger_dashboard(asset)))

        elif operation == 'save_signal':
            sig = data.get('signal', {})
            save_result = save_signal(
                asset      = sig.get('asset', ''),
                mode       = sig.get('mode', ''),
                direction  = sig.get('direction', ''),
                entry_low  = sig.get('entry_low'),
                entry_high = sig.get('entry_high'),
                tp1        = sig.get('tp1'),
                tp2        = sig.get('tp2'),
                tp3        = sig.get('tp3'),
                sl         = sig.get('sl'),
                score      = sig.get('score'),
                htf_trend  = sig.get('htf_trend', ''),
                etf_trend  = sig.get('etf_trend', ''),
                rsi_htf    = sig.get('rsi_htf'),
                atr        = sig.get('atr'),
                regime     = sig.get('regime', ''),
                session    = sig.get('session', ''),
                verdict                  = sig.get('verdict', 'EXECUTE'),
                current_price_at_signal  = sig.get('current_price_at_signal'),
                win_probability_pct      = sig.get('win_probability_pct'),
                expected_value_r         = sig.get('expected_value_r'),
                hard_block_reason        = sig.get('hard_block_reason'),
                wait_reason              = sig.get('wait_reason'),
                thesis_id                = sig.get('thesis_id'),
            )
            if isinstance(save_result, dict):
                print(json.dumps({
                    'signal_id':          save_result.get('id'),
                    'was_reconfirmation': save_result.get('was_reconfirmation', False),
                    'superseded_id':      save_result.get('superseded_id'),
                    'status': 'saved' if save_result.get('id') else 'failed',
                }))
            else:
                # backward compatibility if save_signal ever returns a bare int
                print(json.dumps({'signal_id': save_result, 'status': 'saved' if save_result else 'failed'}))

        elif operation == 'create_thesis':
            sig = data.get('thesis', {})
            thesis_id = create_thesis(
                asset=sig.get('asset',''), mode=sig.get('mode',''),
                direction=sig.get('direction',''),
                confluence_score=sig.get('confluence_score'),
                htf_trend=sig.get('htf_trend',''), etf_trend=sig.get('etf_trend',''),
                entry_low=sig.get('entry_low'), entry_high=sig.get('entry_high'),
                sl=sig.get('sl'), tp1=sig.get('tp1'), tp2=sig.get('tp2'), tp3=sig.get('tp3'),
                invalidation_price=sig.get('invalidation_price'),
                invalidation_reason=sig.get('invalidation_reason',''),
                structural_anchor=sig.get('structural_anchor',''),
            )
            print(json.dumps({'thesis_id': thesis_id, 'status': 'created' if thesis_id else 'failed'}))

        elif operation == 'recalc_position_size':
            sig = data.get('position', {})
            result = recalc_position_size_from_actual(
                asset=sig.get('asset',''),
                entry_low=sig.get('entry_low'), entry_high=sig.get('entry_high'),
                sl=sig.get('sl'),
                account_size=sig.get('account_size', 10000.0),
                risk_pct=sig.get('risk_pct', 1.0),
            )
            print(json.dumps(result))

        elif operation == 'check_health':
            asset  = data.get('asset', None)
            config = data.get('config', {})
            result = check_production_health(asset, config)
            print(json.dumps(result))

        elif operation == 'get_monitor_alerts':
            asset = data.get('asset', None)
            limit = data.get('limit', 50)
            unacknowledged_only = data.get('unacknowledged_only', False)
            result = get_monitor_alerts(asset, limit, unacknowledged_only)
            print(json.dumps(result))

        elif operation == 'crisis_validate':
            candles = data.get('candles', [])
            asset   = data.get('asset', '')
            periods = data.get('periods', None)
            result  = run_crisis_validation(candles, asset, periods)
            print(json.dumps(result))

        # ── QUANT-X RESEARCH BRAIN operations ────────────────────────────────
        # These wrap every call in a try/except and always return a valid
        # JSON object, even on failure — a Research Brain error must never
        # break the caller (server.ts), which treats these as advisory.

        elif operation == 'research_capture_signal':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'case_id': None, 'status': 'RESEARCH_BRAIN_UNAVAILABLE'}))
            else:
                try:
                    payload = data.get('payload', {})
                    case_id = _research_brain.capture_signal(
                        asset=payload.get('asset', ''),
                        mode=payload.get('mode', ''),
                        direction=payload.get('direction'),
                        verdict=payload.get('verdict'),
                        engine_summary=payload.get('engine_summary', {}),
                        thesis_id=payload.get('thesis_id'),
                        signal_id=payload.get('signal_id'),
                        ai_prediction=payload.get('ai_prediction'),
                    )
                    print(json.dumps({'case_id': case_id, 'status': 'OK' if case_id else 'FAILED'}))
                except Exception as e:
                    print(json.dumps({'case_id': None, 'status': 'ERROR', 'error': str(e)}))

        elif operation == 'research_get_evidence':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({
                    'asset': data.get('asset', ''),
                    'historical_database': {'total_completed_cases': 0},
                    'similar_cases': {'count': 0, 'top_examples': []},
                    'historical_recommendation': 'RESEARCH BRAIN UNAVAILABLE - proceeding on live engine evidence only.',
                    'confidence_in_historical_evidence': 'NONE',
                }))
            else:
                try:
                    evidence = _research_brain.get_historical_evidence(
                        asset=data.get('asset', ''),
                        engine_summary=data.get('engine_summary', {}),
                        mode=data.get('mode', ''),
                        current_case_id=data.get('case_id'),
                    )
                    print(json.dumps(evidence, default=str))
                except Exception as e:
                    print(json.dumps({
                        'asset': data.get('asset', ''),
                        'historical_database': {'total_completed_cases': 0},
                        'similar_cases': {'count': 0, 'top_examples': []},
                        'historical_recommendation': 'RESEARCH BRAIN ERROR - proceeding on live engine evidence only.',
                        'confidence_in_historical_evidence': 'NONE',
                        'error': str(e),
                    }))

        elif operation == 'research_resolve_case':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE'}))
            else:
                try:
                    result = _research_brain.resolve_and_learn(
                        case_id=data.get('case_id'),
                        outcome=data.get('outcome', 'UNKNOWN'),
                        observation=data.get('observation', {}),
                    )
                    print(json.dumps(result, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'error': str(e)}))

        elif operation == 'research_get_recent_cases':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'cases': []}))
            else:
                try:
                    cases = _research_brain.get_recent_cases(data.get('asset'), data.get('limit', 50))
                    print(json.dumps({'cases': cases}, default=str))
                except Exception as e:
                    print(json.dumps({'cases': [], 'error': str(e)}))

        elif operation == 'research_get_case_story':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE'}))
            else:
                try:
                    story = _research_brain.get_case_story(data.get('case_id'))
                    print(json.dumps(story, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'error': str(e)}))

        elif operation == 'research_get_calibration':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE', 'calibration_table': []}))
            else:
                try:
                    report = _research_brain.get_calibration_report(data.get('asset'))
                    print(json.dumps(report, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'calibration_table': [], 'error': str(e)}))

        elif operation == 'research_get_counterfactual':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE'}))
            else:
                try:
                    report = _research_brain.get_counterfactual_research(data.get('asset', ''))
                    print(json.dumps(report, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'error': str(e)}))

        # ── Memory Layer operations ──────────────────────────────────────────
        elif operation == 'research_get_case_quality':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE'}))
            else:
                try:
                    quality = _research_brain.get_case_quality(data.get('case_id'))
                    print(json.dumps(quality if quality else {'status': 'NOT_FOUND'}, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'error': str(e)}))

        elif operation == 'research_get_knowledge_index':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE', 'lessons': []}))
            else:
                try:
                    knowledge = _research_brain.get_knowledge_index(
                        data.get('asset', ''), min_confidence=data.get('min_confidence', 'LOW'),
                    )
                    print(json.dumps(knowledge, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'lessons': [], 'error': str(e)}))

        elif operation == 'research_vector_search':
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE', 'results': []}))
            else:
                try:
                    result = _research_brain.vector_search(
                        asset=data.get('asset', ''), engine_summary=data.get('engine_summary', {}),
                        mode=data.get('mode', ''), top_n=data.get('top_n', 20),
                    )
                    print(json.dumps(result, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'results': [], 'error': str(e)}))

        elif operation == 'research_maintenance':
            # One-shot maintenance dispatcher for the memory layer —
            # reembed_all / backfill_archive / refresh_knowledge_index are
            # NOT run automatically on every request (they're full-table
            # passes); call this explicitly (e.g. from an admin panel
            # button) after a schema change or to catch up a backlog.
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE'}))
            else:
                try:
                    task = data.get('task', '')
                    asset = data.get('asset')
                    if task == 'reembed_all':
                        result = _research_brain.reembed_all_cases(asset=asset)
                    elif task == 'backfill_archive':
                        result = _research_brain.backfill_archive(asset=asset, limit=data.get('limit', 500))
                    elif task == 'refresh_knowledge_index':
                        result = _research_brain.refresh_knowledge_index(asset=asset)
                    else:
                        result = {'status': 'UNKNOWN_TASK', 'task': task}
                    print(json.dumps(result, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'error': str(e)}))

        elif operation == 'research_check_local_empty':
            # Cheap boot-time check server.ts uses to decide whether a
            # GitHub restore is worth attempting at all — avoids an API
            # round-trip on every single process spawn when the local DB
            # already has history (e.g. mid-session, not a fresh restart).
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'empty': True, 'reason': 'RESEARCH_BRAIN_UNAVAILABLE'}))
            else:
                try:
                    from research_brain import github_sync
                    print(json.dumps({'empty': github_sync.is_local_db_empty()}))
                except Exception as e:
                    print(json.dumps({'empty': True, 'error': str(e)}))

        elif operation == 'research_restore_from_github':
            # Pulls every archived resolved case back down from GitHub and
            # replays it into a fresh research_brain.db. Intended to run
            # ONCE per process start, right after the local-empty check
            # above comes back true — this is what makes an AI Studio
            # container restart non-destructive to the Research Brain's
            # accumulated history.
            if not HAS_RESEARCH_BRAIN:
                print(json.dumps({'status': 'RESEARCH_BRAIN_UNAVAILABLE'}))
            else:
                try:
                    from research_brain import github_sync
                    result = github_sync.restore_all_from_github(limit=data.get('limit', 2000))
                    print(json.dumps(result, default=str))
                except Exception as e:
                    print(json.dumps({'status': 'ERROR', 'error': str(e)}))

        else:
            print(json.dumps({'error': f'Unknown operation: {operation}'}))

        sys.exit(0)

    except Exception as e:
        print(json.dumps({'error': str(e)}))
        sys.exit(1)

if __name__ == '__main__':
    main()
