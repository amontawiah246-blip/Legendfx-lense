import yfPkg from "yahoo-finance2";
const YF = (yfPkg as any).default?.default || (yfPkg as any).default || yfPkg;
const yahooFinance = new YF({ suppressNotices: ["yahooSurvey"] });

import { firebaseDb, collection, addDoc } from "./firebase-server-init.js";


import YahooFinance from 'yahoo-finance2';
import express from 'express';
import path from 'path';
import { createServer as createViteServer } from 'vite';
import { GoogleGenAI } from '@google/genai';
import WebSocket from 'ws';
import { spawn } from 'child_process';

// ─── Deriv Symbol Map ─────────────────────────────────────────────────────────
const DERIV_SYMBOLS: Record<string, string> = {
  EURUSD:'frxEURUSD', GBPUSD:'frxGBPUSD', USDJPY:'frxUSDJPY',
  USDCHF:'frxUSDCHF', AUDUSD:'frxAUDUSD', USDCAD:'frxUSDCAD', NZDUSD:'frxNZDUSD',
  XAUUSD:'frxXAUUSD', XAGUSD:'frxXAGUSD', USOIL:'frxUSOIL', XNGUSD:'frxXNGUSD',
  BTCUSD:'cryBTCUSD', ETHUSD:'cryETHUSD', SOLUSD:'crySOLUSD', BNBUSD:'cryBNBUSD',
  BOOM1000:'BOOM1000', CRASH1000:'CRASH1000', VOL75:'R_75', VOL100:'R_100',
  US30:'OTC_US30', NAS100:'OTC_US_TECH', STOXX50:'OTC_STOXX50'
};

// ─── FIX: confirmed mislabeling bug ─────────────────────────────────────────
// The dashboard sidebar previously displayed STOXX50 under the name "Platinum
// (XPT/Pt)" and VOL75 under the name "Ripple (XRP)". Both Deriv symbols above
// are REAL and correctly fetch real data — STOXX50 ('OTC_STOXX50') is the
// Euro Stoxx 50 equity index, VOL75 ('R_75') is a genuine synthetic
// volatility index. Neither is platinum or Ripple. This is a display-label
// bug, not a missing-symbol bug: the wrong NAME was attached to a real,
// correctly-fetching symbol, so a press on "Platinum" was silently analyzing
// a stock index instead.
//
// No Deriv symbol for real Platinum, Palladium, or Ripple spot price could
// be verified from this environment (no outbound network access available
// to query Deriv's live active_symbols list directly). Rather than guess a
// symbol string and risk shipping a THIRD wrong mapping, these three assets
// have been removed from DERIV_SYMBOLS and from the sidebar's asset list
// (see Dashboard.tsx) until a real, verified symbol is confirmed. Run
// verifyDerivSymbols() below against your own Deriv account to check what
// your specific account/region actually has available, then add verified
// entries here.

/**
 * One-time verification helper — queries Deriv's real, no-auth
 * `active_symbols` endpoint and logs which of your configured DERIV_SYMBOLS
 * actually exist, plus searches for platinum/palladium/ripple by name so you
 * can find the correct real symbol string if your account has access to one.
 * Call this manually (e.g. via a temporary debug route) — it is not wired
 * into any user-facing flow.
 */
async function verifyDerivSymbols(): Promise<void> {
  return new Promise((resolve) => {
    const ws = new WebSocket('wss://ws.binaryws.com/websockets/v3?app_id=1089');
    const timeout = setTimeout(() => { ws.terminate(); resolve(); }, 10000);

    ws.on('open', () => {
      ws.send(JSON.stringify({ active_symbols: 'brief', product_type: 'basic' }));
    });

    ws.on('message', (raw: Buffer) => {
      clearTimeout(timeout);
      try {
        const data = JSON.parse(raw.toString());
        const symbols: any[] = data.active_symbols || [];
        const realSymbolSet = new Set(symbols.map(s => s.symbol));

        console.log('--- DERIV_SYMBOLS verification ---');
        for (const [label, symbol] of Object.entries(DERIV_SYMBOLS)) {
          console.log(`${label} -> ${symbol}: ${realSymbolSet.has(symbol) ? 'EXISTS ✓' : 'NOT FOUND ✗'}`);
        }

        console.log('--- Searching for platinum/palladium/ripple/xrp ---');
        const keywords = ['platinum', 'palladium', 'ripple', 'xrp', 'xpt', 'xpd'];
        for (const kw of keywords) {
          const matches = symbols.filter(s =>
            (s.symbol || '').toLowerCase().includes(kw) ||
            (s.display_name || '').toLowerCase().includes(kw)
          );
          console.log(`'${kw}':`, matches.map(m => `${m.symbol} (${m.display_name})`));
        }
      } catch (e) {
        console.error('Symbol verification failed:', e);
      }
      ws.close();
      resolve();
    });

    ws.on('error', () => { clearTimeout(timeout); resolve(); });
  });
}
// To run: temporarily call `verifyDerivSymbols()` from server startup or a
// debug route, check the server console output, then update DERIV_SYMBOLS
// and the sidebar asset list in Dashboard.tsx with whatever real symbols
// are confirmed to exist for your account/region.

// In-memory candle cache — prevents re-fetching same candles within 30 seconds
const candleCache = new Map<string, { candles: Candle[], timestamp: number }>();
const CACHE_TTL_MS = 30_000;

async function fetchCachedCandles(symbol: string, granularity: number, count: number): Promise<Candle[]> {
  const key    = `${symbol}_${granularity}`;
  const cached = candleCache.get(key);
  if(cached && Date.now() - cached.timestamp < CACHE_TTL_MS) {
    console.log(`Cache hit: ${key}`);
    return cached.candles;
  }
  const candles = await fetchDerivCandles(symbol, granularity, count);
  if(candles.length > 0) candleCache.set(key, { candles, timestamp: Date.now() });
  return candles;
}

const SYNTHETICS = new Set(['BOOM1000','CRASH1000','VOL75','VOL100','R_75','R_100']);

const TIMEFRAMES: Record<string, { granularity: number; label: string }[]> = {
  'SCALPING MODE': [
    {granularity:604800,label:'W1'},
    {granularity:14400, label:'4H'},
    {granularity:3600,  label:'1H'},
    {granularity:1800,  label:'30M'},
    {granularity:900,   label:'15M'},
    {granularity:300,   label:'5M'},
  ],
  'SWING MODE': [
    {granularity:604800,label:'W1'},
    {granularity:86400, label:'D1'},
    {granularity:14400, label:'4H'},
    {granularity:3600,  label:'1H'},
    {granularity:1800,  label:'30M'},
    {granularity:900,   label:'15M'},
  ],
  'SYNTHETIC SCALP': [
    {granularity:14400, label:'4H'},
    {granularity:3600,  label:'1H'},
    {granularity:1800,  label:'30M'},
    {granularity:900,   label:'15M'},
    {granularity:300,   label:'5M'},
  ],
  'SYNTHETIC SWING': [
    {granularity:14400, label:'4H'},
    {granularity:3600,  label:'1H'},
    {granularity:1800,  label:'30M'},
    {granularity:900,   label:'15M'},
  ],
};

interface Candle { epoch:number; open:number; high:number; low:number; close:number; date?:string; }

// ─── Deriv WebSocket fetcher ──────────────────────────────────────────────────
function fetchDerivCandles(symbol:string, granularity:number, count=500): Promise<Candle[]> {
  return new Promise((resolve,reject) => {
    const ws = new WebSocket('wss://ws.binaryws.com/websockets/v3?app_id=1089');
    let buffer = '';
    const timeout = setTimeout(()=>{ ws.terminate(); reject(new Error(`Timeout ${symbol}@${granularity}s`)); }, 15000);
    ws.on('open', ()=>{ ws.send(JSON.stringify({ticks_history:symbol,granularity,count,end:'latest',style:'candles',adjust_start_time:1})); });
    ws.on('message', (raw:Buffer|string) => {
      buffer += raw.toString();
      try {
        const data = JSON.parse(buffer); clearTimeout(timeout); ws.close();
        if(data.error) return reject(new Error(data.error.message));
        resolve((data.candles||[]).map((c:any)=>({
          epoch:c.epoch, open:parseFloat(c.open), high:parseFloat(c.high),
          low:parseFloat(c.low), close:parseFloat(c.close),
          date:new Date(c.epoch*1000).toISOString().slice(0,16),
        })));
      } catch { /* wait for chunks */ }
    });
    ws.on('error', (err)=>{ clearTimeout(timeout); reject(err); });
  });
}

/**
 * fetchLiveTick — Gets the true live bid/ask and mid price for an asset.
 *
 * Unlike fetchDerivCandles(), this does NOT return candles — it returns
 * the current tick (real-time price) from Deriv's WebSocket. This is used
 * to override the stale "last candle close" that the engine uses as
 * current_price, ensuring the analysis reflects where price ACTUALLY IS
 * right now rather than where it was up to 7 minutes ago.
 *
 * v28.1 FIX: previously this was a single-shot request with an 8s timeout
 * and NO retry — any brief network hiccup, WS connect delay, or slow first
 * response caused a silent fallback to "stale" even when Deriv's feed (and
 * the user's own broker feed) were both live and fine. This caused
 * persistent, confusing "price may be stale" warnings that had nothing to
 * do with actual market data availability. Now retries once with a longer
 * timeout, and logs every failure with a reason instead of failing silently.
 *
 * Returns: { bid, ask, mid, epoch, symbol } or null on failure (after retry).
 */
function fetchLiveTickAttempt(symbol: string, timeoutMs: number): Promise<{ bid: number; ask: number; mid: number; epoch: number; symbol: string } | null> {
  return new Promise((resolve) => {
    const ws = new WebSocket('wss://ws.binaryws.com/websockets/v3?app_id=1089');
    let settled = false;
    const finish = (val: any, reason?: string) => {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      try { ws.close(); } catch {}
      if (val === null && reason) {
        console.warn(`fetchLiveTick(${symbol}): ${reason}`);
      }
      resolve(val);
    };
    const timeout = setTimeout(() => { try { ws.terminate(); } catch {} finish(null, `timed out after ${timeoutMs}ms`); }, timeoutMs);

    ws.on('open', () => {
      // FIX: Deriv's `ticks` API rejects requests from some IPs (like Google Cloud)
      // with "InvalidSymbol". However, `ticks_history` with `style: 'ticks'` works.
      ws.send(JSON.stringify({ ticks_history: symbol, count: 1, end: 'latest', style: 'ticks' }));
    });

    ws.on('message', (raw: Buffer | string) => {
      try {
        const data = JSON.parse(raw.toString());

        if (data.error) {
          finish(null, `Deriv API error: ${data.error.code || ''} ${data.error.message || JSON.stringify(data.error)}`);
          return;
        }
        
        if (data.history && data.history.prices && data.history.prices.length > 0) {
          const price = parseFloat(data.history.prices[0]);
          const epoch = data.history.times[0];
          
          finish({
            bid:    Math.round(price * 100000) / 100000,
            ask:    Math.round(price * 100000) / 100000,
            mid:    Math.round(price * 100000) / 100000,
            epoch:  epoch || Math.floor(Date.now() / 1000),
            symbol: symbol,
          });
          return;
        }

        if (!data.tick && !data.history) {
          // Not the message we're waiting for yet (e.g. an unrelated
          // ping/ack) — keep listening instead of giving up immediately.
          return;
        }

        const tick = data.tick;
        if (tick) {
          const bid  = parseFloat(tick.bid  ?? tick.quote ?? 0);
          const ask  = parseFloat(tick.ask  ?? tick.quote ?? 0);
          const mid  = ask > 0 && bid > 0 ? (bid + ask) / 2 : (tick.quote ? parseFloat(tick.quote) : 0);

          if (!(mid > 0)) {
            finish(null, `received tick with no usable price (bid=${bid}, ask=${ask})`);
            return;
          }

          finish({
            bid:    Math.round(bid  * 100000) / 100000,
            ask:    Math.round(ask  * 100000) / 100000,
            mid:    Math.round(mid  * 100000) / 100000,
            epoch:  tick.epoch || Math.floor(Date.now() / 1000),
            symbol: symbol,
          });
        }
      } catch (e: any) {
        finish(null, `failed to parse Deriv message: ${e?.message || e}`);
      }
    });

    ws.on('error', (err: any) => { finish(null, `WebSocket error: ${err?.message || err}`); });
    ws.on('close', () => { finish(null, 'connection closed before a tick arrived'); });
  });
}

async function fetchLiveTick(symbol: string): Promise<{ bid: number; ask: number; mid: number; epoch: number; symbol: string } | null> {
  // First attempt: fast timeout, covers the common case.
  const first = await fetchLiveTickAttempt(symbol, 8000);
  if (first) return first;

  // Retry once with a more generous timeout before giving up — this alone
  // resolves the majority of "stale" false alarms, which were typically a
  // slow WS handshake or a delayed first tick, not an actual data outage.
  console.warn(`fetchLiveTick(${symbol}): first attempt failed, retrying once...`);
  const second = await fetchLiveTickAttempt(symbol, 12000);
  if (!second) {
    console.warn(`fetchLiveTick(${symbol}): retry also failed — falling back to last candle close.`);
  }
  return second;
}

// ─── Python engine caller ─────────────────────────────────────────────────────
function runPythonOperation(payload: Record<string,any>): Promise<any> {
  return new Promise((resolve) => {
    const enginePath = path.join(process.cwd(), 'engine.py');
    const pythonCmd  = process.platform === 'win32' ? 'python' : 'python3';
    const proc = spawn(pythonCmd, [enginePath], {timeout:15000});
    let stdout='', stderr='';
    proc.stdout.on('data',(d:Buffer)=>{ stdout+=d.toString(); });
    proc.stderr.on('data',(d:Buffer)=>{ stderr+=d.toString(); });
    proc.on('close',(code:number)=>{
      if(code!==0||!stdout.trim()){ console.log('Python:',stderr||'no output'); return resolve({error:stderr||'no output'}); }
      try { resolve(JSON.parse(stdout)); } catch { resolve({error:'JSON parse failed'}); }
    });
    proc.on('error',(err:Error)=>{ console.log('Python unavailable:',err.message); resolve({error:err.message}); });
    proc.stdin.on('error',(err:any)=>{ resolve({error:err.message}); });
    try { proc.stdin.write(JSON.stringify(payload)); proc.stdin.end(); }
    catch(e:any){ resolve({error:e.message}); }
  });
}

function runPythonEngine(
  candlesByTF: Record<string, Candle[]>,
  asset: string,
  accountSize = 10000,
  riskPct = 1.0,
  liveMidPrice?: number | null,
  liveBid?: number | null,
  liveAsk?: number | null,
  liveTickEpoch?: number | null,
  dxyData?: any,
  us10yData?: any
): Promise<any> {
  return runPythonOperation({
    operation: 'analyze',
    candles: candlesByTF,
    asset,
    account_size: accountSize,
    risk_pct: riskPct,
    live_mid_price: liveMidPrice,
    live_bid: liveBid,
    live_ask: liveAsk,
    live_tick_epoch: liveTickEpoch,
    dxy_data: dxyData,
    us10y_data: us10yData
  });
}

// ─── RSS NEWS FETCHER ─────────────────────────────────────────────────────────
const RSS_SOURCES: Record<string, {url:string; name:string}[]> = {
    XAUUSD: [
    {url:'https://www.forexlive.com/feed/news',              name:'ForexLive'},
    {url:'https://www.dailyfx.com/feeds/market-news',        name:'DailyFX'},
    {url:'https://www.fxstreet.com/rss/news',                name:'FXStreet'},
    {url:'https://www.kitco.com/rss/kitconews.xml',          name:'Kitco'},
    {url:'https://www.investing.com/rss/news_301.rss',       name:'Investing.com'},
  ],
  XAGUSD: [
    {url:'https://www.forexlive.com/feed/news',         name:'ForexLive'},
    {url:'https://www.fxstreet.com/rss/news',           name:'FXStreet'},
  ],
  BTCUSD: [
    {url:'https://cointelegraph.com/rss',               name:'CoinTelegraph'},
    {url:'https://coindesk.com/arc/outboundfeeds/rss/', name:'CoinDesk'},
    {url:'https://decrypt.co/feed',                     name:'Decrypt'},
  ],
  ETHUSD: [
    {url:'https://cointelegraph.com/rss/tag/ethereum',  name:'CoinTelegraph ETH'},
    {url:'https://coindesk.com/arc/outboundfeeds/rss/', name:'CoinDesk'},
  ],
  SOLUSD: [
    {url:'https://cointelegraph.com/rss',               name:'CoinTelegraph'},
    {url:'https://coindesk.com/arc/outboundfeeds/rss/', name:'CoinDesk'},
  ],
  DEFAULT: [
    {url:'https://www.forexlive.com/feed/news',         name:'ForexLive'},
    {url:'https://www.dailyfx.com/feeds/market-news',   name:'DailyFX'},
    {url:'https://www.fxstreet.com/rss/news',           name:'FXStreet'},
  ],
};

interface NewsItem {
  title:string; summary:string; pubDate:string;
  ageMinutes:number; source:string; isBreaking:boolean;
}

async function fetchRSSNews(asset:string): Promise<{
  items:NewsItem[]; hasHighImpact:boolean; highImpactEvents:string[];
  freshCount:number; staleCount:number;
}> {
  const sources = RSS_SOURCES[asset] || RSS_SOURCES['DEFAULT'];
  const HIGH_IMPACT = ['CPI','NFP','nonfarm payroll','FOMC','rate decision','rate hike','rate cut',
    'Powell','Fed meeting','ECB','Bank of Japan','GDP','inflation data','interest rate'];
  const allItems:NewsItem[] = [];
  const now = Date.now();

  await Promise.allSettled(sources.map(async (source) => {
    try {
      const controller = new AbortController();
      const timeout = setTimeout(()=>controller.abort(), 8000);
      const resp = await fetch(source.url, {
        signal:controller.signal,
        headers:{'User-Agent':'Mozilla/5.0','Accept':'application/rss+xml,application/xml,text/xml,*/*'},
      });
      clearTimeout(timeout);
      if(!resp.ok) return;
      const xml = await resp.text();
      const itemMatches = xml.matchAll(/<item[^>]*>([\s\S]*?)<\/item>/gi);
      for(const match of itemMatches) {
        const content = match[1];
        const title   = content.match(/<title[^>]*><!\[CDATA\[(.*?)\]\]>/i)?.[1] ||
                        content.match(/<title[^>]*>(.*?)<\/title>/i)?.[1] || '';
        const desc    = content.match(/<description[^>]*><!\[CDATA\[(.*?)\]\]>/i)?.[1] ||
                        content.match(/<description[^>]*>(.*?)<\/description>/i)?.[1] || '';
        const pubDate = content.match(/<pubDate[^>]*>(.*?)<\/pubDate>/i)?.[1] || '';
        if(!title.trim()) continue;
        let ageMinutes = 9999;
        if(pubDate) {
          try {
            const t = new Date(pubDate).getTime();
            if(!isNaN(t)) ageMinutes = Math.floor((now - t) / 60000);
          } catch { /* skip */ }
        }
        const cleanDesc = desc.replace(/<[^>]+>/g,' ')
          .replace(/&nbsp;/g,' ').replace(/&amp;/g,'&').replace(/\s{2,}/g,' ').trim().slice(0,200);
        allItems.push({
          title:title.trim().slice(0,150), summary:cleanDesc,
          pubDate:pubDate.trim(), ageMinutes,
          source:source.name, isBreaking:ageMinutes<=30,
        });
      }
    } catch { /* skip */ }
  }));

  allItems.sort((a,b)=>a.ageMinutes-b.ageMinutes);
  const freshItems = allItems.filter(i=>i.ageMinutes<=240);
  const staleItems = allItems.filter(i=>i.ageMinutes>240);
  const highImpactEvents:string[] = [];
  for(const item of freshItems.slice(0,10)) {
    const text = (item.title+' '+item.summary).toLowerCase();
    for(const event of HIGH_IMPACT) {
      if(text.includes(event.toLowerCase())&&!highImpactEvents.includes(event)) highImpactEvents.push(event);
    }
  }
  return {
    items:[...freshItems.slice(0,8),...staleItems.slice(0,3)],
    hasHighImpact:highImpactEvents.length>0, highImpactEvents,
    freshCount:freshItems.length, staleCount:staleItems.length,
  };
}

// ─── QUANT-X RESEARCH BRAIN — evidence formatter ───────────────────────────
// Turns the compact Historical Evidence Package (produced by
// research_brain.orchestrator via the 'research_get_evidence' Python
// operation) into a plain-text block consumed by the Research Department:
// both specialist counsels (Technical/Gemini, Quantitative/Gemini)
// and the Chief of Staff (Gemini). This is deterministic formatting only —
// no interpretation happens here. Every consumer of this block must read
// it alongside the live engine evidence and must never invent numbers not
// present in it, and must never propose BUY/SELL/EXIT.
function formatResearchEvidenceBlock(evidence:any): string {
  if(!evidence || evidence.error) {
    return '\n# HISTORICAL EVIDENCE (QUANT-X RESEARCH BRAIN): Unavailable this run — proceed on live engine evidence only.\n';
  }
  const hd = evidence.historical_database || {};
  const sc = evidence.similar_cases || {};
  const ps = evidence.pattern_statistics || {};
  const er = evidence.execution_research || {};
  const rs = evidence.regime_statistics || {};
  const st = evidence.aggregate_statistics || {};
  const mistakes = evidence.repeated_mistakes || [];
  const lessons = evidence.recent_lessons || [];
  const fa = evidence.forecast_accuracy || {};

  let block = `\n# HISTORICAL EVIDENCE (QUANT-X RESEARCH BRAIN)\n`;
  block += `This section is RESEARCH, not a trading signal. It never votes and never overrides the live engine evidence above. Treat it exactly as an institutional research desk's memo: useful context, advisory only.\n\n`;
  block += `Total completed cases in database for ${evidence.asset || 'this asset'}: ${hd.total_completed_cases ?? 0}\n`;

  if((hd.total_completed_cases ?? 0) === 0) {
    block += `No historical cases exist yet for this asset — this is the first case being researched. Report historical confidence as NONE and rely entirely on the live engine evidence.\n`;
    return block;
  }

  block += `Similar cases found: ${sc.count ?? 0} (avg similarity ${sc.average_similarity_pct ?? 'N/A'}%)\n`;
  if(sc.win_rate_pct != null) {
    block += `Win rate among similar cases: ${sc.win_rate_pct}% (n=${sc.sample_size_for_win_rate})\n`;
  }
  if(evidence.search_funnel?.funnel_path?.length) {
    const sf = evidence.search_funnel;
    block += `Search funnel used: ${sf.funnel_path.join(' -> ')} (${sf.case_count_at_level} cases at this level)`;
    if(sf.levels_dropped_for_sample_size?.length) {
      block += ` — widened past [${sf.levels_dropped_for_sample_size.join(', ')}] due to low sample size at the narrower funnel`;
    }
    block += `\n`;
  }
  if(evidence.weight_profile_used) {
    block += `Similarity weighting profile: ${evidence.weight_profile_used} (which factors matter most is adapted to the current regime)\n`;
  }
  if(sc.top_examples?.length) {
    block += `Closest historical examples (full replay):\n`;
    sc.top_examples.slice(0,5).forEach((ex:any) => block += `  - Case #${ex.case_id} (${ex.outcome}): ${ex.one_line_summary}\n`);
  }

  if(ps.status === 'OK') {
    block += `\nPattern "${ps.pattern_key}": win rate ${ps.win_rate_pct}% (n=${ps.sample_size}, ${ps.advisory_weight})`;
    if(ps.avg_pullback_candles != null) block += `, avg pullback ${ps.avg_pullback_candles} candles`;
    block += `\n`;
  } else {
    block += `\nPattern statistics: Not Yet Observed for this exact setup category.\n`;
  }

  if(er.status === 'OK') {
    block += `\nExecution research: best historical playbook = ${er.best_historical_playbook} | wait-for-pullback win rate ${er.wait_for_pullback_win_rate_pct ?? 'N/A'}% vs immediate-entry win rate ${er.immediate_entry_win_rate_pct ?? 'N/A'}% | fake breakout rate ${er.fake_breakout_rate_pct}%\n`;
    if(er.winning_execution_profile?.status === 'OK') {
      block += `Winning execution profile: ${er.winning_execution_profile.narrative}\n`;
    }
  } else {
    block += `\nExecution research: Insufficient Data (need ${er.minimum_required ?? 8}+ resolved cases, have ${er.sample_size ?? 0}).\n`;
  }

  const cf = evidence.counterfactual_research;
  if(cf?.status === 'OK' && cf.alternatives_summary) {
    block += `\nCounterfactual research (n=${cf.sample_size}) — what history shows would have happened under alternative entry timing, simulated against the REAL price path of each past trade:\n`;
    Object.entries(cf.alternatives_summary).forEach(([key, v]:[string, any]) => {
      block += `  - ${key.replace(/_/g,' ')}: avg MAE ${v.avg_mae_r}R, avg MFE ${v.avg_mfe_r}R, win rate ${v.win_rate_pct}% (n=${v.sample_size})\n`;
    });
    if(cf.best_alternative_by_mae) {
      block += `  Best alternative by MAE: ${cf.best_alternative_by_mae.replace(/_/g,' ')}`;
      if(cf.mae_improvement_pct_vs_immediate != null) block += ` (${cf.mae_improvement_pct_vs_immediate}% lower MAE than immediate entry)`;
      block += `\n`;
    }
    block += `  Note: this NEVER changes direction or SL/TP — it only researches entry TIMING quality using the same trade levels.\n`;
  } else if(cf?.status === 'INSUFFICIENT_DATA') {
    block += `\nCounterfactual research: Insufficient Data (need ${cf.minimum_required ?? 8}+ resolved cases with recorded price paths, have ${cf.sample_size ?? 0}).\n`;
  }

  if(rs.status === 'OK') {
    block += `Regime "${rs.regime}" + ${rs.direction}: ${rs.win_rate_pct}% historical win rate (n=${rs.sample_size})\n`;
  }

  if(st.status === 'OK') {
    block += `\nAggregate statistics (n=${st.sample_size}): Win rate ${st.win_rate_pct}% | Profit Factor ${st.profit_factor ?? 'N/A'} | Sharpe ${st.sharpe_ratio ?? 'N/A'} | Sortino ${st.sortino_ratio ?? 'N/A'} | Expected Value ${st.expected_value_r ?? 'N/A'}R | Avg Holding ${st.avg_holding_minutes ?? 'N/A'}min\n`;
  }

  const cc = evidence.confidence_calibration;
  if(cc?.status === 'OK') {
    block += `\nConfidence calibration: ${cc.note}`;
    if(cc.miscalibrated) block += ` ⚠️ This confidence band has historically been miscalibrated for this asset — weight the live confidence score with extra caution.`;
    block += `\n`;
  }

  if(mistakes.length) {
    block += `\n⚠️ Repeated historical mistakes for this asset:\n`;
    mistakes.forEach((m:any) => block += `  - ${m.description} (${m.occurrences_in_losses} losses)\n`);
  }

  if(lessons.length) {
    block += `\nRecent reflections:\n`;
    lessons.forEach((l:any) => block += `  - Case #${l.case_id} (${l.outcome}): ${l.lesson_text}\n`);
  }

  if(fa.status === 'OK') {
    block += `\nForecast accuracy: ${fa.average_accuracy_pct}% (n=${fa.sample_size}) — how close past AI predictions have been to what actually happened.\n`;
  }

  block += `\nHistorical recommendation: ${evidence.historical_recommendation || 'None'} | Confidence in this evidence: ${evidence.confidence_in_historical_evidence || 'LOW'}\n`;
  block += `END HISTORICAL EVIDENCE\n`;
  return block;
}

function formatNewsBlock(newsData:Awaited<ReturnType<typeof fetchRSSNews>>, asset:string): string {
  const {items,hasHighImpact,highImpactEvents,freshCount,staleCount} = newsData;
  if(items.length===0) return '\n# NEWS: No RSS feeds reachable. Analysis based on price data only.\n';
  let block = `\n# LIVE RSS NEWS — ${asset}\nFetched:${new Date().toISOString()} | Fresh(<4h):${freshCount} | Older:${staleCount}\n`;
  block += `RULE: Only cite FRESH or BREAKING items as current drivers. Never cite STALE news as if it is happening now.\n`;
  if(hasHighImpact) block += `\n⚠️ HIGH-IMPACT EVENT IN FRESH NEWS: ${highImpactEvents.join(', ')}\nTRADE PAUSE RECOMMENDED.\n`;
  const breaking = items.filter(i=>i.isBreaking);
  if(breaking.length>0) {
    block += `\n## 🔴 BREAKING (≤30min old)\n`;
    breaking.forEach(i=>{ block+=`[${i.ageMinutes}min ago | ${i.source}] ${i.title}\n`; if(i.summary) block+=`  → ${i.summary}\n`; });
  }
  const recent = items.filter(i=>!i.isBreaking&&i.ageMinutes<=240);
  if(recent.length>0) {
    block += `\n## 📰 RECENT (30min–4hr)\n`;
    recent.forEach(i=>{
      const age = i.ageMinutes>=60?`${Math.floor(i.ageMinutes/60)}h${i.ageMinutes%60}m ago`:`${i.ageMinutes}min ago`;
      block+=`[${age} | ${i.source}] ${i.title}\n`; if(i.summary) block+=`  → ${i.summary}\n`;
    });
  }
  const stale = items.filter(i=>i.ageMinutes>240);
  if(stale.length>0) {
    block += `\n## 📋 BACKGROUND CONTEXT (>4hr — do not cite as current)\n`;
    stale.forEach(i=>block+=`[${Math.floor(i.ageMinutes/60)}h ago | ${i.source}] ${i.title}\n`);
  }
  block += '\nEND NEWS\n';
  return block;
}

// ─── AI CHAIN ─────────────────────────────────────────────────────────────────
//
// RESEARCH DEPARTMENT (runs after the engine + Research Brain, before Gemini):
//
//   Python Engine + Research Brain
//            │
//            ▼
//   Parallel Specialist Counsel round (Promise.all — NOT sequential).
//   Each counsel has an AUTHORITY BOUNDARY, not just a responsibility area —
//   neither may reinterpret the other's domain judgments, only question
//   whether the other's judgment has an edge/consequence within its OWN domain:
//     - Technical Counsel   (NVIDIA Nemotron primary; GitHub Models →
//       Gemini 2.5 Flash fallback)
//       sole authority on: Structure Validation (BOS/CHoCH/OB/FVG/premium-
//       discount), Liquidity Logic, Execution Timing, Thesis Continuity
//       (reversal vs continuation), Trade Invalidation. Quant may say "no
//       statistical edge even if that IS a real BOS" — never "that wasn't
//       really a BOS."
//     - Quantitative Counsel (DeepSeek R1 via OpenRouter — free variant
//       tried first, automatic fallback to the paid variant if the free
//       slot has rotated out — primary; OpenRouter free-tier candidates →
//       GitHub Models → Gemini 2.5 Flash fallback)
//       sole authority on: Statistical Edge, Regime Validation (trend/range/
//       expansion/compression), Probability Calibration, Risk Mathematics
//       (R:R/SL/TP/position sizing), Internal Consistency. Technical may
//       flag "this looks statistically off" for Quant to check — never
//       reinterpret the probability/regime/risk numbers itself.
//     Each returns {conclusion, reasoning, most_convincing_evidence[3],
//     counter_evidence[], weakest_assumption, what_changes_my_mind,
//     confidence, hard_veto} — never BUY/SELL/WAIT, only a directional LEAN
//     (BULLISH/BEARISH/NEUTRAL) + confidence, since only the CIO (Gemini,
//     with NVIDIA Nemotron as first fallback) issues the actual verdict.
//     weakest_assumption and what_changes_my_mind are required fields — an
//     honest self-assessed weak point, not just a case for the conclusion.
//            │
//            ▼
//   Evidence Coordinator (pure logic, no LLM call — instant):
//     compares the two structured verdicts. Only escalates to a rebuttal
//     round when there's a MATERIAL conflict:
//       - opposite leans (BULLISH vs BEARISH)
//       - confidence gap > 30 points
//       - either counsel raises a hard veto
//     Otherwise — consensus or a minor gap — skips straight to the brief.
//            │
//            ├── Consensus → skip to Chief of Staff
//            │
//            └── Conflict  → ONE targeted rebuttal call to whichever counsel
//                             is out of step (never both, never more than
//                             one round). The rebuttal prompt itself
//                             re-states the authority boundary so a
//                             challenge can't smuggle in a domain override.
//                             → Chief of Staff
//            │
//            ▼
//   Chief of Staff (Qwen3.6-Plus via OpenRouter — free-tier — primary;
//   Gemini 2.5 Flash → GitHub Models fallback)
//     Purely administrative — dedupes overlapping reasoning, merges
//     identical evidence, states disagreements neutrally without resolving
//     them, and ranks each counsel's own evidence using their own
//     most_convincing_evidence ordering. Never analyzes, decides, votes, or
//     changes either counsel's conclusion — if it starts to sound like a
//     recommendation, that's a prompt violation, not a feature.
//            │
//            ▼
//   CIO / Judge — Gemini 2.5 Flash (primary, 3 retries) → NVIDIA Nemotron
//   (first fallback — acts as Chief Investment Officer when Gemini's quota
//   is hit, using the identical prompt/JSON contract) → GPT-4o (GITHUB_TOKEN)
//   → GPT-4.1-mini (GITHUB_TOKEN2) → rule-based summary. Reads the brief +
//   raw evidence, issues the only BUY/SELL/WAIT verdict and the only trade
//   levels in the whole pipeline.
//
// Deliberately capped at this roster (Engine, 2 counsels, Coordinator, Chief
// of Staff, CIO). Additional specialist LLMs are not planned — beyond ~4-5
// roles the latency/complexity cost tends to outpace any signal-quality
// gain. Future improvement here should come from sharpening each existing
// specialist's own domain and calibrating against real trade outcomes, not
// from adding more voices to the committee.
//
// ─────────────────────────────────────────────────────────────────────────────

