import type React from 'react';
import { useApi } from '../../hooks/useApi';
import { cn } from '../../utils/cn';
import { fmtRupees, fmtSigned, pnlClass } from './format';
import { ModeBadge } from './widgets';
import type {
  DailyBookExitResponse,
  DailyBookExitSide,
  OptionPosition,
} from './types';

type Mode = 'paper' | 'live';
interface Level { label: string; amount: number; at: string | null }

/** "₹6.8k" / "₹1.2L" -- short amounts so the bar keeps its room. */
const kfmt = (n: number) => {
  const a = Math.abs(n);
  return a >= 1e5 ? `₹${(a / 1e5).toFixed(1)}L` : a >= 1e3 ? `₹${(a / 1e3).toFixed(1)}k` : `₹${Math.round(a)}`;
};
const dayHhmm = (iso: string) =>
  new Date(iso).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false });

/** Today's book MTM and margin base for one mode, from the positions the tab already shows.
 * Book = intraday short-premium engine strategies only (seller desk / swing excluded). */
function bookFigures(positions: OptionPosition[], mode: Mode, types: string[], peak: number) {
  const today = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' });
  const mine = positions.filter(
    (p) => p.isPaper === (mode === 'paper') && types.includes(p.strategy) && (p.openedAt ?? '').startsWith(today),
  );
  const open = mine.filter((p) => p.status === 'OPEN');
  const mtm =
    open.reduce((s, p) => s + (p.bookedPnl ?? 0) + (p.unbookedPnl ?? p.pnl ?? 0), 0) +
    mine.filter((p) => p.status !== 'OPEN').reduce((s, p) => s + (p.bookedPnl ?? p.pnl ?? 0), 0);
  const margin = open.reduce((s, p) => s + (p.entryMargin ?? 0), 0);
  return { mtm, base: Math.max(peak, margin) };
}

/** Coloured hover card (replaces the browser's plain-text title). Level rows: green = hit (with time), yellow =
 * the next one, grey = later. */
function HoverCard({ head, mode, summary, levels, levelWord, fmtAt, footer, align }: {
  head: string; mode: Mode; summary: React.ReactNode; levels: Level[]; levelWord: string;
  fmtAt: (at: string) => string; footer?: React.ReactNode; align: 'left' | 'right';
}) {
  const next = levels.find((l) => !l.at);
  return (
    <span
      className={cn(
        'pointer-events-none absolute top-full mt-2 z-50 hidden group-hover/all:block group-focus-visible/all:block font-normal text-left w-max max-w-[440px] rounded-lg border border-gray-700 bg-[#1c2128] px-3 py-2 text-xs leading-relaxed shadow-xl',
        align === 'left' ? 'left-0' : 'right-0',
      )}
    >
      <span className="flex items-center gap-2 font-semibold text-gray-100">
        <ModeBadge isPaper={mode === 'paper'} /> {head}
      </span>
      <span className="block mt-1 text-gray-400">{summary}</span>
      <span className="grid grid-cols-[auto_auto_auto] gap-x-4 mt-1.5">
        {levels.map((l) => (
          <span key={l.label} className="contents">
            <span className="text-gray-400">{l.label} of {levelWord}</span>
            <span className="text-right font-semibold text-gray-100">{fmtRupees(l.amount)}</span>
            {l.at ? (
              <span className="text-green-400">hit {fmtAt(l.at)}</span>
            ) : l === next ? (
              <span className="text-yellow-400">next</span>
            ) : (
              <span className="text-gray-600">—</span>
            )}
          </span>
        ))}
      </span>
      {footer && <span className="block mt-1.5">{footer}</span>}
    </span>
  );
}

/** One level's own hover: what this stretch of the bar means in money. */
function LevelTip({ level, levelWord, state, extra, className }: {
  level: Level; levelWord: string; state: { text: string; color: string }; extra: string; className: string;
}) {
  return (
    <span className={cn('pointer-events-none absolute top-full mt-1 z-50 hidden group-hover/seg:block group-focus-visible/seg:block w-max rounded-lg border border-gray-700 bg-[#1c2128] px-3 py-2 text-left text-xs leading-relaxed shadow-xl', className)}>
      <span className="block text-[13px] font-bold text-gray-100">{fmtRupees(level.amount)}</span>
      <span className="block text-gray-300">{level.label} of {levelWord}{extra}</span>
      <span className={cn('block font-semibold', state.color)}>{state.text}</span>
    </span>
  );
}

