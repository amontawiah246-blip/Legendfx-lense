import React, { useState, useEffect } from 'react';
import { motion } from 'motion/react';
import {
  TrendingUp, TrendingDown, RefreshCw, Activity, Target, Shield,
  BarChart3, Calendar, ChevronDown, ChevronRight, History,
} from 'lucide-react';

interface ActiveTrade {
  id: number;
  asset: string;
  mode: string;
  direction: string;
  entry: number;
  sl: number;
  tp1: number | null;
  tp2: number | null;
  tp3: number | null;
  tp1_hit_at: string | null;
  tp2_hit_at: string | null;
  sl_moved_to_breakeven: number;
  revision_number: number;
  created_at: string;
}

interface HistoryTrade {
  trade_id: number;
  asset: string;
  direction: string;
  original_entry: number;
  final_entry: number;
  final_sl: number;
  outcome: string;
  exit_price: number | null;
  exit_reason: string | null;
  r_multiple: number | null;
  opened_at: string;
  closed_at: string;
  holding_time_minutes: number | null;
  revision_count: number;
  tp1_hit: number;
  tp2_hit: number;
  tp3_hit: number;
}

interface PeriodStats {
  total_trades: number;
  scoreable_trades?: number;
  wins: number;
  losses: number;
  breakeven: number;
  invalidated: number;
  cancelled: number;
  win_rate_pct: number | null;
  loss_rate_pct: number | null;
  breakeven_rate_pct?: number;
  conservative_win_rate_pct?: number;
  profit_factor?: number | string;
  expectancy_r?: number;
  total_r?: number;
  avg_win_r?: number;
  avg_loss_r?: number;
  avg_holding_time_minutes?: number;
  max_consecutive_wins?: number;
  max_consecutive_losses?: number;
  tp1_hit_pct?: number;
  tp2_hit_pct?: number;
  tp3_hit_pct?: number;
  sharpe_ratio?: number;
  sortino_ratio?: number;
  max_drawdown_r?: number;
  recovery_factor?: number | string;
  note?: string;
}

interface ArchiveEntry {
  label: string;
  period_start: string;
  [key: string]: any;
}

interface LedgerData {
  active_trades: ActiveTrade[];
  trade_history: HistoryTrade[];
  stats_today: PeriodStats;
  stats_this_week: PeriodStats;
  stats_this_month: PeriodStats;
  stats_this_year: PeriodStats;
  stats_all_time: PeriodStats;
  weekly_archives: ArchiveEntry[];
  monthly_archives: ArchiveEntry[];
  yearly_archives: ArchiveEntry[];
}

const PERIODS = [
  { key: 'stats_today', label: 'Today' },
  { key: 'stats_this_week', label: 'This Week' },
  { key: 'stats_this_month', label: 'This Month' },
  { key: 'stats_this_year', label: 'This Year' },
  { key: 'stats_all_time', label: 'All Time' },
] as const;

const outcomeBadge = (outcome: string) => {
  switch (outcome) {
    case 'WIN': return 'bg-emerald-50 text-emerald-700 border-emerald-200';
    case 'BREAKEVEN': return 'bg-blue-50 text-blue-700 border-blue-200';
    case 'LOSS': return 'bg-rose-50 text-rose-700 border-rose-200';
    case 'INVALIDATED': return 'bg-amber-50 text-amber-700 border-amber-200';
    case 'CANCELLED': return 'bg-slate-100 text-slate-500 border-slate-200';
    default: return 'bg-slate-100 text-slate-600 border-slate-200';
  }
};

const fmtDate = (iso: string) => {
  try {
    const d = new Date(iso);
    return d.toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' }) +
      ' · ' + d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  } catch { return iso; }
};

const fmtHolding = (mins: number | null | undefined) => {
  if (mins == null) return '—';
  if (mins < 60) return `${Math.round(mins)}m`;
  const h = Math.floor(mins / 60);
  const m = Math.round(mins % 60);
  return `${h}h ${m}m`;
};

interface TradeLedgerProps {
  currentAsset: string;
  lastAnalysisCompletedAt?: number;
}

