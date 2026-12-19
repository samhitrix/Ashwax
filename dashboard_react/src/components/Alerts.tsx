import { Fragment, useState } from 'react';
import { AlertCircle, CheckCircle2 } from 'lucide-react';
import { useTradingStore } from '../store/tradingStore';
import type { AlertItem } from '../store/tradingStore';
import { cn } from '../utils/cn';
import { AlertBody } from './AlertBody';

const TIER_STYLE: Record<AlertItem['tier'], { badge: string; card: string; pulse: boolean }> = {
  INFO:      { badge: 'bg-blue-500/20 text-blue-300',     card: 'bg-[#161b22] border-blue-500/20',   pulse: false },
  WARNING:   { badge: 'bg-yellow-500/20 text-yellow-300', card: 'bg-[#161b22] border-yellow-500/30', pulse: false },
  ALERT:     { badge: 'bg-orange-500/20 text-orange-300', card: 'bg-[#161b22] border-orange-500/40', pulse: false },
  CRITICAL:  { badge: 'bg-red-500/20 text-red-300',       card: 'bg-red-500/10 border-red-500/60',   pulse: false },
  EMERGENCY: { badge: 'bg-red-600/30 text-red-200',       card: 'bg-red-500/10 border-red-500/60',   pulse: true  },
};

const FILTERS = [
  { key: 'all', label: 'All', dot: 'bg-gray-500' },
  { key: 'LIVE', label: 'Live', dot: 'bg-[#16a34a]' },
  { key: 'PAPER', label: 'Paper', dot: 'bg-[#59636f]' },
  { key: 'SYSTEM', label: 'System', dot: 'bg-purple-500' },
] as const;
type FilterKey = (typeof FILTERS)[number]['key'];

/** "YYYY-MM-DD 09:48:47" -> "Wed 16 Dec" (the date part, as a section heading). */
function dayLabel(ts: string): string {
  const date = new Date(`${ts.slice(0, 10)}T00:00:00`);
  return Number.isNaN(date.getTime())
    ? ts.slice(0, 10)
    : date.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' });
}

function SystemAlertCard({ alert }: { alert: AlertItem }) {
  const style = TIER_STYLE[alert.tier];
  return (
    <div className={cn('rounded-xl p-4 border flex items-start gap-3', style.card)}>
      <div className={cn('mt-0.5 w-8 h-8 rounded-lg flex items-center justify-center flex-shrink-0', style.badge,
        style.pulse && 'animate-pulse')}>
        <AlertCircle className="w-4 h-4" />
      </div>
      <AlertBody alert={alert} badge={style.badge} time={alert.ts.slice(11) || alert.ts} />
      {alert.acknowledged && <span className="text-xs text-gray-600 ml-2 flex-shrink-0">ACK</span>}
    </div>
  );
}

// Order-level alerts (SL_BREACH/ORDER_REJECTED/etc, with Critical/High/Active/Resolved
// tiles) used to render here too, but nothing in the app has ever populated that store
// field — it was permanently empty, always showing "No Active Alerts" regardless of
// what was actually happening (STOCKA sat unprotected for 12+ hours while
// this said everything was fine). Removed until there's a real backend feed for it —
// see System Alerts below for what's actually wired to the supervisor.
export function Alerts() {
  const { systemAlerts } = useTradingStore();
  const [filter, setFilter] = useState<FilterKey>('all');

  const newestFirst = [...systemAlerts].reverse();
  const shown = filter === 'all' ? newestFirst : newestFirst.filter((a) => a.mode === filter);
  const critical = systemAlerts.filter((a) => a.tier === 'CRITICAL' || a.tier === 'EMERGENCY').length;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h2 className="text-2xl font-bold text-white">Alerts</h2>
          <p className="text-gray-400">{critical ? `${critical} critical. ` : ''}Newest first.</p>
        </div>
        <div className="inline-flex flex-wrap items-center gap-1 bg-[#0d1117] border border-gray-800 rounded-xl p-1">
          {FILTERS.map((f) => (
            <button
              key={f.key}
              onClick={() => setFilter(f.key)}
              aria-pressed={filter === f.key}
              className={cn(
                'flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-bold transition-all',
                filter === f.key
                  ? 'bg-blue-500/20 text-white ring-2 ring-blue-400'
                  : 'text-gray-400 hover:text-gray-200 hover:bg-gray-800'
              )}
            >
              <span className={cn('w-2 h-2 rounded-full', f.dot)} />
              {f.label}
              <span className="text-xs font-medium opacity-80">
                {f.key === 'all' ? systemAlerts.length : systemAlerts.filter((a) => a.mode === f.key).length}
              </span>
            </button>
          ))}
        </div>
      </div>

      {shown.length > 0 ? (
        <div className="space-y-3">
          {shown.map((a, i) => (
            <Fragment key={a.id}>
              {(i === 0 || shown[i - 1].ts.slice(0, 10) !== a.ts.slice(0, 10)) && (
                <h3 className="text-xs font-semibold text-gray-400 pt-2">{dayLabel(a.ts)}</h3>
              )}
              <SystemAlertCard alert={a} />
            </Fragment>
          ))}
        </div>
      ) : (
        <div className="bg-[#161b22] rounded-xl border border-gray-800 p-12 text-center">
          <CheckCircle2 className="w-12 h-12 text-green-400 mx-auto mb-4" />
          <h3 className="text-lg font-semibold text-gray-400">
            {filter === 'all' ? 'No alerts' : `No ${filter.toLowerCase()} alerts`}
          </h3>
        </div>
      )}
    </div>
  );
}
