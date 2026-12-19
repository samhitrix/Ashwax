import { useMemo, useState } from 'react';
import { Search } from 'lucide-react';
import { cn } from '../../utils/cn';
import type { StrategyGroup } from './aggregate';
import { fmtSigned, legLabel, pnlClass } from './format';
import { ProductBadge } from './widgets';
import type { OptionOrder, OptionOrdersResponse } from './types';

const CHARGE_ROWS: [keyof OptionOrder['charges'], string][] = [
  ['brokerage', 'Brokerage charges'],
  ['stt', 'STT'],
  ['exchange', 'Exchange transaction charges'],
  ['gst', 'GST'],
  ['stamp', 'Stamp duty'],
  ['sebi', 'SEBI turnover fee'],
];

const COLS_ALL = 'grid grid-cols-[76px_minmax(240px,1.2fr)_minmax(250px,1.3fr)_96px_80px_56px_88px_108px] gap-x-5 items-center';
const COLS_ONE = 'grid grid-cols-[76px_minmax(250px,1.6fr)_96px_80px_56px_88px_108px] gap-x-5 items-center';

const rupee2 = (n: number) => `₹${n.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const brokerName = (b: string) => b.split('_').map((w) => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');

/** Human label for why an order happened; the raw exit reason stays in the tooltip. */
function whyLabel(o: OptionOrder): string {
  if (o.kind === 'entry') return 'Entry';
  const r = o.reason.toUpperCase();
  if (r.includes('TIME')) return 'Time exit';
  if (r.includes('LOCK') || r.includes('GIVEBACK')) return 'Profit lock';
  if (r.includes('TARGET') || r.includes('PROFIT')) return 'Target';
  if (r.includes('STOP') || r.includes('SL')) return 'Stop-loss';
  if (r.includes('KILL')) return 'Kill switch';
  if (r.includes('EXPIR')) return 'Expiry';
  if (r.includes('MANUAL')) return 'Manual';
  return 'Exit';
}

/** "14:45:00" for today's orders, "5 Dec 11:02" for older ones (an NRML entry from an earlier day). */
function orderTime(iso: string): string {
  const d = new Date(iso.replace(' ', 'T'));
  if (isNaN(d.getTime())) return '—';
  if (d.toDateString() === new Date().toDateString()) return d.toLocaleTimeString('en-GB', { hour12: false });
  return `${d.getDate()} ${d.toLocaleString('en-GB', { month: 'short' })} ${d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}`;
}

function sumCharges(orders: OptionOrder[]): OptionOrder['charges'] {
  const t = { brokerage: 0, stt: 0, exchange: 0, sebi: 0, stamp: 0, gst: 0, dp: 0, total: 0 };
  for (const o of orders) for (const k of Object.keys(t) as (keyof typeof t)[]) t[k] += o.charges[k] ?? 0;
  return t;
}

interface Row extends OptionOrder {
  group: StrategyGroup;
  label: string;
}

/** Orders tab of the strategy detail screen. Scope follows the left panel: Groups = every
 * strategy shown, otherwise the selected one. Data: /api/options/orders (legs-derived), fetched by StrategyDetail. */
export function OptionsOrders({
  groups,
  selected,
  allScope,
  onSelect,
  onAll,
  data,
}: {
  data: OptionOrdersResponse | null;
  groups: StrategyGroup[];
  selected: StrategyGroup | null;
  allScope: boolean;
  onSelect: (key: string) => void;
  onAll: () => void;
}) {
  const [q, setQ] = useState('');
  const [showCharges, setShowCharges] = useState(false);

  // positionId -> its group and position, for every strategy the mode filter / closed toggle shows.
  const byPosition = useMemo(() => {
    const m = new Map<string, { group: StrategyGroup; underlying: string; expiry: string }>();
    for (const g of groups) for (const p of g.positions) m.set(p.positionId, { group: g, underlying: p.underlying, expiry: p.expiry });
    return m;
  }, [groups]);

  const all: Row[] = useMemo(
    () =>
      (data?.orders ?? []).flatMap((o) => {
        const hit = byPosition.get(o.positionId);
        return hit ? [{ ...o, group: hit.group, label: legLabel(hit.underlying, hit.expiry, o) }] : [];
      }),
    [data, byPosition]
  );

  const scoped = allScope || !selected ? all : all.filter((o) => o.group.key === selected.key);
  const ql = q.trim().toLowerCase();
  const rows = ql ? scoped.filter((o) => o.label.toLowerCase().includes(ql) || o.group.name.toLowerCase().includes(ql)) : scoped;

  const exits = rows.filter((o) => o.kind === 'exit');
  const gross = exits.reduce((s, o) => s + (o.legPnl ?? 0), 0);
  const charges = sumCharges(rows);
  const closedCharges = sumCharges(rows.filter((o) => o.legClosed)).total;
  const openCharges = charges.total - closedCharges;
  const net = gross - closedCharges;
  const turnover = rows.reduce((s, o) => s + o.price * o.qty, 0);
  const pct = gross > 0 ? `${((closedCharges / gross) * 100).toFixed(1)}%` : '—';
  const adjusted = new Set(data?.adjusted ?? []);
  const anyAdjusted = rows.some((o) => adjusted.has(o.positionId));
  const dupName = (g: StrategyGroup) => groups.filter((x) => x.name === g.name).length > 1;
  const cols = allScope ? COLS_ALL : COLS_ONE;

  const stats = [
    { l: 'Orders', v: String(rows.length), s: `${rows.filter((o) => o.legClosed).length} on closed legs` },
    { l: 'Turnover', v: `₹${Math.round(turnover).toLocaleString('en-IN')}`, s: 'premium × qty' },
    { l: 'Gross booked', v: fmtSigned(gross), s: 'closed legs', c: pnlClass(gross) },
    { l: 'Charges', v: rupee2(charges.total), s: 'all orders shown' },
    { l: 'Net booked', v: fmtSigned(net), s: 'after charges', c: pnlClass(net) },
    { l: 'Charges / gross', v: pct, s: 'cost drag' },
  ];

  const chargeGroups = [false, true].flatMap((paper) => {
    const brokers = [...new Set(rows.filter((o) => o.isPaper === paper).map((o) => o.broker))];
    return brokers.map((b) => {
      const g = rows.filter((o) => o.isPaper === paper && o.broker === b);
      return { title: `${paper ? 'Paper' : 'Live'} · ${brokerName(b)} ${paper ? 'rate card' : 'account'} · ${g.length} orders`, t: sumCharges(g) };
    });
  });

  return (
    <section className="bg-[#161b22] border border-gray-800 rounded-xl overflow-hidden min-w-0">
      <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-4">
        <div className="flex items-center gap-2.5 flex-wrap min-w-0">
          <h3 className="text-xl font-semibold text-indigo-400 break-all">{allScope || !selected ? 'All strategies' : selected.name}</h3>
        </div>
        <div className="flex flex-wrap gap-2.5">
          <label className="relative">
            <span className="sr-only">Search orders</span>
            <Search className="w-4 h-4 text-gray-500 absolute left-3 top-1/2 -translate-y-1/2" aria-hidden="true" />
            <input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Search contract or strategy"
              className="min-h-[44px] w-60 pl-9 pr-3 rounded-lg bg-[#0d1117] border border-gray-800 text-gray-200 text-base placeholder:text-gray-600 focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </label>
          <button
            onClick={() => setShowCharges(true)}
            className="min-h-[44px] px-5 rounded-lg bg-[#0d1117] border border-gray-700 text-gray-100 text-sm font-semibold hover:bg-gray-800"
          >
            Charges
          </button>
        </div>
      </div>

      <div className="flex flex-nowrap overflow-x-auto mx-5 border border-gray-800 rounded-lg">
        {stats.map((s) => (
          <div key={s.l} className="flex-1 shrink-0 px-3 py-3 text-center whitespace-nowrap border-r border-gray-800 last:border-0">
            <div className="text-xs text-gray-500">{s.l}</div>
            <div className={cn('text-lg font-semibold tabular-nums mt-1', s.c ?? 'text-gray-100')}>{s.v}</div>
            <div className="text-[11px] text-gray-500 mt-0.5">{s.s}</div>
          </div>
        ))}
      </div>

      <div className="flex flex-wrap gap-2 px-5 pt-4 pb-3" role="group" aria-label="Strategy filter">
        <button
          onClick={onAll}
          aria-pressed={allScope}
          className={cn('min-h-[36px] px-3 rounded-full text-sm border', allScope ? 'bg-blue-600 border-blue-600 text-white' : 'bg-[#0d1117] border-gray-800 text-gray-300 hover:bg-gray-800')}
        >
          All strategies ({all.length})
        </button>
        {groups.map((g) => {
          const on = !allScope && selected?.key === g.key;
          return (
            <button
              key={g.key}
              onClick={() => onSelect(g.key)}
              aria-pressed={on}
              className={cn('min-h-[36px] px-3 rounded-full text-sm border', on ? 'bg-blue-600 border-blue-600 text-white' : 'bg-[#0d1117] border-gray-800 text-gray-300 hover:bg-gray-800')}
            >
              {g.name}
              {dupName(g) ? ` · ${g.isPaper ? 'Paper' : 'Live'}` : ''} ({all.filter((o) => o.group.key === g.key).length})
            </button>
          );
        })}
      </div>

      <div className="overflow-x-auto">
        <div className={allScope ? 'min-w-[1150px]' : 'min-w-[880px]'}>
          <div className={cn(cols, 'px-5 min-h-[40px] text-xs text-gray-500 bg-[#0d1117] border-y border-gray-800')}>
            <span>Time</span>
            {allScope && <span>Strategy</span>}
            <span>Instrument</span>
            <span>Why</span>
            <span className="text-right">LTP</span>
            <span className="text-right">Qty</span>
            <span className="text-right">Avg price</span>
            <span className="text-center">Status</span>
          </div>
          {rows.length === 0 && <p className="text-gray-500 text-sm py-8 text-center">No orders for this filter</p>}
          {rows.map((o) => (
            <div key={o.orderId} className={cn(cols, 'px-5 min-h-[56px] text-sm border-b border-gray-800 hover:bg-white/[0.03]')}>
              <span className="text-gray-400 tabular-nums whitespace-nowrap">{orderTime(o.at)}</span>
              {allScope && (
                <span className="text-indigo-400 truncate" title={o.group.name}>
                  {o.group.name}
                </span>
              )}
              <span className="flex items-center gap-2.5 min-w-0">
                <span
                  className={cn(
                    'inline-block min-w-[40px] text-center px-1.5 py-0.5 rounded text-[11px] font-semibold',
                    o.side === 'BUY' ? 'text-blue-300 bg-blue-500/20' : 'text-red-300 bg-red-500/15'
                  )}
                >
                  {o.side}
                </span>
                <span className="inline-block min-w-[44px] text-center">
                  <ProductBadge product={o.group.positions.find((p) => p.positionId === o.positionId)?.product} />
                </span>
                <span className="font-medium text-gray-100 whitespace-nowrap">{o.label}</span>
              </span>
              <span className={cn('text-[13px]', o.kind === 'entry' ? 'text-gray-400' : 'text-amber-400')} title={o.reason || undefined}>
                {whyLabel(o)}
              </span>
              <span className="text-right tabular-nums text-gray-100">{o.ltp != null ? o.ltp.toFixed(2) : '—'}</span>
              <span className="text-right tabular-nums text-gray-300">{o.qty}</span>
              <span className="text-right tabular-nums text-gray-300">{o.price.toFixed(2)}</span>
              <span className="text-center">
                <span
                  className={cn(
                    'inline-block min-w-[92px] px-2 py-0.5 rounded text-[11px] font-semibold',
                    o.isPaper ? 'text-blue-300 bg-blue-500/10' : 'text-green-400 bg-green-500/10'
                  )}
                >
                  {o.isPaper ? 'PAPER FILL' : 'COMPLETE'}
                </span>
              </span>
            </div>
          ))}
        </div>
      </div>
      <p className="px-5 py-3 text-xs text-gray-500">
        Today's orders only (IST); the list clears at midnight. Positions carried from earlier days stay on the Positions
        tab until closed and appear here only when an order is placed today (e.g. their exit). Live rows carry the broker
        fill recorded on the position, paper rows the simulated fill. Charges covers exactly the orders listed.
        {anyAdjusted && ' Rolled legs of adjusted positions are not listed.'}
      </p>

      {showCharges && (
        <div className="fixed inset-0 z-50 flex justify-end bg-black/70" onClick={() => setShowCharges(false)}>
          <div
            role="dialog"
            aria-modal="true"
            aria-label="Charges"
            onClick={(e) => e.stopPropagation()}
            className="w-full max-w-md h-full overflow-y-auto bg-[#161b22] border-l border-gray-800 p-6 flex flex-col gap-4"
          >
            <div className="flex items-baseline justify-between gap-3 pb-4 border-b border-gray-800">
              <span className="text-gray-300">Total charges</span>
              <span className="text-2xl font-bold tabular-nums text-gray-100">{rupee2(charges.total)}</span>
            </div>
            <div className="text-sm text-gray-400">
              {rows.length} orders · {allScope || !selected ? 'all strategies' : selected.name}
            </div>
            {chargeGroups.map((g) => (
              <div key={g.title} className="bg-[#0d1117] border border-gray-800 rounded-lg overflow-hidden">
                <div className="flex justify-between gap-3 px-3.5 py-2.5 bg-blue-500/10 text-[13px] font-semibold text-gray-200">
                  <span>{g.title}</span>
                  <span className="tabular-nums">{rupee2(g.t.total)}</span>
                </div>
                {CHARGE_ROWS.map(([k, l]) => (
                  <div key={k} className="flex justify-between px-3.5 py-2 text-sm border-t border-gray-800">
                    <span className="text-gray-400">{l}</span>
                    <span className="tabular-nums font-semibold text-gray-100">{rupee2(g.t[k])}</span>
                  </div>
                ))}
              </div>
            ))}
            <div className="border border-gray-800 rounded-lg overflow-hidden text-sm">
              {[
                { l: 'Gross booked (closed legs)', v: fmtSigned(gross), c: pnlClass(gross) },
                { l: 'Charges on closed legs', v: `−${rupee2(closedCharges)}`, c: 'text-gray-300' },
                { l: 'Net booked', v: fmtSigned(net), c: pnlClass(net) },
                { l: 'Charges / gross', v: pct, c: 'text-gray-300' },
                { l: 'Paid on open legs (exit still to come)', v: rupee2(openCharges), c: 'text-gray-300' },
              ].map((r) => (
                <div key={r.l} className="flex justify-between gap-3 px-3.5 py-2.5 border-t border-gray-800 first:border-0">
                  <span className="text-gray-300">{r.l}</span>
                  <span className={cn('tabular-nums font-bold', r.c)}>{r.v}</span>
                </div>
              ))}
            </div>
            <p className="text-xs text-gray-500 leading-relaxed">
              Live orders use the rate card of the broker holding them. Paper uses paper_rates_broker in charges.json. SENSEX
              and BANKEX are priced at BSE exchange rates. Estimates from charges.json; your contract note is final.
            </p>
            <button
              onClick={() => setShowCharges(false)}
              className="mt-auto min-h-[44px] rounded-lg border border-gray-700 text-gray-100 text-sm font-semibold hover:bg-gray-800"
            >
              Close
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
