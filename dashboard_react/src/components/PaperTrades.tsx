import { Fragment, useState } from 'react';
import { FileText } from 'lucide-react';
import { useApi } from '../hooks/useApi';
import { cn } from '../utils/cn';
import {
  exitClass,
  exitLabel,
  fmtDay,
  fmtMoney,
  fmtPrice,
  fmtWhen,
  moneyClass,
  strategyName,
} from './paperTradesFormat';

type Segment = 'INTRADAY' | 'SWING' | 'OPTIONS';

interface PaperTrade {
  symbol: string;
  direction: string;
  quantity: number;
  segment: Segment;
  entryPrice: number;
  exitPrice: number;
  ltp: number | null;
  pnl: number;
  partialPnlBooked: number;
  unrealizedPnl: number | null;
  strategy: string;
  state: string;
  exitReason: string;
  sl: number;
  target: number;
  initialSl: number | null;
  initialTarget: number | null;
  entryAt: string;
  closedAt: string;
  // options only: every leg of the structure, open and already-closed (per-leg stops)
  legs?: PaperLeg[];
}

interface PaperLeg {
  contract: string;
  direction: string;
  quantity: number;
  entry: number;
  price: number | null;
  pnl: number | null;
  state: string;
  exitReason: string;
  exitAt: string;
}

const UNFILLED_STATES: Record<string, string> = {
  REJECTED: 'Rejected',
  CANCELLED: 'Cancelled',
  TIMED_OUT: 'Timed out',
};

const SEGMENT_TABS: { key: Segment | 'ALL'; label: string }[] = [
  { key: 'ALL', label: 'All Segments' },
  { key: 'INTRADAY', label: 'Intraday' },
  { key: 'SWING', label: 'Swing' },
  { key: 'OPTIONS', label: 'Options' },
];

// Fixed widths keep the columns lined up across the day cards.
const COLUMNS: { label: string; width: string; right?: boolean }[] = [
  { label: 'Symbol', width: '17%' },
  { label: 'Segment', width: '7.5%' },
  { label: 'Dir', width: '4.5%' },
  { label: 'Strategy', width: '14%' },
  { label: 'Qty', width: '4%', right: true },
  { label: 'Entry', width: '7%', right: true },
  { label: 'Exit / LTP', width: '7.5%', right: true },
  { label: 'SL', width: '6.5%', right: true },
  { label: 'Target', width: '6.5%', right: true },
  { label: 'P&L', width: '7.5%', right: true },
  { label: 'Time', width: '9%' },
  { label: 'Exit Reason', width: '9%' },
];

const CELL = 'py-3 px-2';
const NUM = 'py-3 px-2 text-right';

function segmentBadgeClass(segment: Segment): string {
  if (segment === 'OPTIONS') return 'text-purple-400 bg-purple-500/10 border-purple-500/30';
  if (segment === 'SWING') return 'text-orange-400 bg-orange-500/10 border-orange-500/30';
  return 'text-cyan-400 bg-cyan-500/10 border-cyan-500/30';
}

function dayKey(iso: string): string {
  // entryAt is an ISO-ish timestamp string; take the date portion.
  return iso ? iso.slice(0, 10) : 'unknown';
}

function rowDay(t: PaperTrade): string {
  // A closed trade's realized P&L belongs to the day it was booked, not the day it was
  // entered (a spread opened yesterday and closed today was hidden under yesterday).
  return dayKey(t.state === 'CLOSED' && t.closedAt ? t.closedAt : t.entryAt);
}

function rowPnl(t: PaperTrade): number | null {
  return t.state === 'CLOSED' ? t.pnl : t.unrealizedPnl;
}

// Open trades add what partial exits / stopped-out legs already booked.
function dayPnl(t: PaperTrade): number {
  return t.state === 'CLOSED' ? t.pnl : (t.unrealizedPnl ?? 0) + t.partialPnlBooked;
}

function statusLabel(t: PaperTrade): string {
  if (t.exitReason) return exitLabel(t.exitReason);
  if (UNFILLED_STATES[t.state]) return UNFILLED_STATES[t.state];
  if (t.state !== 'CLOSED' && t.segment !== 'OPTIONS' && !t.entryPrice) return 'Waiting to fill';
  return '—';
}

// Net premium per unit to close an option structure (closed legs at their exit price, open
// ones at LTP), signed like the entry: sold legs add, bought legs subtract.
function exitPremium(legs: PaperLeg[], quantity: number): number | null {
  if (!quantity || legs.some((l) => l.price == null)) return null;
  return legs.reduce((s, l) => s + (l.direction === 'SELL' ? 1 : -1) * (l.price ?? 0) * l.quantity, 0) / quantity;
}