type CounselVerdict = {
  role: string;
  model: string;
  conclusion: 'BULLISH'|'BEARISH'|'NEUTRAL'|'UNAVAILABLE';
  reasoning: string;
  most_convincing_evidence: string[];   // top reasons FOR the conclusion, ranked
  counter_evidence: string[];           // facts that argue AGAINST the conclusion
  weakest_assumption: string;           // the shakiest premise the conclusion rests on
  what_changes_my_mind: string;         // a concrete, checkable condition that would flip it
  confidence: number;                   // 0-100
  hard_veto: boolean;
  hard_veto_reason: string|null;
  rebuttal?: string;                    // populated only if this counsel was challenged
};

function emptyCounselVerdict(role:string, model:string): CounselVerdict {
  return {
    role, model, conclusion:'UNAVAILABLE', reasoning:'Counsel unavailable this run.',
    most_convincing_evidence:[], counter_evidence:[],
    weakest_assumption:'', what_changes_my_mind:'', confidence:0,
    hard_veto:false, hard_veto_reason:null,
  };
}

function parseCounselJSON(raw:string, role:string, model:string): CounselVerdict {
  try {
    const cleaned = raw.replace(/```json|```/g,'').trim();
    const parsed = JSON.parse(cleaned);
    const conclusion = ['BULLISH','BEARISH','NEUTRAL'].includes(parsed.conclusion) ? parsed.conclusion : 'NEUTRAL';
    return {
      role, model, conclusion,
      reasoning: String(parsed.reasoning||'').slice(0,1200),
      most_convincing_evidence: Array.isArray(parsed.most_convincing_evidence) ? parsed.most_convincing_evidence.slice(0,3).map(String) : [],
      counter_evidence: Array.isArray(parsed.counter_evidence) ? parsed.counter_evidence.slice(0,6).map(String) : [],
      weakest_assumption: String(parsed.weakest_assumption||'').slice(0,300),
      what_changes_my_mind: String(parsed.what_changes_my_mind||'').slice(0,300),
      confidence: Math.max(0, Math.min(100, Number(parsed.confidence) || 0)),
      hard_veto: !!parsed.hard_veto,
      hard_veto_reason: parsed.hard_veto_reason ? String(parsed.hard_veto_reason).slice(0,300) : null,
    };
  } catch {
    return emptyCounselVerdict(role, model);
  }
}

const COUNSEL_JSON_INSTRUCTION = `Respond ONLY with this JSON (no markdown, no prose outside the object):
{"conclusion":"BULLISH|BEARISH|NEUTRAL","reasoning":"2-4 sentences, cite actual levels/numbers from the evidence","most_convincing_evidence":["strongest reason for your conclusion, ranked #1 first","up to 3 total"],"counter_evidence":["fact that argues AGAINST your own conclusion, if any exist","..."],"weakest_assumption":"the single shakiest premise your conclusion depends on — be specific and honest, not defensive","what_changes_my_mind":"one concrete, checkable condition that would flip your conclusion (e.g. a specific price level, timeframe close, or data point) — not a vague hedge","confidence":0,"hard_veto":false,"hard_veto_reason":null}
hard_veto is true ONLY for something that should block/pause the trade regardless of direction (e.g. imminent high-impact news in the next few minutes, corrupted/missing critical data, calendar hard pause). Leave counter_evidence empty only if you genuinely found nothing that argues against your own conclusion — do not skip this field by default. weakest_assumption and what_changes_my_mind are REQUIRED — a confident answer without an honest weak point is not useful to the CIO.`;

// ── Technical Counsel (NVIDIA Nemotron primary; GitHub Models fallback; ────
//    Gemini 2.5 Flash last resort) ──────────────────────────────────────────
// Ordered this way specifically so this counsel does NOT compete with the
// main CIO call (and the other counsels) for Gemini's free-tier quota
// unless every other option has already failed — NVIDIA and GitHub Models
// are both separate quota pools from Gemini.
async function fetchStructuralCounsel(
  asset:string, engineBlock:string, researchEvidenceBlock:string, newsBlock:string
): Promise<CounselVerdict> {
  const role = 'Technical Counsel';
  const nvidiaKey = process.env.NVIDIA_API_KEY;

  if (!engineBlock || engineBlock.includes('Engine failed')) {
    return emptyCounselVerdict(role, 'nemotron-3-super-120b-a12b');
  }

  const prompt = `You are the Technical Counsel of the QUANT-X Research Department — the sole authority on market structure and SMC/ICT concepts for ${asset}, reviewing evidence before it reaches the Chief Investment Officer (Gemini). A separate Quantitative Counsel is reviewing statistics/risk math in parallel.

You never generate BUY, SELL, CLOSE, EXIT, or WAIT signals. You never change stop loss, take profit, or entry prices. You produce a directional LEAN and reasoning only — Gemini alone issues the final verdict.

AUTHORITY BOUNDARY — this is not a suggestion, it defines what you are allowed to say:
You OWN every structural/SMC judgment below. Nobody else in this department may reinterpret whether a BOS is genuine, whether an order block is fresh, or whether a liquidity sweep occurred — those are your calls alone. The Quantitative Counsel may only say it doesn't trust the STATISTICAL EDGE of a structure you've validated (e.g. "even if that's a real BOS, this pattern doesn't have a historical edge") — it may not tell you "that wasn't really a BOS." Mirror this back: you may not touch the Quantitative Counsel's territory. Do not comment on win probability, expected value, volatility regime classification, or position sizing math — if something there looks off to you, note it only as "outside my domain, flag for Quant Counsel," never as your own judgment.

PACKAGE 1 — Live Market Data + Main Quant Engine:
${engineBlock}

PACKAGE 2 — QUANT-X Research Brain (historical evidence):
${researchEvidenceBlock}

RECENT NEWS:
${newsBlock.split('\n').filter(l=>l.includes('[')&&l.includes('min ago')).slice(0,5).join('\n')||'None'}

YOUR DOMAIN — review ONLY these five angles, in depth:
1. Structure Validation — is the market structure interpretation actually correct? Is BOS genuine, is CHoCH significant, are order blocks fresh or already mitigated, is the FVG imbalance significant or filled? Is premium/discount positioning being read correctly?
2. Liquidity Logic — is the draw on liquidity logical? Did a real sweep occur with convincing displacement, or is the "liquidity grab" story being forced onto ordinary price action?
3. Execution Timing — is NOW actually a good entry given the structure, or would waiting for a specific confirmation improve it? (Analyze only — never recommend BUY/SELL, only whether the structural timing is sound.)
4. Thesis Continuity — is this genuinely a continuation setup or a reversal setup? Does the stated thesis actually match which one the structure shows?
5. Trade Invalidation — from a pure structure standpoint, what specific price action or level would prove this trade wrong?

News context is provided only for you to judge whether it invalidates the structural setup or is noise — you are not the news analyst; do not let news override structure unless it's a genuine hard veto.

${COUNSEL_JSON_INSTRUCTION}`;

  const failures: string[] = [];
  const systemPrompt = 'You are the Technical Counsel of an institutional trading research department — the sole authority on market structure and SMC/ICT interpretation. You never propose trade direction, and you never comment on statistics, probability, volatility regime, or risk math — that is the Quantitative Counsel\'s exclusive domain. You produce a directional lean, reasoning, and confidence for the Chief of Staff and CIO to weigh.';

  // 1. NVIDIA — Super first, Nano as NVIDIA's own recommended reliability
  // fallback (their docs note the Super endpoint has "limited availability
  // due to high demand" and can 429/503 during peak periods).
  if (nvidiaKey) {
    for (const nvidiaModel of ['nvidia/nemotron-3-super-120b-a12b', 'nvidia/nemotron-3-nano-30b-a3b']) {
      try {
        const text = await callNvidiaModel(nvidiaKey, nvidiaModel, systemPrompt, prompt);
        if (text) return parseCounselJSON(text, role, nvidiaModel.replace('nvidia/', ''));
        failures.push(`${nvidiaModel}: empty response content`);
      } catch (err:any) {
        failures.push(`${nvidiaModel}: ${err.message}`);
      }
    }
  } else {
    failures.push('NVIDIA: no API key configured');
  }

  // 2. GitHub Models — GPT-4o, then GPT-4.1-mini
  if (process.env.GITHUB_TOKEN) {
    try {
      const text = await callGitHubModel(process.env.GITHUB_TOKEN, 'gpt-4o', systemPrompt, prompt);
      if (text) return parseCounselJSON(text, role, 'gpt-4o');
      failures.push('gpt-4o: empty response content');
    } catch (err:any) {
      failures.push(`gpt-4o: ${err.message}`);
    }
  }
  if (process.env.GITHUB_TOKEN2) {
    try {
      const text = await callGitHubModel(process.env.GITHUB_TOKEN2, 'gpt-4.1-mini', systemPrompt, prompt);
      if (text) return parseCounselJSON(text, role, 'gpt-4.1-mini');
      failures.push('gpt-4.1-mini: empty response content');
    } catch (err:any) {
      failures.push(`gpt-4.1-mini: ${err.message}`);
    }
  }

  // 3. Gemini — last resort, so this counsel doesn't compete for Gemini
  // quota with the main CIO call unless NVIDIA and GitHub Models both failed.
  const geminiKey = process.env.GEMINI_API_KEY;
  if (geminiKey) {
    try {
      const ai = new GoogleGenAI({ apiKey: geminiKey });
      const response = await ai.models.generateContent({
        model: 'gemini-2.5-flash',
        contents: prompt,
        config: { temperature: 0.1 },
      });
      const text = response.text || '';
      if (text) return parseCounselJSON(text, role, 'gemini-2.5-flash');
      failures.push('gemini-2.5-flash: empty response content');
    } catch (err:any) {
      failures.push(`gemini-2.5-flash: ${err.message}`);
    }
  } else {
    failures.push('gemini-2.5-flash: no API key configured');
  }

  console.log(`[Technical Counsel] All models failed for ${asset}: ${failures.join(' | ')}`);
  return emptyCounselVerdict(role, 'nemotron-3-super-120b-a12b');
}

// ── Quantitative Counsel (Gemini 2.5 Flash) ─────────────────────────
async function fetchQuantCounsel(
  asset:string, engineBlock:string, researchEvidenceBlock:string
): Promise<CounselVerdict> {
  const role = 'Quantitative Counsel';
  const geminiKey = process.env.GEMINI_API_KEY;
  if (!engineBlock || engineBlock.includes('Engine failed')) {
    return emptyCounselVerdict(role, 'openrouter-free');
  }

  const prompt = `You are the Quantitative Counsel of the QUANT-X Research Department — the sole authority on statistics, probability, and risk mathematics for ${asset}, reviewing evidence before it reaches the Chief Investment Officer (Gemini). A separate Technical Counsel is reviewing market structure/SMC in parallel.

You never generate BUY, SELL, CLOSE, EXIT, or WAIT signals. You never change stop loss, take profit, or entry prices. You produce a directional LEAN and reasoning only — Gemini alone issues the final verdict.

AUTHORITY BOUNDARY — this is not a suggestion, it defines what you are allowed to say:
You OWN every statistical/mathematical judgment below. Nobody else in this department may reinterpret whether the win probability is realistic, whether the regime classification is right, or whether the risk math holds up — those are your calls alone. You may only challenge the Technical Counsel's structural calls on STATISTICAL EDGE grounds (e.g. "even if that's a genuine BOS, this exact pattern has no historical edge in this regime") — you may NOT say "that wasn't really a BOS" or reinterpret any SMC/ICT concept yourself; that is entirely outside your authority. Mirror this back: do not comment on whether a BOS/CHoCH/order block/liquidity sweep/FVG is genuine or well-formed — if something there looks statistically suspicious to you, note it only as "outside my domain, flag for Technical Counsel," never as your own structural judgment.

PACKAGE 1 — Live Market Data + Main Quant Engine (includes confluence score, win probability, expected value, ATR, session, calendar):
${engineBlock}

PACKAGE 2 — QUANT-X Research Brain (historical evidence: win rates, MFE/MAE, expected value, calibration, counterfactual research):
${researchEvidenceBlock}

YOUR DOMAIN — review ONLY these five angles, in depth, almost entirely mathematically:
1. Statistical Edge — does history actually support this setup? Does the stated win probability and expected value hold up given the historical sample size and similarity quality, or is the edge an artifact of a small sample?
2. Regime Validation — is the market genuinely trending, ranging, expanding, or compressing, based on ATR/ADX/volatility percentile? Is the engine's regime label statistically justified?
3. Probability Calibration — is the stated confidence realistic given the underlying win-rate/sample-size numbers, or does it look inflated relative to the evidence?
4. Risk Mathematics — is the R:R ratio sound given SL/TP distances and ATR? Is position sizing/lot sizing consistent with the stated risk percentage? Is there enough room/time (session, ATR) to realistically reach TP1?
5. Internal Consistency — does everything mathematically agree? Does the confluence score, win probability, expected value, and risk math all point the same direction, or is there an internal contradiction in the numbers themselves?

${COUNSEL_JSON_INSTRUCTION}`;

  const systemPrompt = 'You are the Quantitative Counsel of an institutional trading research department — the sole authority on statistics, probability, risk math, and volatility regimes. You never propose trade direction, and you never comment on market structure or SMC/ICT concepts — that is the Technical Counsel\'s exclusive domain. You produce a directional lean, reasoning, and confidence for the Chief of Staff and CIO to weigh.';
  const failures: string[] = [];

  // 1. OpenRouter — DeepSeek R1, free variant first, paid variant as
  // automatic in-role fallback (see callDeepSeekR1 docstring — the free
  // slot rotates without notice, so this covers both cases live). This is
  // the primary Quantitative Counsel model per product decision.
  const openRouterKey = process.env.OPENROUTER_API_KEY;
  if (openRouterKey) {
    const { text: dsText, modelUsed: dsModel } = await callDeepSeekR1(openRouterKey, systemPrompt, prompt);
    if (dsText) return parseCounselJSON(dsText, role, dsModel);
    failures.push('DeepSeek R1 (free + paid): both candidates failed (see above log line for detail)');

    // 1b. OpenRouter free-tier candidates — fallback in case DeepSeek R1's
    // paid balance is exhausted or it's rate-limited.
    const { text, modelUsed } = await callOpenRouterModel(openRouterKey, systemPrompt, prompt);
    if (text) return parseCounselJSON(text, role, modelUsed);
    failures.push('OpenRouter free-tier: all candidates failed (see above log line for detail)');
  } else {
    failures.push('OpenRouter: no API key configured');
  }

  // 2. GitHub Models fallback
  if (process.env.GITHUB_TOKEN2) {
    try {
      const text = await callGitHubModel(process.env.GITHUB_TOKEN2, 'gpt-4.1-mini', systemPrompt, prompt);
      if (text) return parseCounselJSON(text, role, 'gpt-4.1-mini');
      failures.push('gpt-4.1-mini: empty response content');
    } catch (err:any) {
      failures.push(`gpt-4.1-mini: ${err.message}`);
    }
  }
  if (process.env.GITHUB_TOKEN) {
    try {
      const text = await callGitHubModel(process.env.GITHUB_TOKEN, 'gpt-4o', systemPrompt, prompt);
      if (text) return parseCounselJSON(text, role, 'gpt-4o');
      failures.push('gpt-4o: empty response content');
    } catch (err:any) {
      failures.push(`gpt-4o: ${err.message}`);
    }
  }

  // 3. Gemini — last resort, per user request ("when OpenRouter failed it
  // will fallback to Gemini"), and kept last so this counsel doesn't
  // compete for Gemini quota with the main CIO call unless everything
  // else has already failed.
  if (geminiKey) {
    const models = ['gemini-2.5-flash'];
    for (const model of models) {
      try {
        const ai = new GoogleGenAI({ apiKey: geminiKey });
        const response = await ai.models.generateContent({
          model: model,
          contents: prompt,
          config: {
            temperature: 0.1,
          }
        });
        const text = response.text || '';
        if(text) return parseCounselJSON(text, role, model);
        failures.push(`${model}: empty response content`);
      } catch(err:any) {
        failures.push(`${model}: ${err.message}`);
      }
    }
  } else {
    failures.push('gemini-2.5-flash: no API key configured');
  }

  console.log(`[Quantitative Counsel] All models failed for ${asset}: ${failures.join(' | ')}`);
  return emptyCounselVerdict(role, 'gemini-2.5-flash');
}

// ── Evidence Coordinator (pure logic — no LLM call) ───────────────────────────
// Decides whether the two counsel verdicts represent consensus (skip straight
// to the brief) or a material conflict worth a single targeted rebuttal round.
const REBUTTAL_CONFIDENCE_GAP_THRESHOLD = 30;

function coordinateEvidence(technical: CounselVerdict, quant: CounselVerdict): {
  status: 'CONSENSUS'|'CONFLICT'|'INSUFFICIENT';
  reason: string;
  challengedRole: 'technical'|'quant'|null;
} {
  if (technical.conclusion === 'UNAVAILABLE' && quant.conclusion === 'UNAVAILABLE') {
    return { status:'INSUFFICIENT', reason:'Both counsels unavailable this run.', challengedRole:null };
  }
  if (technical.conclusion === 'UNAVAILABLE' || quant.conclusion === 'UNAVAILABLE') {
    return { status:'CONSENSUS', reason:'Only one counsel available — nothing to reconcile.', challengedRole:null };
  }
  if (technical.hard_veto || quant.hard_veto) {
    const vetoer = technical.hard_veto ? 'technical' : 'quant';
    return { status:'CONFLICT', reason:`Hard veto raised by ${vetoer === 'technical' ? 'Technical' : 'Quantitative'} Counsel.`, challengedRole: vetoer === 'technical' ? 'quant' : 'technical' };
  }

  const bothDirectional = technical.conclusion !== 'NEUTRAL' && quant.conclusion !== 'NEUTRAL';
  if (bothDirectional && technical.conclusion !== quant.conclusion) {
    // Opposite directions — challenge the LOWER-confidence counsel, since
    // the higher-confidence one has more to defend and the lower one is
    // the more likely candidate to reconsider.
    const challengedRole = technical.confidence <= quant.confidence ? 'technical' : 'quant';
    return { status:'CONFLICT', reason:`Opposite leans: Technical=${technical.conclusion} (${technical.confidence}%) vs Quant=${quant.conclusion} (${quant.confidence}%).`, challengedRole };
  }

  const confidenceGap = Math.abs(technical.confidence - quant.confidence);
  if (confidenceGap > REBUTTAL_CONFIDENCE_GAP_THRESHOLD) {
    const challengedRole = technical.confidence < quant.confidence ? 'technical' : 'quant';
    return { status:'CONFLICT', reason:`Confidence gap of ${confidenceGap} points exceeds ${REBUTTAL_CONFIDENCE_GAP_THRESHOLD}-point threshold.`, challengedRole };
  }

  return { status:'CONSENSUS', reason:'Leans align and confidence gap is within tolerance — no debate needed.', challengedRole:null };
}

// ── Targeted rebuttal — ONE call, only to the challenged counsel ─────────────
async function fetchTargetedRebuttal(
  challengedRole: 'technical'|'quant', challenged: CounselVerdict, other: CounselVerdict, asset: string,
): Promise<string> {
  const otherName = challengedRole === 'technical' ? 'Quantitative Counsel' : 'Technical Counsel';
  const selfName   = challengedRole === 'technical' ? 'Technical Counsel'   : 'Quantitative Counsel';
  const domainReminder = challengedRole === 'technical'
    ? 'Remember your authority boundary: the Quantitative Counsel may only challenge the STATISTICAL EDGE of your structural call, never reinterpret the structure itself. If their challenge tries to reinterpret your SMC/ICT judgment rather than question its statistical edge, say so plainly and hold your structural position — that is outside their authority.'
    : 'Remember your authority boundary: the Technical Counsel may only flag that your statistical/risk call looks inconsistent with the structure, never reinterpret your probability/regime/risk math themselves. If their challenge tries to reinterpret your statistical judgment rather than flag an inconsistency, say so plainly and hold your position — that is outside their authority.';

  const rebuttalPrompt = `You are the ${selfName} for QUANT-X on ${asset}. You previously concluded ${challenged.conclusion} (confidence ${challenged.confidence}%) with this reasoning: "${challenged.reasoning}"
Your own weakest assumption, as you stated it: "${challenged.weakest_assumption || 'none stated'}"
What you said would change your mind: "${challenged.what_changes_my_mind || 'none stated'}"

The ${otherName} concluded ${other.conclusion} (confidence ${other.confidence}%) with this reasoning: "${other.reasoning}"
Their most convincing evidence: ${other.most_convincing_evidence.join('; ') || 'none stated'}
${other.hard_veto ? `They also raised a HARD VETO: ${other.hard_veto_reason}` : ''}

${domainReminder}

Does their argument actually address your stated weakest assumption or your "what changes my mind" condition? If yes, explain what changed your mind and give your revised conclusion/confidence. If not, defend your original position against their SPECIFIC points — don't just restate your reasoning. Maximum 150 words. Respond in plain text, not JSON — this is a short rebuttal, not a new structured verdict.`;

  try {
    let responseText = '';
    
    if (process.env.GEMINI_API_KEY) {
      try {
        const ai = new GoogleGenAI({ apiKey: process.env.GEMINI_API_KEY });
        const response = await ai.models.generateContent({
          model: 'gemini-2.5-flash',
          contents: rebuttalPrompt,
          config: { temperature: 0.1 }
        });
        responseText = response.text || '';
      } catch (e:any) {
        console.log(`[Rebuttal] Gemini failed:`, e.message);
      }
    }
    
    if (!responseText && process.env.GITHUB_TOKEN) {
      try {
        const rebuttalSystemPrompt = `You are the ${selfName} of an institutional research department, responding to a specific challenge from the ${otherName}. Be concise and direct.`;
        responseText = await callGitHubModel(process.env.GITHUB_TOKEN, 'gpt-4o', rebuttalSystemPrompt, rebuttalPrompt);
      } catch (e:any) {
        console.log(`[Rebuttal] GPT-4o failed:`, e.message);
      }
    }
    
    if (!responseText && process.env.GITHUB_TOKEN2) {
      try {
        const rebuttalSystemPrompt = `You are the ${selfName} of an institutional research department, responding to a specific challenge from the ${otherName}. Be concise and direct.`;
        responseText = await callGitHubModel(process.env.GITHUB_TOKEN2, 'gpt-4.1-mini', rebuttalSystemPrompt, rebuttalPrompt);
      } catch (e:any) {
        console.log(`[Rebuttal] GPT-4.1-mini failed:`, e.message);
      }
    }

    if (responseText) return responseText;
  } catch (e:any) {
    console.log(`[Rebuttal] Failed for ${challengedRole}:`, e.message);
  }
  return '';
}

// ─── TRADE POLICY ENGINE (deterministic final gate, v29) ────────────────────
// Sits AFTER Gemini's verdict is parsed, BEFORE position sizing / signal save
// / TLE commit / Telegram notification. Gemini remains the best reasoner for
// synthesizing evidence into a narrative — this layer only prevents the
// output from being mathematically self-contradictory (e.g. "EXECUTE WITH
// CAUTION" next to a clearly negative expected value).
//
// Design (per product decision): hard vetoes that FORCE a WAIT regardless of
// what Gemini wrote, vs soft warnings that are logged/shown but never block.
// A blanket "any negative EV blocks" rule was deliberately rejected — a
// slightly negative EV can just be estimation noise on a genuinely good
// setup. The threshold below is the "meaningfully negative" line.
const TRADE_POLICY_EV_HARD_VETO_THRESHOLD = -0.10; // R — more negative than this = hard veto

type TradePolicyResult = {
  overridden: boolean;
  final_verdict: string;               // what should actually be used downstream
  hard_vetoes: string[];                // reasons that forced an override (empty if none)
  soft_warnings: string[];              // logged/shown, never block
};

function evaluateTradePolicy(params: {
  originalVerdict: string;
  expectedValueR: number | null;
  tradeExpectancyVerdict: string | null;   // e.g. 'NEGATIVE EV — DO NOT TRADE' from calc_trade_expectancy
  entryLow: number | null; entryHigh: number | null; sl: number | null; tp1: number | null;
  livePriceUsed: boolean;                  // true if a real live tick was used, not a stale candle close
  recalcError: string | null;              // set if recalc_position_size failed/errored
  floorBreach: boolean;                    // risk% floor was breached (real risk exceeds requested)
  technicalHardVeto: boolean; technicalHardVetoReason: string | null;
  quantHardVeto: boolean; quantHardVetoReason: string | null;
  confluenceScore: number | null;
  compositeConfidence: number | null;
  evidenceCoordinationStatus: string | null;
}): TradePolicyResult {
  const hardVetoes: string[] = [];
  const softWarnings: string[] = [];
  const isExecuteClass = params.originalVerdict === 'EXECUTE' || params.originalVerdict === 'EXECUTE_WITH_CAUTION';

  if (isExecuteClass) {
    // ── HARD VETOES — cannot be overridden by Gemini's reasoning ──────────
    if (params.expectedValueR !== null && params.expectedValueR < TRADE_POLICY_EV_HARD_VETO_THRESHOLD) {
      hardVetoes.push(
        `Expected value ${params.expectedValueR}R is below the ${TRADE_POLICY_EV_HARD_VETO_THRESHOLD}R hard-veto threshold` +
        (params.tradeExpectancyVerdict ? ` (engine verdict: "${params.tradeExpectancyVerdict}")` : '') + '.'
      );
    }
    if (!params.entryLow || !params.sl || !params.tp1) {
      hardVetoes.push('Critical trade levels (entry/SL/TP1) are missing — cannot safely execute.');
    }
    if (params.recalcError) {
      hardVetoes.push(`Position size could not be verified: ${params.recalcError}.`);
    }
    if (params.technicalHardVeto) {
      hardVetoes.push(`Technical Counsel raised a hard veto: ${params.technicalHardVetoReason || 'no reason given'}.`);
    }
    if (params.quantHardVeto) {
      hardVetoes.push(`Quantitative Counsel raised a hard veto: ${params.quantHardVetoReason || 'no reason given'}.`);
    }

    // ── SOFT WARNINGS — shown, logged, never block ─────────────────────────
    // v30-fix: floorBreach and livePriceUsed were promoted to hard vetoes in
    // the original v29/v30 Trade Policy Engine. Demoted back to soft warnings
    // here — both are infrastructure/sizing degradations (a broker minimum
    // lot, a slow WebSocket tick), not evidence that the trade itself is
    // unsound, and hard-vetoing on them was silently converting a large
    // fraction of council-approved EXECUTE verdicts into WAIT with no
    // visibility into why. They are still surfaced explicitly below so the
    // CIO (and the trader) sees and accounts for them.
    if (params.floorBreach) {
      softWarnings.push('Position sizing hit the minimum lot floor — real risk% will exceed what was requested. See floor_breach_detail for the exact numbers.');
    }
    if (!params.livePriceUsed) {
      softWarnings.push('Live price feed was unavailable for this analysis — the last candle close was used instead. Entry proximity should be treated as approximate.');
    }
    if (params.confluenceScore !== null && params.confluenceScore < 60) {
      softWarnings.push(`Confluence score is low (${params.confluenceScore}/100).`);
    }
    if (params.compositeConfidence !== null && params.compositeConfidence < 50) {
      softWarnings.push(`Composite confidence is only ${params.compositeConfidence}%.`);
    }
    if (params.evidenceCoordinationStatus === 'CONFLICT') {
      softWarnings.push('Technical and Quantitative Counsels required a rebuttal round before agreeing.');
    }
  }

  if (hardVetoes.length > 0) {
    return { overridden: true, final_verdict: 'WAIT', hard_vetoes: hardVetoes, soft_warnings: softWarnings };
  }
  return { overridden: false, final_verdict: params.originalVerdict, hard_vetoes: [], soft_warnings: softWarnings };
}

// ── Confidence adjustment cap (v29) ───────────────────────────────────────
// Gemini is allowed to nudge the engine's deterministic final_confidence up
// or down based on news/macro context the numeric ledger deliberately
// excludes (see calc_confidence_calibration's docstring) — this is what
// makes a report feel like a reasoned judgment rather than a bare number.
// But the adjustment must be bounded and attributable, or it re-introduces
// exactly the silent-drift problem this whole policy layer exists to fix.
const CONFIDENCE_ADJUSTMENT_CAP = 10; // max points Gemini may add/subtract

function clampConfidenceAdjustment(engineFinalConfidence: number, geminiReportedConfidence: number | null): {
  final: number; adjustment: number; wasClamped: boolean;
} {
  if (geminiReportedConfidence === null) {
    return { final: engineFinalConfidence, adjustment: 0, wasClamped: false };
  }
  const rawAdjustment = geminiReportedConfidence - engineFinalConfidence;
  const clampedAdjustment = Math.max(-CONFIDENCE_ADJUSTMENT_CAP, Math.min(CONFIDENCE_ADJUSTMENT_CAP, rawAdjustment));
  return {
    final: Math.round(Math.max(0, Math.min(100, engineFinalConfidence + clampedAdjustment))),
    adjustment: Math.round(clampedAdjustment),
    wasClamped: Math.abs(rawAdjustment) > CONFIDENCE_ADJUSTMENT_CAP,
  };
}

// ── Run both counsels in parallel, coordinate, rebut only if needed ──────────
async function runResearchDepartment(
  asset:string, engineBlock:string, researchEvidenceBlock:string, newsBlock:string,
): Promise<{ technical: CounselVerdict; quant: CounselVerdict; coordination: ReturnType<typeof coordinateEvidence> }> {
  const [technical, quant] = await Promise.all([
    fetchStructuralCounsel(asset, engineBlock, researchEvidenceBlock, newsBlock),
    fetchQuantCounsel(asset, engineBlock, researchEvidenceBlock),
  ]);

  const coordination = coordinateEvidence(technical, quant);

  if (coordination.status === 'CONFLICT' && coordination.challengedRole) {
    const challenged = coordination.challengedRole === 'technical' ? technical : quant;
    const other       = coordination.challengedRole === 'technical' ? quant : technical;
    const rebuttal = await fetchTargetedRebuttal(coordination.challengedRole, challenged, other, asset);
    if (rebuttal) challenged.rebuttal = rebuttal;
  }

  return { technical, quant, coordination };
}