export function TradeLedger({ currentAsset, lastAnalysisCompletedAt }: TradeLedgerProps) {
  const [data, setData] = useState<LedgerData | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [scope, setScope] = useState<'ALL' | 'SELECTED'>('ALL');
  const [period, setPeriod] = useState<typeof PERIODS[number]['key']>('stats_this_week');
  const [showArchives, setShowArchives] = useState(false);

  const fetchLedger = async () => {
    setIsLoading(true);
    try {
      const assetParam = scope === 'SELECTED' ? `?asset=${currentAsset}` : '';
      const res = await fetch(`/api/tle-ledger${assetParam}`);
      if (res.ok) {
        const json = await res.json();
        if (json && !json.error) setData(json);
      }
    } catch (e) {
      console.error('Failed to fetch trade ledger:', e);
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => { fetchLedger(); }, [scope, currentAsset]);
  useEffect(() => { if (lastAnalysisCompletedAt) fetchLedger(); }, [lastAnalysisCompletedAt]);

  const stats = data?.[period];

  return (
    <div className="space-y-4">
      {/* Header + scope toggle */}
      <div className="bg-white border border-slate-200 p-5 rounded-2xl text-left shadow-sm">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-[14px] font-sans text-slate-500 font-medium flex items-center gap-1.5">
              <History className="w-4 h-4 text-orange-500" />
              Trade Lifecycle Ledger
            </h3>
            <p className="text-[10px] text-slate-450 font-sans mt-0.5 leading-normal">
              Permanent, professional-grade record — every trade tracked from entry to final outcome.
            </p>
          </div>
          <button
            onClick={fetchLedger}
            disabled={isLoading}
            className="p-2 hover:bg-slate-50 text-slate-400 hover:text-slate-800 rounded-lg cursor-pointer border border-slate-200"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isLoading ? 'animate-spin' : ''}`} />
          </button>
        </div>
        <div className="flex bg-slate-100 p-0.5 rounded-lg border border-slate-200 font-sans text-[9px] font-bold mt-3 w-fit">
          {(['ALL', 'SELECTED'] as const).map(s => (
            <button
              key={s}
              onClick={() => setScope(s)}
              className={`py-1 px-3 rounded text-center transition-all cursor-pointer ${scope === s ? 'bg-white text-slate-950 shadow-sm font-black' : 'text-slate-500 hover:text-slate-800'}`}
            >
              {s === 'ALL' ? 'All Assets' : currentAsset}
            </button>
          ))}
        </div>
      </div>

      {/* Active trade card */}
      {data && data.active_trades.length > 0 && data.active_trades.map(t => {
        const isLong = t.direction === 'BULLISH';
        const stage = t.tp2_hit_at ? 'PARTIAL WIN (TP2 secured)' : t.tp1_hit_at ? 'PARTIAL WIN (TP1 secured, SL at breakeven)' : 'ACTIVE';
        return (
          <div key={t.id} className="bg-white border border-orange-200 p-5 rounded-2xl text-left shadow-sm">
            <div className="flex items-center justify-between mb-3">
              <div className="flex items-center gap-2">
                {isLong ? <TrendingUp className="w-4 h-4 text-emerald-600" /> : <TrendingDown className="w-4 h-4 text-rose-600" />}
                <span className="font-sans font-black text-sm">{t.asset}</span>
                <span className="font-mono text-[9px] text-slate-400">#{t.id} · rev {t.revision_number}</span>
              </div>
              <span className="text-[9px] font-bold uppercase px-2 py-1 rounded-md border bg-amber-50 text-amber-700 border-amber-200">
                {stage}
              </span>
            </div>
            <div className="grid grid-cols-4 gap-2 font-mono text-[10px]">
              <div><span className="text-slate-400 block">Entry</span>{t.entry}</div>
              <div><span className="text-slate-400 block">SL {t.sl_moved_to_breakeven ? '(BE)' : ''}</span>{t.sl}</div>
              <div><span className="text-slate-400 block">TP1{t.tp1_hit_at ? ' ✓' : ''}</span>{t.tp1 ?? '—'}</div>
              <div><span className="text-slate-400 block">TP3</span>{t.tp3 ?? '—'}</div>
            </div>
          </div>
        );
      })}

      {/* Period stats */}
      <div className="bg-white border border-slate-200 rounded-2xl shadow-sm overflow-hidden">
        <div className="flex overflow-x-auto border-b border-slate-100 font-sans text-[10px] font-bold">
          {PERIODS.map(p => (
            <button
              key={p.key}
              onClick={() => setPeriod(p.key)}
              className={`px-4 py-2.5 whitespace-nowrap cursor-pointer transition-colors ${period === p.key ? 'text-orange-600 border-b-2 border-orange-500' : 'text-slate-400 hover:text-slate-700'}`}
            >
              {p.label}
            </button>
          ))}
        </div>

        <div className="p-4">
          {!stats || stats.total_trades === 0 ? (
            <p className="text-[11px] text-slate-400 font-sans py-4 text-center">
              {stats?.note || 'No closed trades in this period yet.'}
            </p>
          ) : (
            <>
              <div className="grid grid-cols-3 gap-3 mb-4">
                <StatCard label="Win Rate" value={`${stats.win_rate_pct}%`} sub={`${stats.wins}W / ${stats.losses}L`} positive={(stats.win_rate_pct ?? 0) >= 50} />
                <StatCard label="Expectancy" value={`${(stats.expectancy_r ?? 0) >= 0 ? '+' : ''}${stats.expectancy_r}R`} sub={`Total ${stats.total_r}R`} positive={(stats.expectancy_r ?? 0) >= 0} />
                <StatCard label="Profit Factor" value={`${stats.profit_factor}`} sub={`Breakeven ${stats.breakeven_rate_pct}%`} positive={typeof stats.profit_factor === 'number' ? stats.profit_factor >= 1 : true} />
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-[10px] font-mono">
                <MiniStat icon={<BarChart3 className="w-3 h-3" />} label="Sharpe" value={stats.sharpe_ratio} />
                <MiniStat icon={<Activity className="w-3 h-3" />} label="Sortino" value={stats.sortino_ratio} />
                <MiniStat icon={<Shield className="w-3 h-3" />} label="Max DD" value={stats.max_drawdown_r != null ? `${stats.max_drawdown_r}R` : '—'} />
                <MiniStat icon={<Target className="w-3 h-3" />} label="Recovery" value={stats.recovery_factor} />
                <MiniStat icon={<Target className="w-3 h-3" />} label="TP1 Hit%" value={stats.tp1_hit_pct != null ? `${stats.tp1_hit_pct}%` : '—'} />
                <MiniStat icon={<Target className="w-3 h-3" />} label="TP2 Hit%" value={stats.tp2_hit_pct != null ? `${stats.tp2_hit_pct}%` : '—'} />
                <MiniStat icon={<Target className="w-3 h-3" />} label="TP3 Hit%" value={stats.tp3_hit_pct != null ? `${stats.tp3_hit_pct}%` : '—'} />
                <MiniStat icon={<Activity className="w-3 h-3" />} label="Avg Hold" value={fmtHolding(stats.avg_holding_time_minutes)} />
              </div>
              <div className="flex gap-4 mt-3 text-[9px] font-mono text-slate-400">
                <span>Max win streak: <b className="text-emerald-600">{stats.max_consecutive_wins}</b></span>
                <span>Max loss streak: <b className="text-rose-500">{stats.max_consecutive_losses}</b></span>
                <span>Conservative WR: <b>{stats.conservative_win_rate_pct}%</b></span>
                {(stats.invalidated ?? 0) > 0 && <span>Invalidated: <b>{stats.invalidated}</b> (excluded from win rate)</span>}
              </div>
            </>
          )}
        </div>
      </div>

      {/* Trade history table (MT5-style) */}
      <div className="bg-white border border-slate-200 rounded-2xl shadow-sm overflow-hidden">
        <div className="px-4 py-3 border-b border-slate-100">
          <h4 className="text-[12px] font-sans font-bold text-slate-700">Trade History</h4>
          <p className="text-[9px] text-slate-400 font-sans">Permanent record — most recent first</p>
        </div>
        {!data || data.trade_history.length === 0 ? (
          <p className="text-[11px] text-slate-400 font-sans py-6 text-center">No completed trades yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-[10px] font-mono">
              <thead>
                <tr className="text-slate-400 text-[8px] uppercase border-b border-slate-100">
                  <th className="text-left px-3 py-2">Closed</th>
                  <th className="text-left px-3 py-2">Asset</th>
                  <th className="text-left px-3 py-2">Dir</th>
                  <th className="text-right px-3 py-2">Entry</th>
                  <th className="text-right px-3 py-2">Exit</th>
                  <th className="text-right px-3 py-2">R</th>
                  <th className="text-right px-3 py-2">Hold</th>
                  <th className="text-center px-3 py-2">Rev</th>
                  <th className="text-center px-3 py-2">Outcome</th>
                </tr>
              </thead>
              <tbody>
                {data.trade_history.map(t => (
                  <tr key={t.trade_id} className="border-b border-slate-50 hover:bg-slate-50/50">
                    <td className="px-3 py-2 text-slate-500 whitespace-nowrap">{fmtDate(t.closed_at)}</td>
                    <td className="px-3 py-2 font-bold">{t.asset}</td>
                    <td className="px-3 py-2">
                      {t.direction === 'BULLISH' ? <TrendingUp className="w-3 h-3 text-emerald-600" /> : <TrendingDown className="w-3 h-3 text-rose-600" />}
                    </td>
                    <td className="px-3 py-2 text-right">{t.final_entry}</td>
                    <td className="px-3 py-2 text-right">{t.exit_price ?? '—'}</td>
                    <td className={`px-3 py-2 text-right font-bold ${(t.r_multiple ?? 0) > 0 ? 'text-emerald-600' : (t.r_multiple ?? 0) < 0 ? 'text-rose-500' : 'text-slate-400'}`}>
                      {t.r_multiple != null ? `${t.r_multiple >= 0 ? '+' : ''}${t.r_multiple}R` : '—'}
                    </td>
                    <td className="px-3 py-2 text-right text-slate-400">{fmtHolding(t.holding_time_minutes)}</td>
                    <td className="px-3 py-2 text-center text-slate-400">{t.revision_count}</td>
                    <td className="px-3 py-2 text-center">
                      <span className={`inline-block border text-[8px] font-bold uppercase px-1.5 py-0.5 rounded ${outcomeBadge(t.outcome)}`}>
                        {t.outcome}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Frozen weekly/monthly/yearly archives */}
      <div className="bg-white border border-slate-200 rounded-2xl shadow-sm overflow-hidden">
        <button
          onClick={() => setShowArchives(!showArchives)}
          className="w-full flex items-center justify-between px-4 py-3 cursor-pointer"
        >
          <h4 className="text-[12px] font-sans font-bold text-slate-700 flex items-center gap-1.5">
            <Calendar className="w-3.5 h-3.5 text-orange-500" />
            Archived Periods (frozen at rollover)
          </h4>
          {showArchives ? <ChevronDown className="w-4 h-4 text-slate-400" /> : <ChevronRight className="w-4 h-4 text-slate-400" />}
        </button>
        {showArchives && data && (
          <div className="border-t border-slate-100 divide-y divide-slate-50">
            {[...data.weekly_archives, ...data.monthly_archives, ...data.yearly_archives].length === 0 ? (
              <p className="text-[11px] text-slate-400 font-sans py-4 text-center">
                Nothing archived yet — a period freezes automatically once it ends and you press Get Signal.
              </p>
            ) : (
              [...data.weekly_archives, ...data.monthly_archives, ...data.yearly_archives]
                .sort((a, b) => b.period_start.localeCompare(a.period_start))
                .map((a, i) => (
                  <div key={i} className="px-4 py-2.5 flex items-center justify-between text-[10px] font-mono">
                    <span className="font-sans font-bold text-slate-600">{a.label}</span>
                    <span className={`font-bold ${(a.win_rate_pct ?? 0) >= 50 ? 'text-emerald-600' : 'text-rose-500'}`}>
                      {a.win_rate_pct}% WR
                    </span>
                    <span className="text-slate-400">{a.wins}W / {a.losses}L / {a.breakeven}BE</span>
                    <span className="text-slate-400">Sharpe {a.sharpe_ratio}</span>
                  </div>
                ))
            )}
          </div>
        )}
      </div>
    </div>
  );
}

function StatCard({ label, value, sub, positive }: { label: string; value: string; sub: string; positive: boolean }) {
  return (
    <div className="bg-slate-50 border border-slate-100 rounded-xl p-3">
      <div className="text-[8px] font-bold uppercase tracking-wider text-slate-400 mb-1">{label}</div>
      <div className={`text-base font-black font-mono ${positive ? 'text-emerald-600' : 'text-rose-500'}`}>{value}</div>
      <div className="text-[9px] text-slate-400 font-mono mt-0.5">{sub}</div>
    </div>
  );
}

function MiniStat({ icon, label, value }: { icon: React.ReactNode; label: string; value: any }) {
  return (
    <div className="flex items-center gap-1.5 bg-slate-50 border border-slate-100 rounded-lg px-2 py-1.5">
      <span className="text-slate-400">{icon}</span>
      <span className="text-slate-400">{label}</span>
      <span className="ml-auto font-bold text-slate-700">{value ?? '—'}</span>
    </div>
  );
}