/** One mode's bar. Every level is an equal step (not to scale), so the bar is full only when the LAST level is
 * hit and each step is easy to point at. White ticks = levels hit; light green = reached (peak) and then given
 * back. Colour: red = loss, yellow = profit but no level hit yet, green = a level hit (operator decision). */
function LevelBar({ mode, amount, levels, peak, card, done, levelWord, fmtAt, target, label, separated }: {
  mode: Mode; amount: number; levels: Level[]; peak: number | null; card: React.ReactNode; done?: string;
  levelWord: string; fmtAt: (at: string) => string; target?: string; label?: string; separated?: boolean;
}) {
  const n = levels.length;
  const hit = levels.filter((l) => l.at);
  const next = levels.find((l) => !l.at);
  const funded = (levels[n - 1]?.amount ?? 0) > 0; // no margin / max profit yet: nothing to measure against
  const pos = (v: number) => {
    if (!funded || v <= 0) return 0;
    const i = levels.filter((l) => l.amount <= v).length;
    if (i >= n) return 100;
    const prev = i ? levels[i - 1].amount : 0;
    return ((i + (v - prev) / (levels[i].amount - prev)) / n) * 100;
  };
  const color = amount < 0 ? 'bg-red-500' : hit.length === 0 ? 'bg-yellow-500' : 'bg-green-500';
  const stateOf = (l: Level) => {
    if (l.at) {
      const when = l.at.includes('T') || /\d\d:\d\d/.test(l.at) ? `Hit ${fmtAt(l.at)}` : 'Hit';
      return l.amount <= amount
        ? { text: `${when}, still held`, color: 'text-green-400' }
        : { text: `${when}, given back`, color: 'text-green-300' };
    }
    return l === next
      ? { text: `Next: ${fmtRupees(l.amount - amount)} to go`, color: 'text-yellow-400' }
      : { text: 'Not reached', color: 'text-gray-500' };
  };
  return (
    <span className={cn('relative flex-1 basis-[380px] min-w-0 flex items-center gap-2 cursor-default', separated && 'border-l border-gray-800 pl-4')}>
      {label && half(label)}
      <ModeBadge isPaper={mode === 'paper'} />
      <span tabIndex={0} className={cn('group/all relative w-16 shrink-0 text-right text-[13px] font-bold', pnlClass(amount))}>
        {fmtSigned(amount)}
        {card}
      </span>
      <span className="relative block flex-1 min-w-[120px] h-4">
        <span className="absolute inset-x-0 top-[3px] h-2.5 rounded-full bg-gray-800" />
        {peak != null && peak > Math.max(amount, 0) && (
          // reached up to here (today / since entry), then gave it back
          <span className="absolute left-0 top-[3px] h-2.5 rounded-full bg-green-500/35" style={{ width: `${pos(peak)}%` }} />
        )}
        {/* a loss is drawn at the same step size as a profit of that amount */}
        <span className={cn('absolute left-0 top-[3px] h-2.5 rounded-full', color)} style={{ width: `${pos(Math.abs(amount))}%` }} />
        {levels.map((l, i) => (
          <span key={l.label}>
            <span className={cn('absolute top-0 -ml-0.5 w-0.5 h-4', l.at ? 'bg-gray-100' : 'bg-gray-600')} style={{ left: `${((i + 1) / n) * 100}%` }} />
            <button
              type="button"
              aria-label={`${l.label} of ${levelWord}, ${fmtRupees(l.amount)}, ${stateOf(l).text}`}
              className="group/seg absolute -top-1.5 h-7 cursor-pointer bg-transparent"
              style={{ left: `${(i / n) * 100}%`, width: `${100 / n}%` }}
            >
              <LevelTip
                level={l}
                levelWord={levelWord}
                state={stateOf(l)}
                extra={l.label === target ? ' · exit target' : ''}
                className={i < n / 3 ? 'left-0' : i >= (2 * n) / 3 ? 'right-0' : 'left-1/2 -translate-x-1/2'}
              />
            </button>
          </span>
        ))}
      </span>
      <span className="shrink-0 text-[11px] text-gray-400">
        {done ?? (
          <>
            <b className="text-gray-100">{hit.length}/{n}</b> {next ? (funded ? `→ ${kfmt(next.amount)}` : '') : 'all hit'}
          </>
        )}
      </span>
    </span>
  );
}