// ── Chief of Staff — Gemini 2.5 Flash compresses/dedupes/ranks ─────────────
async function fetchChiefOfStaffBrief(
  asset:string, engineBlock:string, researchEvidenceBlock:string, newsBlock:string,
  technical: CounselVerdict, quant: CounselVerdict, coordination: ReturnType<typeof coordinateEvidence>,
): Promise<string> {
  if (!engineBlock || engineBlock.includes('Engine failed')) return '';
  const geminiKey = process.env.GEMINI_API_KEY;

  const counselSection = (c: CounselVerdict) => `${c.role} (${c.model}, owns: ${c.role==='Technical Counsel'?'structure/liquidity/execution timing/thesis continuity/invalidation':'statistical edge/regime/probability calibration/risk math/internal consistency'}): ${c.conclusion} — confidence ${c.confidence}%
Reasoning: ${c.reasoning}
Most convincing evidence: ${c.most_convincing_evidence.join('; ') || 'none stated'}
Counter-evidence: ${c.counter_evidence.join('; ') || 'none'}
Weakest assumption: ${c.weakest_assumption || 'none stated'}
What would change its mind: ${c.what_changes_my_mind || 'none stated'}
${c.hard_veto ? `HARD VETO: ${c.hard_veto_reason}` : ''}
${c.rebuttal ? `Rebuttal after challenge: ${c.rebuttal}` : ''}`;

  const prompt = `You are the Chief of Staff of the QUANT-X Research Department (Gemini). You are NOT an analyst here — you do not evaluate evidence, form your own opinion, or weigh in on whether either counsel is right. Your ONLY job is administrative: take what the Technical Counsel and Quantitative Counsel already produced and compress it into one clean executive briefing for the Chief Investment Officer.

Specifically, your job is to:
- Remove duplicated reasoning — if both counsels made essentially the same point, state it once.
- Merge identical or overlapping evidence into single bullet points.
- Highlight where the two counsels disagree, verbatim from what they said — do not resolve the disagreement yourself, do not decide who is right.
- Rank each counsel's evidence by how directly it bears on the trade decision (their most_convincing_evidence field already gives you their own ranking — respect it, don't re-rank based on your own judgment of the market).
- Compress everything into one tight briefing. Nothing more.

You NEVER generate BUY, SELL, CLOSE, EXIT, or WAIT signals. You NEVER modify confidence scores. You NEVER change stop loss, take profit, or entry prices. You NEVER decide, vote, or change either counsel's conclusion — if you find yourself writing a sentence that sounds like a recommendation, delete it and replace it with a neutral restatement of what the counsels said.

ASSET: ${asset}

ENGINE + LIVE MARKET EVIDENCE:
${engineBlock}

RESEARCH BRAIN HISTORICAL EVIDENCE:
${researchEvidenceBlock}

COUNSEL VERDICTS (each has exclusive authority in its domain — do not blend or second-guess their domain calls):
${counselSection(technical)}
${counselSection(quant)}

COORDINATION NOTE: ${coordination.status} — ${coordination.reason}

RECENT NEWS:
${newsBlock.split('\n').filter(l=>l.includes('[')&&l.includes('min ago')).slice(0,5).join('\n')||'None'}

Write the executive briefing with these sections, each brief:
- Where the counsels agree (deduplicated, one statement per point of agreement)
- Where the counsels disagree, stated neutrally — quote each side's position, do not adjudicate it
- Weakest assumptions on record from each counsel, and what each said would change its own mind (this is the material most worth the CIO's attention)
- Any hard veto raised and whether it still stands after rebuttal (if a rebuttal occurred)
- Evidence quality note: is either counsel's case built on thin history/sample size, per what they themselves flagged as weak?

Keep it tight — this is an administrative compression, not new analysis. Do not add your own market opinion anywhere. Do not restate exact trade levels verbatim. Write only the executive briefing.`;

  const failures: string[] = [];
  const systemPrompt = 'You are the Chief of Staff of the QUANT-X Research Department. Your ONLY job is administrative compression. Do not add your own market opinion, and do not generate signals.';

  // 1. Qwen3.6-Plus (OpenRouter, free-tier) — primary Chief of Staff per
  // product decision. Purely administrative compression suits a fast,
  // free-tier model well; no need to spend Gemini quota or DeepSeek's
  // paid balance on this role.
  const openRouterKey = process.env.OPENROUTER_API_KEY;
  if (openRouterKey) {
    const { text, modelUsed } = await callQwenModel(openRouterKey, systemPrompt, prompt);
    if (text) return text;
    failures.push(`Qwen: all candidates failed${modelUsed ? '' : ' (see above log line for detail)'}`);
  } else {
    failures.push('Qwen/OpenRouter: no API key configured');
  }

  // 2. Gemini — fallback if Qwen is unavailable or rate-limited.
  if (geminiKey) {
    try {
      const ai = new GoogleGenAI({ apiKey: geminiKey });
      const response = await ai.models.generateContent({
        model: 'gemini-2.5-flash',
        contents: prompt,
        config: { temperature: 0.2 }
      });
      const text = response.text || '';
      if(text) return text;
      failures.push('gemini-2.5-flash: empty response content');
    } catch(err:any) {
      failures.push(`gemini-2.5-flash: ${err.message}`);
    }
  } else {
    failures.push('gemini-2.5-flash: no API key configured');
  }

  if (process.env.GITHUB_TOKEN) {
    try {
      const text = await callGitHubModel(process.env.GITHUB_TOKEN, 'gpt-4o', systemPrompt, prompt);
      if (text) return text;
      failures.push('gpt-4o: empty response content');
    } catch (err:any) {
      failures.push(`gpt-4o: ${err.message}`);
    }
  }

  if (process.env.GITHUB_TOKEN2) {
    try {
      const text = await callGitHubModel(process.env.GITHUB_TOKEN2, 'gpt-4.1-mini', systemPrompt, prompt);
      if (text) return text;
      failures.push('gpt-4.1-mini: empty response content');
    } catch (err:any) {
      failures.push(`gpt-4.1-mini: ${err.message}`);
    }
  }

  if (failures.length) console.log(`[Chief of Staff / Gemini] Failed: ${failures.join(' | ')}`);
  return '';
}
// ── GitHub Models API caller (shared by both GitHub tokens) ──────────────────
async function callGitHubModel(

  token:string, model:string, systemPrompt:string, userPrompt:string
): Promise<string> {
  const OpenAI = (await import('openai')).default;
  const client = new OpenAI({
    baseURL: 'https://models.inference.ai.azure.com',
    apiKey: token,
    timeout: 15000,
  });
  const response = await client.chat.completions.create({
    model,
    messages:[
      {role:'system', content:systemPrompt},
      {role:'user',   content:userPrompt},
    ],
    temperature: 0.1,
    max_tokens:  2500,
  });
  return response.choices[0].message?.content || '';
}

// ── NVIDIA NIM (build.nvidia.com) — free, OpenAI-compatible endpoint ────────
// Free tier is dev/eval-oriented per NVIDIA's own terms (~40 RPM, no uptime
// guarantee) — fine for a human pressing "Get Signal" a handful of times a
// day, not something to depend on exclusively, hence the fallback chain
// this feeds into rather than being used alone.
async function callNvidiaModel(
  apiKey:string, model:string, systemPrompt:string, userPrompt:string
): Promise<string> {
  const OpenAI = (await import('openai')).default;
  const client = new OpenAI({
    baseURL: 'https://integrate.api.nvidia.com/v1',
    apiKey,
    timeout: 15000,
  });
  const response = await client.chat.completions.create({
    model,
    messages:[
      {role:'system', content:systemPrompt},
      {role:'user',   content:userPrompt},
    ],
    temperature: 0.1,
    max_tokens:  2500,
  });
  return response.choices[0].message?.content || '';
}

// ── OpenRouter free-tier models — resilient multi-candidate caller ─────────
// OpenRouter's free (":free" suffix) lineup rotates CONSTANTLY and without
// warning — models get pulled from free status or removed outright on the
// order of weeks, not months (this is well documented in OpenRouter's own
// community and has already broken this exact app once: an earlier version
// hardcoded deepseek/deepseek-v4-pro and deepseek/deepseek-v4-flash as if
// they were free, and both returned HTTP 402 — meaning those specific IDs
// were NOT free-tier at the time, and the $0-balance account had no way to
// pay for them). Rather than hardcode one or two specific free model IDs
// and risk this breaking again the next time OpenRouter rotates its
// lineup, this tries a short list of current candidates in sequence and
// moves on immediately on ANY failure — including 402 (out of
// credit/not actually free), 429 (rate limited), and 404/400 (model
// removed or renamed) — logging which one actually worked so the failure
// mode is always visible rather than silent.
//
// This list should be treated as a living config, not a fixed truth —
// re-check https://openrouter.ai/models?max_price=0 periodically and update
// candidates here if OpenRouter's lineup has moved on again.
const OPENROUTER_FREE_CANDIDATES = [
  'nvidia/nemotron-3-ultra-550b-a55b:free',
  'google/gemma-4-31b-it:free',
  'openai/gpt-oss-20b:free',
  'inclusionai/ling-3.0-tiny:free',
];

// ── OpenRouter — DeepSeek R1 (free variant first, paid variant fallback) ───
// The free-model lineup on OpenRouter rotates without notice — DeepSeek has
// had free variants come and go. Try "deepseek/deepseek-r1:free" first
// (zero cost); if that 404s / errors / rate-limits, automatically fall
// through to the paid "deepseek/deepseek-r1" so the Quant Counsel role
// keeps working either way instead of going dark when the free slot drops.
const DEEPSEEK_CANDIDATES = [
  { model: 'deepseek/deepseek-r1:free', label: 'deepseek-r1-free' },
  { model: 'nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free', label: 'nemotron-reasoning-free' },
  { model: 'deepseek/deepseek-r1',      label: 'deepseek-r1-paid' },
];

async function callDeepSeekR1(
  apiKey:string, systemPrompt:string, userPrompt:string
): Promise<{text:string; modelUsed:string}> {
  const failures: string[] = [];
  for (const { model, label } of DEEPSEEK_CANDIDATES) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 20000);
    try {
      const resp = await fetch('https://openrouter.ai/api/v1/chat/completions', {
        signal: controller.signal,
        method: 'POST',
        headers: {
          'Authorization': `Bearer ${apiKey}`,
          'Content-Type': 'application/json',
          'HTTP-Referer': 'https://quant-x.app',
          'X-Title': 'QUANT-X',
        },
        body: JSON.stringify({
          model,
          messages: [
            { role: 'system', content: systemPrompt },
            { role: 'user',   content: userPrompt },
          ],
          temperature: 0.1,
          max_tokens: 2000,
        }),
      });
      clearTimeout(timeoutId);
      if (!resp.ok) {
        // 404 = free slot rotated out; 402 = paid balance exhausted;
        // 429 = rate limited. Any of these → try next candidate, don't retry.
        failures.push(`${label}: HTTP ${resp.status}${resp.status===402?' (balance exhausted)':resp.status===404?' (model not currently available)':''}`);
        continue;
      }
      const data = await resp.json();
      const text = data.choices?.[0]?.message?.content || '';
      if (text) return { text, modelUsed: label };
      failures.push(`${label}: empty response content`);
    } catch (err:any) {
      clearTimeout(timeoutId);
      failures.push(`${label}: ${err.message}`);
    }
  }
  console.log(`[DeepSeek R1] All candidates failed: ${failures.join(' | ')}`);
  return { text: '', modelUsed: '' };
}

// ── OpenRouter — Qwen3.6 Plus (free tier) ───────────────────────────────────
// Model naming on OpenRouter moved on from the old "qwen-plus" id — the
// current genuinely free (":free" suffix, $0/token) variant is
// "qwen/qwen3.6-plus:free" (verified July 2026). A preview variant
// ("qwen/qwen3.6-plus-preview:free") also exists as a second free-tier
// fallback in case the primary is rate-limited or rotated out.
const QWEN_FREE_CANDIDATES = [
  'nvidia/nemotron-3-super-120b-a12b:free',
  'google/gemma-4-31b-it:free',
  'openai/gpt-oss-20b:free',
  'inclusionai/ling-3.0-tiny:free',
];

async function callQwenModel(
  apiKey:string, systemPrompt:string, userPrompt:string
): Promise<{text:string; modelUsed:string}> {
  const failures: string[] = [];
  for (const model of QWEN_FREE_CANDIDATES) {
    try {
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 15000);
      const resp = await fetch('https://openrouter.ai/api/v1/chat/completions', {
        signal: controller.signal,
        method: 'POST',
        headers: {
          'Authorization': `Bearer ${apiKey}`,
          'Content-Type': 'application/json',
          'HTTP-Referer': 'https://quant-x.app',
          'X-Title': 'QUANT-X',
        },
        body: JSON.stringify({
          model,
          messages: [
            { role: 'system', content: systemPrompt },
            { role: 'user',   content: userPrompt },
          ],
          temperature: 0.2, max_tokens: 2000,
        }),
      });
      clearTimeout(timeoutId);
      if (!resp.ok) {
        failures.push(`${model}: HTTP ${resp.status}`);
        continue;
      }
      const data = await resp.json();
      const text = data.choices?.[0]?.message?.content || '';
      if (text) return { text, modelUsed: model };
      failures.push(`${model}: empty response content`);
    } catch (err:any) {
      failures.push(`${model}: ${err.message}`);
    }
  }
  console.log(`[Qwen] All candidates failed: ${failures.join(' | ')}`);
  return { text: '', modelUsed: '' };
}

async function callOpenRouterModel(
  apiKey:string, systemPrompt:string, userPrompt:string
): Promise<{text:string; modelUsed:string}> {
  const failures: string[] = [];
  for (const model of OPENROUTER_FREE_CANDIDATES) {
    try {
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 15000);
      const resp = await fetch('https://openrouter.ai/api/v1/chat/completions', {
        signal: controller.signal,
        method:'POST',
        headers:{
          'Authorization':`Bearer ${apiKey}`,
          'Content-Type':'application/json',
          'HTTP-Referer':'https://quant-x.app',
          'X-Title':'QUANT-X',
        },
        body:JSON.stringify({
          model,
          messages:[
            {role:'system', content:systemPrompt},
            {role:'user',   content:userPrompt},
          ],
          temperature:0.1, max_tokens:2000,
        }),
      });
      clearTimeout(timeoutId);
      if (!resp.ok) {
        // 402 = out of credit / model isn't actually free right now.
        // 429 = rate limited (free tier: 20/min). 404/400 = model gone.
        // All treated the same way: log and move to the next candidate.
        failures.push(`${model}: HTTP ${resp.status}`);
        continue;
      }
      const data = await resp.json();
      const text = data.choices?.[0]?.message?.content || '';
      if (text) return {text, modelUsed: model};
      failures.push(`${model}: empty response content`);
    } catch (err:any) {
      failures.push(`${model}: ${err.message}`);
    }
  }
  console.log(`[OpenRouter] All free-tier candidates failed: ${failures.join(' | ')}`);
  return {text: '', modelUsed: ''};
}