function LegRow({ leg, positionClosed, day }: { leg: PaperLeg; positionClosed: boolean; day: string }) {
  const closed = leg.state === 'CLOSED';
  const status = !closed ? 'Open' : leg.exitReason ? exitLabel(leg.exitReason) : 'Closed';
  return (
    <tr className={cn('border-b border-gray-900 text-xs bg-[#0d1117] text-gray-400', closed && !positionClosed && 'opacity-60')}>
      <td className="py-1.5 pl-5 pr-2 break-words">↳ {leg.contract.split(':').pop()}</td>
      <td />
      <td className={cn('py-1.5 px-2 uppercase', leg.direction === 'BUY' ? 'text-blue-300' : 'text-orange-300')}>{leg.direction}</td>
      <td />
      <td className="py-1.5 px-2 text-right">{leg.quantity}</td>
      <td className="py-1.5 px-2 text-right">{fmtPrice(leg.entry)}</td>
      <td className="py-1.5 px-2 text-right">{fmtPrice(leg.price)}</td>
      <td />
      <td />
      <td className={cn('py-1.5 px-2 text-right', moneyClass(leg.pnl ?? 0))}>{leg.pnl != null ? fmtMoney(leg.pnl) : '—'}</td>
      <td className="py-1.5 px-2">{leg.exitAt ? fmtWhen(leg.exitAt, day) : ''}</td>
      <td className={cn('py-1.5 px-2', exitClass(status))} title={leg.exitReason || undefined}>{status}</td>
    </tr>
  );
}

function TradeRows({ trade: t, day, expanded, onToggle }: { trade: PaperTrade; day: string; expanded: boolean; onToggle: () => void }) {
  const isOptions = t.segment === 'OPTIONS';
  const legs = t.legs ?? [];
  const expandable = legs.length > 0;
  const closed = t.state === 'CLOSED';
  const pnl = rowPnl(t);
  const status = statusLabel(t);
  const direction = t.direction?.toLowerCase();
  // An option structure's row quantity is its largest leg (the API drops closed legs from it).
  const quantity = isOptions && expandable ? Math.max(...legs.map((l) => l.quantity)) : t.quantity;
  // For options the API's entryPrice is the whole structure's net premium in rupees;
  // per unit it reads like the leg prices underneath.
  const entry = isOptions ? (quantity ? t.entryPrice / quantity : 0) : t.entryPrice;
  const exit = isOptions ? exitPremium(legs, quantity) : closed ? t.exitPrice : t.ltp;

  return (
    <Fragment>
      <tr
        className={cn('border-b border-gray-900 text-gray-200', expandable && 'cursor-pointer hover:bg-white/5')}
        onClick={expandable ? onToggle : undefined}
        onKeyDown={expandable ? (e) => e.key === 'Enter' && onToggle() : undefined}
        tabIndex={expandable ? 0 : undefined}
        aria-expanded={expandable ? expanded : undefined}
      >
        <td className={cn(CELL, 'pl-0 font-medium break-words')}>
          {isOptions ? `${t.symbol.split(' ')[0].split(':').pop()} ${strategyName(t.strategy).toLowerCase()}` : t.symbol.split(':').pop()}
          {expandable && <span className="text-gray-500"> {expanded ? '▾' : '▸'}</span>}
        </td>
        <td className={CELL}>
          <span className={cn('px-2 py-0.5 rounded text-xs font-medium border', segmentBadgeClass(t.segment))}>{t.segment}</span>
        </td>
        <td className={cn(CELL, 'font-medium uppercase', direction === 'long' ? 'text-green-400' : direction ? 'text-red-400' : 'text-gray-500')}>
          {t.direction || '—'}
        </td>
        <td className={cn(CELL, 'text-gray-400 break-words')}>{strategyName(t.strategy)}</td>
        <td className={NUM}>{quantity}</td>
        <td className={NUM} title={isOptions && entry ? `Net premium per unit; ₹${fmtPrice(t.entryPrice)} in total` : undefined}>
          {fmtPrice(entry)}
        </td>
        <td className={NUM} title={isOptions && exit != null ? `Net premium per unit ${closed ? 'at exit' : 'now'}` : undefined}>
          {/* A structure that expired worthless really is 0.00, not a missing price. */}
          {isOptions && exit === 0 ? '0.00' : fmtPrice(exit)}
        </td>
        <td className={cn(NUM, 'text-gray-400')} title={t.initialSl != null && t.initialSl !== t.sl ? `Started at ${fmtPrice(t.initialSl)}` : undefined}>
          {fmtPrice(t.sl)}
        </td>
        <td className={cn(NUM, 'text-gray-400')} title={t.initialTarget != null && t.initialTarget !== t.target ? `Started at ${fmtPrice(t.initialTarget)}` : undefined}>
          {fmtPrice(t.target)}
        </td>
        <td className={cn(NUM, 'font-semibold', pnl == null ? 'text-gray-500' : moneyClass(pnl))}>
          {pnl == null ? '—' : fmtMoney(pnl)}
          {t.partialPnlBooked !== 0 && (
            <span className={cn('block text-xs font-normal', moneyClass(t.partialPnlBooked))} title={closed ? 'Included in the P&L above' : 'Already booked, counted in the day total'}>
              {fmtMoney(t.partialPnlBooked)} booked
            </span>
          )}
        </td>
        <td className={cn(CELL, 'text-gray-400 whitespace-nowrap')}>
          {fmtWhen(t.entryAt, day)}
          {t.closedAt && ` – ${fmtWhen(t.closedAt, day)}`}
        </td>
        <td className={cn(CELL, 'pr-0', exitClass(status))} title={t.exitReason || undefined}>{status}</td>
      </tr>
      {expanded && legs.map((leg) => <LegRow key={leg.contract} leg={leg} positionClosed={closed} day={day} />)}
    </Fragment>
  );
}