const half = (label: string) => (
  <span className="w-16 shrink-0 text-[11px] font-bold uppercase tracking-wide text-gray-400">{label}</span>
);

/** Intraday options book bar for one mode (config options_trading.options_daily_book_profit_exit). */
function IntradayBar({ side, positions, mode, data, label }: {
  side: DailyBookExitSide; positions: OptionPosition[]; mode: Mode; data: DailyBookExitResponse; label?: string;
}) {
  if (!side.enabled || side.targetPct == null) {
    return (
      <span className="flex-1 basis-[380px] flex items-center gap-2 text-xs text-gray-500">
        {label && half(label)}
        <ModeBadge isPaper={mode === 'paper'} /> off
      </span>
    );
  }
  const f = bookFigures(positions, mode, data.bookStrategyTypes, side.peakMargin);
  const peak = Math.max(
    f.mtm,
    side.dayPeak?.mtm ?? -Infinity,
    side.lockToday?.peak ?? -Infinity,
    ...Object.values(side.touches).map((t) => (typeof t?.mtm === 'number' ? t.mtm : -Infinity)),
  );
  // One ladder: every level is a % of today's peak margin, so amounts only go up. Hit = the day's peak reached it.
  const levels: Level[] = data.levelsPct.map((l) => {
    const amount = (l / 100) * f.base;
    return { label: `${l}%`, amount, at: side.reached?.[String(l)] ?? (amount > 0 && peak >= amount ? 'reached' : null) };
  });
  const target = (side.targetPct / 100) * f.base;
  const fmtAt = (at: string) => (at.includes('T') ? dayHhmm(at).slice(-5) : at);
  const card = (
    <HoverCard
      head={`Intraday options book${side.mode === 'live' ? '' : ' · shadow, records only'}`}
      mode={mode}
      align="left"
      levelWord="margin"
      fmtAt={fmtAt}
      summary={
        <>
          Now <b className={pnlClass(f.mtm)}>{fmtSigned(f.mtm)}</b>
          {peak > f.mtm && (
            <>
              {' '}· peak <b className="text-green-300">{fmtSigned(peak)}</b>
              {side.dayPeak && side.dayPeak.mtm >= peak && ` at ${dayHhmm(side.dayPeak.at).slice(-5)}`}
            </>
          )}{' '}
          · margin base{' '}
          <b className="text-gray-200">{fmtRupees(f.base)}</b>
        </>
      }
      levels={levels}
      footer={
        <span className="text-amber-400">
          Exit target {side.targetPct}% · {fmtRupees(target)}
          {side.targetHit && ` · hit ${side.targetHit.at.slice(0, 5)}${side.exited ? ', exited' : ''}`}
          {side.mode !== 'live' && <span className="text-gray-500"> (shadow)</span>}
        </span>
      }
    />
  );
  const done = side.exited && side.targetHit ? `exited ${side.targetHit.at.slice(0, 5)}` : undefined;
  return (
    <LevelBar mode={mode} amount={f.mtm} levels={levels} peak={peak} card={card} done={done} label={label}
      levelWord="margin" fmtAt={fmtAt} target={`${side.targetPct}%`} />
  );
}

/** The open multi-day desk spreads of one mode (not the intraday book, not MIS). */
const deskSpreads = (positions: OptionPosition[], mode: Mode, types: string[]) =>
  positions.filter(
    (p) => p.status === 'OPEN' && p.isPaper === (mode === 'paper') && !types.includes(p.strategy) && p.product !== 'MIS',
  );
const maxProfitOf = (spreads: OptionPosition[]) => spreads.reduce((s, p) => s + (p.maxProfit ?? 0), 0);

/** Seller desk carry book bar for one mode (config options_trading.desk_book_levels). Now and max profit come
 * from the open positions the tab already shows (open, not the intraday book, not MIS); the peak and level hit
 * times come from the desk's 5-minute record, used only when it is for the same set of positions. */