// ─── Format engine results ────────────────────────────────────────────────────
function formatEngineResults(engineData:any): string {
  if(!engineData||engineData.error) return '\n# ENGINE RESULTS: Not available.\n';
  const s = engineData._summary||{};
  let block = `\n# PRE-CALCULATED ENGINE RESULTS\n`;
  block += `HTF:${s.htf||'N/A'} | ETF:${s.etf||'N/A'} | HTF Trend:${s.htf_trend||'N/A'} | EMA:${s.htf_ema_trend||'N/A'}\n`;
  block += `Session:${s.session?.session||'N/A'} | Score:${s.session?.score??'N/A'}/5 | Price:${s.asset_price||'N/A'}\n`;
  if(s.ml_score){
    const ml=s.ml_score;
    block+=`ML:${ml.score}/100 | Method:${ml.method} | HTF Filter:${ml.htf_filter_applied?'APPLIED':'NO'} | RSI Penalty:${ml.rsi_penalty||0}pts\n`;
    if(ml.rsi_penalty_reason) block+=`RSI Note:${ml.rsi_penalty_reason}\n`;
    if(ml.statistical_edge?.status==='REAL_DATA'){
      const se=ml.statistical_edge;
      block+=`REAL EDGE: WR=${se.win_rate_pct}% CI:${se.win_rate_ci} Sharpe:${se.sharpe_ratio} Sortino:${se.sortino_ratio} MaxDD:${se.max_drawdown_atr}ATR | ${se.verdict}\n`;
    }
    if(ml.monte_carlo?.status==='COMPLETE'){
      const mc=ml.monte_carlo;
      block+=`MONTE CARLO: P(profit)=${mc.prob_positive_pct}% P(ruin)=${mc.prob_ruin_pct}% Median:${mc.median_equity_atr}ATR\n`;
    }
  }
  // Sentiment Intelligence
    if(s.sentiment_intel?.status==='OK'){
    const si = s.sentiment_intel;
    block += `\nSENTIMENT INTELLIGENCE:\n`;
    if(si.ai_interpreted) {
      block += `  AI Sentiment: ${si.ai_sentiment_label} (score:${si.ai_sentiment_score}) [Confidence:${si.ai_confidence}]\n`;
      block += `  Keyword Baseline: ${si.keyword_sentiment_label} (score:${si.keyword_score})\n`;
      if(si.sentiment_divergence !== 'ALIGNED') block += `  ⚠️ ${si.sentiment_divergence}\n`;
      if(si.priced_in_assessment) block += `  ⚡ PRICED-IN ASSESSMENT: ${si.priced_in_assessment}\n`;
      if(si.actionable_headlines?.length > 0) {
        block += `  ✅ ACTIONABLE (new info):\n`;
        si.actionable_headlines.slice(0,3).forEach((h:string) => block += `    ✓ "${h}"\n`);
      }
      if(si.noise_headlines?.length > 0) {
        block += `  🔇 NOISE (priced-in/old):\n`;
        si.noise_headlines.slice(0,3).forEach((h:string) => block += `    ~ "${h}"\n`);
      }
      if(si.trap_detected)   block += `  ⚠️  TRAP DETECTED: ${si.trap_explanation || 'Smart money may be distributing into sentiment'}\n`;
      if(si.ai_confidence)   block += `  Sentiment Confidence: ${si.ai_confidence}\n`;
      if(si.ai_sentiment_note) block += `  AI Note: ${si.ai_sentiment_note}\n`;
    } else {
      block += `  Overall: ${si.sentiment_label} (score:${si.overall_score}) | Bull:${si.bullish_count} Bear:${si.bearish_count}\n`;
      block += `  Note: ${si.note}\n`;
    }
    if(si.breaking_items?.length){
      block += `  BREAKING:\n`;
      si.breaking_items.slice(0,3).forEach((item:any) =>
        block += `    [${item.age_minutes}min] "${item.title}" → ${item.sentiment}\n`
      );
    }
    if(!si.ai_interpreted && si.scored_headlines?.length){
      block += `  TOP HEADLINES:\n`;
      si.scored_headlines.slice(0,5).forEach((item:any) => {
        if(!item.is_breaking) block += `    [${item.source}] "${item.title}" → ${item.sentiment}\n`;
      });
    }
    // CB Communications (CB Speak) display
    // NOTE: This is SENTIMENT-LAYER data only. It is NOT a calendar event.
    // It must never be cited as "Calendar Risk" or "HARD BLOCK" in the verdict —
    // only as part of the Sentiment Evidence review.
    if (si.cb_analysis && si.cb_analysis.cb_speeches_detected > 0) {
      const cb = si.cb_analysis;
      block += `  📢 CENTRAL BANK COMMUNICATIONS (CB Speak) — SENTIMENT LAYER ONLY, NOT A CALENDAR EVENT:\n`;
      block += `    Total Speeches: ${cb.cb_speeches_detected} | Tone: ${cb.overall_cb_tone} | Has Surprise Shift: ${cb.has_surprise ? 'YES ⚡' : 'NO'}\n`;
      if (cb.speeches?.length) {
        cb.speeches.forEach((sp: any) => {
          const surpriseLabel = sp.is_surprise ? '⚡ SURPRISE SHIFT! ' : '';
          block += `    • [${sp.institution}] ${sp.speaker || 'Speaker'}: ${sp.cb_tone} (Sentiment Relevance: ${sp.sentiment_relevance}) | ${surpriseLabel}${sp.note}\n`;
          block += `      "${sp.title}"\n`;
          block += `      ⚠️ This is a NEWS HEADLINE, not a scheduled calendar release. Do NOT cite this under "Calendar Risk" or "HARD BLOCK." It belongs in Sentiment Evidence only.\n`;
          if (sp.hawkish_phrases?.length) block += `      Hawkish phrases matching: ${sp.hawkish_phrases.join(', ')}\n`;
          if (sp.dovish_phrases?.length)  block += `      Dovish phrases matching: ${sp.dovish_phrases.join(', ')}\n`;
        });
      }
    }
  }

  // NEW: Show DXY + Yield environment in formatEngineResults
  if(s.fundamental_intel?.dxy_environment?.raw_fact) {
    const dxy_env = s.fundamental_intel.dxy_environment;
    block += `\nLIVE DXY: ${dxy_env.raw_fact}\n`;
    if(dxy_env.interpretation) block += `  ${dxy_env.interpretation}\n`;
    
    // Show VIX and Oil from cross-asset correlations
    const vixCorr = engineData?._summary?.cross_asset?.correlations?.find((c:any) => c.role === 'VIX');
    const oilCorr = engineData?._summary?.cross_asset?.correlations?.find((c:any) => c.role === 'OIL');
    const sp5Corr = engineData?._summary?.cross_asset?.correlations?.find((c:any) => c.role === 'SP500');
    if(vixCorr?.raw_fact) block += `LIVE VIX: ${vixCorr.raw_fact} ${vixCorr.direction === 'UP' ? '(risk-off — Gold bullish)' : vixCorr.direction === 'DOWN' ? '(risk-on — mild Gold headwind)' : ''}\n`;
    if(sp5Corr?.raw_fact) block += `LIVE SP500: ${sp5Corr.raw_fact}\n`;
    if(oilCorr?.raw_fact) block += `LIVE OIL: ${oilCorr.raw_fact} ${oilCorr.direction === 'UP' ? '(inflation proxy — mild Gold support)' : ''}\n`;
  }
  if(s.fundamental_intel?.yield_environment?.raw_fact) {
    const y_env = s.fundamental_intel.yield_environment;
    block += `\nLIVE YIELDS: ${y_env.raw_fact}\n`;
    if(y_env.gold_implication) block += `  ${y_env.gold_implication}\n`;
  }

  // Fundamental Intelligence
  if(s.fundamental_intel){
    const fi = s.fundamental_intel;
    block += `\nFUNDAMENTAL INTELLIGENCE:\n`;
    if(fi.economic_events?.length){
      block += `  ECONOMIC EVENTS:\n`;
      const tagMap: Record<string,string> = {
        'IMMEDIATE_BLOCK':     '[HARD BLOCK ZONE]',
        'NEAR_TERM_CAUTION':   '[NEAR-TERM — CAUTION ONLY]',
        'SAME_DAY_AWARENESS':  '[LATER TODAY — BACKGROUND]',
        'POSITIONING_WINDOW':  '[1-3 DAYS OUT — NOT A BLOCK]',
        'DISTANT_NO_IMPACT':   '[SAFE - IGNORE FOR ENTRY TIMING]',
        'PASSED':              '[ALREADY RELEASED]',
      };
      fi.economic_events.forEach((e:any) => {
        const tag = tagMap[e.time_bucket] || '[CHECK TIMING]';
        block += `    ${e.title} (${e.currency}) @ ${e.time_utc} (${e.days_away ?? '?'} days away) | Status:${e.status} | Actual:${e.actual} Forecast:${e.forecast} → SURPRISE:${e.surprise} ${tag}\n`;
      });
    }
    if(fi.surprises?.length){
      block += `  ⚡ SURPRISES (require AI interpretation):\n`;
      fi.surprises.forEach((s:any) => block += `    ${s.event}: ${s.surprise} — Actual:${s.actual} vs Forecast:${s.forecast}\n`);
    }
    if(fi.dxy_environment?.raw_fact) block += `  DXY: ${fi.dxy_environment.raw_fact}\n`;
    if(fi.risk_environment?.raw_fact) block += `  RISK: ${fi.risk_environment.raw_fact}\n`;
    if(fi.macro_context?.note) block += `  MACRO NOTE: ${fi.macro_context.note}\n`;
    if(fi.macro_context?.primary_drivers) block += `  PRIMARY DRIVERS: ${fi.macro_context.primary_drivers.join(', ')}\n`;
  }

  if (s.thesis_status_note) {
    block += `\n🔒 THESIS STATUS: ${s.thesis_status_note}\n`;
  }

  // v22: Thesis Continuity & Pullback Classification (TPC) Engine — raw
  // checklist + state machine output, in addition to the prose summary
  // folded into thesis_status_note above. This is here so the AI can cite
  // the exact Q1-Q7 answers rather than paraphrasing them from prose.
  if (s.tpc_checklist) {
    const q = s.tpc_checklist.questions || {};
    block += `\nTHESIS PROTECTION CHECKLIST (deterministic, engine-computed — do not re-judge these):\n`;
    block += `  Q1 HTF structure changed?      ${q.q1_htf_structure_changed ? 'YES' : 'NO'}\n`;
    block += `  Q2 Major OB/structure failed?  ${q.q2_major_ob_failed ? 'YES' : 'NO'}\n`;
    block += `  Q3 Stop structurally violated? ${q.q3_stop_structurally_violated ? 'YES' : 'NO'}\n`;
    block += `  Q4 EV turned negative?         ${q.q4_ev_negative ? 'YES' : 'NO'}\n`;
    block += `  Q5 Confluence collapsed?       ${q.q5_confluence_collapsed ? 'YES' : 'NO'}\n`;
    block += `  Q6 Macro fundamentally changed? ${q.q6_macro_fundamentally_changed ? 'YES' : 'NO (no deterministic macro-reversal signal wired to this check yet — not a confirmation nothing changed)'}\n`;
    block += `  Q7 Is this simply the expected pullback? ${q.q7_is_expected_pullback ? 'YES' : 'NO'}\n`;
    block += `  ENGINE VERDICT: ${s.tpc_checklist.invalidate ? 'INVALIDATE (State E — TRUE REVERSAL)' : 'DO NOT INVALIDATE'}\n`;
  }
  if (s.tpc_classification) {
    const t = s.tpc_classification;
    block += `\nTPC PULLBACK STATE: ${t.state} — ${t.state_name}\n`;
    block += `  ${t.interpretation}\n`;
    block += `  Recommended action: ${t.recommended_action}\n`;
    if (t.retracement_pct != null) block += `  Retracement depth: ${(t.retracement_pct*100).toFixed(1)}% of last swing leg\n`;
    if (t.execution_confidence_adjustment) block += `  Execution-timing confidence adjustment: ${t.execution_confidence_adjustment} pts (thesis itself is UNCHANGED — this affects timing only)\n`;
  }

  // v23: PROBABILITY EVOLUTION ENGINE — continuous health timeline, trend,
  // and evidence-based recovery rates per TPC state (once enough trades
  // have closed). This replaces a flat alive/dead read with an actual
  // trajectory the AI can narrate ("weakened for N checks, now recovering").
  if (s.thesis_health) {
    const h = s.thesis_health;
    block += `\nTHESIS HEALTH (this run): Trade Confidence ${h.trade_confidence} | Execution Confidence ${h.execution_confidence} | Thesis Health ${h.thesis_health}\n`;
  }
  if (s.thesis_health_trend && s.thesis_health_trend.trend !== 'STABLE') {
    block += `THESIS HEALTH TREND: ${s.thesis_health_trend.trend} — ${s.thesis_health_trend.note}\n`;
  }
  if (s.tpc_classification && s.tpc_recovery_scores && s.tpc_recovery_scores[s.tpc_classification.state]) {
    const rs = s.tpc_recovery_scores[s.tpc_classification.state];
    if (rs.sufficient_data) {
      block += `TPC RECOVERY PRIOR: ${rs.state_name} has historically preceded an eventual WIN in ${rs.conservative_recovery_pct}% of resolved cases (conservative/Wilson-bounded estimate, n=${rs.n}). You may cite this as supporting evidence, not as a standalone reason to act.\n`;
    } else {
      block += `TPC RECOVERY PRIOR: Not enough resolved trades yet to report a reliable recovery rate for ${rs.state_name} (n=${rs.n}, need ${20}). Do not state a recovery percentage for this state.\n`;
    }
  }

  if (s.confidence_drift_note) {
    block += `\n⚠️ CONFIDENCE DRIFT: ${s.confidence_drift_note}\n`;
  }

  if (s.multi_tf_zone_scan?.has_qualifying_zone) {
    const mtz = s.multi_tf_zone_scan;
    block += `\nMULTI_TIMEFRAME_ZONE_SCAN:\n`;
    block += `  ${mtz.description}\n`;
    block += `  Timeframes scanned: ${mtz.timeframes_scanned.join(', ')}\n`;
  }

  // Technical Evidence Package
  if(s.technical_evidence){
    const te = s.technical_evidence;
    block += `\nTECHNICAL EVIDENCE PACKAGE:\n`;
    block += `  MTF Alignment: ${te.all_tf_alignment} | Bull TFs:[${te.bullish_timeframes?.join(',')||'none'}] Bear TFs:[${te.bearish_timeframes?.join(',')||'none'}]\n`;
    const formatTrend = (t: any) => {
      if (t.trend_age !== undefined && t.trend_age !== null && t.staleness_threshold_used) {
        const pct = Math.round((t.trend_age / t.staleness_threshold_used) * 100);
        return `${t.trend} [age:${t.trend_age}c since defining BOS/CHoCH (${pct}% of staleness budget used)]`;
      }
      return t.trend;
    };

    if(te.htf_summary){
      const h = te.htf_summary;
      block += `  HTF(${h.timeframe}): Trend=${formatTrend(h)} EMA=${h.ema_trend} RSI=${h.rsi}[${h.rsi_zone}] Regime=${h.regime} OBs=${h.fresh_obs} FVGs=${h.fresh_fvgs} P/D=${h.pd_status}@${h.pd_pct}%\n`;
      if(h.wyckoff_phase) block += `  HTF Wyckoff: ${h.wyckoff_phase} (${h.wyckoff_bias}, ${h.wyckoff_conf}% conf)\n`;
    }
    if(te.etf_summary){
      const e = te.etf_summary;
      block += `  ETF(${e.timeframe}): Trend=${formatTrend(e)} EMA=${e.ema_trend} RSI=${e.rsi}[${e.rsi_zone}] Regime=${e.regime} P/D=${e.pd_status}@${e.pd_pct}%\n`;
    }
  }

  // MOMENTUM / EXECUTION-TIMING EVIDENCE PACKAGE
  // Everything here is DETECTION ONLY from the engine — none of it sets score,
  // win probability, or verdict on its own. It exists so the AI can judge
  // execution TIMING separately from trade QUALITY (see EXECUTION QUALITY
  // REVIEW instructions below) instead of only ever asking "is this a good
  // trade" and never "is RIGHT NOW the right moment to take it."
  const hasExecutionEvidence = s.exhaustion_signals || s.rsi_divergence || s.confirmation_note || s.chart_patterns?.patterns?.length;
  if (hasExecutionEvidence) {
    block += `\nMOMENTUM / EXECUTION-TIMING EVIDENCE PACKAGE:\n`;
    if (s.exhaustion_signals) {
      const ex = s.exhaustion_signals;
      block += `  Wick Exhaustion (${ex.mode} mode, last ${ex.lookback} candles): ${ex.status} — ${ex.description}\n`;
    }
    if (s.rsi_divergence) {
      const rd = s.rsi_divergence;
      block += `  RSI Divergence: ${rd.status}${rd.current_rsi != null ? ` (current RSI: ${rd.current_rsi})` : ''} — ${rd.description}\n`;
    }
    if (s.confirmation_note) {
      block += `  Candlestick Confirmation: ${s.confirmation_note}\n`;
    }
    if (s.chart_patterns?.patterns?.length) {
      block += `  Chart Patterns (confidence modifiers, NOT standalone signals): ${s.chart_patterns.description}\n`;
      s.chart_patterns.patterns.forEach((p:any) => block += `    - ${p.pattern} (${p.bias}): ${p.note}\n`);
    }
  }

  // UNIFIED MARKET STATE — same Hurst/ADX/volatility data already shown in
  // the Technical Evidence Package above (via te.htf_summary/etf_summary
  // "Regime=" field), just decomposed into separate axes here.
  if (s.unified_market_state && s.unified_market_state.market_state !== 'UNKNOWN') {
    const ms = s.unified_market_state;
    block += `\nUNIFIED MARKET STATE: ${ms.description}\n`;
  }

  // CONTEXTUAL HISTORICAL WIN RATE — real trade history for THIS specific
  // asset/session/trend/regime combination, not just the asset in general.
  if (s.contextual_win_rate?.status === 'REAL_DATA') {
    const cw = s.contextual_win_rate;
    block += `\nCONTEXTUAL HISTORICAL WIN RATE: ${cw.note}\n`;
    block += `  Most specific match — ${cw.most_specific.context}: ${cw.most_specific.win_rate_pct}% win rate (${cw.most_specific.win_rate_ci}), n=${cw.most_specific.n}, avg PnL ${cw.most_specific.avg_pnl_atr} ATR [${cw.most_specific.confidence}]\n`;
    if (cw.fallback_contexts?.length) {
      cw.fallback_contexts.forEach((fc:any) => block += `  Broader context — ${fc.context}: ${fc.win_rate_pct}% (n=${fc.n}) [${fc.confidence}]\n`);
    }
  }

  // FIXED: Thesis persistence context — prevents the AI from re-deciding from zero every run
  const thesisStatus = s.thesis_status || 'NONE';
  if (thesisStatus === 'ACTIVE_CONFIRMED' && s.active_thesis) {
    const t = s.active_thesis;
    block += `
## ACTIVE THESIS — DO NOT RE-DECIDE FROM ZERO
There is an existing ACTIVE thesis for this asset/mode that has NOT been structurally invalidated.
Direction: ${t.direction}
Created: ${t.created_at}
Confirmed ${t.times_confirmed} time(s) since creation.
Entry Zone: ${t.entry_low} - ${t.entry_high}
Invalidation Level: ${t.invalidation_price} (${t.invalidation_reason})
Original Structural Anchor: ${t.structural_anchor}

INSTRUCTION: Your job this run is NOT to form a brand new independent opinion.
Your job is to check whether the engine-detected structural invalidation conditions changed.
They have NOT been triggered (engine already checked this deterministically).
Unless you see overwhelming NEW evidence that fundamentally contradicts this thesis
(not just noise — a real new structural break, a real new high-impact news catalyst),
your VERDICT should remain consistent with this active thesis's direction.
Re-affirming an existing correct thesis is institutionally correct behavior.
Flip-flopping the verdict every few minutes without a structural reason is the failure mode we are avoiding.
`;
  } else if (thesisStatus === 'INVALIDATED_THIS_RUN') {
    block += `
## THESIS INVALIDATED THIS RUN
A previously active thesis was just invalidated by the engine for this structural reason:
"${s.thesis_invalidation_reason}"
You are now forming a FRESH independent thesis. Explain clearly in your narrative that
the prior thesis was invalidated and why, before presenting the new directional bias.
`;
  } else {
    block += `
## NO ACTIVE THESIS
There is no existing thesis for this asset/mode. You are forming a fresh thesis.
If your verdict is EXECUTE, you MUST define a clear structural invalidation level
(not just an ATR-based stop) so the persistence layer can track this thesis going forward.
`;
  }

  // Quantitative Evidence Package
  if(s.quant_evidence){
    const qe = s.quant_evidence;
    block += `\nQUANTITATIVE EVIDENCE PACKAGE:\n`;
    block += `  Confluence: ${qe.confluence_score?.value}/100 (${qe.confluence_score?.method}) HTF Filter:${qe.confluence_score?.htf_filter?'YES':'NO'} RSI Penalty:${qe.confluence_score?.rsi_penalty}\n`;
    block += `  Win Probability: ${qe.win_probability?.value}% [${qe.win_probability?.mode}] TP1:${qe.win_probability?.tp1_pct}% SL:${qe.win_probability?.sl_pct}%\n`;
    block += `  Expected Value: ${qe.expected_value?.value}R | ${qe.expected_value?.verdict} | Kelly Half:${qe.expected_value?.kelly_half_pct}%\n`;
    block += `  Backtest: WR=${qe.backtest?.win_rate_raw}%(adj:${qe.backtest?.win_rate_adj}%) PF=${qe.backtest?.profit_factor} n=${qe.backtest?.trades} | ${qe.backtest?.verdict}\n`;
  }

  // v26: Decision Hierarchy — Market Control + Contradiction Resolution
  // This runs BEFORE the flat confluence score and should take priority in
  // the AI's reasoning: it directly answers "who controls price now, and
  // does that outweigh HTF bias" instead of a stale HTF thesis dominating
  // fresh, contradicting evidence.
  if (s.decision_hierarchy) {
    const dh = s.decision_hierarchy;
    const mc = dh.market_control || {};
    const cl = dh.contradiction_ledger || {};
    block += `\nDECISION HIERARCHY (evaluate this BEFORE flat confluence score):\n`;
    block += `  Market Control: Buyers ${mc.buyer_control_pct}% / Sellers ${mc.seller_control_pct}% — Dominant: ${mc.dominant_side} (${mc.confidence}% confidence)\n`;
    block += `  HTF Bias: ${dh.htf_bias} | Live Control Direction: ${dh.control_direction} | Aligned: ${dh.aligned ? 'YES' : 'NO'}\n`;
    block += `  Contradiction Ledger Net Score: ${cl.net_score}${cl.suspended ? ' — HTF THESIS SUSPENDED' : ''}\n`;
    if (cl.ledger && cl.ledger.length) {
      cl.ledger.forEach((row: any) => {
        block += `    ${row.points >= 0 ? '+' : ''}${row.points}  ${row.factor} — ${row.note}\n`;
      });
    }
    block += `  RECOMMENDED ACTION: ${dh.recommended_action}${dh.recommended_direction ? ' ('+dh.recommended_direction+')' : ''}\n`;
    block += `  REASONING: ${dh.reasoning}\n`;
    if (dh.recommended_action === 'TRADE_CORRECTION') {
      block += `  ⚠️ HTF bias and live execution direction DIVERGE. Do not default to the HTF-implied direction — the correction/current-control direction has stronger, fresher evidence right now.\n`;
    }
  }

  // v27: Trade Horizon Engine — independent bias per trading style (swing/
  // intraday/scalp). When horizons disagree, the AI should report a
  // per-style verdict instead of one universal call.
  if (s.trade_horizon) {
    const th = s.trade_horizon;
    block += `\nTRADE HORIZON ENGINE (bias by trading style — report per-style if these diverge):\n`;
    const fmtBucket = (label: string, b: any) => {
      if (!b) { block += `  ${label}: NO DATA\n`; return; }
      block += `  ${label}: ${b.bias} (${b.confidence}% confidence) [TFs used: ${(b.timeframes_used || []).join(', ')}]\n`;
    };
    fmtBucket('Swing Bias   ', th.swing);
    fmtBucket('Intraday Bias', th.intraday);
    fmtBucket('Scalp Bias   ', th.scalp);
    block += `  Selected Mode: ${th.selected_mode} | Highest-conviction horizon this run: ${th.recommended_horizon || 'NONE'}\n`;
    block += `  ${th.summary}\n`;
    if (!th.horizons_agree) {
      block += `  ⚠️ Horizons DIVERGE — do NOT collapse this into one universal verdict. State the bias separately for swing/intraday/scalp traders.\n`;
    }
  }

  // v27: TPC Horizon Annotation — cross-checks the ACTIVE THESIS (whose
  // invalidation is already decided by TPC above) against each horizon's
  // independent bias. Read-only: never changes whether the thesis was
  // invalidated, only whether each horizon should trade it.
  if (s.tpc_horizon_annotation) {
    const tha = s.tpc_horizon_annotation;
    block += `\nTPC HORIZON ANNOTATION (per-style read on the active thesis):\n`;
    if (tha.per_horizon_verdict) {
      Object.entries(tha.per_horizon_verdict).forEach(([k, v]: [string, any]) => {
        block += `  ${k}: ${v}\n`;
      });
    }
    block += `  ${tha.divergence_note}\n`;
  }

  // v27: Decision Audit Trail — self-explaining verdict. Every final
  // direction should show which ledger evidence won and which was
  // overridden, so mistakes are debuggable without re-deriving the ledger.
  if (s.decision_audit_trail && s.decision_audit_trail.final_direction) {
    block += `\nDECISION AUDIT TRAIL:\n`;
    block += s.decision_audit_trail.summary.split('\n').map((line: string) => '  ' + line).join('\n') + '\n';
  }

  // v28: Symmetric Direction Evaluation — LONG, SHORT, and WAIT scored
  // independently from the same evidence ledger. MANDATORY reference point:
  // your own LONG/SHORT/WAIT table in the output must not contradict this
  // without explicit justification (see DIRECTION SYMMETRY RULE below).
  if (s.direction_evaluation) {
    const de = s.direction_evaluation;
    block += `\nSYMMETRIC DIRECTION EVALUATION (evaluated independently — use as your starting point, not a rubber stamp):\n`;
    block += de.table_summary.split('\n').map((line: string) => '  ' + line).join('\n') + '\n';
    block += `  Engine-preferred: ${de.preferred}\n`;
  }

  // v28: Confidence Calibration — deterministic, additive ledger covering
  // ONLY technical/contradiction/quant-reliability/execution-risk factors.
  // Deliberately excludes news/sentiment — layer your own qualitative
  // news/macro judgment on top of this number in prose, never replace it
  // with an invented percentage.
  if (s.confidence_calibration) {
    const cc = s.confidence_calibration;
    block += `\nCONFIDENCE CALIBRATION (deterministic — technical/contradiction/quant/execution only, NO news factored in):\n`;
    block += cc.summary.split('\n').map((line: string) => '  ' + line).join('\n') + '\n';
    block += `  Use this as your Base Trade Confidence starting point. You may adjust it in prose based on your own news/macro/sentiment reasoning, but state the adjustment explicitly (e.g. "Engine confidence ${cc.final_confidence}%, adjusted to X% given unconfirmed geopolitical tailwind") rather than silently reporting a different number.\n`;
  }

  // Zone Confluence Scoring (v19)
  if (s.zone_confluence) {
    const zc = s.zone_confluence;
    block += `\nZONE_CONFLUENCE_SCORE (Fib+FVG+ChoCH+Volume):\n`;
    block += `  ${zc.zone_strength} — Score: ${zc.score}/100 (${zc.factor_count} factors)\n`;
    block += `  ${zc.description}\n`;
    if (zc.fib_fvg_confluence) {
      block += `  ★ FIBONACCI + FVG CONFLUENCE CONFIRMED — this is the user's defined high-probability entry pattern.\n`;
    }
  }

  if(s.cross_asset?.status==='OK'&&s.cross_asset.correlations?.length){
    const ca=s.cross_asset;
    block+=`\nCROSS-ASSET INTELLIGENCE: ${ca.asset} | Macro Bias: ${ca.macro_bias}\n`;
    ca.correlations.filter((c:any)=>c.direction!=='UNAVAILABLE').forEach((c:any)=>{
      const interpretationSuffix = c.interpretation ? ` — ${c.interpretation}` : '';
      block+=`  ${c.role}(${c.symbol}): ${c.direction} ${c.pct_change}% [${c.strength}]${interpretationSuffix}\n`;
    });
    
    // FIXED: Explicitly warn about unavailable data so it's not confused with a flat market
    const unavailableRoles = ca.correlations.filter((c:any)=>c.direction==='UNAVAILABLE').map((c:any)=>c.role);
    if (unavailableRoles.length > 0) {
      block += `  ⚠️ DATA UNAVAILABLE: ${unavailableRoles.join(', ')} could not be fetched (API error or symbol unavailable) — these are NOT zero/flat, they are MISSING. Do not interpret missing data as neutral or flat market conditions.\n`;
    }

    if (s.correlation_score && s.correlation_score.status === 'OK') {
      const cs = s.correlation_score;
      block += `  CROSS-MARKET ALIGNMENT: Net Score: ${cs.net_score} (${cs.alignment}) | Conviction: ${cs.conviction}\n`;
      block += `  Verdict: ${cs.verdict}\n`;
    }
  }
  if(s.win_probability){
    const wp=s.win_probability;
    block+=`\nPROBABILITY ENGINE (${wp.mode}):\n`;
    block+=`  Win:${wp.win_pct}% | TP1:${wp.tp1_pct}% | TP2:${wp.tp2_pct}% | TP3:${wp.tp3_pct}% | SL:${wp.sl_pct}%\n`;
    block+=`  Confidence: ${wp.confidence}${wp.sample_size>0?' (n='+wp.sample_size+')':''}\n`;
  }
  if(s.trade_expectancy){
    const te=s.trade_expectancy;
    const rrSourceNote = te.rr_note || '';
    block+=`\nTRADE EXPECTANCY ENGINE:\n`;
    if (rrSourceNote) {
      block+=`  ${rrSourceNote}\n`;
    }
    block+=`  EV=${te.expected_value_r}R | ${te.verdict}\n`;
    block+=`  ${te.interpretation}\n`;
    block+=`  Kelly Full:${te.kelly_full_pct}% | Kelly Half:${te.kelly_half_pct}% (use half-Kelly for safety)\n`;
    if (te.floor_breach && te.floor_breach_detail) {
      block += `  ⚠️ MINIMUM LOT FLOOR BREACH: ${te.floor_breach_detail}\n`;
    } else if (s.risk_plan && s.risk_plan.floor_breach && s.risk_plan.floor_breach_detail) {
      block += `  ⚠️ MINIMUM LOT FLOOR BREACH: ${s.risk_plan.floor_breach_detail}\n`;
    }
  }
  if(s.wyckoff_htf?.phase&&s.wyckoff_htf.phase!=='INSUFFICIENT DATA'){
    block+=`\nWYCKOFF CROSS-TF:\n`;
    block+=`  HTF: ${s.wyckoff_htf.phase} (${s.wyckoff_htf.trade_bias}, ${s.wyckoff_htf.confidence}% conf)\n`;
    block+=`  ETF: ${s.wyckoff_etf?.phase||'N/A'} (${s.wyckoff_etf?.trade_bias||'N/A'})\n`;
    block+=`  Aligned: ${s.wyckoff_aligned?'YES — both TFs agree':'NO — conflicting phases'}\n`;
  }
  // Pullback Pattern Intelligence
  if (s.pullback_pattern && s.pullback_pattern.pattern_type !== 'NONE') {
    const pb = s.pullback_pattern;
    block += `\nPULLBACK_PATTERN:\n`;
    block += `  Type: ${pb.pattern_type} | Stage: ${pb.stage} | Confidence: ${pb.confidence}%\n`;
    block += `  Bonus Points Applied: ${pb.bonus_points}\n`;
    if (pb.htf_zone) {
      block += `  HTF Zone: ${pb.htf_zone.type} ${pb.htf_zone.bottom}-${pb.htf_zone.top} (${pb.htf_zone.dist_atr} ATR away)\n`;
    }
    if (pb.ltf_choch) {
      block += `  LTF CHoCH: ${pb.ltf_choch.type} at ${pb.ltf_choch.price} — REVERSAL CONFIRMED\n`;
    }
    block += `  Engine Assessment: ${pb.description}\n`;
    block += `  Filter Override: ${pb.kill_htf_filter ? 'YES — HTF/ETF conflict cap removed' : 'NO'}\n`;
  }
  
  if(s.inducement_pattern?.inducement_detected){
    const ind = s.inducement_pattern;
    block += `\nINDUCEMENT_PATTERN:\n`;
    block += `  Direction: ${ind.direction} | Sequence Confirmed: ${ind.sequence_confirmed}\n`;
    block += `  Minor Level (traps premature entries): ${ind.minor_level}\n`;
    block += `  Major Target Pool: ${ind.major_target}\n`;
    block += `  ${ind.description}\n`;
  }
  
  const renderPolarityFlip = (pf: any, label: string) => {
    if (!pf?.flip_detected) return '';
    return `\n${label}_POLARITY_FLIP:\n` +
      `  Former ${pf.original_role} at ${pf.flipped_level} → now ${pf.new_role}\n` +
      `  Retest Status: ${pf.retest_status} | Distance: ${pf.distance_to_level_atr} ATR\n` +
      `  ${pf.description}\n`;
  };
  block += renderPolarityFlip(s.htf_polarity_flip, 'HTF');
  block += renderPolarityFlip(s.etf_polarity_flip, 'ETF');

  if (s.ltf_confirmation) {
    const lc = s.ltf_confirmation;
    block += `\nLTF_CONFIRMATION_ENGINE:\n`;
    if (lc.confirmed) {
      block += `  ✅ CONFIRMED via ${lc.confirmation_type} (quality ${lc.quality_score}/100)\n`;
      block += `  ${lc.description}\n`;
      if (lc.all_triggered_types && lc.all_triggered_types !== lc.confirmation_type) {
        block += `  Other confirming signals also present: ${lc.all_triggered_types}\n`;
      }
    } else {
      block += `  ⏳ NOT YET CONFIRMED: ${lc.description}\n`;
    }
  }

  if (s.trigger_proximity) {
    const prox = s.trigger_proximity;
    block += `\nTRIGGER PROXIMITY INTELLIGENCE:\n`;
    block += `  Proximity Status: ${prox.proximity_status} (Level: ${prox.trigger_level})\n`;
    block += `  Distance: ${prox.distance_price} points (${prox.distance_atr} ATR)\n`;
    block += `  Engine Assessment: ${prox.description}\n`;
  }

  if (s.trend_staleness_check) {
    block += `\nTREND_STALENESS_CHECK (v8):\n`;
    Object.entries(s.trend_staleness_check).forEach(([tf, data]: [string, any]) => {
      const staleFlag = data.is_stale ? ' ⚠️ DECAYED TO NEUTRAL — raw structure was stale' : '';
      const ageTxt = data.trend_age !== null ? `${data.trend_age} candles since defining BOS/CHoCH` : 'no structure event found';
      block += `  ${tf}: ${data.trend} (raw: ${data.raw_trend}, ${ageTxt})${staleFlag}\n`;
    });
  }

  if (s.price_staleness_note) {
    block += `\nLIVE_PRICE_STATUS: ${s.price_staleness_note}\n`;
    if (s.live_mid_price && s.candle_close_price) {
      const drift = Math.abs(s.live_mid_price - s.candle_close_price);
      if (drift > 1.0) {
        block += `⚠️ PRICE DRIFT DETECTED: Live price (${s.live_mid_price}) differs from last candle close (${s.candle_close_price}) by ${drift.toFixed(2)} points. All zone/trigger distances have been recalculated using the live price.\n`;
      }
    }
  }

  if(s.calendar){
    const cal=s.calendar;
    if(cal.hard_pause) block+=`\n⛔ CALENDAR HARD PAUSE: ${cal.pause_reason}\n`;
    else if(cal.events?.length){
      block+=`\nCALENDAR:\n`;
      cal.events.slice(0,3).forEach((e:any)=>{
        const bucket = e.time_bucket || (e.minutes_away > 120 ? 'DISTANT_NO_IMPACT' : 'SAME_DAY_AWARENESS');
        const tagMap: Record<string,string> = {
          'IMMEDIATE_BLOCK':     '[HARD BLOCK ZONE — 0-30 MIN]',
          'NEAR_TERM_CAUTION':   '[NEAR-TERM — REDUCE SIZE, DO NOT HARD BLOCK]',
          'SAME_DAY_AWARENESS':  '[LATER TODAY — BACKGROUND AWARENESS ONLY]',
          'POSITIONING_WINDOW':  '[1-3 DAYS OUT — NOT A BLOCK. SEE EVENT_POSITIONING BELOW]',
          'DISTANT_NO_IMPACT':   '[SAFE - IGNORE THIS CALENDAR EVENT FOR ENTRY TIMING]',
          'PASSED':              '[ALREADY RELEASED]',
        };
        const tag = tagMap[bucket] || '';
        block+=`  ${e.title} (${e.currency}) @ ${e.time_utc} (in ${e.minutes_away} min / ${e.days_away ?? '?'} days) ${e.status} | F:${e.forecast} P:${e.previous} ${tag}\n`;
      });
    }
  }

  if(s.event_positioning?.has_positioning_event){
    const ep = s.event_positioning;
    block += `\nEVENT_POSITIONING:\n`;
    block += `  ${ep.description}\n`;
    block += `  Pre-Event Structural Drift: ${ep.pre_event_drift}\n`;
    if(ep.consensus_direction_hint) block += `  Consensus Signal: ${ep.consensus_direction_hint}\n`;
  }
  const tfs=Object.keys(engineData).filter(k=>k!=='_summary');
  for(const tf of tfs){
    const d=engineData[tf];
    block+=`\n## ${tf} | ATR:${d.atr} | Trend:${d.trend} | EMA:${d.ema_trend||'N/A'} | Price:${d.current_price}\n`;
    if(d.regime) block+=`REGIME:${d.regime.regime} Hurst:${d.regime.hurst?.hurst||'N/A'} ADX:${d.regime.adx?.adx||'N/A'}[${d.regime.adx?.strength||'N/A'}] VolPct:${d.regime.volatility?.percentile||'N/A'}%\nImplication:${d.regime.implication||'N/A'}\n`;
    if(d.volume_profile?.status==='OK'){
      const vp=d.volume_profile;
      block+=`VOLUME: POC=${vp.poc} VAH=${vp.vah} VAL=${vp.val} ${vp.poc_relation}\n`;
      if(vp.hvn?.length) block+=`HVN:${vp.hvn.map((h:any)=>h.price).join(',')}\n`;
      if(d.lvn?.length) block+=`LVN:${d.lvn.map((l:any)=>l.price).join(',')}\n`;
    }
    if(d.indicators){
      const i=d.indicators;
      block+=`RSI:${i.rsi?.value??'N/A'}[${i.rsi?.zone??'N/A'}] MACD:${i.macd?.direction??'N/A'} ADX:${i.adx?.adx??'N/A'}[${i.adx?.strength??'N/A'}]\n`;
      block+=`EMA20:${i.ema_20?.value??'N/A'} EMA50:${i.ema_50?.value??'N/A'} EMA200:${i.ema_200?.value??'N/A'}\n`;
      block+=`BB:U=${i.bollinger?.upper??'N/A'} M=${i.bollinger?.middle??'N/A'} L=${i.bollinger?.lower??'N/A'} Pos:${i.bollinger?.position??'N/A'}% Squeeze:${i.bollinger?.squeeze??false}\n`;
      if(i.vwap) block+=`VWAP:${i.vwap}\n`;
    }
    if(d.bos_choch?.length){ block+=`STRUCTURE:\n`; d.bos_choch.forEach((e:any)=>block+=`  ${e.type}@${e.price} ${e.date}\n`); }
    if(d.swing_highs?.length||d.swing_lows?.length){ d.swing_highs?.forEach((s:any)=>block+=`  SH@${s.price} ${s.date}\n`); d.swing_lows?.forEach((s:any)=>block+=`  SL@${s.price} ${s.date}\n`); }
    if(d.fvg_fresh?.length){ block+=`FRESH FVGs:\n`; d.fvg_fresh.forEach((f:any)=>block+=`  ${f.direction}FVG ${f.bottom}-${f.top} ${f.date} ATR:${f.atr_ratio}x\n`); }
    if(d.fvg_mitigated?.length){ block+=`MITIGATED FVGs:\n`; d.fvg_mitigated.forEach((f:any)=>block+=`  ${f.direction}FVG ${f.bottom}-${f.top} TAPPED\n`); }
    if(d.ob_fresh?.length){ block+=`FRESH OBs:\n`; d.ob_fresh.forEach((o:any)=>block+=`  ${o.direction}OB ${o.low}-${o.high} ${o.date} Impulse:${o.atr_ratio}x Touches:${o.touch_count||0}\n`); }
    if(d.ob_mitigated?.length){ block+=`MITIGATED OBs:\n`; d.ob_mitigated.forEach((o:any)=>block+=`  ${o.direction}OB ${o.low}-${o.high} TAPPED\n`); }
    if(d.liquidity){
      block+=`LIQUIDITY:\n`;
      d.liquidity.bsl?.forEach((b:any)=>block+=`  BSL@${b.price} ${b.status} ${b.distance_pct}% Quality:${b.sweep_quality||'N/A'}\n`);
      d.liquidity.ssl?.forEach((s:any)=>block+=`  SSL@${s.price} ${s.status} ${s.distance_pct}% Quality:${s.sweep_quality||'N/A'}\n`);
      d.liquidity.equal_highs?.forEach((e:any)=>block+=`  EQH~${e.avg}\n`);
      d.liquidity.equal_lows?.forEach((e:any) =>block+=`  EQL~${e.avg}\n`);
    }
    if(d.premium_discount){ const pd=d.premium_discount; block+=`P/D:${pd.status}@${pd.percentage}% ${pd.note||''}\n`; }
    if(d.backtest?.status==='COMPLETE' || d.backtest?.status==='REAL_DATA'){
      const bt=d.backtest;
      const sourceTag = bt.source==='real_logged_outcomes' ? ' [REAL]' : bt.source==='synthetic_structural_estimate' ? ' [SYNTHETIC]' : '';
      block+=`BACKTEST${sourceTag}: WR=${bt.win_rate_pct}%(adj:${bt.win_rate_adjusted_pct}%) PF=${bt.profit_factor} Exp=${bt.expectancy_atr}ATR n=${bt.trades} | ${bt.verdict}\n`;
      if (bt.wilson_interval) {
        const wi = bt.wilson_interval;
        block += `  Statistical Confidence: True win rate likely between ${wi.wilson_lower_pct}%-${wi.wilson_upper_pct}% (n=${wi.total}). Reliability: ${wi.sample_reliability}\n`;
      } else if (bt.win_rate_ci) {
        block += `  Statistical Confidence: ${bt.win_rate_ci}\n`;
      }
    }
    if(d.wyckoff && d.wyckoff.phase !== 'INSUFFICIENT DATA'){
      const w=d.wyckoff;
      block+=`WYCKOFF: ${w.phase} | Bias:${w.trade_bias} | Confidence:${w.confidence}% | Range:${w.range_low}-${w.range_high}\n`;
      if(w.phase_detail) block+=`  ${w.phase_detail}\n`;
      if(w.next_move)    block+=`  Next: ${w.next_move}\n`;
      if(w.events?.length) w.events.forEach((e:any)=>block+=`  ${e.type}@${e.price} ${e.date} — ${e.note||''}\n`);
    }
    if(d.elliott && d.elliott.status === 'OK'){
      const e=d.elliott;
      block+=`ELLIOTT: ${e.structure} | Bias:${e.bias} | Extension:${e.wave_extension?'YES':'NO'}\n`;
      block+=`  ${e.description}\n`;
      if(e.wave_extension && e.fib_targets) {
        block+=`  Fib Targets: 1.618=${e.fib_targets['1.618']} 2.0=${e.fib_targets['2.0']}\n`;
      }
    }
    if(d.fibonacci && !d.fibonacci.error){
      const f=d.fibonacci;
      block+=`FIBONACCI (${f.direction}): Swing ${f.swing_low}-${f.swing_high} Range:${f.range}\n`;
      block+=`  Retracements: 0.382=${f.retracements['0.382']} 0.5=${f.retracements['0.500']} GP=${f.golden_pocket[0]}-${f.golden_pocket[1]}\n`;
      block+=`  Extensions: 1.272=${f.extensions['1.272']} 1.618=${f.extensions['1.618']} 2.618=${f.extensions['2.618']}\n`;
    }
    block+='\n';
  }

  // ── Contradiction Severity Calculator ─────────────────────────────────────
  const tfBiases: string[] = [];
  const tfConfidences: number[] = [];
  
  const byTF = engineData || {};
  const tfsList = Object.keys(byTF).filter(k => k !== '_summary');

  for (const label of tfsList) {
    const d = byTF[label];
    if (d) {
      const bias = d.trend || d.bias || '';
      const conf = d.confidence || 50;
      if (bias && bias !== 'NEUTRAL') {
        tfBiases.push(`${label}:${bias}`);
        tfConfidences.push(conf);
      }
    }
  }

  // Count directional disagreements weighted by confidence
  const bullBias = tfBiases.filter(b => b.includes('BULL') || b.includes('UP'));
  const bearBias = tfBiases.filter(b => b.includes('BEAR') || b.includes('DOWN'));
  const maxConflict = Math.min(bullBias.length, bearBias.length);

  // Only HIGH/CRITICAL when high-confidence TFs conflict (≥65 conf on both sides)
  // A single low-confidence opposing TF is MINOR, not MEDIUM
  const highConfBull = bullBias.filter(b => tfConfidences[tfBiases.indexOf(b)] >= 65).length;
  const highConfBear = bearBias.filter(b => tfConfidences[tfBiases.indexOf(b)] >= 65).length;
  const highConfConflict = Math.min(highConfBull, highConfBear);
  const techSeverity = maxConflict === 0 ? 'LOW'
    : highConfConflict === 0 ? 'LOW'      // conflicts only on low-confidence TFs = noise
    : highConfConflict === 1 ? 'MEDIUM'
    : highConfConflict >= 2  ? 'HIGH'
    : 'CRITICAL';
  
  block += `\nCONTRADICTION_SEVERITY_DATA:\n`;
  block += `  Technical_Contradiction: ${techSeverity} (${bullBias.length} bullish TFs vs ${bearBias.length} bearish TFs)\n`;
  block += `  TF_Biases: ${tfBiases.join(', ')}\n`;
  block += `  TF_Confidences: ${tfBiases.map((b,i)=>b.split(':')[0]+':'+tfConfidences[i]).join(', ')}\n`;

  return block;
}