export function PaperTrades() {
  const { data } = useApi<PaperTrade[]>('/api/paper_trades', 5000);
  const allTrades = data ?? [];
  const today = new Date().toISOString().slice(0, 10);
  const [openDays, setOpenDays] = useState<Record<string, boolean>>({ [today]: true });
  const [openRows, setOpenRows] = useState<Record<string, boolean>>({});
  const [segment, setSegment] = useState<Segment | 'ALL'>('ALL');

  const trades = segment === 'ALL' ? allTrades : allTrades.filter((t) => t.segment === segment);

  const byDay = trades.reduce<Record<string, PaperTrade[]>>((acc, t) => {
    (acc[rowDay(t)] ??= []).push(t);
    return acc;
  }, {});
  const days = Object.keys(byDay).sort().reverse();

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-2xl font-bold text-white">📝 Paper Trades</h2>
        <p className="text-gray-400">Every simulated trade — intraday, swing and options — in one place</p>
      </div>

      <div className="flex gap-2">
        {SEGMENT_TABS.map((s) => (
          <button
            key={s.key}
            onClick={() => setSegment(s.key)}
            className={cn(
              'px-4 py-1.5 rounded-lg text-sm font-medium border transition-colors',
              segment === s.key
                ? 'bg-blue-500/20 border-blue-500/40 text-blue-300'
                : 'bg-[#161b22] border-gray-800 text-gray-400 hover:text-gray-200'
            )}
          >
            {s.label}
          </button>
        ))}
      </div>

      {days.length === 0 && (
        <p className="text-gray-400 text-sm py-8 text-center">
          {allTrades.length === 0 ? 'No paper trades in the last 30 days' : 'No paper trades in this segment'}
        </p>
      )}

      {days.map((day) => {
        const rows = byDay[day];
        const net = rows.reduce((s, t) => s + dayPnl(t), 0);
        const isOpen = openDays[day] ?? false;
        return (
          <div key={day} className="bg-[#161b22] rounded-xl border border-gray-800">
            <button
              className="w-full flex items-center justify-between px-6 py-4"
              aria-expanded={isOpen}
              onClick={() => setOpenDays((o) => ({ ...o, [day]: !isOpen }))}
            >
              <span className="font-semibold text-white">
                {isOpen ? '▾' : '▸'} {day === today ? 'Today' : fmtDay(day)}
                <span className="font-normal text-gray-400"> · {rows.length} trade{rows.length === 1 ? '' : 's'}</span>
              </span>
              <span className={cn('text-lg font-bold tabular-nums', moneyClass(net))}>{fmtMoney(net)}</span>
            </button>
            {isOpen && (
              <div className="px-6 pb-4 overflow-x-auto">
                <table className="w-full min-w-[1100px] table-fixed text-sm tabular-nums">
                  <colgroup>
                    {COLUMNS.map((c) => <col key={c.label} style={{ width: c.width }} />)}
                  </colgroup>
                  <thead>
                    <tr className="text-gray-400 border-b border-gray-800">
                      {COLUMNS.map((c, i) => (
                        <th key={c.label} className={cn('py-2 px-2', i === 0 && 'pl-0', c.right ? 'text-right' : 'text-left')}>{c.label}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((t) => {
                      const key = `${t.symbol}|${t.entryAt}|${t.strategy}`;
                      return (
                        <TradeRows
                          key={key}
                          trade={t}
                          day={day}
                          expanded={openRows[key] ?? false}
                          onToggle={() => setOpenRows((o) => ({ ...o, [key]: !o[key] }))}
                        />
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        );
      })}
      <div className="flex items-center gap-2 text-xs text-gray-600">
        <FileText className="w-3 h-3" /> Paper trades never reach the broker.
      </div>
    </div>
  );
}