function DeskBar({ side, positions, mode, data, label, separated }: {
  side: DailyBookExitSide; positions: OptionPosition[]; mode: Mode; data: DailyBookExitResponse;
  label?: string; separated?: boolean;
}) {
  const mine = deskSpreads(positions, mode, data.bookStrategyTypes);
  const max = maxProfitOf(mine);
  const now = mine.reduce((s, p) => s + (p.unbookedPnl ?? p.pnl ?? 0), 0);
  const d = side.desk ?? {};
  const ids = mine.map((p) => p.positionId).sort();
  const recorded = JSON.stringify(d.ids ?? []) === JSON.stringify(ids);
  const touches = recorded ? d.touches ?? {} : {};
  // Desk peak = sum of each open spread's best open P&L since entry (operator: one desk, one number).
  // A spread with no recorded peak counts at its current P&L.
  const sincePeak = mine.reduce((s, p) => s + Math.max(p.peakPnl ?? -Infinity, p.unbookedPnl ?? p.pnl ?? 0), 0);
  const peak = Math.max(now, recorded ? d.peak ?? now : now, sincePeak);
  const levels: Level[] = data.deskLevelsPct.map((l) => {
    const amount = (l / 100) * max;
    const at = touches[String(l)] ?? (sincePeak >= amount ? 'since entry' : null);
    return { label: `${l}%`, amount, at };
  });
  const fmtAt = (at: string) => (at.includes('T') ? dayHhmm(at) : at);
  const card = (
    <HoverCard
      head={`Seller desk multi-day spreads · ${mine.length} open`}
      mode={mode}
      align="right"
      levelWord="max profit"
      fmtAt={fmtAt}
      summary={
        <>
          Now <b className={pnlClass(now)}>{fmtSigned(now)}</b> · peak since entry <b className="text-green-300">{fmtSigned(peak)}</b> ·
          max profit <b className="text-gray-200">{fmtRupees(max)}</b>
        </>
      }
      levels={levels}
    />
  );
  return (
    <LevelBar mode={mode} amount={now} levels={levels} peak={peak} card={card} label={label} separated={separated}
      levelWord="max profit" fmtAt={fmtAt} />
  );
}

/** Options P&L tile, one line: Intraday book bars | Desk book bars, per mode. Record only (SHADOW). */
export function OptionsDailyProfitExitTile({ positions, modeFilter }: { positions: OptionPosition[]; modeFilter: 'all' | Mode }) {
  const { data } = useApi<DailyBookExitResponse>('/api/options_daily_book_profit_exit', 15000);
  if (!data) return null;
  const all: Mode[] = modeFilter === 'all' ? ['live', 'paper'] : [modeFilter];
  // An intraday book shows only when a strategy runs in that mode (registry execution_mode) or it still holds
  // positions today (e.g. a strategy switched to paper with a live position still open).
  const types = data.bookStrategyTypes;
  const today = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' });
  const hasToday = (m: Mode) =>
    positions.some((p) => p.isPaper === (m === 'paper') && types.includes(p.strategy) && (p.openedAt ?? '').startsWith(today));
  const intraday = (data.paper.enabled || data.live.enabled ? all : []).filter((m) => data[m].hasStrategies || hasToday(m));
  // A mode with no open spreads is not shown at all: the other bars take the space (operator decision).
  const desk = data.deskLevelsPct.length
    ? all.filter((m) => maxProfitOf(deskSpreads(positions, m, types)) > 0)
    : [];
  if (intraday.length === 0 && desk.length === 0) return null;
  return (
    <div className="bg-[#161b22] border border-gray-800 rounded-xl px-4 py-2 min-w-0 flex flex-wrap items-center gap-x-4 gap-y-2 text-xs tabular-nums">
      {intraday.map((m, i) => (
        <IntradayBar key={m} side={data[m]} positions={positions} mode={m} data={data}
          label={i === 0 ? 'Intraday' : undefined} />
      ))}
      {desk.map((m, i) => (
        <DeskBar key={`desk-${m}`} side={data[m]} positions={positions} mode={m} data={data}
          label={i === 0 ? 'Desk' : undefined} separated={i === 0 && intraday.length > 0} />
      ))}
    </div>
  );
}