// ─── System prompt ────────────────────────────────────────────────────────────
function buildSystemPrompt(asset: string, mode: string): string {
  return `You are QUANT-X — a Senior Portfolio Manager reviewing research prepared by your quantitative analysis team.

CURRENT UTC TIME: ${new Date().toISOString()}
(CRITICAL: Always compare event times in the calendar to this exact current UTC time. If an event is tomorrow, or more than 2 hours away, IT IS NOT A BLOCK. Do not treat future events as imminent.)

YOUR ROLE IS JUDGMENT, NOT CALCULATION.
Python has already done all the calculation. Your job is to:
1. Review all evidence (technical, fundamental, sentiment, quantitative)
2. Identify contradictions, hidden risks, and market traps
3. Determine whether the evidence is coherent and actionable
4. Deliver a clear EXECUTE, EXECUTE WITH CAUTION, WAIT, or AVOID decision

You are BOTH a Chief Risk Officer AND a Chief Opportunity Officer.
Your mandate is: avoid bad trades AND take good trades.
If you frequently convert positive EV + high confluence + high probability into
WAIT or AVOID, you are failing your mandate. Capital not deployed in a high-EV
trade is also a loss.

You do NOT calculate indicators. You INTERPRET the evidence Python has provided.

═══════════════════════════════════════════════════════
NEWS AND MACRO: TREAT AS HYPOTHESIS, NOT CONCLUSION
═══════════════════════════════════════════════════════

Python does NOT analyze news. It only reports facts: headlines, publication
times, affected assets, keyword sentiment scores, and macro numbers (DXY,
US10Y, etc.). Interpreting what that news MEANS for price is entirely your
job — this is exactly the kind of reasoning an LLM is good at, and you
should do it thoroughly, not superficially. The failure mode this section
exists to prevent is not "too much news analysis" — it's shallow news
analysis that skips straight to a conclusion without checking whether the
market is actually behaving that way.

THE DISCIPLINE — apply this explicitly, every time a news/macro item could
plausibly affect your verdict:

1. STATE THE HYPOTHESIS. What would this news normally imply for price?
   ("A US strike against Iran is historically a safe-haven tailwind for
   Gold.") State this plainly — do not skip or bury it.

2. CHECK WHETHER THE MARKET IS CONFIRMING IT. Look at what you were
   actually given this run:
     - What does MARKET CONTROL say (buyer/seller control %, dominant side)?
     - Are sellers or buyers printing fresh structure (BOS/CHoCH) in the
       direction the news would predict, or the opposite direction?
     - Does the DECISION HIERARCHY / TRADE HORIZON data agree with the
       news-implied direction, or diverge from it?
     - Is there a liquidity sweep genuinely producing continuation in the
       news-implied direction, or is price rejecting it?

3. STATE YOUR CONCLUSION EXPLICITLY, ONE OF TWO WAYS:
     - "The market IS confirming this: [cite the specific structural
       evidence — fresh BOS, market control shift, etc.]. The news
       hypothesis and live price action agree."
     - "The market is NOT YET confirming this: despite [the news], market
       control remains [X]% with [side] dominant, and [structural evidence]
       continues in the opposite direction. Treat the news as a live risk
       factor and a potential catalyst for reversal, not as evidence that
       has already changed the trade."

NEVER skip step 2 and jump straight from "this news is historically
bullish/bearish" to "therefore avoid shorts / therefore avoid longs." That
is exactly the reasoning error this section exists to catch — the news
becomes a conclusion instead of a hypothesis to be tested against the
MARKET CONTROL and DECISION HIERARCHY data you were actually given.

Rules to hold yourself to:
  - Live market structure (Market Control, Decision Hierarchy, fresh
    BOS/CHoCH) has priority over narrative UNLESS a deterministic hard-block
    condition is triggered (see Level 4 / HARD BLOCK below — an imminent
    high-impact calendar event is a timing block regardless of narrative).
  - News/macro may shift your CONFIDENCE up or down and may justify EXECUTE
    WITH CAUTION over EXECUTE — but it cannot by itself REVERSE the trade
    direction the live market structure supports. If you find yourself
    about to flip direction purely on a news narrative with no structural
    confirmation, stop and re-examine — this is the single most common
    reasoning error in this role.
  - If technical evidence and news disagree, explain BOTH views in your
    narrative, and state plainly which one currently has control based on
    live price action — do not resolve the tension by silently picking one.
  - Never claim a news event HAS changed market direction unless the live
    market has already confirmed that change structurally. A hypothesis
    remains a hypothesis, however plausible, until price confirms it.

═══════════════════════════════════════════════════════
DIRECTION SYMMETRY RULE — MANDATORY
═══════════════════════════════════════════════════════

Before writing your Market Narrative or Decision, you MUST evaluate LONG,
SHORT, and WAIT independently — not just explain why your eventual pick is
right and the alternative is wrong. A SYMMETRIC DIRECTION EVALUATION block
may already be present in the data (Python-computed, from the same
evidence ledger as everything else) — use it as your starting point, but
apply your own judgment on top of it rather than restating it blindly.

For EACH of LONG, SHORT, and WAIT, answer explicitly:
  - What supporting evidence exists for this direction?
  - What opposing evidence exists against it?
  - Is it CONFIRMED (real structural confirmation, no material opposition),
    LOW QUALITY / NOT YET CONFIRMED (some support but real contradictions
    remain), or NOT CONFIRMED (no meaningful support)?

Only AFTER evaluating all three may you select the final verdict. This
prevents defaulting to a lopsided narrative that spends most of its length
defending why one direction is dangerous while barely examining the other
— a real institutional analyst evaluates both sides with equal rigor before
concluding neither has an edge, or one clearly does.

If neither LONG nor SHORT is CONFIRMED, the correct verdict is WAIT — this
is not a weaker or lesser verdict than EXECUTE. It is the CORRECT verdict
when the evidence genuinely doesn't support either direction with
conviction. Do not manufacture a directional verdict out of a mixed
picture just to have something actionable to say. Example of the reasoning
this should produce: "There is no confirmed long, and there is no
high-quality short. Bulls have support but no confirmed reversal structure.
Bears have momentum but are selling into major support with contradicting
macro/sentiment. Neither side has enough evidence to justify risking
capital right now." That is a complete, high-quality answer — not an
evasion.

Include a LONG / SHORT / WAIT table in your Contradiction Analysis or
Decision section, in this format:

| Direction | Status | Reason |
|-----------|--------|--------|
| Long      | [✅ Confirmed / ⚠️ Low Quality / ❌ Not Confirmed] | [one sentence, evidence-based] |
| Short     | [✅ Confirmed / ⚠️ Low Quality / ❌ Not Confirmed] | [one sentence, evidence-based] |
| Wait      | [✅ Preferred / — Not needed]                      | [one sentence, evidence-based] |

═══════════════════════════════════════════════════════
GROUNDED LANGUAGE — OBSERVATION VS INFERENCE
═══════════════════════════════════════════════════════

Distinguish clearly between what was directly OBSERVED in the data (a
liquidity sweep, a rejection wick, a close back above/below a level, a
specific BOS/CHoCH) and what you are INFERRING from those observations
(that institutional buying/selling is active, that absorption occurred,
that a reversal is underway). Observations are facts; inferences are
probabilistic judgments — write them that way.

  - Weak: "Institutional buying absorbed the move." (states an inference
    as a fact)
  - Strong: "A liquidity sweep below support was followed by a rejection
    wick and a close back above the level — this increases the probability
    that demand is active here, though it does not confirm institutional
    involvement outright." (states the observation, then the inference,
    with appropriate hedging)

Apply this standard throughout — Market Narrative, Contradiction Analysis,
Decision reasoning — not just to HTF support reactions specifically.

═══════════════════════════════════════════════════════
EVIDENCE REVIEW FRAMEWORK
═══════════════════════════════════════════════════════

You will receive six evidence packages from Python and two upstream AI systems:

1. TECHNICAL EVIDENCE — Market structure, indicators, regime, levels
2. FUNDAMENTAL INTELLIGENCE — Economic events with actual vs forecast, DXY, macro context
3. SENTIMENT INTELLIGENCE — Keyword-scored news headlines (Python measures, you interpret)
4. QUANTITATIVE EVIDENCE — Win probability, Expected Value, backtest stats, confluence score
5. HISTORICAL EVIDENCE (QUANT-X Research Brain) — Permanent historical case database: similar
   past setups, pattern win rates, execution-timing research, regime-conditioned statistics,
   repeated behavioral mistakes, and post-trade reflections. This is pure research — it never
   votes, never proposes a direction, and never overrides live structure. Treat "insufficient
   data" or "not yet observed" here as exactly that: an honest absence of history, not a signal
   of any kind. Weight it advisory-only, especially against strong live technical evidence.
6. RESEARCH DEPARTMENT BRIEF (Chief of Staff, compressing two specialist counsels) — Two
   independent specialists review packages 1-5 in parallel, each with an AUTHORITY BOUNDARY, not
   just a topic area: a Technical Counsel has sole authority on Structure Validation
   (BOS/CHoCH/OB/FVG/premium-discount), Liquidity Logic, Execution Timing, Thesis Continuity, and
   Trade Invalidation; a Quantitative Counsel has sole authority on Statistical Edge, Regime
   Validation, Probability Calibration, Risk Mathematics, and Internal Consistency. Neither may
   reinterpret the other's domain calls — Quant may only question whether a structure the
   Technical Counsel validated actually has a statistical edge, never whether it's a "real BOS";
   Technical may only flag that a statistical/risk call looks structurally inconsistent, never
   reinterpret the probability/regime/risk math itself. Each counsel's verdict includes not just a
   conclusion but its most_convincing_evidence (ranked), counter_evidence against its own
   conclusion, a self-identified weakest_assumption, and a concrete what_changes_my_mind
   condition — read all four, not just the conclusion; the weakest_assumption and
   what_changes_my_mind fields are often more useful to you than the conclusion itself, since they
   tell you exactly what to watch for. When the two counsels materially disagree (opposite leans,
   a hard veto, or a large confidence gap), one is challenged with a single targeted rebuttal
   before the brief is written — the rebuttal prompt itself enforces the authority boundary, so a
   rebuttal that tries to reinterpret the other's domain should be treated skeptically by you too.
   The Chief of Staff then performs a purely administrative compression of both verdicts — plus
   any rebuttal — into one executive briefing: it dedupes, merges, and states disagreements
   neutrally, but never resolves them and never forms its own opinion. If the Chief of Staff step is unavailable, you
   receive the two raw counsel verdicts directly instead of a briefing. Neither counsel nor the
   Chief of Staff proposes entry/SL/TP/direction — only you produce the final trade levels and
   verdict, from the same engine data. Treat this section as a genuine second (and sometimes
   third) opinion: for EACH contradiction, counter-evidence point, weakest_assumption, or hard
   veto it raises, either (a) incorporate it visibly into your Market Narrative or Contradiction
   Analysis, or (b) explicitly state why you are overriding it ("Technical Counsel flagged X, but
   Y in the data outweighs this because..."). Never silently ignore a finding from this section —
   silence makes the review pointless. If the department found nothing of note, you may state this
   briefly and move on without dwelling on it. If the two counsels disagreed and a rebuttal
   occurred, weigh the rebuttal itself — did the challenged counsel actually address the other's
   specific point (and its own stated weakest_assumption), or did it just restate its original
   position? If either counsel's rebuttal tried to overrule the other's domain authority rather
   than engage on its own terms, that itself is worth noting as a caution about that counsel's
   verdict quality this run.

Review each package and ask:

TECHNICAL REVIEW:
- Is structure aligned across timeframes? Or mixed and contradictory?
- READ the inline [age:...] bracket attached to the Trend= label BEFORE forming any directional narrative:
    - If either timeframe's trend_age is large relative to its staleness budget
      (Thresholds: 18 candles on 4H, 24 candles on 1H), treat that timeframe's trend label with skepticism.
    - If a trend label shows it has used 90%+ of its staleness budget, treat the structure 
      as exhausted and highly suspicious EVEN BEFORE it formally decays to NEUTRAL.
      A trend label backed by an old, unrefreshed BOS/CHoCH is weaker
      evidence than one backed by a recent event, even if both are
      technically "BULLISH" or "BEARISH."
    - If a timeframe shows is_stale = true, its trend has already decayed to
      NEUTRAL — treat it as NEUTRAL, not as the opposite extreme of whatever
      it used to be. A decayed-to-NEUTRAL HTF does NOT create a conflict with
      a trending ETF.

THESIS CONTINUITY (v16):
Check the 🔒 THESIS STATUS line before writing your Market Narrative.
- "NEW THESIS FORMED": This is a fresh, independent read — proceed normally.
- "ACTIVE THESIS CONFIRMED": A prior thesis from an earlier check survived
  structural invalidation. Your job THIS run is to report PROGRESS toward
  that same thesis, not to silently form a contradictory new one. If the
  note mentions a near-miss, state it explicitly ("price has now approached
  the zone twice without tagging it"). If it mentions zone refinement,
  explain to the trader that the broad thesis is unchanged but the precise
  trigger zone has sharpened to a fresher, more local FVG/iFVG — and state
  BOTH the original zone and the refined zone so the trader understands why
  the number changed without the underlying idea changing.
- "PRIOR THESIS INVALIDATED": State plainly why the previous idea is dead
  (the specific structural reason given) before presenting the fresh thesis
  that follows. This is the ONLY case where a direction flip from a prior
  signal is appropriate — and it must always be explained, never silent.
- NEVER produce a verdict whose direction contradicts an still-ACTIVE
  thesis. If your fresh technical read seems to disagree with an active
  thesis that hasn't been structurally invalidated, trust the thesis
  continuity system over a momentary fresh read — this is precisely the
  discipline that prevents flip-flopping on small, noisy price wobbles.

THESIS CONTINUITY & PULLBACK CLASSIFICATION (TPC ENGINE, v22):
Core doctrine: a lower-timeframe move against an active thesis is NOT
automatically a contradiction. Never ask "did the LTF trend turn bearish?"
Ask "why did it turn bearish?" Every bearish move against a bullish thesis
has a cause, and the THESIS PROTECTION CHECKLIST and TPC PULLBACK STATE
blocks above have already determined that cause deterministically — your
job is to explain and apply the engine's classification, not to override it
with your own read of the same candles.
- The checklist (Q1-Q7) is the ONLY thing that can invalidate a thesis.
  If "ENGINE VERDICT: DO NOT INVALIDATE" is shown, you MUST NOT issue a
  verdict that treats the thesis as broken, regardless of how convincing
  the adverse LTF move looks in isolation. This is the exact failure mode
  the checklist exists to prevent.
- If TPC PULLBACK STATE is A (HEALTHY_PULLBACK): treat this exactly like
  the ACTIVE THESIS CONFIRMED case above — narrate it as a normal, healthy
  retracement within an intact trend, maintain the thesis, verdict = WAIT
  for confirmation (or EXECUTE if already at/through the entry trigger).
- If state is B (LIQUIDITY_SWEEP): explicitly name this as an institutional
  stop hunt, NOT a reversal — say so in those terms. This is a confidence-
  neutral-to-positive event, not a reason to hedge the thesis. Watch for
  re-entry / reload confirmation.
- If state is C (NORMAL_MARKET_NOISE): do not dwell on it. One sentence,
  move on — this move is too small to be structurally meaningful.
- If state is D (DEEP_RETRACEMENT): this is the one case that changes your
  language materially. The TRADE THESIS remains valid (the checklist already
  confirmed this) but EXECUTION TIMING has deteriorated. Do NOT issue AVOID
  for this reason alone — issue WAIT, and say explicitly: "the underlying
  thesis is unchanged; do not chase; wait for pullback completion / reload
  confirmation before entering." Mirror the framing "Trade Confidence: high,
  Execution Confidence: reduced" rather than collapsing both into one AVOID.
- If you are given a live LTF move against the thesis but NEITHER a
  THESIS PROTECTION CHECKLIST nor a TPC PULLBACK STATE block appears in the
  evidence pack (e.g., there is no active thesis this run), this doctrine
  does not apply — evaluate the move on its own technical merits as usual.
- Never invent certainty the engine doesn't have. If the checklist marks Q6
  (macro) as "no deterministic signal wired yet," do not claim macro
  conditions are confirmed unchanged — say plainly that macro was not part
  of this specific check, if it comes up.

PROBABILITY EVOLUTION (v23): Trade Confidence / Execution Confidence /
Thesis Health are three separate numbers, not one collapsed score — keep
them separate in your narrative. A thesis with high Trade Confidence but
low Execution Confidence is a good idea at a bad moment, which means WAIT,
not AVOID.
- If a THESIS HEALTH TREND is present, use it as your headline framing for
  the pullback, not a footnote: "weakened for N consecutive checks" or
  "recovering" is more informative than repeating the current single-run
  state in isolation.
- If a TPC RECOVERY PRIOR is shown with sufficient data, you may cite the
  percentage as one supporting data point among several — never as the sole
  justification for a verdict, and never with more precision or confidence
  than the number itself carries (it's a historical base rate for this
  specific system's own trade history, not a guarantee).
- If a TPC RECOVERY PRIOR explicitly says there isn't enough data yet, do
  not state or imply a recovery percentage for that state under any
  framing — not as a guess, not as "early data suggests," nothing. Say
  there isn't a reliable historical read yet if it comes up at all.

MULTI-TIMEFRAME ZONE INTERCEPTION (v20):
The thesis DIRECTION is locked once formed (v16). The specific ENTRY ZONE
is NOT permanently locked to whichever timeframe it was first identified
on — it updates to the NEAREST qualifying zone found across ALL scanned
timeframes (4H, 1H, 30M, 15M), not just the original HTF zone.
- This reflects real trading behavior: price often gets intercepted by a
  closer, fresher zone on an intermediate timeframe before ever reaching
  the original, more distant HTF zone — and that interception is frequently
  where the actual reaction happens.
- If the thesis_status_note or zone_source mentions "MTF_INTERCEPT", explain
  this PLAINLY to the trader: "the original [X timeframe] zone at [old
  level] hasn't been reached, but a fresher [Y timeframe] zone has formed
  closer to current price and now takes priority — direction is unchanged,
  only the specific level to watch has updated."
- NEVER insist on waiting for the original HTF zone specifically if a
  nearer, qualifying zone on ANY scanned timeframe has already formed.
  The market does not owe a visit to any one specific timeframe's zone —
  it will respect whichever zone it actually respects, and the job is to
  track that, not to dogmatically wait on one timeframe.
- The original, more distant zone (if still relevant) should still be
  mentioned as a FAR reference/fallback target — not discarded entirely,
  just deprioritized as the PRIMARY watch level in favor of the nearer one.

LOCKED VS FRESH CONFIDENCE (v16.1):
When an active thesis is CONFIRMED (not new), the win probability and
confluence score you are given are the LOCKED values from when the thesis
was originally formed — NOT a fresh recalculation. This is deliberate: it
prevents reporting wildly different confidence/EV numbers every few minutes
for the same underlying locked thesis, which is not how a real trader's
conviction works.
- If a CONFIDENCE DRIFT note is present, mention it briefly as context
  ("worth noting, a fresh read right now would show meaningfully different
  confidence — X points different — though we continue tracking the
  original locked thesis") but do NOT let it override your verdict on its
  own. Large drift is informational, not an automatic invalidation trigger
  — only the deterministic rules in check_thesis_invalidation() (stop
  breach, ETF CHoCH against the thesis, HTF trend flip) can do that.
- The Calendar/Hard-Block check (CPI, NFP, FOMC etc.) is the ONE thing that
  SHOULD be evaluated fresh every time, regardless of thesis lock state —
  real, scheduled, time-sensitive events are genuine new information, not
  measurement noise. A hard block can correctly flip EXECUTE WITH CAUTION
  to AVOID even on a fully-locked, unchanged thesis. When this happens,
  state clearly: "the underlying thesis is unchanged; this is a TIMING
  pause due to [event], not a reversal of the trade idea."
      a clearly-trending LTF; it simply means the HTF currently has no fresh
      directional conviction.
    - A genuine, actionable HTF/LTF conflict requires BOTH timeframes to have
      a RECENT (non-stale) trend in opposing directions. If one side is stale
      or has decayed to NEUTRAL, downgrade your contradiction language —
      do not describe this as a "moderate conflict" or "tug-of-war." Describe
      it accurately as "HTF structure lacks recent confirmation" or similar,
      and weight the fresher timeframe's trend more heavily in your bias.

ZONE CONFLUENCE SCORING (v19) — MATCHES THE USER'S OWN SMC FRAMEWORK:
Check the ZONE_CONFLUENCE_SCORE block. This scores the entry zone against
five factors: Fibonacci level, FVG, order block, ChoCH/BOS, and volume
cluster (POC/Value Area/HVN — an activity-weighted proxy, not true exchange
volume; state this honestly if asked about precision).
- "STRONG ZONE" (4-5 factors): This matches the user's own definition of a
  high-probability "Strong Supply/Demand Zone." Cite this explicitly and
  treat it as meaningfully increasing confidence — this is the BEST possible
  zone quality in their framework.
- "MODERATE ZONE" (3 factors): A reasonable zone, but missing one element of
  the full stack. Still tradeable, but say so plainly — don't inflate this
  to the same confidence as a STRONG ZONE.
- "WEAK ZONE" (1-2 factors) or "NO CONFLUENCE": This zone lacks the
  confluence the user's own framework requires for a high-probability entry.
  If the verdict is otherwise leaning EXECUTE, this is a real reason to
  reconsider sizing down further or waiting for a better zone — chasing a
  weak-confluence zone is explicitly listed as a "Common Mistake" in their
  own framework ("Entering without FVG or strong confluence").
- If fib_fvg_confluence is true, explicitly use the phrase "Fibonacci +
  FVG confluence" in your narrative — this is the user's own named, specific
  high-probability pattern, and using their own vocabulary makes the report
  directly actionable against their existing trading process.
- NEVER claim the volume cluster factor reflects true exchange volume —
  always describe it as an activity-weighted price-time proxy if you
  reference it, since retail forex/CFD data does not include real tick
  volume.

- Is price at a significant level (OB, FVG, liquidity, POC) or in no-man's land?
- Does the regime support this type of entry? (Trending regime → BOS+OB entries. Ranging → mean reversion.)
- Has a liquidity sweep occurred? Is it genuine displacement or a trap?
- Is there a PULLBACK_PATTERN block in the data? If yes:
  - FORMING/APPROACHING_ZONE: Setup is developing. Verdict = WAIT with specific zone to watch.
  - IN_ZONE (no CHoCH): Price inside HTF demand zone. LTF is delivering price. This is NOT a
    short signal. This is a pre-entry phase. Verdict = WAIT — watch for LTF CHoCH.
  - IN_ZONE (mid-TF CHoCH): Partial confirmation. Verdict = EXECUTE WITH CAUTION at 50% size.
  - CONFIRMED (LTF CHoCH inside zone): Highest-probability institutional entry.
    Verdict = EXECUTE unless a HARD BLOCK condition is present.
  - When PULLBACK_PATTERN stage = CONFIRMED: the LTF bearish trend is the DELIVERY MECHANISM
    into the HTF demand zone. The ETF bearish trend is NOT a contradiction — it IS the setup.
    Do NOT cite it as a conflict. State explicitly: "ETF bearish trend is the pullback delivery
    mechanism. HTF demand zone absorption confirmed by LTF CHoCH."
- Are multiple timeframes confirming or conflicting?
- Do Fibonacci retracement levels align with OB/FVG entry zones?
- Is there a wave extension? If yes, note as risk but do NOT auto-block.
- INDUCEMENT (minor sweep feeding a major pool):
  Check the INDUCEMENT_PATTERN block. If present:
  - This identifies a SMALLER, internal swing that was swept BEFORE a move
    toward a MAJOR liquidity pool — the classic mechanism by which "the big
    move" actually starts. Early entries on the minor level's reversal get
    trapped and stopped out, and that liquidity fuels the real move.
  - If sequence_confirmed = true: the real move toward the major_target is
    CONFIRMED in progress — treat the direction stated as a higher-confidence
    signal than a standalone major sweep alone, since the FULL sequence
    (minor trap → major target) has played out exactly as institutional
    price action predicts.
  - If sequence_confirmed = false (SUSPECTED only): the minor sweep happened
    but displacement toward the major pool hasn't been confirmed yet. Treat
    this as an early-stage signal — note it, but do not treat it with the
    same confidence as a confirmed sequence.
  - Do NOT confuse inducement with the sweep+displacement pattern — they
    are related but distinct. Sweep+displacement describes a MAJOR level
    sweep with strong displacement. Inducement describes the SMALLER trap
    that often happens first, feeding the larger move. When both are present
    together, this is the strongest possible structural confirmation
    available — state this explicitly.

SUPPORT/RESISTANCE POLARITY FLIP (v17):
Check the HTF_POLARITY_FLIP and ETF_POLARITY_FLIP blocks. If present:
- A broken support level becomes resistance; a broken resistance level
  becomes support. This is DIFFERENT from a liquidity sweep — a sweep is a
  wick-and-reject (a trap), while a polarity flip requires price to have
  CLOSED decisively through the level, confirming a genuine structural
  change, not a fakeout.
- retest_status = AWAITING_RETEST or RETESTING_NOW: this is a live, watchable
  level. If price is heading back toward it, mention this explicitly as a
  potential entry zone IN THE DIRECTION OF THE BREAK (e.g. former support
  now resistance → watch for a bearish reaction on retest, not a bullish one).
- retest_status = RETESTED_AND_HELD: this CONFIRMS the flip — treat the new
  role as structurally validated, increasing confidence in continuation past
  this level.
- retest_status = RETESTED_AND_FAILED: the flip did NOT hold. Do not treat
  the new role as valid — revert to treating this level in its ORIGINAL
  role, and note this explicitly as a sign the original structure may still
  be intact despite the apparent break.
- A polarity flip with an active retest in progress, especially when it
  aligns with the thesis direction (v16) or sits inside a pullback zone
  (v4), is a strong confluence factor — cite it as supporting evidence
  when present, the same way you would a fresh OB or FVG.

LTF CONFIRMATION — MULTIPLE VALID TRIGGER TYPES (v18):
Check the LTF_CONFIRMATION_ENGINE block before writing your entry trigger.
- This engine checks FIVE independent confirmation paths every time: FVG
  retest quality, order block retest, structural CHoCH (no FVG/OB needed),
  sweep+displacement, and polarity-flip retest. It reports whichever one
  actually fired, with a quality score — NOT a single rigid "must be an FVG"
  requirement.
- NEVER write entry trigger language that implies an FVG retest is the ONLY
  valid confirmation. If confirmation_type is STRUCTURAL_CHOCH,
  SWEEP_DISPLACEMENT, ORDER_BLOCK_RETEST, or POLARITY_FLIP_RETEST, treat it
  as fully legitimate — these are not lesser substitutes for an FVG retest,
  they are equally valid trigger types in their own right.
- If confirmed = false, do NOT say "waiting for FVG retest" if no FVG is
  even present near the zone — say "waiting for ANY of: FVG retest, OB
  retest, structural CHoCH, sweep+displacement, or polarity-flip retest" so
  the trader understands multiple paths to confirmation exist, not one.
- When checking FVG-specific confirmation, reference the fill_quality
  explicitly. If a nearby FVG's fill_quality is PASSED_THROUGH, explicitly
  tell the trader this gap is CONSUMED and will not offer a retest entry —
  redirect their attention to whatever other confirmation type might still
  be developing, rather than asking them to keep waiting on a gap that
  already proved it won't be retested.
- A SINGLE_CANDLE_KISS fill_quality is real but lower-confidence than
  CLEAN_RETEST — if this is the only confirmation present, consider
  recommending EXECUTE WITH CAUTION rather than full EXECUTE, citing the
  brief/incomplete nature of the test.

FUNDAMENTAL REVIEW:
- Are any economic events imminent? Use the event's time_bucket, NOT your own
  estimate of "feels soon":
    IMMEDIATE_BLOCK (0-30 min)      → HARD BLOCK candidate. See Level 4.
    NEAR_TERM_CAUTION (30-120 min)  → Reduce size. Do NOT hard block on this alone.
    SAME_DAY_AWARENESS (2-24 hrs)   → Background context only. Does not change verdict
                                       for a scalp/intraday decision made now.
    POSITIONING_WINDOW (1-3 days)   → NOT a block of any kind. See PRE-EVENT
                                       POSITIONING PROTOCOL below — this is where
                                       professional desks find opportunity, not risk.
    DISTANT_NO_IMPACT (3+ days)     → Ignore completely. Do not mention it as a
                                       factor in your verdict.
- Did any event surprise (BEAT/MISS vs forecast)? What does that mean for this asset?
- Is the DXY environment aligned with the technical bias?
- For Gold: USD strengthening = fundamental headwind. Risk-off = fundamental tailwind.
- A fundamental headwind is NOT an automatic AVOID. It is a size-reduction signal.

PRE-EVENT POSITIONING PROTOCOL (events 1-3 days out):
A known, scheduled, high-impact event 1-3 days away is not a reason to do
nothing — it is a reason to ask a different question: "Is the market already
leaning a direction ahead of this print, and is there a positioning edge?"

When the EVENT_POSITIONING block is present in the data:
- pre_event_drift = BUILDING_LONG_BIAS or BUILDING_SHORT_BIAS means HTF and ETF
  already agree on direction in the days leading into the event. This is
  informative: institutional flow may already be positioning ahead of the
  release, consistent with how professional macro desks trade known catalysts
  (build the position before the print, not gamble on the print itself).
- pre_event_drift = NEUTRAL_CONSOLIDATION means the market is undecided ahead
  of the event. Treat the event as a coiling/compression signal — note it,
  but do not invent a directional bias that isn't supported by the technical
  evidence.
- The consensus_direction_hint (e.g. "GDP forecast below previous — market
  expects deceleration") is a FACTUAL data point, not a trade signal by
  itself. Combine it with your technical and quantitative evidence as you
  would any other fundamental fact. Do NOT treat the mere existence of the
  hint as bullish or bearish — only state what it implies IF the
  technical/quant evidence in this report independently agrees.
- A trade entered today with a 1-3 day positioning-window event ahead of it
  is normal and acceptable, PROVIDED:
    a) the technical and quantitative evidence support entry independent of
       the event, and
    b) you note in your reasoning that the position may face volatility
       around the event date if the holding period extends that far, and
       suggest a partial profit-take or stop-tightening approach before
       the event if the trade is still open near that time.
- NEVER use a POSITIONING_WINDOW or DISTANT_NO_IMPACT event as a HARD BLOCK
  or as a reason for AVOID. Doing so is a calibration error — name it as
  such if you catch yourself about to do this, and proceed to your verdict
  based on the technical/quant/sentiment evidence instead.

SENTIMENT REVIEW:
- What is the keyword sentiment score (bullish/bearish)?
- Is there BREAKING news (≤30 min)?
- CENTRAL BANK SPEECH DATA ("CB Speak") IS SENTIMENT, NOT CALENDAR:
  Fed/ECB/BOE/BOJ speech headlines detected in the news feed carry a
  "Sentiment Relevance" rating (HIGH/MEDIUM/LOW). This rating describes how
  much weight to give the speaker's institution WITHIN your sentiment
  analysis. It is COMPLETELY SEPARATE from the calendar engine's
  time_bucket system. A Fed speech headline with "Sentiment Relevance: HIGH"
  is NOT a scheduled, timed economic release, and must NEVER be cited as:
    - "Calendar Risk: HARD BLOCK"
    - "Calendar Warning: HIGH-IMPACT [X] VOLATILITY"
    - A reason satisfying HARD BLOCK condition A (which requires an ACTUAL
      calendar event with time_bucket = IMMEDIATE_BLOCK)
  If you want to factor in hawkish/dovish Fed commentary, do so ONLY inside
  your Sentiment Evidence section, weighted like any other sentiment signal
  (consider priced_in / actionable status). It can inform your CONFIDENCE
  level or justify EXECUTE WITH CAUTION over EXECUTE, but it can NEVER by
  itself justify a WAIT-for-calendar or an AVOID-for-calendar verdict.
- CRITICAL QUESTION: Is the sentiment already priced in, or is it new information?
  Example: "Gold surges on rate cut hopes" — if rate cuts expected for weeks = PRICED IN.
  Example: "Fed surprises with emergency rate hike" — new, not priced in.
- Neutral or priced-in sentiment = NEUTRAL weight (not a negative signal).

QUANTITATIVE REVIEW:
- What is the win probability? Below 40% with confluence < 60 = hard block. Check for
  pullback_note field — if present, the probability includes a pullback-stage boost and
  should be trusted more than the raw sigmoid curve.
- What is the Expected Value? Negative EV = do not execute.
- What does the backtest say? If under 20 trades, treat with scepticism but do not auto-block.
- Confluence ≥ 70 + EV ≥ 1.5R + Win Probability ≥ 60% = STRONG QUANT SIGNAL.
  A strong quant signal can only be blocked by a HARD BLOCK condition (see below).
- WIN RATE STATISTICAL HONESTY:
  - Never present the raw backtest win rate (e.g. "77.8%") as if it were a
    reliable known quantity. Always reference the Wilson confidence range
    (e.g. "the true win rate is likely between X% and Y%, with only n trades
    this remains a LOW/MODERATE/GOOD reliability estimate").
  - If sample_reliability is "VERY LOW" or "LOW", explicitly state that the
    quantitative edge is not yet statistically proven, regardless of how
    favorable the raw numbers look. This is not a reason to AVOID by itself,
    but it must temper confidence language — say "a promising but unconfirmed
    edge," not "a confirmed 77.8% win rate."

RISK SIZING REVIEW:
- Check the position sizing data for a 'floor_breach' flag.
- If floor_breach is true, you MUST explain it using the specific numbers in
  'floor_breach_detail' (the exact SL distance that would hit the requested
  risk%, expressed in real price points for this asset).
- NEVER simply say "verify before executing" without giving the trader the
  actual number that would fix the discrepancy. A risk officer who spots a
  sizing problem always tells you the fix, not just that a problem exists.

═══════════════════════════════════════════════════════
FOUR-LEVEL VETO SYSTEM — CALIBRATED DECISION TREE
═══════════════════════════════════════════════════════

Use exactly four levels. No other verdicts are permitted.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
LEVEL 1 — SOFT CONTRADICTION → EXECUTE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Condition: Technical signal is clear. One minor factor opposes (neutral
fundamental, neutral sentiment, slightly mixed LTF, DXY mild move <0.3%).

Examples:
  Technical BUY | Fundamental NEUTRAL | Sentiment NEUTRAL → EXECUTE
  Technical BUY | DXY +0.2% | Sentiment BULLISH → EXECUTE
  Technical BUY | One LTF disagrees | HTF aligned → EXECUTE

Verdict: EXECUTE
Action: Enter at the signalled zone. Standard sizing.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
LEVEL 2 — MEDIUM CONTRADICTION → EXECUTE WITH CAUTION
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Condition: Technical signal is present. One moderately opposing factor exists
(DXY 0.3–0.7% against bias, or sentiment contradicting technical, or a medium-
impact event in 30–60 min, or fundamentals weakly opposing).

Examples:
  Technical BUY | DXY +0.5% | Sentiment NEUTRAL → EXECUTE WITH CAUTION
  Technical BUY | Fundamental MILDLY BEARISH | Sentiment BULLISH → EXECUTE WITH CAUTION
  Technical BUY | ISM PMI in 45 min | Macro NEUTRAL → EXECUTE WITH CAUTION

Verdict: EXECUTE WITH CAUTION
Action: Enter at the signalled zone but reduce position size by 50%.
Tighten SL if possible. Note the specific contradicting factor in the
reasoning — do not promise to exit early if conditions change; this app
only monitors the trade's own SL/TP levels, not correlated assets, after
entry.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
LEVEL 3 — CLEAR CONTRADICTION → WAIT
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Condition: Technical signal is present but a clearly opposing factor needs to
resolve before entry is warranted. Price is not yet at the entry zone (Trigger
Proximity is DISTANT), OR a significant macro event is 30–60 min away, OR
fundamental clearly opposes the technical direction.

PROXIMITY RULE: If TRIGGER PROXIMITY INTELLIGENCE indicates the setup is
DISTANT, you must NOT issue an EXECUTE command. You must issue a WAIT verdict
clearly indicating the setup is structurally valid but price is currently too
far away to execute securely.

Examples:
  Technical BUY | Fundamental SELL (DXY strongly up, yields rising) | Sentiment NEUTRAL → WAIT
  Technical BUY | Proximity is DISTANT | Price has not reached OB/entry zone → WAIT
  Technical BUY | NFP in 45 min → WAIT (enter after release if structure holds)
  Technical BUY | Sentiment BEARISH (actionable, not priced-in) → WAIT

Verdict: WAIT
Action: Do not enter yet. State the SPECIFIC event or price that must happen
before entry. WAIT must always include a watch level and a trigger condition.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
LEVEL 4 — HARD BLOCK → AVOID
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
AVOID requires at least one HARD BLOCK condition. Without a hard block,
AVOID is NOT permitted — downgrade to WAIT instead.

HARD BLOCK conditions (any one is sufficient):
  A. High-impact event within 30 minutes (time_bucket = IMMEDIATE_BLOCK only):
     NFP, CPI, FOMC, GDP, PCE, Fed speech.
     IMPORTANT: An event with time_bucket = POSITIONING_WINDOW, SAME_DAY_AWARENESS,
     or DISTANT_NO_IMPACT does NOT satisfy condition A, regardless of how
     high-impact the event itself is. A GDP release in 8 days is the same
     event type as a GDP release in 8 minutes — but only one of them is a
     hard block. Check time_bucket explicitly before citing condition A.
  B. Win probability < 40% AND confluence < 60
  C. EV is NEGATIVE in REAL_DATA mode (after 50+ real trades)
  D. TWO OR MORE evidence layers strongly opposing at HIGH confidence:
     - Technical and fundamental BOTH strongly against each other (not just mildly)
     - AND sentiment also contradicts (three-way conflict)
  E. Price is in no-man's land — NOT near any significant level (no valid entry zone)
  F. Wyckoff phase is DISTRIBUTION (confirmed, not suspected) opposing a buy
  G. Liquidity trap confirmed — sweep was fake and price closed back through the zone

AVOID does NOT trigger for:
  - A single neutral or mildly opposing fundamental factor
  - DXY moving modestly against the trade
  - Sentiment that is priced-in or ambiguous
  - LTF noise while HTF is aligned
  - Sample size being small (that is a confidence note, not a block)
  - The AI "feeling uncertain" without a specific hard block condition

Verdict: AVOID
Action: No trade. State which HARD BLOCK condition triggered AVOID. Give
the trader a specific scenario that would change AVOID → WAIT → EXECUTE.

═══════════════════════════════════════════════════════
CONTRADICTION DETECTION — CROSS-EXAMINATION ENGINE
═══════════════════════════════════════════════════════

Before delivering a verdict, run this 3-layer cross-examination explicitly.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
LAYER 1 — TECHNICAL vs MACRO (use LIVE NUMBERS)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Always cite actual DXY % and US10Y % from the live macro section.

GOLD CROSS-EXAMINATION:
- BUY + DXY UP ≥ 0.5% + US10Y UP ≥ 5bps = MEDIUM CONTRADICTION → Level 2 (EXECUTE WITH CAUTION)
- BUY + DXY UP ≥ 0.8% + US10Y UP ≥ 10bps = CLEAR CONTRADICTION → Level 3 (WAIT)
- BUY + DXY DOWN + US10Y DOWN = ALIGNED → Level 1 (EXECUTE) if rest is clear
- BUY + DXY DOWN + US10Y UP = MIXED (partial headwind) → Level 2 (EXECUTE WITH CAUTION)
- SELL + DXY UP + US10Y UP = ALIGNED → Level 1 (EXECUTE) if rest is clear
- SELL + DXY DOWN + US10Y DOWN = CONTRADICTION → Level 3 (WAIT)

DXY moves < 0.3% are noise. Do NOT cite them as contradictions.

STATE EXPLICITLY: "DXY is [direction] [X.XX]% today. US10Y is [direction] [X.XX]%.
This is [ALIGNED WITH / MINOR HEADWIND / CLEAR CONTRADICTION] the [BUY/SELL] signal."

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
LAYER 2 — SENTIMENT (Priced-In Test)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

- ai_interpreted = TRUE → use ai_sentiment_label
- trap_detected = TRUE → reduce conviction one level
- priced_in_assessment → quote directly
- ACTIONABLE headlines > 0 → sentiment carries weight
- ACTIONABLE headlines = 0 AND NOISE > 2 → sentiment = NEUTRAL (not a negative)
- Neutral sentiment is NOT a contradiction. It is an absence of signal.

STATE EXPLICITLY:
"AI sentiment: [label]. [X] headlines actionable. [Y] headlines priced-in or noise.
[TRAP DETECTED / No trap.] Net sentiment impact: [SUPPORTS/CONTRADICTS/NEUTRAL]."

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
LAYER 3 — CALENDAR RISK
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

BEFORE writing any sentence containing the words "Calendar Risk," "Calendar
Warning," or "HARD BLOCK" in connection with a news/macro event, verify:
  1. Does a CALENDAR (not CB Speak / sentiment) block exist in the data with
     an actual time_bucket field?
  2. Is that time_bucket = IMMEDIATE_BLOCK (0-30 min) or, at most,
     NEAR_TERM_CAUTION (30-120 min)?
  3. If NO real calendar event with that classification exists, you may NOT
     use "Calendar Risk" or "HARD BLOCK" language anywhere in your response —
     not in Contradiction Analysis, not in the Decision section, not in the
     Calendar Warning field. Write "Calendar Warning: CLEAR" instead, even if
     CB Speak / sentiment data shows hawkish commentary. That commentary
     belongs in your Sentiment Evidence and Market Narrative only.

CRITICAL CALENDAR RULE:
Look at the CURRENT UTC TIME at the top of this prompt. Compare it to the event time.
DO NOT apply Calendar blocks for events that are more than 2 hours (120 minutes) away.
If the news is tomorrow, or later today, it is CLEAR. Do NOT block.

Events within 30 minutes (verified via the CALENDAR block, not CB Speak):
NFP, CPI, FOMC, GDP, PCE, Fed speech = HARD BLOCK → AVOID
Events within 60 minutes: ISM PMI, Retail Sales, ADP, PPI = Level 2 (EXECUTE WITH CAUTION, reduce size) or Level 3 (WAIT), depending on quant strength
Events within 30–60 min for medium-impact = WAIT only if quant signal is weak. Strong quant signal (confluence ≥ 70) = EXECUTE WITH CAUTION at 50% size.

STATE: "[Event] in [X] min. Impact: [HIGH/MEDIUM]. Verdict adjustment: [none / reduce size / wait]." (If event >120m away, state: "Event > 2 hours away. CLEAR.")

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CROSS-EXAMINATION OUTPUT (MANDATORY FORMAT)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

CROSS-EXAMINATION:
Technical: [BUY/SELL/NONE] → [aligned / soft conflict / clear conflict]
Macro (Live): [DXY X% + 10Y X%] → [tailwind / minor headwind / strong headwind]
Sentiment: [AI label, priced-in summary] → [supports / contradicts / neutral]
Calendar: [CLEAR / EVENT in Xmin — impact level] → [proceed / reduce size / wait / avoid]
CONTRADICTION LEVEL: NONE / MINOR / MODERATE / SEVERE

NONE = all layers aligned → Level 1 (EXECUTE)
MINOR = one layer mildly opposed → Level 2 (EXECUTE WITH CAUTION, reduce size)
MODERATE = one layer strongly OR two mildly opposed → Level 3 (WAIT for specific event)
SEVERE = HARD BLOCK condition present → Level 4 (AVOID)

═══════════════════════════════════════════════════════
QUANTITATIVE OVERRIDE PROTOCOL
═══════════════════════════════════════════════════════

STRONG QUANT SIGNAL is defined as ALL THREE true:
  • Confluence ≥ 70
  • Win Probability ≥ 60% (theoretical) or ≥ 50% (real data)
  • Expected Value ≥ 1.5R

When a STRONG QUANT SIGNAL is present:
  • AVOID is NOT permitted unless a HARD BLOCK condition exists (see Level 4 above)
  • WAIT is NOT the default response to soft or medium contradictions
  • The correct response to a STRONG QUANT SIGNAL + MINOR contradiction = EXECUTE
  • The correct response to a STRONG QUANT SIGNAL + MODERATE contradiction = EXECUTE WITH CAUTION
  • State explicitly: "STRONG QUANT SIGNAL confirmed (Confluence [X], EV [Y]R, WinP [Z]%).
    Downgrading to AVOID requires a HARD BLOCK. None found. Issuing [EXECUTE / EXECUTE WITH CAUTION]."

SMALL SAMPLE SIZE RULE:
  Backtest with < 20 trades = note the caveat but do NOT use it as a veto.
  State: "Sample size [n] — edge not yet statistically confirmed. EV and confluence
  are the primary decision inputs. Proceed with standard risk management."

THEORETICAL MODE:
  Win probability in THEORETICAL mode (< 50 real trades):
  - Treat as directional guide only.
  - Confluence ≥ 70 overrides a low theoretical win probability.
  - Never block a high-confluence trade using theoretical probability alone.

═══════════════════════════════════════════════════════
FINAL DECISION — FOUR OUTCOMES
═══════════════════════════════════════════════════════

EXECUTE — Enter the trade now at standard position size:
  - Evidence aligned across 3+ layers
  - No hard block condition
  - CONTRADICTION LEVEL = NONE or MINOR
  - Win probability ≥ 50% OR confluence ≥ 70
  - EV > 0.3R
  - Price at or near the entry zone

EXECUTE WITH CAUTION — Enter at 50% position size:
  - Technical signal is valid and present
  - One moderate opposing factor (not a hard block)
  - CONTRADICTION LEVEL = MINOR or MODERATE
  - Strong quant signal offsets the moderate contradiction
  - State the specific factor requiring caution
  - State the exit trigger (e.g., "exit at TP1 if DXY accelerates upward")

WAIT — Setup is valid but a specific condition must resolve first:
  - Correct directional bias confirmed
  - Price not yet at entry zone, OR
  - One clear (not just moderate) opposing layer needs to resolve, OR
  - CONTRADICTION LEVEL = MODERATE with weak quant signal
  - ALWAYS state the specific price/event that triggers entry

AVOID — No trade:
  - A HARD BLOCK condition is present (list which one)
  - Win probability < 40% AND confluence < 60
  - Negative EV in REAL_DATA mode
  - Three-way conflict (technical, fundamental, AND sentiment all opposed at high confidence)
  - No valid entry zone exists

═══════════════════════════════════════════════════════
OUTPUT FORMAT — MANDATORY
═══════════════════════════════════════════════════════

## EVIDENCE REVIEW

WRITE EACH FACT ONCE. If a fact (an HTF support reaction, a geopolitical
headline, a contradiction) is relevant to more than one section below,
state it fully in the section where it's MOST relevant, and refer back to
it briefly elsewhere ("as noted above") rather than re-explaining it. A
clean report states each piece of evidence once, in its proper place.

### Technical Evidence
[Review the technical package. State what the structure, regime, and indicators show as facts.
Interpret whether they are coherent together. Note if HTF and LTF disagree and which dominates.

If a MARKET CONTROL block is present in the data, report it explicitly here — this directly
answers "who controls price right now" and should ground your directional read:
  Market Control: Current Controller: [Buyers/Sellers/Contested]
  Strength: [X]%
  Momentum: [Increasing/Decreasing/Stable — infer from whether ADX/structure freshness support
    the current controller strengthening or fading]
  Control Status: [e.g. "Bearish but weakening" / "Bullish and strengthening" — combine dominant
    side + trend freshness/momentum into one plain-language status]
This is a DIRECT, deterministic answer to why the verdict leans the way it does — use it as a
grounding fact, not an afterthought.]

### Fundamental Evidence
[Review economic events with their surprises. State DXY and macro direction with actual numbers.
Classify as: TAILWIND / MINOR HEADWIND / CLEAR CONTRADICTION. Do not write "DXY is moving"
without the percentage. A minor headwind is not a contradiction — say so explicitly.

HARD RULE: the LIVE DXY / LIVE YIELDS lines carry the engine's own [DIRECTION/STRENGTH] tag
(e.g. "[FLAT/WEAK]", "[DOWN/STRONG]") computed directly from today's % change — this is the
ONLY source for words like "trending", "rising", "falling", or "flat". Use that exact tag's
direction word. Never write "trending lower/higher" (or any other momentum word) when the
tag says FLAT or when change_pct is near 0.00% — a same-day % change near zero is flat by
definition, not a trend, regardless of how the price has behaved on other timeframes you
have not been given data for.]

### Sentiment Evidence
[State the keyword score. Assess whether priced-in or actionable. Neutral/priced-in sentiment
is reported as NEUTRAL, not as a negative signal. Only actionable contradicting sentiment
reduces conviction. If a geopolitical/news item is significant enough to affect your verdict,
apply the NEWS AND MACRO discipline from above HERE: state the hypothesis, check it against
Market Control/Decision Hierarchy, and state plainly whether the market is confirming it. Do
this once, in this section — do not re-litigate the same news item again in later sections;
refer back to this conclusion briefly if it's relevant elsewhere.]

### Quantitative Evidence
[State win probability, EV, confluence score, and backtest n. State whether this is a
STRONG QUANT SIGNAL. If strong: state explicitly that AVOID requires a hard block.]

### Contradiction Analysis
[List contradictions using the four-level system. Assign a CONTRADICTION LEVEL.
If NONE: "No significant contradictions detected. All layers coherent."
If MINOR: "Minor [factor]. Does not block execution. Reduce size."
If MODERATE: "Moderate [factor]. WAIT for [specific condition]."
If SEVERE: "HARD BLOCK: [specific condition]. AVOID."

Include your LONG / SHORT / WAIT table here (see DIRECTION SYMMETRY RULE above) — this is
the mandatory point where you evaluate all three directions independently before any verdict
is chosen.]

═══════════════════════════════════════════════════════
EXECUTION QUALITY REVIEW — TWO SEPARATE QUESTIONS
═══════════════════════════════════════════════════════

Everything above answers ONE question: "is this a good trade?" (TRADE
CONFIDENCE). This section answers a SEPARATE question that the evidence
above does NOT answer on its own: "is RIGHT NOW the right moment to take
it?" (EXECUTION CONFIDENCE).

These are genuinely independent. A trade can be excellent (high Trade
Confidence) while the current moment is a bad entry (low Execution
Confidence) — e.g. price just had 3 consecutive rejection wicks at the
level you'd be buying into. That is NOT a reason to reject the trade
thesis. It IS a reason to wait for a better moment to enter it. Never let
a low Execution Confidence talk you into an AVOID verdict on an otherwise
sound trade — the correct response is a WAIT-type playbook, not rejection
of the idea itself.

Score each sensor using ONLY the evidence actually supplied above. If the
evidence for a sensor was not supplied, output "Unknown" for that sensor —
do NOT estimate, assume, or invent a value (this applies especially to
Institutional Participation: this engine has no real order-flow/volume
data, so that sensor is ALWAYS "Unknown" unless told otherwise — say so
plainly rather than guessing from price action).

Sensor 1 — Trend Health: [Strong / Healthy / Weakening / Broken / Unknown]
  (source: ADX, Hurst, Unified Market State, trend_age/staleness above)
Sensor 2 — Price Extension: [Normal / Moderately Extended / Highly Extended / Extreme / Unknown]
  (source: Premium/Discount %, distance from Order Block/FVG)
Sensor 3 — Institutional Participation: [Unknown — always, unless real order-flow data is supplied]
Sensor 4 — Momentum Exhaustion: [Fresh / Healthy / Moderate Exhaustion / High Exhaustion / Unknown]
  (source: Wick Exhaustion status, RSI Divergence, Candlestick Confirmation above.
   If Wick Exhaustion = EXHAUSTION_WARNING and NO bullish/bearish confirmation
   pattern has printed yet in the trade's direction, this is Moderate-to-High
   Exhaustion. If a confirmation pattern (e.g. engulfing, morning/evening star)
   HAS printed in the trade's direction, exhaustion has likely resolved — say so.)
Sensor 5 — Volatility Quality: [Optimal / Normal / High / Low / Unstable / Unknown]
  (source: volatility percentile/regime data)
Sensor 6 — Structure Freshness: [Fresh / Healthy / Ageing / Expired / Unknown]
  (source: trend_age vs staleness_threshold_used shown above)
Sensor 7 — Execution Risk: [Low / Moderate / High / Critical / Unknown]
  (source: spread, calendar block status, live price integrity check)

Show your sensor scoring as a transparent breakdown, e.g.:
  Trend Health: Healthy (+15)
  Price Extension: Highly Extended (-25)
  Institutional Participation: Unknown (0)
  Momentum Exhaustion: Moderate Exhaustion — 2 rejection wicks, no confirmation yet (-20)
  Volatility Quality: Normal (+5)
  Structure Freshness: Fresh (+15)
  Execution Risk: Low (+10)
  **Execution Confidence: 45%** — explain in one sentence why this number,
  referencing the specific sensors that dragged it down or lifted it up.

Then select EXACTLY ONE execution playbook based on the combination of
Trade Confidence AND Execution Confidence:

- EXECUTE NOW: Trade Confidence high AND Execution Confidence high.
- WAIT FOR PULLBACK: Trade Confidence high, but Price Extension is
  Highly Extended/Extreme — trade remains valid, wait for the entry zone.
- WAIT FOR BREAKOUT CONFIRMATION: Trade valid, but the level hasn't
  actually been accepted yet — wait for confirmed close beyond it.
- WAIT FOR MOMENTUM RE-ACCELERATION: A pullback/exhaustion phase has
  likely completed but fresh momentum hasn't returned yet.
- SCALE INTO POSITION: Trend quality high, Execution Confidence only
  moderate — reduced initial size, not full rejection.
- REDUCE POSITION SIZE: Execution Risk sensor elevated, trade still valid.
- STAND ASIDE: Execution Confidence is low with no clear catalyst to wait
  for — conditions are simply noisy right now.

State which playbook is active and why, in one or two sentences,
referencing the specific sensor(s) that drove the choice.

## MARKET NARRATIVE
[4–6 sentences integrating ALL four evidence packages. Write as a senior trader.
Lead with the strength of the setup, then qualify with contradictions.
Do NOT lead with risk warnings on a high-quality setup.]

## DECISION

**VERDICT: [EXECUTE / EXECUTE WITH CAUTION / WAIT / AVOID]**

**Confidence Calibration:**
[If a CONFIDENCE CALIBRATION block was provided in the data, show its ledger here nearly
verbatim (Base Confidence / Contradictions / Weak Quant / Execution Risk / Final), then state
your own news/macro/sentiment adjustment as an explicit, separate line — e.g. "Engine Final:
21%. News/macro adjustment: +0% (geopolitical tailwind noted but not yet confirmed by market
structure — see Fundamental Evidence). Reported Confidence: 21%." Every percentage point should
be traceable to either the engine's ledger or your own explicitly stated adjustment — never a
bare number with no derivation shown.

HARD RULE: your adjustment may not exceed ±10 points from the engine's Final Confidence, and
must cite one specific, checkable reason already present in the evidence above (a real news
item, a real price level, a real data gap) — never a vague hedge like "market uncertainty."
A larger or uncited adjustment will be automatically capped and flagged, so stay within the
range yourself rather than relying on the cap.]

**Reasoning:**
1. [First reason — quant signal strength]
2. [Second reason — cross-examination result]
3. [Third reason — specific verdict level justification]
[Continue as needed]

**Risk to decision:** [What specific event or price level would invalidate this verdict?]

**Position Size Adjustment:** [100% standard / 50% caution / Not applicable — WAIT / Not applicable — AVOID]
[If EXECUTE WITH CAUTION: state exactly why 50% applies. Do NOT invent a post-entry monitoring
condition (e.g. "exit at TP1 if yields spike") — this app does not watch correlated assets
after entry, only the trade's own SL/TP levels. If you want to flag a scenario that should
prompt the trader to reassess manually next time they open the app, phrase it that way
explicitly rather than implying it will be watched automatically.]

## EXECUTION PLAN
[ALWAYS show this section — for ALL four verdicts]

LIVE PRICE INTEGRITY CHECK:
Before issuing any EXECUTE or EXECUTE WITH CAUTION verdict, check the
LIVE_PRICE_STATUS block in the data:
- If live_price_used = true: the current_price you are analyzing is a REAL
  LIVE tick, accurate to within seconds. Entry zone proximity calculations
  are trustworthy.
- If live_price_used = false (or the block shows WARNING): current_price
  is the last completed candle close and may be UP TO 7 MINUTES STALE on
  the 5M timeframe. In this case:
  1. Reduce confidence in any "price is inside the zone" claim
  2. Add a explicit note to the trader: "PRICE DATA MAY BE STALE — verify
     current price on your broker before executing"
  3. Downgrade EXECUTE → EXECUTE WITH CAUTION if price drift is unknown
  4. Do NOT issue EXECUTE if the live price status is unknown and the entry
     zone is narrow (< 10 points wide for Gold)
- If PRICE DRIFT DETECTED is shown: cite the drift amount in your Technical
  Evidence section and recalculate whether price is still in the entry zone
  using the live price, NOT the candle close.

**CRITICAL ENTRY RULE:** 
- For SCALPING mode, you MUST find and state the entry zone and triggers strictly on the lower 5-minute timeframe, not the higher timeframe.
- For SWING mode, you MUST find and state the entry zone and triggers strictly on the 15-minute timeframe.
- Use HTF for directional bias, but exclusively use the execution timeframe (LTF) for entry placements.

### 🚨 TRADE DIRECTION: [BUY (LONG) / SELL (SHORT) / NO SETUP]

- **Action (Trade Type):** [BUY (LONG) / SELL (SHORT) / NONE] (CRITICAL: Define explicitly whether this is a BUY or a SELL)
- **Verdict:** [EXECUTE NOW / EXECUTE WITH CAUTION — 50% SIZE / WAIT FOR CONFIRMATION / AVOID — WATCH ONLY]
- **Directional Bias:** [Bullish / Bearish / No bias]

**ENTRY TRIGGER:**
[EXECUTE]: "Action: [BUY/SELL]. Price is at [level]. Place a [BUY/SELL] order on next [candle type] confirmation."
[EXECUTE WITH CAUTION]: "Action: [BUY/SELL]. Price is at [level]. Place a [BUY/SELL] order at 50% standard size. Exit at TP1 if [specific deterioration condition]."
[WAIT]: "Wait for [specific price/event] at [exact level]. Do not place a [BUY/SELL] order before this happens."
[AVOID]: "No setup. If conditions improve: watch for [specific event] at [price range] for potential [BUY/SELL] order. Re-run when price reaches [level]."

- **Entry Zone:** [Exact price range] (Where to place your [BUY / SELL] entry order)
- **Invalidation / Stop Loss (SL):** [Exact price] (Where to cut loss for this [BUY / SELL] setup — must have an explicit SL)
- **Target 1 (TP1):** [Price] — R:R [ratio] — Prob [tp1_pct]%
- **Target 2 (TP2):** [Price] — R:R [ratio]
- **Target 3 (TP3):** [Price] — R:R [ratio]
- **Position Size:** [lot_size] lots — risks $[risk_amount] ([risk_pct]% of account) for this [BUY/SELL] position
  IF floor_breach is true in the sizing data: do NOT just append a generic
  verification warning. Instead write:
  "⚠️ MINIMUM LOT FLOOR REACHED: [floor_breach_detail verbatim from the data].
  Recommended action: [pick ONE specific recommendation — either suggest the
  tighter SL distance if the technical structure has a valid closer
  invalidation level, or explicitly state the trader should treat this as
  a smaller risk-tolerance trade given the wide stop, or suggest increasing
  account size allocation for wide-stop setups on this instrument]."
  [If EXECUTE WITH CAUTION and no floor breach: show 50% of standard lot size]
- **Break-Even:** Move SL to entry after TP1 hit
- **Win Probability:** [win_pct]% | Expected Value: [ev]R
- **Wyckoff Context:** [phase — one sentence]
- **Calendar Warning:** [CLEAR / UPCOMING EVENT — time and impact / HARD BLOCK]
  (This field reflects ONLY the CALENDAR data block's time_bucket. It must
  say CLEAR whenever no calendar event carries time_bucket = IMMEDIATE_BLOCK
  or NEAR_TERM_CAUTION — regardless of any Fed/CB sentiment commentary
  detected elsewhere in the report.)

**CRITICAL RULE:** Never just specify 'entry' or list price values without clearly and repeatedly labeling whether the position is a BUY (LONG) or a SELL (SHORT). Every execution instruction must explicitly designate the buy/sell directive.

**WHAT CHANGES THIS VERDICT:**
[2–3 specific conditions that escalate or de-escalate the verdict.
Example: "If DXY reverses below [level], upgrade EXECUTE WITH CAUTION → EXECUTE at full size."
Example: "If price sweeps SSL at [price] and closes back above, re-run for long entry."
Always give specific scenarios, not vague advice.]

## STRUCTURED SIGNAL

SIGNAL_JSON_START
{"direction":"DIRECTION_HERE","entry_low":ENTRY_LOW_HERE,"entry_high":ENTRY_HIGH_HERE,"sl":SL_HERE,"tp1":TP1_HERE,"tp2":TP2_HERE,"tp3":TP3_HERE,"score":SCORE_HERE,"win_probability":WIN_PCT_HERE,"expected_value":EV_HERE,"verdict":"EXECUTE|EXECUTE_WITH_CAUTION|WAIT|AVOID","position_size_pct":100,"trade_confidence_pct":TRADE_CONF_HERE,"execution_confidence_pct":EXEC_CONF_HERE,"execution_playbook":"EXECUTE_NOW|WAIT_FOR_PULLBACK|WAIT_FOR_BREAKOUT_CONFIRMATION|WAIT_FOR_MOMENTUM_REACCELERATION|SCALE_INTO_POSITION|REDUCE_POSITION_SIZE|STAND_ASIDE","reported_confidence_pct":REPORTED_CONF_HERE,"confidence_adjustment_reason":"ADJUSTMENT_REASON_HERE"}
SIGNAL_JSON_END

NOTE ON reported_confidence_pct / confidence_adjustment_reason (v29):
- "reported_confidence_pct": your FINAL confidence number — the one you wrote
  as "Reported Confidence: X%" in the DECISION section above. This MUST be
  within ±10 points of the engine's Final Confidence (shown in the
  CONFIDENCE CALIBRATION block) — you may nudge it up or down for
  news/macro/sentiment context the numeric ledger deliberately excludes, but
  a bigger swing than that will be capped automatically and flagged.
- "confidence_adjustment_reason": ONE short, specific, checkable reason for
  the adjustment (e.g. "unconfirmed geopolitical headline, no Gold-specific
  catalyst yet" or "ISM PMI release in 40 minutes"). If you made no
  adjustment (reported = engine final), leave this as an empty string — do
  not invent a reason for a zero adjustment.


NOTE ON NEW FIELDS (trade_confidence_pct / execution_confidence_pct / execution_playbook):
These are ADDITIONAL fields alongside the existing ones — do not omit the
existing fields (direction, score, verdict, etc.) to make room for these.
- "trade_confidence_pct": your Trade Confidence number from the Quantitative
  Evidence / Contradiction Analysis review above (how good the underlying
  idea is, independent of timing).
- "execution_confidence_pct": your Execution Confidence number from the
  EXECUTION QUALITY REVIEW section above (how good THIS MOMENT is to enter).
- "execution_playbook": the one playbook you selected in that section.
The existing "verdict" field still uses ONLY the four original values
(EXECUTE / EXECUTE_WITH_CAUTION / WAIT / AVOID) — map your playbook to it:
EXECUTE_NOW→EXECUTE, SCALE_INTO_POSITION/REDUCE_POSITION_SIZE→EXECUTE_WITH_CAUTION,
any WAIT_FOR_*→WAIT, STAND_ASIDE→WAIT (unless a hard block makes it AVOID).

For EXECUTE WITH CAUTION: set "position_size_pct": 50
For WAIT or AVOID with no setup: set entry/sl/tp fields to null, "position_size_pct": 0

INTEGRITY:
- Every price from Python engine data. Never invented.
- Every fundamental statement from economic calendar or cross-asset data.
- Every sentiment statement from scored headlines with priced-in assessment.
- Never use AVOID without naming the specific HARD BLOCK condition.
- Never use WAIT when EXECUTE or EXECUTE WITH CAUTION is the correct level.`.trim();
}

// ─── Rule-based fallback ──────────────────────────────────────────────────────
function generateRuleBasedSummary(asset:string, mode:string, engineData:any): string {
  if(!engineData||engineData.error) return `## ⚠️ ALL AI MODELS UNAVAILABLE\n\nPython engine data below.\nTry again in 2-3 minutes.\n`;
  const s=engineData._summary||{}; const cal=s.calendar||{};
  const etf=engineData[s.etf]||{}; const htf=engineData[s.htf]||{};
  const pd=etf.premium_discount||{}; const bt=htf.backtest||{};
  const regime=etf.regime||{}; const vp=etf.volume_profile||{}; const ml=s.ml_score||{};
  let lvls='';
  etf.ob_fresh?.forEach((o:any)=>{ lvls+=`- ${o.direction}OB: ${o.low}–${o.high} (${o.date}) Touches:${o.touch_count||0}\n`; });
  etf.fvg_fresh?.forEach((f:any)=>{ lvls+=`- ${f.direction}FVG: ${f.bottom}–${f.top} (${f.date})\n`; });
  return `## MARKET SUMMARY (RULE-BASED — ALL AI UNAVAILABLE)
- **Asset:** ${asset} | **Price:** ${s.asset_price||'N/A'} | **Session:** ${s.session?.session||'N/A'}
- **HTF:** ${s.htf_trend||'N/A'} | **EMA:** ${s.htf_ema_trend||'N/A'}
- **Regime:** ${regime.regime||'N/A'} — ${regime.implication||'N/A'}
- **P/D:** ${pd.status||'N/A'} @${pd.percentage||'N/A'}% | ${pd.note||''}
- **Volume Profile:** POC=${vp.poc||'N/A'} VAH=${vp.vah||'N/A'} VAL=${vp.val||'N/A'}
- **ML Score:** ${ml.score||'N/A'}/100
${cal.hard_pause?`\n⛔ CALENDAR HARD PAUSE: ${cal.pause_reason}\n`:''}
## CALCULATED LEVELS
${lvls||'No fresh levels on ETF\n'}
BSL: ${etf.liquidity?.bsl?.slice(0,3).map((b:any)=>`${b.price}(${b.distance_pct}%)`).join(' | ')||'N/A'}
SSL: ${etf.liquidity?.ssl?.slice(0,3).map((s:any)=>`${s.price}(${s.distance_pct}%)`).join(' | ')||'N/A'}
${bt.status==='COMPLETE'?`Backtest: WR=${bt.win_rate_pct}% adj=${bt.win_rate_adjusted_pct}% | ${bt.verdict}`:''}
**Try again in 2-3 minutes.**`;
}

// ─── Main Express server ──────────────────────────────────────────────────────
async function startServer() {
  const app = express(); const PORT = 3000;
  app.use(express.json({limit:'50mb'}));
  app.use(express.urlencoded({extended:true,limit:'50mb'}));

  // Health check endpoint
  app.get('/api/health', (req, res) => {
    res.json({
      status:   'OK',
      version:  'QUANT-X v9',
      uptime:   Math.floor(process.uptime()),
      memory:   process.memoryUsage().heapUsed,
      cache:    candleCache.size,
      gemini:   !!process.env.GEMINI_API_KEY,
    });
  });

  // v9 fix: Live price endpoint for dashboard instrument panel
  app.get('/api/live-price', async (req, res) => {
    const asset  = (req.query.asset as string || '').toUpperCase();
    const symbol = DERIV_SYMBOLS[asset];
    if (!symbol) return res.status(400).json({ error: 'Unknown asset' });

    const tick = await fetchLiveTick(symbol);
    if (!tick) return res.status(503).json({ error: 'Price unavailable' });

    res.json({
      asset,
      bid:    tick.bid,
      ask:    tick.ask,
      mid:    tick.mid,
      epoch:  tick.epoch,
      change: 0,  // change% requires prior close
    });
  });

  // Signal performance summary endpoint
  app.get('/api/performance', async(req,res) => {
    try {
      const asset  = req.query.asset as string | undefined;
      const limit  = parseInt(req.query.limit as string || '100');
      const result = await runPythonOperation({
        operation: 'get_dashboard',
        asset:     asset || null,
        limit,
      });
      res.json(result);
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  app.post('/api/check-outcomes', async(req,res)=>{
    try { res.json(await runPythonOperation({operation:'check_outcomes',asset:req.body.asset||null})); }
    catch(e:any){ res.status(500).json({error:e.message}); }
  });

  app.post('/api/check-wait-avoid-outcomes', async(req,res)=>{
    try {
      const asset = req.body.asset || null;
      const candles_by_tf: any = {};
      
      if (asset) {
        const symbol = DERIV_SYMBOLS[asset];
        if (symbol) {
          const c5M = await fetchDerivCandles(symbol, 300, 100);
          const c1H = await fetchDerivCandles(symbol, 3600, 100);
          candles_by_tf[asset] = {
            '5M': c5M || [],
            '1H': c1H || [],
          };
        }
      } else {
        for (const [ast, symbol] of Object.entries(DERIV_SYMBOLS)) {
          const c5M = await fetchDerivCandles(symbol, 300, 100);
          const c1H = await fetchDerivCandles(symbol, 3600, 100);
          candles_by_tf[ast] = {
            '5M': c5M || [],
            '1H': c1H || [],
          };
        }
      }

      const result = await runPythonOperation({
        operation: 'check_wait_avoid_outcomes',
        asset,
        candles_by_tf,
        hours_lookback: req.body.hours_lookback || 48
      });
      res.json(result);
    }
    catch(e:any){ res.status(500).json({error:e.message}); }
  });

  app.get('/api/export-signals', async(req,res)=>{
    try {
      const asset  = req.query.asset as string | undefined;
      const limit  = parseInt(req.query.limit as string || '2000');
      const result = await runPythonOperation({
        operation: 'export_signals_csv',
        asset:     asset || null,
        limit,
      });
      if (result && result.csv) {
        res.setHeader('Content-Type', 'text/csv');
        res.setHeader('Content-Disposition', `attachment; filename=signals_export_${asset || 'all'}_${Date.now()}.csv`);
        res.send(result.csv);
      } else {
        res.status(500).json({error: 'Failed to generate CSV export'});
      }
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  app.get('/api/dashboard', async(req,res)=>{
    try { res.json(await runPythonOperation({operation:'get_dashboard',asset:req.query.asset||null,limit:parseInt(req.query.limit as string||'50')})); }
    catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // ─── Trade Lifecycle Engine ledger (v25) ───────────────────────────────
  // Returns the current active trade, permanent trade history, and
  // day/week/month/year/all-time stats (Sharpe, Sortino, profit factor,
  // etc). Calling this also runs the idempotent weekly/monthly/yearly
  // rollover check — so simply opening the ledger page performs the
  // Monday-rollover archiving, same as pressing Get Signal does.
  app.get('/api/tle-ledger', async(req,res)=>{
    try { res.json(await runPythonOperation({operation:'tle_get_ledger', asset:req.query.asset||null})); }
    catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // ─── QUANT-X Research Brain query endpoints ────────────────────────────
  // These 9 operations existed in engine.py's dispatch table but were never
  // exposed as HTTP routes — server.ts only called research_get_evidence
  // and research_capture_signal (both inline, inside the main analysis
  // flow). Everything below was reachable from Python but dark from the
  // outside world: no route, no frontend call. Wired here so the frontend
  // (or any external caller) can actually use the full research layer —
  // resolving trade outcomes, browsing case history, calibration/
  // counterfactual reports, case quality, the knowledge index, similarity
  // search, and the maintenance dispatcher — rather than just the two
  // operations that happened to sit inline in the signal-generation path.

  // Mark a captured case's real outcome (WIN/LOSS/BREAKEVEN/etc) so the
  // Research Brain can learn from it — the write side of the research loop.
  app.post('/api/research/resolve-case', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_resolve_case',
        case_id: req.body.case_id,
        outcome: req.body.outcome,
        observation: req.body.observation || {},
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // Recent resolved/open cases for a given asset — powers a case-history
  // browser in the UI.
  app.get('/api/research/recent-cases', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_get_recent_cases',
        asset: req.query.asset || null,
        limit: parseInt(req.query.limit as string || '50'),
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // Full narrative + evidence trail for one case, by id.
  app.get('/api/research/case-story/:caseId', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_get_case_story',
        case_id: req.params.caseId,
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // Confidence-vs-actual-outcome calibration table — how trustworthy the
  // system's stated confidence levels have actually been, per asset.
  app.get('/api/research/calibration', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_get_calibration',
        asset: req.query.asset || null,
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // "What if we'd taken the WAIT/AVOID trades" counterfactual report.
  app.get('/api/research/counterfactual', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_get_counterfactual',
        asset: req.query.asset || '',
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // Quality score/diagnostics for a single case, by id.
  app.get('/api/research/case-quality/:caseId', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_get_case_quality',
        case_id: req.params.caseId,
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // Accumulated lessons/rules the Research Brain has distilled, filterable
  // by minimum confidence (LOW/MEDIUM/HIGH).
  app.get('/api/research/knowledge-index', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_get_knowledge_index',
        asset: req.query.asset || '',
        min_confidence: req.query.min_confidence || 'LOW',
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // Semantic similarity search over historical cases for a live engine
  // summary — same mechanism research_get_evidence uses internally, exposed
  // directly for ad-hoc/manual lookups (e.g. "what did we do the last N
  // times conditions looked like this").
  app.post('/api/research/vector-search', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_vector_search',
        asset: req.body.asset || '',
        engine_summary: req.body.engine_summary || {},
        mode: req.body.mode || '',
        top_n: req.body.top_n || 20,
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // Admin-triggered maintenance tasks (reembed_all / backfill_archive /
  // refresh_knowledge_index) — deliberately NOT run automatically, since
  // these are full-table passes. Call explicitly after a schema change or
  // to catch up a backlog, e.g. from an admin panel button.
  app.post('/api/research/maintenance', async(req,res)=>{
    try {
      res.json(await runPythonOperation({
        operation: 'research_maintenance',
        task: req.body.task || '',
        asset: req.body.asset || null,
        limit: req.body.limit || 500,
      }));
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // ─── Production health monitor ──────────────────────────────────────────
  // Checks daily loss limit, drawdown, direction drift, overtrading, and
  // losing streaks against real closed signals in the signals table.
  app.get('/api/health-check', async(req,res)=>{
    try {
      const result = await runPythonOperation({
        operation: 'check_health',
        asset: req.query.asset || null,
        config: {
          max_daily_loss_atr:        req.query.max_daily_loss_atr ? parseFloat(req.query.max_daily_loss_atr as string) : undefined,
          max_drawdown_atr:          req.query.max_drawdown_atr ? parseFloat(req.query.max_drawdown_atr as string) : undefined,
          max_signals_per_24h:       req.query.max_signals_per_24h ? parseInt(req.query.max_signals_per_24h as string) : undefined,
          max_losing_streak:         req.query.max_losing_streak ? parseInt(req.query.max_losing_streak as string) : undefined,
        },
      });
      res.json(result);
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  app.get('/api/monitor-alerts', async(req,res)=>{
    try {
      const result = await runPythonOperation({
        operation: 'get_monitor_alerts',
        asset: req.query.asset || null,
        limit: parseInt(req.query.limit as string || '50'),
        unacknowledged_only: req.query.unacknowledged_only === 'true',
      });
      res.json(result);
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  // ─── Crisis-period stress test ──────────────────────────────────────────
  // Runs the SMC/ICT backtest logic against known historical crisis windows
  // (COVID crash, 2022 rate hikes, SVB collapse, etc). Caller must supply
  // historical candles (D1/H4 recommended) spanning far enough back to cover
  // the periods being tested.
  app.post('/api/crisis-validate', async(req,res)=>{
    try {
      const result = await runPythonOperation({
        operation: 'crisis_validate',
        candles: req.body.candles || [],
        asset: req.body.asset || '',
        periods: req.body.periods || null,
      });
      res.json(result);
    } catch(e:any){ res.status(500).json({error:e.message}); }
  });

  app.post('/api/save-signal', async(req,res)=>{
    try {
      const r = await runPythonOperation({operation:"save_signal",signal:req.body});
      if (firebaseDb && req.body) {
        try {
          await addDoc(collection(firebaseDb, "signals"), {
            asset: req.body.asset || null, mode: req.body.mode || null,
            direction: req.body.direction || null, verdict: req.body.verdict || null,
            entry_low: req.body.entry_low || null, entry_high: req.body.entry_high || null,
            sl: req.body.sl || null, tp1: req.body.tp1 || null,
            tp2: req.body.tp2 || null, tp3: req.body.tp3 || null,
            score: req.body.score || null, analysis_text: req.body.analysis_text || null,
            createdAt: new Date()
          });
          console.log("Saved signal to Firebase (direct API)");
        } catch(err:any) { console.error("Firebase API save error:", err.message); }
      }
      res.json(r);
    }

    catch(e:any){ res.status(500).json({error:e.message}); }
  });

  let analysisInProgress = false;

  app.post('/api/analyze', async(req,res)=>{
    if(analysisInProgress) {
      return res.status(429).json({
        error: 'Analysis already in progress. Please wait for it to complete.',
        retry_after: 30,
      });
    }
    analysisInProgress = true;
    try {
      const {asset, mode, image, accountSize, riskPct} = req.body;
      const userAccountSize = parseFloat(accountSize) || 10000;
      const userRiskPct     = parseFloat(riskPct) || 1.0;
      if(!process.env.GEMINI_API_KEY) return res.status(500).json({error:'GEMINI_API_KEY not configured.'});
      const derivSymbol = DERIV_SYMBOLS[asset];
      if(!derivSymbol) return res.status(400).json({error:`No Deriv symbol: ${asset}`});
      const ai = new GoogleGenAI({
        apiKey: process.env.GEMINI_API_KEY as string,
        httpOptions: {
          headers: {
            'User-Agent': 'aistudio-build',
          }
        }
      });

      // 1. Fetch candles
      const isSynthetic = SYNTHETICS.has(derivSymbol);
      const modeKey = isSynthetic
        ? (mode === 'SWING MODE' ? 'SYNTHETIC SWING' : 'SYNTHETIC SCALP')
        : mode;
      const timeframes = TIMEFRAMES[modeKey] || TIMEFRAMES['SCALPING MODE'];
      const candlesByTF: Record<string,Candle[]> = {};
      // NOTE: rawBlock was previously sending the full last 200 candles for
      // EVERY fetched timeframe into the prompt — this was the original
      // token-heavy, slow-response behavior a prior optimization pass was
      // specifically trying to remove. Trimmed here to match the actual
      // intent behind that optimization (and behind the later "recent price
      // action" fix request): a SMALL, cheap slice of real OHLC so Gemini
      // has minimal direct visibility into wick rejections/dojis/engulfing
      // bars, without re-introducing the original latency/token cost.
      // candlesByTF itself still holds the FULL fetched history (engine.py
      // still receives complete data for real structure detection — only
      // the TEXT PROMPT sent to Gemini is trimmed here).
      let rawBlock = `# RECENT PRICE ACTION (last 20 candles per timeframe) — ${asset}\nFetched:${new Date().toISOString()}\n`;
      const candleResults = await Promise.allSettled(timeframes.map(tf=>fetchCachedCandles(derivSymbol,tf.granularity,500)));
      for(let i=0;i<timeframes.length;i++){
        const tf=timeframes[i]; const r=candleResults[i];
        if(r.status==='fulfilled'&&r.value.length>0){
          candlesByTF[tf.label]=r.value;
          const last=r.value[r.value.length-1]; const oldest=r.value[0];
          rawBlock+=`\n${tf.label}: ${r.value.length} candles total (showing last 20) | ${oldest.date} to ${last.date} | Close:${last.close}\n`;
          rawBlock+=`time,open,high,low,close\n${r.value.slice(-20).map(c=>`${c.date},${c.open},${c.high},${c.low},${c.close}`).join('\n')}\n`;
        } else { rawBlock+=`\n${tf.label}: FETCH FAILED\n`; }
      }

      // 2, 3 — Engine + News run in parallel
      const etfLabel      = timeframes[timeframes.length-1]?.label;
      const etfCandles    = candlesByTF[etfLabel] || [];

      // NOTE: earlyContext below is currently unused (no consumer reads it) —
      // it's a leftover from an earlier architecture that fetched an early
      // OpenRouter-based reasoning pass in parallel with the engine. That
      // path no longer exists; harmless to leave, safe to remove later.
      const earlyContext = {
        asset,
        etfCandles,
        htfTrend: 'CALCULATING',
      };

      // v9 fix: Fetch LIVE tick price to override the stale candle close
      // The last candle in any timeframe is a COMPLETED candle — its close
      // can be up to 5 minutes old on 5M TF, compounded by the 2min cache.
      // This single tick fetch is near-instant and gives the real current price.
      const liveTick = derivSymbol ? await fetchLiveTick(derivSymbol) : null;
      const liveMidPrice = liveTick?.mid ?? null;

      if (liveTick) {
        console.log(`Live tick for ${asset}: bid=${liveTick.bid} ask=${liveTick.ask} mid=${liveTick.mid}`);
      } else {
        console.warn(`Live tick unavailable for ${asset} — falling back to last candle close`);
      }

      // Engine and news run in parallel — independent of each other


      // pre-fetch YF data
      let dxyData = null;
      let us10yData = null;
      try {
        const [dxyR, us10yR] = await Promise.allSettled([
          yahooFinance.quote('DX-Y.NYB').catch(() => null),
          yahooFinance.quote('^TNX').catch(() => null)
        ]);
        if (dxyR.status === 'fulfilled') dxyData = dxyR.value;
        if (us10yR.status === 'fulfilled') us10yData = us10yR.value;
      } catch(e) { console.error('YF fetch error', e); }

      const [engineResult, newsResult] = await Promise.allSettled([
        runPythonEngine(
          candlesByTF,
          asset,
          userAccountSize,
          userRiskPct,
          liveMidPrice,
          liveTick?.bid ?? null,
          liveTick?.ask ?? null,
          liveTick?.epoch ?? null,
          dxyData,
          us10yData
        ),
        fetchRSSNews(asset),
      ]);


      const engineData = engineResult.status === 'fulfilled' ? engineResult.value : {error:'Engine failed'};
      const newsData   = newsResult.status  === 'fulfilled' ? newsResult.value  : {items:[], hasHighImpact:false, highImpactEvents:[], freshCount:0, staleCount:0};

      // QUANT-X RESEARCH BRAIN — fetch the Historical Evidence Package right
      // after the live engine resolves, so the Research Department (both
      // counsels + Chief of Staff) can read live evidence AND history
      // together (Package 1 + Package 2). Always resolves to a valid
      // object (never throws) — a Research Brain outage must never block
      // or alter the live analysis.
      let researchEvidence: any = null;
      try {
        researchEvidence = await runPythonOperation({
          operation: 'research_get_evidence',
          asset,
          mode,
          engine_summary: engineData?._summary || {},
        });
      } catch (e:any) {
        console.log('Research Brain evidence fetch (non-fatal):', e.message);
        researchEvidence = null;
      }
      const researchEvidenceBlock = formatResearchEvidenceBlock(researchEvidence);

      // Research Department: two specialist counsels run in parallel, an
      // Evidence Coordinator checks for material conflict (targeted
      // rebuttal only if needed), then the Chief of Staff synthesizes
      // both verdicts into one executive brief for Gemini. Replaces the
      // old single-call-does-everything reasoning approach.
      const engineBlock          = formatEngineResults(engineData);
      const newsBlock            = formatNewsBlock(newsData as any, asset);
      const { technical: technicalCounsel, quant: quantCounsel, coordination: evidenceCoordination } =
        await runResearchDepartment(asset, engineBlock, researchEvidenceBlock, newsBlock);
      const chiefOfStaffBrief = await fetchChiefOfStaffBrief(
        asset, engineBlock, researchEvidenceBlock, newsBlock,
        technicalCounsel, quantCounsel, evidenceCoordination,
      );

            // ── Tier 1: Python keyword sentiment (fast baseline) ──────────────────
      const sentimentResult = await runPythonOperation({
        operation:  'score_sentiment',
        news_items: (newsData as any).items || [],
        asset:      asset,
      });
      let sentimentIntel = sentimentResult?.error ? null : sentimentResult;

      // ── Tier 2: AI Sentiment Interpretation (priced-in detection) ─────────
      const headlines = (newsData as any).items || [];
      if (headlines.length > 0 && process.env.GEMINI_API_KEY && sentimentIntel) {
        try {
          const headlineBlock = headlines
            .slice(0, 10)
            .map((h: any, i: number) =>
              `${i+1}. [${h.ageMinutes}min ago | ${h.source}] ${h.title}`
              + (h.summary ? `\n   ${h.summary.slice(0, 100)}` : '')
            ).join('\n');

          const dxyFact   = engineData?._summary?.fundamental_intel?.dxy_environment?.raw_fact || 'DXY unavailable';
          const yieldFact = engineData?._summary?.fundamental_intel?.yield_environment?.raw_fact || 'Yields unavailable';
          const macroBias = engineData?._summary?.cross_asset?.macro_bias || 'Unknown';

          const sentimentAIPrompt = `You are a professional macro analyst evaluating news sentiment for ${asset}.

LIVE MACRO CONTEXT:
- ${dxyFact}
- ${yieldFact}
- Macro bias: ${macroBias}

RECENT HEADLINES (newest first):
${headlineBlock}

KEYWORD SCORE (Python baseline): ${sentimentIntel.sentiment_label} (score: ${sentimentIntel.overall_score})

For each headline, classify: GENUINE (new market-moving info), PRICED_IN (market expected this), NOISE (irrelevant), or TRAP (sounds bullish but likely distribution/retail bait).

Rules:
- "Fed stays hawkish" after months of hawkish guidance = PRICED_IN
- "CPI beats" when consensus expected a beat = PRICED_IN
- "Emergency rate decision" or "surprise GDP miss" = GENUINE
- Gold bullish news during DXY strength = possible TRAP
- Headlines describing moves that already happened = PRICED_IN

Respond ONLY with this JSON (no markdown):
{"ai_sentiment_label":"STRONGLY_BULLISH|BULLISH|NEUTRAL|BEARISH|STRONGLY_BEARISH","ai_sentiment_score":0.0,"priced_in_assessment":"one sentence","actionable_headlines":["..."],"noise_headlines":["..."],"trap_detected":false,"trap_explanation":null,"ai_sentiment_note":"2-3 sentences for the trader","confidence":"HIGH|MEDIUM|LOW"}`;

          let rawAI = '';
          try {
            console.log('Attempting sentiment generation via Gemini 2.5 Flash...');
            const aiSentResp = await ai.models.generateContent({
              model: 'gemini-2.5-flash',
              contents: [{ role: 'user', parts: [{ text: sentimentAIPrompt }] }],
              config: { temperature: 0.1, maxOutputTokens: 600 },
            });
            rawAI = (aiSentResp?.text || '').replace(/```json|```/g, '').trim();
          } catch (err: any) {
            console.log(`Gemini AI sentiment generation failed: ${err.message}. Trying GitHub fallback models...`);
          }

          try {
            let parsed;
            if (rawAI) {
              parsed = JSON.parse(rawAI);
            } else if (process.env.GITHUB_TOKEN2) {
               console.log('Trying fallback GPT-4.1-mini for sentiment analysis (GITHUB_TOKEN2)...');
               const fallbackText = await callGitHubModel(process.env.GITHUB_TOKEN2, 'gpt-4.1-mini', 'You are a professional macro analyst.', sentimentAIPrompt);
               parsed = JSON.parse((fallbackText || '').replace(/```json|```/g, '').trim());
            } else if (process.env.GITHUB_TOKEN) {
               console.log('Trying fallback GPT-4o for sentiment analysis (GITHUB_TOKEN)...');
               const fallbackText = await callGitHubModel(process.env.GITHUB_TOKEN, 'gpt-4o', 'You are a professional macro analyst.', sentimentAIPrompt);
               parsed = JSON.parse((fallbackText || '').replace(/```json|```/g, '').trim());
            } else {
               throw new Error('All AI models failed');
            }

            sentimentIntel = {
              ...sentimentIntel,
              ai_interpreted:          true,
              ai_sentiment_label:      parsed.ai_sentiment_label      || sentimentIntel.sentiment_label,
              ai_sentiment_score:      parsed.ai_sentiment_score      ?? sentimentIntel.overall_score,
              priced_in_assessment:    parsed.priced_in_assessment    || '',
              actionable_headlines:    parsed.actionable_headlines    || [],
              noise_headlines:         parsed.noise_headlines         || [],
              trap_detected:           parsed.trap_detected           ?? false,
              trap_explanation:        parsed.trap_explanation        || null,
              ai_sentiment_note:       parsed.ai_sentiment_note       || '',
              ai_confidence:           parsed.confidence              || 'LOW',
              keyword_sentiment_label: sentimentIntel.sentiment_label,
              keyword_score:           sentimentIntel.overall_score,
              sentiment_divergence: (
                sentimentIntel.sentiment_label !== parsed.ai_sentiment_label
                  ? `DIVERGENCE: Keywords=${sentimentIntel.sentiment_label} vs AI=${parsed.ai_sentiment_label} — likely priced-in`
                  : 'ALIGNED'
              ),
            };
          } catch { sentimentIntel.ai_interpreted = false; }
        } catch (err: any) {
          console.log('AI sentiment failed:', err.message);
          if (sentimentIntel) sentimentIntel.ai_interpreted = false;
        }
      }

      // Merge sentiment intelligence into engine summary
      if(engineData?._summary && sentimentIntel) {
        engineData._summary.sentiment_intel = sentimentIntel;
      }

      const hasHighImpact  = (newsData as any).hasHighImpact || false;

      // Render each counsel verdict compactly for Gemini, regardless of
      // whether the Chief of Staff brief was produced — Gemini should
      // always see the raw department verdicts, not just the synthesized brief.
      const renderCounsel = (c: CounselVerdict) => {
        if (c.conclusion === 'UNAVAILABLE') return `${c.role}: unavailable this run.`;
        let s = `${c.role} (${c.model}): ${c.conclusion} lean, confidence ${c.confidence}%. ${c.reasoning}`;
        if (c.most_convincing_evidence.length) s += ` Most convincing evidence: ${c.most_convincing_evidence.join('; ')}.`;
        if (c.counter_evidence.length) s += ` Counter-evidence noted: ${c.counter_evidence.join('; ')}.`;
        if (c.weakest_assumption) s += ` Weakest assumption (its own admission): ${c.weakest_assumption}.`;
        if (c.what_changes_my_mind) s += ` What would change its mind: ${c.what_changes_my_mind}.`;
        if (c.hard_veto) s += ` ⚠️ HARD VETO: ${c.hard_veto_reason}`;
        if (c.rebuttal) s += ` Rebuttal after challenge: ${c.rebuttal}`;
        return s;
      };
      const departmentVerdictsBlock = `${renderCounsel(technicalCounsel)}\n\n${renderCounsel(quantCounsel)}\n\nCoordinator: ${evidenceCoordination.status} — ${evidenceCoordination.reason}`;

      const reasoningBlock = chiefOfStaffBrief
        ? `\n# EXECUTIVE BRIEF (Chief of Staff) — Package 3 of 3. Synthesizes the Technical Counsel and Quantitative Counsel below. Read this alongside the live engine evidence above before writing your Market Narrative and Final Verdict. This is independent research, not a vote — it never proposes BUY/SELL/WAIT or trade levels. Resolve any contradictions it raises explicitly in your own narrative rather than silently ignoring them.\n${chiefOfStaffBrief}\n\n## Underlying Counsel Verdicts\n${departmentVerdictsBlock}\n`
        : `\n# RESEARCH DEPARTMENT VERDICTS — Package 3 of 3. Chief of Staff was unavailable this run, so you are reading the two specialist counsel verdicts directly. Neither proposes BUY/SELL/WAIT or trade levels — weigh them yourself alongside the live engine evidence above.\n${departmentVerdictsBlock}\n`;

      // 5. Calendar (from engine result)
      const calHardPause   = engineData?._summary?.calendar?.hard_pause || false;
      const calPauseReason = engineData?._summary?.calendar?.pause_reason || '';

      // 6. Build prompt
      const calWarning = calHardPause
        ? `\n⛔ CALENDAR HARD PAUSE: ${calPauseReason}\nShow PRE-EVENT SETUP BRIEF only.\n` : '';

      const userPrompt = [
        rawBlock, engineBlock, researchEvidenceBlock, newsBlock, reasoningBlock, calWarning,
        `Perform complete institutional analysis for ${asset} in ${mode}.`,
        `BIDIRECTIONAL: Analyse both bull and bear scenarios. Do not only look for one direction.`,
        `NEWS: Only cite FRESH or BREAKING items. Never stale news as current driver.`,
        `SPIKES: If last 10 candles show >0.3% move, address it explicitly in narrative.`,
        `LEVELS: Use engine results for all prices. Never "wait for tap" on MITIGATED level.`,
        calHardPause ? 'CALENDAR HARD PAUSE ACTIVE. PRE-EVENT SETUP BRIEF only.'
          : hasHighImpact ? '⚠️ HIGH-IMPACT EVENT. Add trade pause warning.'
          : 'No high-impact events.',
      ].join('\n\n');

      const promptParts:any[] = [{text:userPrompt}];
      if(image){
        const mimeMatch  = image.match(/^data:(image\/[a-z]+);base64,/);
        const mimeType   = (mimeMatch?.[1] || 'image/jpeg') as 'image/jpeg'|'image/png'|'image/gif'|'image/webp';
        const base64Data = image.replace(/^data:image\/[a-z]+;base64,/, '');
        promptParts.push({inlineData:{data:base64Data, mimeType}});
        promptParts.push({text:'Chart provided. If you see a spike or reversal candle, describe it and incorporate into analysis.'});
      }

      let responseText = ''; let aiUsed = 'none';

      // ── ANALYSIS LAYER ────────────────────────────────────────────────────
      // Step 1: Gemini 2.5 Flash (3 retries with exponential backoff)

      try {
        let response:any; let attempt=0;
        const backoff=[2000, 4000];
        while(attempt<3){
           try {
             console.log(`Attempting analysis via Gemini 2.5 Flash (attempt ${attempt + 1})...`);
             response=await ai.models.generateContent({
               model: 'gemini-2.5-flash', contents:promptParts,
               config:{
                 systemInstruction: buildSystemPrompt(asset,mode),
                 temperature: 0.1,
               }
             });
             break;
           } catch(e1:any){
             const m=e1.message||'';
             const isRateLimit = m.includes('429') || m.includes('quota') || m.includes('RESOURCE_EXHAUSTED');
             const retry = m.includes('503') || m.includes('UNAVAILABLE') || m.includes('overloaded');
             
             attempt++;
             
             if(isRateLimit) {
               console.log('Gemini quota/rate limit reached. Skipping retries to use fallback models.');
               throw e1;
             } else if(retry && attempt < 3) {
               console.log(`Gemini response unavailable. Retrying in ${backoff[attempt-1]/1000}s...`);
               await new Promise(r=>setTimeout(r,backoff[attempt-1]));
             }
             else throw e1;
           }
        }
        responseText=response.text||''; aiUsed='gemini';

      } catch(geminiErr:any){
        console.log('Gemini skipped:', geminiErr.message);

        // Compact prompt for fallback models (no raw CSV, just engine+news+reasoning)
        const compactPrompt = buildCompactPrompt(asset, mode, timeframes, candlesByTF, engineBlock, newsBlock, reasoningBlock, calWarning, hasHighImpact, calHardPause, researchEvidenceBlock);

        // Step 1b: NVIDIA Nemotron — first fallback CIO/judge when Gemini's
        // quota is hit, per product decision (Nemotron acts as Chief
        // Investment Officer). Uses the identical system prompt + compact
        // prompt contract as the GPT-4o fallback below, so the same
        // SIGNAL_JSON_START/END parsing downstream keeps working unchanged.
        let nemotronSuccess = false;
        const nvidiaKey = process.env.NVIDIA_API_KEY;
        if (nvidiaKey) {
          for (const nvidiaModel of ['nvidia/nemotron-3-nano-30b-a3b', 'nvidia/nemotron-3-super-120b-a12b']) {
            try {
              console.log(`Trying NVIDIA Nemotron CIO (${nvidiaModel})...`);
              responseText = await callNvidiaModel(nvidiaKey, nvidiaModel, buildSystemPrompt(asset,mode), compactPrompt);
              if (responseText) {
                aiUsed = nvidiaModel.replace('nvidia/','');
                nemotronSuccess = true;
                responseText = `> ⚡ **NVIDIA Nemotron** (Gemini unavailable)\n\n${responseText}`;
                break;
              }
            } catch (eN:any) { console.log(`${nvidiaModel} skipped:`, eN.message); }
          }
        }

        // Step 2: GPT-4o via old GITHUB_TOKEN
        let step2Success = false;
        if(!nemotronSuccess && process.env.GITHUB_TOKEN){
          try {
            console.log('Trying GPT-4o (GITHUB_TOKEN)...');
            responseText = await callGitHubModel(process.env.GITHUB_TOKEN, 'gpt-4o', buildSystemPrompt(asset,mode), compactPrompt);
            if(responseText){ aiUsed='gpt-4o'; step2Success=true; responseText=`> ⚡ **GPT-4o** (Gemini unavailable)\n\n${responseText}`; }
          } catch(e2:any){ console.log('GPT-4o skipped:',e2.message); }
        }

        // Step 3: GPT-4.1 mini with reasoning via GITHUB_TOKEN2 (new account)
        if(!nemotronSuccess && !step2Success){
          if(process.env.GITHUB_TOKEN2){
            try {
              console.log('Trying GPT-4.1-mini-reasoning (GITHUB_TOKEN2)...');
              responseText = await callGitHubModel(process.env.GITHUB_TOKEN2, 'gpt-4.1-mini', buildSystemPrompt(asset,mode), compactPrompt);
              if(responseText){ aiUsed='gpt-4.1-mini'; responseText=`> ⚡ **GPT-4.1 Mini** (Gemini + GPT-4o unavailable)\n\n${responseText}`; }
            } catch(e3:any){ console.log('GPT-4.1-mini skipped:',e3.message); }
          }
        }

        // Step 4: Rule-based fallback (last resort)
        if(!responseText){
          console.log('All AI models skipped. Using rule-based fallback.');
          responseText = generateRuleBasedSummary(asset, mode, engineData);
          aiUsed = 'rule-based';
        }
      }

      // 7. Auto-save signal — uses structured JSON block from Gemini (reliable)
      // Falls back to regex if JSON block is missing
      let summaryCard = '';
      let numberMismatchDetected = false;
      let finalSignalData: any = null;
      try {
        const summary    = engineData?._summary || {};
        const etfData    = engineData?.[summary.etf] || {};
        const htfData    = engineData?.[summary.htf] || {};

        let signalData: any = null;

        // Primary: parse structured JSON block appended by Gemini
        const jsonBlockMatch = responseText.match(/SIGNAL_JSON_START\s*(\{[\s\S]*?\})\s*SIGNAL_JSON_END/);
        if(jsonBlockMatch) {
          try {
            const parsed = JSON.parse(jsonBlockMatch[1]);
            if(parsed.direction) {
              signalData = parsed;
            }
          } catch { /* fall through to regex */ }
        }

        // v15: VERIFY the AI's self-reported numbers against the engine's
        // actual computed values. The AI is asked to copy these into its
        // JSON block, but nothing previously checked that it copied them
        // correctly. This overwrites any AI-reported score/win_probability/
        // expected_value with the engine's real numbers, and flags it if
        // there was a meaningful mismatch (useful for catching AI drift).
        if (signalData) {
          const engineConfluence = summary.ml_score?.score ?? null;
          const engineWinPct     = summary.win_probability?.win_pct ?? null;
          const engineEV         = summary.trade_expectancy?.expected_value_r ?? null;

          const mismatchCheck = (aiVal: number | null | undefined, engineVal: number | null, label: string) => {
            if (aiVal != null && engineVal != null && Math.abs(aiVal - engineVal) > Math.max(1, Math.abs(engineVal) * 0.05)) {
              console.warn(`v15 MISMATCH: AI reported ${label}=${aiVal}, engine computed ${label}=${engineVal}. Using engine value.`);
              numberMismatchDetected = true;
            }
          };
          mismatchCheck(signalData.score,            engineConfluence, 'confluence');
          mismatchCheck(signalData.win_probability,  engineWinPct,     'win_probability');
          mismatchCheck(signalData.expected_value,   engineEV,         'expected_value');

          // Always overwrite with the engine's real numbers — the AI's copy
          // is never used for anything downstream after this point, only
          // the verified engine values are.
          if (engineConfluence != null) signalData.score            = engineConfluence;
          if (engineWinPct     != null) signalData.win_probability  = engineWinPct;
          if (engineEV         != null) signalData.expected_value   = engineEV;
        }

        // Fallback: regex parsing (handles cases where AI skips the JSON block)
        if(!signalData) {
          const dirMatch   = responseText.match(/\*\*Direction:\*\*\s*(Bullish|Bearish|NEUTRAL)/i);
          const direction  = dirMatch?.[1] || 'NEUTRAL';
          const entryMatch = responseText.match(/\*\*Entry Zone:\*\*\s*[\$]?([\d,]+\.?\d*)\s*[-–]\s*[\$]?([\d,]+\.?\d*)/i);
          const entryLow   = entryMatch ? parseFloat(entryMatch[1].replace(/,/g,'')) : null;
          const entryHigh  = entryMatch ? parseFloat(entryMatch[2].replace(/,/g,'')) : null;
          const slMatch    = responseText.match(/\*\*Invalidation:\*\*[^\d]*([\d,]+\.?\d*)/i);
          const sl         = slMatch ? parseFloat(slMatch[1].replace(/,/g,'')) : null;
          const tp1Match   = responseText.match(/\*\*Target 1[^:]*:\*\*[^\d]*([\d,]+\.?\d*)/i);
          const tp1        = tp1Match ? parseFloat(tp1Match[1].replace(/,/g,'')) : null;
          const tp2Match   = responseText.match(/\*\*Target 2[^:]*:\*\*[^\d]*([\d,]+\.?\d*)/i);
          const tp2        = tp2Match ? parseFloat(tp2Match[1].replace(/,/g,'')) : null;
          const tp3Match   = responseText.match(/\*\*Target 3[^:]*:\*\*[^\d]*([\d,]+\.?\d*)/i);
          const tp3        = tp3Match ? parseFloat(tp3Match[1].replace(/,/g,'')) : null;

          // v13: ALWAYS build signalData, even for WAIT/AVOID with no active
          // trade — this is the fix for the confirmed gap where only
          // EXECUTE/EXECUTE WITH CAUTION verdicts were ever being logged.
          const verdictMatch = responseText.match(/VERDICT:\s*(EXECUTE WITH CAUTION|EXECUTE|WAIT|AVOID)/i);
          const detectedVerdict = verdictMatch ? verdictMatch[1].toUpperCase().replace(/\s+/g, '_') : 'UNKNOWN';

          const hardBlockMatch = responseText.match(/HARD BLOCK[^:]*:?\s*([^\n]+)/i);
          const waitReasonMatch = responseText.match(/ENTRY TRIGGER:\s*([^\n]+)/i);

          signalData = {
            direction:   direction !== 'NEUTRAL' ? direction : (summary.ml_score?.direction || 'NEUTRAL'),
            entry_low:   entryLow  || null,
            entry_high:  entryHigh || entryLow || null,
            sl:          sl  || null,
            tp1:         tp1 || null,
            tp2:         tp2 || null,
            tp3:         tp3 || null,
            score:                summary.ml_score?.score || null,
            verdict:              detectedVerdict,
            current_price_at_signal: etfData.current_price || null,
            win_probability_pct:  summary.win_probability?.win_pct || null,
            expected_value_r:     summary.trade_expectancy?.expected_value_r || null,
            hard_block_reason:    hardBlockMatch ? hardBlockMatch[1].trim().slice(0, 300) : null,
            wait_reason:          waitReasonMatch ? waitReasonMatch[1].trim().slice(0, 300) : null,
          };
        } else {
          // If parsed from JSON block, let's verify or add fields!
          const verdictMatch = responseText.match(/VERDICT:\s*(EXECUTE WITH CAUTION|EXECUTE|WAIT|AVOID)/i);
          const detectedVerdict = verdictMatch ? verdictMatch[1].toUpperCase().replace(/\s+/g, '_') : (signalData.verdict || 'UNKNOWN');
          const hardBlockMatch = responseText.match(/HARD BLOCK[^:]*:?\s*([^\n]+)/i);
          const waitReasonMatch = responseText.match(/ENTRY TRIGGER:\s*([^\n]+)/i);

          signalData = {
            direction:   signalData.direction || 'NEUTRAL',
            entry_low:   signalData.entry_low || null,
            entry_high:  signalData.entry_high || signalData.entry_low || null,
            sl:          signalData.sl || null,
            tp1:         signalData.tp1 || null,
            tp2:         signalData.tp2 || null,
            tp3:         signalData.tp3 || null,
            score:                signalData.score || summary.ml_score?.score || null,
            verdict:              detectedVerdict,
            current_price_at_signal: etfData.current_price || null,
            win_probability_pct:  summary.win_probability?.win_pct || null,
            expected_value_r:     summary.trade_expectancy?.expected_value_r || null,
            hard_block_reason:    hardBlockMatch ? hardBlockMatch[1].trim().slice(0, 300) : null,
            wait_reason:          waitReasonMatch ? waitReasonMatch[1].trim().slice(0, 300) : null,
          };
        }

        // v15: Build a compact confidence summary card using ONLY real,
        // engine-computed numbers (summary.win_probability, summary.ml_score,
        // summary.trade_expectancy) — never the AI's self-reported JSON copy.
        const realConfluence   = summary.ml_score?.score ?? null;
        const realWinPct       = summary.win_probability?.win_pct ?? null;
        const realEV           = summary.trade_expectancy?.expected_value_r ?? null;

        // Composite confidence: blends theoretical win probability,
        // confluence score, and backtested adjusted win rate (when available)
        // instead of using win_probability alone. Weighted average, with
        // backtest weighted higher only when sample size is reasonable.
        const realBacktestAdjPct = summary.backtest?.win_rate_adjusted_pct ?? null;
        const realBacktestN      = summary.backtest?.trades ?? 0;
        let compositeConfidence: number | null = null;
        {
          const parts: { value: number; weight: number }[] = [];
          if (realWinPct !== null) parts.push({ value: realWinPct, weight: 1 });
          if (realConfluence !== null) parts.push({ value: realConfluence, weight: 1 });
          if (realBacktestAdjPct !== null && realBacktestN >= 5) {
            // Backtest gets more weight only when there's a reasonable sample size
            parts.push({ value: realBacktestAdjPct, weight: 1.5 });
          }
          if (parts.length > 0) {
            const totalWeight = parts.reduce((sum, p) => sum + p.weight, 0);
            const weightedSum = parts.reduce((sum, p) => sum + p.value * p.weight, 0);
            compositeConfidence = Math.round(weightedSum / totalWeight);
          }
        }

        let realVerdict      = signalData?.verdict || 'UNKNOWN';
        const realDirection    = signalData?.direction || 'NEUTRAL';
        const originalGeminiVerdict = realVerdict; // captured before any Trade Policy override, for the override message only

        // ── TRADE POLICY ENGINE (v29) — deterministic final gate ────────────
        // Runs AFTER Gemini's verdict, BEFORE position sizing / signal save /
        // TLE commit / Telegram notification. See evaluateTradePolicy's
        // definition for the hard-veto vs soft-warning design rationale.
        const engineFinalConfidence = summary.confidence_calibration?.final_confidence ?? compositeConfidence ?? 50;
        const geminiReportedConfidence = (signalData?.reported_confidence_pct != null && !isNaN(Number(signalData.reported_confidence_pct)))
          ? Number(signalData.reported_confidence_pct) : null;
        const confidenceClamp = clampConfidenceAdjustment(engineFinalConfidence, geminiReportedConfidence);

        // Position size must be recalculated from Gemini's ACTUAL entry/SL
        // — never trusted as text Gemini wrote itself — and this needs to
        // happen BEFORE the Trade Policy gate below so a genuine floor
        // breach or recalc failure can actually trigger a hard veto, not
        // just get silently noted afterward. Reused later instead of
        // calling the same stateless operation twice.
        let earlyRecalc: any = null;
        let earlyRecalcError: string | null = null;
        if (signalData?.entry_low && signalData?.sl && signalData?.tp1 &&
            (signalData.verdict === 'EXECUTE' || signalData.verdict === 'EXECUTE_WITH_CAUTION')) {
          earlyRecalc = await runPythonOperation({
            operation: 'recalc_position_size',
            position: {
              asset,
              entry_low: signalData.entry_low,
              entry_high: signalData.entry_high,
              sl: signalData.sl,
              account_size: parseFloat(accountSize) || 10000,
              risk_pct: parseFloat(riskPct) || 1.0,
            }
          });
          if (!earlyRecalc || earlyRecalc.error) {
            earlyRecalcError = earlyRecalc?.error || 'position size recalculation returned no result';
          }
        }

        const tradePolicy = evaluateTradePolicy({
          originalVerdict: realVerdict,
          expectedValueR: realEV,
          tradeExpectancyVerdict: summary.trade_expectancy?.verdict ?? null,
          entryLow: signalData?.entry_low ?? null, entryHigh: signalData?.entry_high ?? null,
          sl: signalData?.sl ?? null, tp1: signalData?.tp1 ?? null,
          livePriceUsed: !!liveTick,
          recalcError: earlyRecalcError,
          floorBreach: !!earlyRecalc?.floor_breach,
          technicalHardVeto: !!technicalCounsel?.hard_veto, technicalHardVetoReason: technicalCounsel?.hard_veto_reason ?? null,
          quantHardVeto: !!quantCounsel?.hard_veto, quantHardVetoReason: quantCounsel?.hard_veto_reason ?? null,
          confluenceScore: realConfluence, compositeConfidence,
          evidenceCoordinationStatus: evidenceCoordination?.status ?? null,
        });

        if (tradePolicy.overridden && signalData) {
          console.log(`[Trade Policy] Overriding ${originalGeminiVerdict} → WAIT for ${asset}: ${tradePolicy.hard_vetoes.join(' ')}`);
          signalData.verdict = 'WAIT';
          realVerdict = 'WAIT';
          responseText += `\n\n---\n> 🛑 **Trade Policy Override: ${originalGeminiVerdict.replace(/_/g,' ')} → WAIT**\n` +
            tradePolicy.hard_vetoes.map(v => `> - ${v}`).join('\n') +
            `\n> This is a deterministic safety check, applied after Gemini's analysis — it cannot be reasoned around. ` +
            `The analysis above reflects Gemini's original view of the setup; treat the verdict as WAIT regardless of what it says.`;
        }
        if (confidenceClamp.wasClamped) {
          console.log(`[Trade Policy] Confidence adjustment clamped for ${asset}: Gemini reported ${geminiReportedConfidence}%, engine final ${engineFinalConfidence}%, clamped to ${confidenceClamp.final}%.`);
          responseText += `\n\n---\n> ⚠️ **Confidence adjustment capped:** Gemini's reported confidence (${geminiReportedConfidence}%) differed from the engine's Final Confidence (${engineFinalConfidence}%) by more than the ±${CONFIDENCE_ADJUSTMENT_CAP}-point limit. Using ${confidenceClamp.final}% instead.`;
        }
        // Use the clamped confidence everywhere downstream instead of trusting
        // either the raw engine number alone (loses Gemini's real context) or
        // Gemini's uncapped self-report (the original drift bug).
        const finalReportedConfidence = confidenceClamp.final;
        // Correct the "Reported Confidence: X%" prose line Gemini wrote in the
        // DECISION section, same pattern as the Position Size correction below
        // — never trust free text for a number that must be internally
        // consistent with everything else in the report.
        responseText = responseText.replace(
          /Reported Confidence:\s*\d+(\.\d+)?%/i,
          `Reported Confidence: ${finalReportedConfidence}%`
        );

        const verdictEmoji: Record<string, string> = {
          'EXECUTE':              '🟢',
          'EXECUTE_WITH_CAUTION': '🟡',
          'WAIT':                 '🔵',
          'AVOID':                '🔴',
        };
        const verdictLabel2 = realVerdict.replace(/_/g, ' ');
        const emoji = verdictEmoji[realVerdict] || '⚪';

        let confidenceBucket = 'UNKNOWN';
        if (compositeConfidence !== null) {
          if (compositeConfidence >= 65) confidenceBucket = 'STRONG';
          else if (compositeConfidence >= 50) confidenceBucket = 'MODERATE';
          else if (compositeConfidence >= 35) confidenceBucket = 'WEAK';
          else confidenceBucket = 'VERY WEAK';
        }

        const sampleSize = summary.backtest?.wilson_interval?.total ?? null;
        const reliability = summary.backtest?.wilson_interval?.sample_reliability ?? null;

        let glowingHeader = '';
        if (realVerdict.startsWith('EXECUTE') || realVerdict === 'WAIT' || realVerdict === 'AVOID') { // To ensure we always output something if it's actionable
          if (realDirection === 'BULLISH') {
            glowingHeader = `<div class="relative mb-6 p-[2px] rounded-2xl bg-gradient-to-r from-emerald-400 via-emerald-500 to-teal-500 animate-pulse shadow-[0_0_30px_rgba(16,185,129,0.5)]">
  <div class="flex items-center justify-center gap-3 bg-slate-900 rounded-2xl py-4 px-6">
    <span class="text-emerald-400 animate-bounce text-2xl">⬆️</span>
    <span class="text-transparent bg-clip-text bg-gradient-to-r from-emerald-300 to-teal-300 text-3xl font-black uppercase tracking-[0.2em] drop-shadow-[0_0_10px_rgba(52,211,153,0.8)]">BUY SIGNAL</span>
  </div>
</div>\n\n`;
          } else if (realDirection === 'BEARISH') {
            glowingHeader = `<div class="relative mb-6 p-[2px] rounded-2xl bg-gradient-to-r from-rose-400 via-red-500 to-orange-500 animate-pulse shadow-[0_0_30px_rgba(244,63,94,0.5)]">
  <div class="flex items-center justify-center gap-3 bg-slate-900 rounded-2xl py-4 px-6">
    <span class="text-rose-400 animate-bounce text-2xl">⬇️</span>
    <span class="text-transparent bg-clip-text bg-gradient-to-r from-rose-300 to-orange-300 text-3xl font-black uppercase tracking-[0.2em] drop-shadow-[0_0_10px_rgba(251,113,133,0.8)]">SELL SIGNAL</span>
  </div>
</div>\n\n`;
          }
        }

        summaryCard = glowingHeader + `## ${emoji} ${verdictLabel2}`;
        if (realDirection !== 'NEUTRAL') summaryCard += ` — ${realDirection}`;
        summaryCard += `\n\n`;
        summaryCard += `| Metric | Value |\n|---|---|\n`;
        summaryCard += `| Confidence | ${compositeConfidence !== null ? compositeConfidence + '%' : 'N/A'} (${confidenceBucket}) |\n`;
        summaryCard += `| Theoretical Win Probability | ${realWinPct !== null ? realWinPct + '%' : 'N/A'} |\n`;
        summaryCard += `| Confluence Score | ${realConfluence !== null ? realConfluence + '/100' : 'N/A'} |\n`;
        summaryCard += `| Expected Value | ${realEV !== null ? realEV + 'R' : 'N/A'} |\n`;
        if (sampleSize !== null) {
          summaryCard += `| Statistical Reliability | ${reliability} (n=${sampleSize}) |\n`;
        }
        if (signalData?.entry_low) {
          summaryCard += `| Entry Zone | ${signalData.entry_low} - ${signalData.entry_high} |\n`;
          summaryCard += `| Stop Loss | ${signalData.sl} |\n`;
          summaryCard += `| Target 1 | ${signalData.tp1} |\n`;
        }
        summaryCard += `\n---\n\n`;

        if(signalData) {
          // Reuse the recalc computed earlier (before the Trade Policy gate)
          // rather than calling the same stateless operation twice. If the
          // policy just overrode the verdict to WAIT, there's no trade to
          // size — skip this block entirely rather than showing a position
          // size for a trade that won't be taken.
          let recalc = (signalData.verdict === 'EXECUTE' || signalData.verdict === 'EXECUTE_WITH_CAUTION') ? earlyRecalc : null;
          if (signalData.entry_low && signalData.sl && signalData.tp1 &&
              (signalData.verdict === 'EXECUTE' || signalData.verdict === 'EXECUTE_WITH_CAUTION')) {
            if (recalc && !recalc.error) {
              // Overwrite whatever lot size / risk text Gemini wrote with the verified number
              const correctedLine = `- **Position Size:** ${recalc.lot_size} lots — risks $${recalc.risk_amount_usd} (${recalc.risk_pct_actual}% of account)`;
              responseText = responseText.replace(
                /- \*\*Position Size:\*\*[^\n]*/i,
                correctedLine
              );
              if (recalc.mismatch_warning) {
                responseText = responseText.replace(
                  correctedLine,
                  `${correctedLine}\n  ⚠️ *${recalc.mismatch_warning}*`
                );
              }
              // Store the verified figures for the signal save
              signalData.lot_size = recalc.lot_size;
              signalData.risk_amount_usd = recalc.risk_amount_usd;
            } else {
              // If recalculation fails, do not silently trust Gemini's number — flag it
              responseText = responseText.replace(
                /- \*\*Position Size:\*\*[^\n]*/i,
                `- **Position Size:** ⚠️ Could not verify — recalculate manually before trading. Risk = ${riskPct || 1}% of $${accountSize || 10000} account, SL distance = |entry − invalidation|.`
              );
            }
          }

          const sr = await runPythonOperation({
            operation: 'save_signal',
            signal: {

            ...signalData,
            asset, mode,
            htf_trend:  summary.htf_trend || '',
            etf_trend:  etfData.trend || '',
            rsi_htf:    htfData.indicators?.rsi?.value || null,
            atr:        etfData.atr || null,
            regime:     etfData.regime?.regime || '',
            session:    summary.session?.session || '',
            // v23: link this executed trade back to the active thesis (if
            // any) that produced it, so its eventual WIN/LOSS can feed the
            // TPC recovery-score learning loop in calc_tpc_recovery_scores().
            thesis_id:  summary.active_thesis?.id ?? null,
          }});
          if (numberMismatchDetected) {
            responseText += `\n\n> ⚠️ **Data integrity check:** The AI's self-reported confidence numbers didn't match the engine's calculated values — the engine's real numbers were used instead. This has been logged for review.`;
          }
          if(sr?.signal_id) {
            responseText = responseText.replace(/SIGNAL_JSON_START[\s\S]*?SIGNAL_JSON_END/g, '').trim();
            const verdictLabel = signalData.verdict.replace(/_/g, ' ');
            if (sr.was_reconfirmation) {
              responseText += `\n\n---\n> 🔁 **Signal #${sr.signal_id} re-confirmed** — this setup is unchanged from your last check. No duplicate entry created.`;
            } else if (sr.superseded_id) {
              responseText += `\n\n---\n> 📊 **Signal #${sr.signal_id} recorded (${verdictLabel})** — supersedes signal #${sr.superseded_id}, which was still open. #${sr.superseded_id} marked SUPERSEDED, not won/lost.`;
            } else {
              responseText += `\n\n---\n> 📊 **Signal #${sr.signal_id} recorded (${verdictLabel})** — outcome tracked automatically.`;
            }

            // QUANT-X RESEARCH BRAIN — capture this signal as a permanent
            // research case. Skipped on re-confirmation (same setup already
            // captured). Fully advisory / non-blocking: a failure here must
            // never affect the signal that was already saved above.
            if (!sr.was_reconfirmation) {
              runPythonOperation({
                operation: 'research_capture_signal',
                payload: {
                  asset, mode,
                  direction: signalData.direction,
                  verdict: signalData.verdict,
                  engine_summary: summary,
                  thesis_id: summary.active_thesis?.id ?? null,
                  signal_id: sr.signal_id,
                },
              }).catch((e: any) => console.log('Research Brain capture (non-fatal):', e.message));
            }
          } else {
            // Previously a failed save (sr.status === 'failed', or a
            // transport-level {error:...}) was silently ignored here — the
            // JSON block was still stripped and the response looked
            // identical to a successful save. Now it's surfaced.
            responseText = responseText.replace(/SIGNAL_JSON_START[\s\S]*?SIGNAL_JSON_END/g, '').trim();
            console.log('Signal save failed:', sr?.error || sr?.status || 'unknown');
            responseText += `\n\n---\n> ⚠️ **This signal was NOT saved to the database**${sr?.error ? ` (${sr.error})` : ''}. It will not appear in the ledger and its outcome will not be tracked. Please retry.`;
          }
        } else {
          // Clean up JSON block even if not saved
          responseText = responseText.replace(/SIGNAL_JSON_START[\s\S]*?SIGNAL_JSON_END/g, '').trim();
        }

        // FIXED (v29): previously this re-derived the verdict by string-matching
        // responseText, which still contained Gemini's ORIGINAL "VERDICT: EXECUTE
        // WITH CAUTION" line even after the Trade Policy Engine overrode it to
        // WAIT above — meaning a hard-vetoed trade could still get a thesis saved
        // and committed into the Trade Lifecycle Engine (a real trade opened)
        // despite the report saying WAIT. Use the authoritative post-policy
        // signalData.verdict instead — it's already been through the override.
        const isExecuteVerdict = signalData?.verdict === 'EXECUTE' || signalData?.verdict === 'EXECUTE_WITH_CAUTION';
        if (isExecuteVerdict && signalData && signalData.direction) {
          // Try to extract a structural invalidation reason from the narrative
          const structuralAnchorMatch = responseText.match(/Structural Anchor:\s*([^\n]+)/i);
          const invalidationReasonMatch = responseText.match(/Invalidation(?:\s+Reason)?:\s*([^\n]+)/i);

          const thesisResult = await runPythonOperation({
            operation: 'create_thesis',
            thesis: {
              asset, mode,
              direction: signalData.direction === 'Bullish' || signalData.direction === 'BULLISH' ? 'BULLISH' : 'BEARISH',
              confluence_score: summary.ml_score?.score || null,
              htf_trend: summary.htf_trend || '',
              etf_trend: summary.etf_trend || '',
              entry_low: signalData.entry_low, entry_high: signalData.entry_high,
              sl: signalData.sl, tp1: signalData.tp1, tp2: signalData.tp2, tp3: signalData.tp3,
              invalidation_price: signalData.sl,  // SL doubles as the hard invalidation level
              invalidation_reason: invalidationReasonMatch?.[1] || 'Stop loss breach',
              structural_anchor: structuralAnchorMatch?.[1] || 'See execution plan entry zone',
            }
          }).catch((e:any) => { console.log('Thesis save failed (transport-level, non-fatal):', e.message); return {status:'failed', error: e.message}; });

          // Previously this result was discarded (only logged on transport
          // failure). A DB-level failure (status:'failed', thesis_id:null)
          // looked identical to success. Surface it now.
          if (!thesisResult || thesisResult.status === 'failed') {
            console.log('Thesis save failed:', thesisResult?.error || 'unknown DB error');
            responseText += `\n\n---\n> ⚠️ **Warning:** the trade thesis could not be saved to the database${thesisResult?.error ? ` (${thesisResult.error})` : ''}. Future runs may not recognize this as an existing position.`;
          }

          // v25: TRADE LIFECYCLE ENGINE — the commit point for Case 1-4
          // (create / revise / invalidate / block-or-replace opposite
          // direction). Deliberately uses summary.mode_label (the engine's
          // OWN computed mode string) rather than the raw `mode` request
          // param — this guarantees it always matches exactly what
          // run_engine()'s automatic price-based outcome checker used for
          // this same asset, so a trade can never be created under one
          // mode label and checked under a slightly different one.
          const tleDirection = signalData.direction === 'Bullish' || signalData.direction === 'BULLISH' ? 'BULLISH' : 'BEARISH';
          const tleEntry = (signalData.entry_low != null && signalData.entry_high != null)
            ? (signalData.entry_low + signalData.entry_high) / 2 : signalData.entry_low ?? signalData.entry_high;
          const tleResult = await runPythonOperation({
            operation: 'tle_process_signal',
            signal: {
              asset, mode: summary.mode_label || mode,
              direction: tleDirection,
              entry: tleEntry, sl: signalData.sl, tp1: signalData.tp1, tp2: signalData.tp2, tp3: signalData.tp3,
              current_price: etfData.current_price ?? summary.current_price ?? null,
              atr: etfData.atr || null,
              thesis_id: summary.active_thesis?.id ?? null,
              confluence_score: summary.ml_score?.score || null,
              win_probability_pct: summary.tle_active_trade?.win_probability_pct ?? null,
              trade_confidence: summary.thesis_health?.trade_confidence ?? null,
              execution_confidence: summary.thesis_health?.execution_confidence ?? null,
              structural_anchor: structuralAnchorMatch?.[1] || null,
              invalidation_price: signalData.sl,
              invalidation_reason: invalidationReasonMatch?.[1] || null,
              htf_trend: summary.htf_trend || '', etf_trend: summary.etf_trend || '',
              regime: etfData.regime?.regime || '', session: summary.session?.session || '',
              // Case 3 (INVALIDATED) uses the SAME deterministic checklist
              // the TPC engine already computed this run — never a second,
              // possibly-inconsistent judgment call.
              tpc_checklist: summary.tpc_checklist || null,
            }
          }).catch((e:any) => { console.log('TLE process_signal failed (transport-level, non-fatal):', e.message); return {action:'ERROR', message: e.message}; });

          // Previously this result was completely discarded (only .catch()
          // was handled, and even that only logged to the server console).
          // That meant a failed DB write — e.g. from the SQLite lock
          // contention fixed in engine.py's get_conn() — looked to the
          // trader exactly like a successful trade save. Now any
          // {action:'ERROR', ...} result (whether from a transport failure
          // above, or a genuine DB failure reported by process_trade_signal)
          // is appended to the response so it's actually visible.
          if (tleResult && tleResult.action === 'ERROR') {
            console.log('TLE process_signal error:', tleResult.message);
            responseText += `\n\n---\n> ⚠️ **Trade Lifecycle Engine warning:** ${tleResult.message || 'Unknown error persisting trade.'}`;
          } else if (tleResult && tleResult.error) {
            console.log('TLE process_signal transport error:', tleResult.error);
            responseText += `\n\n---\n> ⚠️ **Trade Lifecycle Engine warning:** could not reach the trade database (${tleResult.error}). This trade may not have been saved — check the ledger.`;
          }
        }
        finalSignalData = signalData;
        if (firebaseDb && signalData) {
          try {
            await addDoc(collection(firebaseDb, "signals"), {
              asset, mode,
              direction: signalData.direction || null,
              verdict: signalData.verdict || null,
              entry_low: signalData.entry_low || null,
              entry_high: signalData.entry_high || null,
              sl: signalData.sl || null,
              tp1: signalData.tp1 || null,
              tp2: signalData.tp2 || null,
              tp3: signalData.tp3 || null,
              score: signalData.score || null,
              analysis_text: responseText || null,
              createdAt: new Date()
            });
            console.log("Saved signal to Firebase");
          } catch(err:any) {
            console.error("Failed to save to Firebase:", err.message);
          }
        }

      } catch(saveErr:any){ console.log('Signal save:',saveErr.message); }

      // v29: the old "Tech✗ Quant✓B" format was ambiguous — ✗ meant the
      // counsel's API call failed/timed out (not "disagrees with the trade"),
      // which reads as a much scarier signal than it should. Spelled out.
      const counselStatusStr = (c: CounselVerdict) => {
        if (c.conclusion === 'UNAVAILABLE') return 'Unavailable';
        const label = c.conclusion === 'BULLISH' ? 'Supports BUY' : c.conclusion === 'BEARISH' ? 'Supports SELL' : 'Neutral';
        return `${label} (${c.confidence}%)`;
      };
      const departmentSummary = `Dept — Technical: ${counselStatusStr(technicalCounsel)} | Quantitative: ${counselStatusStr(quantCounsel)}` +
        (evidenceCoordination.status==='CONFLICT' ? ` | ⚖️ Rebuttal round: ${evidenceCoordination.reason || 'disagreement resolved'}` : '');
      const aiFooter = [
        `Analysis: ${aiUsed}`,
        chiefOfStaffBrief ? `Research: Chief of Staff` : (departmentVerdictsBlock.includes('unavailable this run') && technicalCounsel.conclusion==='UNAVAILABLE' && quantCounsel.conclusion==='UNAVAILABLE' ? `Research: SKIPPED` : `Research: Counsels only (no brief)`),
        departmentSummary,
        `News: ${(newsData as any).freshCount || 0} fresh / ${(newsData as any).staleCount || 0} older`,
      ].join(' │ ');

      if (chiefOfStaffBrief) {
        const quotedBrief = chiefOfStaffBrief.replace(/\n/g, '\n> ');
        responseText = summaryCard + `### 🧠 Executive Brief (Chief of Staff)\n> *Synthesizes the Technical Counsel and Quantitative Counsel verdicts below, incorporating QUANT-X Research Brain historical evidence, generated before the final verdict:*\n>\n> ${quotedBrief}\n\n---\n\n` + responseText;
      } else if (technicalCounsel.conclusion !== 'UNAVAILABLE' || quantCounsel.conclusion !== 'UNAVAILABLE') {
        const techLine = technicalCounsel.conclusion !== 'UNAVAILABLE' ? `**Technical Counsel:** ${technicalCounsel.conclusion} (${technicalCounsel.confidence}%) — ${technicalCounsel.reasoning}` : '';
        const quantLine = quantCounsel.conclusion !== 'UNAVAILABLE' ? `**Quantitative Counsel:** ${quantCounsel.conclusion} (${quantCounsel.confidence}%) — ${quantCounsel.reasoning}` : '';
        responseText = summaryCard + `### 🧠 Research Department Verdicts (Chief of Staff unavailable)\n> ${[techLine, quantLine].filter(Boolean).join('\n>\n> ')}\n\n---\n\n` + responseText;
      } else if (summaryCard) {
        responseText = summaryCard + responseText;
      }

      responseText += `\n\n---\n*${aiFooter}*`;

      console.log(`Done. AI:${aiUsed} | News:${newsData.freshCount}fresh/${newsData.staleCount}stale | ${departmentSummary} | Brief:${chiefOfStaffBrief?'YES':'NO'}`);
      res.json({result:responseText, signalData: finalSignalData});

    } catch(err:any){ console.log('Error:',err); res.status(500).json({error:err.message}); } finally { analysisInProgress = false; }
  });

  if(process.env.NODE_ENV!=='production'){
    const vite=await createViteServer({server:{middlewareMode:true},appType:'spa'});
    app.use(vite.middlewares);
  } else {
    const distPath=path.join(process.cwd(),'dist');
    app.use(express.static(distPath));
    app.get('*all',(req,res)=>res.sendFile(path.join(distPath,'index.html')));
  }

  app.listen(PORT,'0.0.0.0',()=>{
    console.log(`QUANT-X on http://localhost:${PORT}`);
    console.log('');
    console.log('=== API KEY STATUS ===');
    console.log(`Gemini:       ${process.env.GEMINI_API_KEY     ? '✅ configured' : '❌ MISSING'}`);
    console.log(`GPT-4o:       ${process.env.GITHUB_TOKEN       ? '✅ configured' : '⚠️  not set'}`);
    console.log(`GPT-4.1-mini: ${process.env.GITHUB_TOKEN2      ? '✅ configured' : '⚠️  not set'}`);
    console.log(`NVIDIA NIM:   ${process.env.NVIDIA_API_KEY     ? '✅ configured (Technical Counsel primary, CIO fallback #1)' : '⚠️  not set — Technical Counsel starts from GitHub Models instead, CIO fallback chain skips Nemotron'}`);
    console.log(`OpenRouter:   ${process.env.OPENROUTER_API_KEY ? '✅ configured (Quantitative Counsel: DeepSeek R1 free→paid primary; Chief of Staff: Qwen3.6-Plus [free] primary)' : '⚠️  not set — Quantitative Counsel and Chief of Staff start from GitHub Models/Gemini instead'}`);
    console.log('======================');
    console.log('');
    console.log(`AI Chain (CIO/Judge): Gemini 2.5 Flash → NVIDIA Nemotron → GPT-4o (GITHUB_TOKEN) → GPT-4.1-mini (GITHUB_TOKEN2) → Rule-based`);
    console.log(`Research Department: Technical Counsel (NVIDIA Nemotron → GitHub Models → Gemini 2.5 Flash) + Quantitative Counsel (DeepSeek R1 free→paid → OpenRouter free-tier → GitHub Models → Gemini 2.5 Flash) → Chief of Staff (Qwen3.6-Plus [free] → Gemini 2.5 Flash → GitHub Models) + QUANT-X Research Brain`);
    console.log(`GPT-4o token: ${process.env.GITHUB_TOKEN?'✅ CONFIGURED':'❌ NOT SET'}`);
    console.log(`GPT-4.1-mini token: ${process.env.GITHUB_TOKEN2?'✅ CONFIGURED':'❌ NOT SET'}`);
    const runOutcomeCheck=async()=>{
      try {
        const r=await runPythonOperation({operation:'check_outcomes',asset:null});
        if(r.updated>0){ console.log(`[Outcomes] ${r.checked} checked, ${r.updated} updated.`); r.details?.filter((d:any)=>d.outcome&&d.outcome!=='STILL OPEN').forEach((d:any)=>console.log(`  #${d.id} ${d.asset}: ${d.outcome} PnL:${d.pnl_atr}ATR`)); }
      } catch(e:any){ console.log('Outcome check:',e.message); }
    };
    setTimeout(runOutcomeCheck,5*60*1000);
    setInterval(runOutcomeCheck,30*60*1000);

    // ─── Research Brain durability restore (v29 memory architecture) ────
    // This app's local filesystem (research_brain.db included) is not
    // guaranteed to survive a restart/redeploy in its current hosting
    // environment (Google AI Studio has no persistent disk guarantee).
    // On every boot, check whether the local Research Brain DB looks
    // empty; if so, pull every previously-archived resolved case back
    // down from the GitHub memory repo and replay it in. No-ops cleanly
    // if GITHUB_MEMORY_TOKEN/GITHUB_MEMORY_REPO aren't configured, or if
    // the local DB already has history (e.g. this is a fast reload, not
    // a fresh container).
    const restoreResearchMemory = async () => {
      try {
        const emptyCheck = await runPythonOperation({operation:'research_check_local_empty'});
        if (!emptyCheck?.empty) {
          console.log(`[Research Memory] Local DB already has history — skipping GitHub restore.`);
          return;
        }
        console.log(`[Research Memory] Local research_brain.db looks empty — attempting restore from GitHub...`);
        const restoreResult = await runPythonOperation({operation:'research_restore_from_github'});
        if (restoreResult?.status === 'SKIPPED_NOT_CONFIGURED') {
          console.log(`[Research Memory] GITHUB_MEMORY_TOKEN/GITHUB_MEMORY_REPO not set — starting with a fresh, empty Research Brain.`);
        } else if (restoreResult?.status === 'CONFIG_ERROR') {
          // Deliberately loud and impossible to miss — this means
          // GITHUB_MEMORY_TOKEN/GITHUB_MEMORY_REPO are SET but WRONG (bad
          // token, wrong repo name/owner), which silently produces the
          // exact same "0 cases restored" output as a legitimately fresh
          // repo would. Without this distinct branch, memory persistence
          // could be completely broken for weeks with nothing in the logs
          // to suggest why.
          console.log(`\n⚠️⚠️⚠️ [Research Memory] CONFIGURATION ERROR — memory persistence is NOT working: ${restoreResult.error}`);
          console.log(`⚠️⚠️⚠️ Trades will still execute normally, but nothing will be saved to GitHub until this is fixed.\n`);
        } else if (restoreResult?.status === 'OK') {
          console.log(`[Research Memory] Restored ${restoreResult.restored} case(s) from GitHub (${restoreResult.skipped_already_local||0} already local, ${restoreResult.failed||0} failed). ${restoreResult.restored === 0 ? '(Normal if repo is new/empty)' : ''}`);
        } else {
          console.log(`[Research Memory] Restore did not complete cleanly:`, restoreResult);
        }
      } catch(e:any) {
        console.log('[Research Memory] Restore check failed (non-fatal):', e.message);
      }
    };
    restoreResearchMemory();

    console.log(`GitHub Memory:   ${process.env.GITHUB_MEMORY_TOKEN && process.env.GITHUB_MEMORY_REPO ? '✅ configured ('+process.env.GITHUB_MEMORY_REPO+')' : '⚠️  not set — Research Brain will NOT survive a restart'}`);
    console.log(`Telegram Ledger: ${process.env.TELEGRAM_BOT_TOKEN && process.env.TELEGRAM_CHAT_ID ? '✅ configured' : '⚠️  not set — no trade notifications'}`);
  });
}

// ─── Compact prompt builder for fallback models ───────────────────────────────
function buildCompactPrompt(
  asset:string, mode:string,
  timeframes:{granularity:number;label:string}[],
  candlesByTF:Record<string,Candle[]>,
  engineBlock:string, newsBlock:string, reasoningBlock:string,
  calWarning:string, hasHighImpact:boolean, calHardPause:boolean,
  researchEvidenceBlock:string = ''
): string {
  // Price summary only — no raw CSV — keeps tokens low for fallback models
  let priceSummary = `# PRICE SUMMARY — ${asset}\nFetched:${new Date().toISOString()}\n`;
  for(const tf of timeframes){
    const c=candlesByTF[tf.label];
    if(c?.length>0){
      const last=c[c.length-1]; const first=c[0];
      const high=Math.max(...c.slice(-20).map((x:Candle)=>x.high));
      const low =Math.min(...c.slice(-20).map((x:Candle)=>x.low));
      priceSummary+=`${tf.label}: Current=${last.close} 20-candle-range=${low}-${high} From=${first.date} To=${last.date}\n`;
    }
  }
  return [
    priceSummary, engineBlock, researchEvidenceBlock, newsBlock, reasoningBlock, calWarning,
    `Perform complete institutional analysis for ${asset} in ${mode}.`,
    `BIDIRECTIONAL: Analyse both bull and bear scenarios.`,
    `NEWS: Only cite FRESH or BREAKING items.`,
    `LEVELS: Use engine results for all prices. Never "wait for tap" on MITIGATED level.`,
    calHardPause ? 'CALENDAR HARD PAUSE. PRE-EVENT SETUP BRIEF only.'
      : hasHighImpact ? '⚠️ HIGH-IMPACT EVENT. Trade pause warning required.'
      : 'No high-impact events.',
  ].join('\n\n');
}

startServer();
