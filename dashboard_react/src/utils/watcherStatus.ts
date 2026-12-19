// How the Watcher page words and colours statuses, and what counts as a usable API answer. Only OK
// is ever green: every other status means "nothing is confirmed fine", so none may look healthy.

import type {
  WatcherCheck,
  WatcherCoverage,
  WatcherFixAction,
  WatcherFixRequest,
  WatcherIncident,
  WatcherSegment,
  WatcherStatus,
} from '../types/watcher';

export type StatusTone = 'ok' | 'finding' | 'grey';

const WORDS: Record<string, string> = {
  OK: 'OK',
  FINDING: 'FINDING',
  UNKNOWN: 'UNKNOWN',
  NOT_JUDGED: 'did not look',
  STALE: 'no fresh run',
  NO_RUN: 'never ran',
  NOT_WATCHED: 'not watched',
};

export function statusWord(status: string): string {
  return WORDS[status] ?? status.replace(/_/g, ' ').toLowerCase();
}

export function statusTone(status: string): StatusTone {
  if (status === 'OK') return 'ok';
  if (status === 'FINDING') return 'finding';
  return 'grey';
}

/** Tailwind classes for a status badge. FINDING is red for P1, amber otherwise. */
export function statusClasses(status: string, severity?: string): string {
  const tone = statusTone(status);
  if (tone === 'ok') return 'bg-green-500/20 text-green-400';
  if (tone === 'finding') {
    return severity === 'P1' ? 'bg-red-500/20 text-red-400' : 'bg-amber-500/20 text-amber-400';
  }
  return 'bg-gray-500/20 text-gray-400';
}

export function severityClasses(severity: string): string {
  if (severity === 'P1') return 'bg-red-500/20 text-red-400';
  if (severity === 'P2') return 'bg-amber-500/20 text-amber-400';
  return 'bg-blue-500/20 text-blue-400';
}

/** True when the nav dot should be red: watcher enabled but down, or a P1 finding is open. */
export function needsRedDot(s: {
  enabled?: boolean;
  alive?: boolean;
  open?: { P1?: number };
}): boolean {
  // A malformed 200 must not throw: a missing field reads as "nothing wrong to report".
  return (s.enabled === true && s.alive !== true) || (s.open?.P1 ?? 0) > 0;
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

// ---------- segment tiles ----------

export const SEGMENTS = ['Swing', 'Intraday', 'Options', 'System', 'Logs'] as const;

const TILE_WORDS: Record<string, string> = {
  OK: 'OK',
  FINDING: 'FINDING',
  ACTION: 'ACTION',
  NOT_BUILT: 'Not built yet',
  UNKNOWN: 'Could not check',
  STALE: 'No fresh run',
  NO_RUN: 'Never ran',
  NOT_WATCHED: 'Not watched',
  NOT_JUDGED: 'Not checking now',
};

export function tileWord(status: string): string {
  return TILE_WORDS[status] ?? status.replace(/_/g, ' ').toLowerCase();
}

/** Accent and text classes of a tile. The accent is a shadow: both themes force border colours. Anything not listed, including a future status, is grey. */
export function tileClasses(status: string): { accent: string; text: string } {
  if (status === 'OK') return { accent: 'shadow-[inset_4px_0_0_0_var(--color-green-500)]', text: 'text-green-400' };
  if (status === 'ACTION') return { accent: 'shadow-[inset_4px_0_0_0_var(--color-red-500)]', text: 'text-red-400' };
  if (status === 'FINDING') return { accent: 'shadow-[inset_4px_0_0_0_var(--color-amber-500)]', text: 'text-amber-400' };
  return { accent: 'shadow-[inset_4px_0_0_0_var(--color-gray-500)]', text: 'text-gray-400' };
}

/** The tile of one segment. Missing or malformed data reads as UNKNOWN, never as OK. */
export function segmentOf(status: WatcherStatus, name: string): WatcherSegment {
  const raw: unknown = status.segments?.[name];
  if (!isRecord(raw) || typeof raw.status !== 'string') {
    return { status: 'UNKNOWN', open: 0, checks: 0, waiting: 0 };
  }
  return {
    status: raw.status,
    open: typeof raw.open === 'number' ? raw.open : 0,
    checks: typeof raw.checks === 'number' ? raw.checks : 0,
    waiting: typeof raw.waiting === 'number' ? raw.waiting : 0,
  };
}

export function checkSegments(check: WatcherCheck | undefined): string[] {
  return Array.isArray(check?.segments) ? check.segments.filter((s) => typeof s === 'string') : [];
}

/** Segments a finding is labelled with: its own evidence.segment, else its check's segments. */
export function findingSegments(incident: WatcherIncident, checks: WatcherCheck[]): string[] {
  const raw = isRecord(incident.evidence) ? incident.evidence.segment : undefined;
  const told: unknown[] = typeof raw === 'string' ? [raw] : Array.isArray(raw) ? raw : [];
  const own = SEGMENTS.filter((s) => told.includes(s));
  if (own.length > 0) return own;
  return checkSegments(checks.find((c) => c.checkId === incident.checkId));
}

// ---------- check wording ----------

const CHECK_WORDS: Record<string, string> = {
  'orders.unfilled': 'Order sent but not filled in time',
  'orders.no_stop': 'Open position with no stop order',
  'orders.mis_past_flat_by': 'Intraday position still open after square-off time',
  'orders.options_past_expiry': 'Option position still open past its expiry',
  'orders.duplicate_symbol': 'Two trades on the same symbol in the same mode',
  'orders.outside_window': 'Order placed outside trading hours',
  'money.closed_missing_pnl': 'Closed trade with no P&L stored',
  'money.pnl_mismatch': 'Stored P&L differs from the fills',
  'money.fill_outside_bar': 'Fill price outside that minute’s candle range',
  'money.loss_beyond_risk': 'Loss bigger than the risk set for the trade',
  'money.recon_stale_or_gaps': 'Broker reconciliation old or has gaps',
  'live.engine_heartbeat': 'Engine heartbeat is fresh',
  'live.loop_dead': 'A background loop has stopped',
  'live.loop_stale': 'A loop is alive but not ticking on time',
  'live.candles_stale': 'Price candles are not updating',
  'live.telegram_failures': 'Telegram messages are failing',
  'logs.error_burst': 'ERROR or CRITICAL lines far above the normal rate',
  'logs.repeat_exception': 'The same exception repeating',
  'logs.new_exception': 'An exception type never seen before',
  'logs.broker_auth': 'Broker login or token errors',
  'logs.telegram_parse': 'Telegram message rejected (cannot parse)',
};

export function checkWords(checkId: string): string | undefined {
  return CHECK_WORDS[checkId];
}

const GROUPS: Array<[string, string]> = [
  ['orders', 'Orders'],
  ['money', 'Money'],
  ['live', 'Liveness'],
  ['liveness', 'Liveness'],
  ['logs', 'Logs'],
];

export function groupName(group: string): string {
  return GROUPS.find(([k]) => k === group)?.[1] ?? group;
}

export function groupRank(group: string): number {
  const i = GROUPS.findIndex(([k]) => k === group);
  return i === -1 ? GROUPS.length : i;
}

// ---------- fix mode ----------

export function fixActions(status: WatcherStatus | null): WatcherFixAction[] {
  const raw: unknown = status?.fix?.actions;
  if (!Array.isArray(raw)) return [];
  return raw.filter(
    (a: unknown): a is WatcherFixAction =>
      isRecord(a) && typeof a.key === 'string' && typeof a.label === 'string',
  );
}

/**
 * What a finding's card may offer. `fixNow` is returned only when every condition holds: fresh
 * data, watcher enabled and alive, config master on, mode fix, and this check's action switched on.
 */
export function fixOffer(
  checkId: string,
  status: WatcherStatus | null,
  stale: boolean,
): { fixNow: WatcherFixAction } | { hint: string } {
  if (status === null || stale) return { hint: 'Cannot tell whether a fix can be offered right now.' };
  if (checkId.startsWith('orders.') || checkId.startsWith('money.')) {
    return { hint: 'Orders, stops and trade records are never changed automatically. You decide.' };
  }
  const action = fixActions(status).find(
    (a) => Array.isArray(a.checkIds) && a.checkIds.includes(checkId),
  );
  if (!action) return { hint: 'There is no automatic fix for this. You decide.' };
  if (status.enabled !== true) return { hint: 'No fix can run while the watcher is switched off.' };
  if (status.alive !== true) return { hint: 'No fix is offered while the watcher is down.' };
  if (status.fix?.master !== true) {
    return { hint: 'Fix mode is switched off in config/watcher.json on the server.' };
  }
  if (status.mode !== 'fix') return { hint: `Fix mode could: ${action.label.toLowerCase()}.` };
  if (action.on !== true) return { hint: 'This fix is switched off in the list below.' };
  return { fixNow: action };
}

// ---------- response guards ----------
// A 200 that is not the expected shape is treated like a failed poll.

const isTextOrNull = (v: unknown) => v === null || v === undefined || typeof v === 'string';

export function isStatus(v: unknown): v is WatcherStatus {
  if (!isRecord(v) || !isRecord(v.open)) return false;
  const open = v.open;
  return (
    typeof v.enabled === 'boolean' &&
    typeof v.alive === 'boolean' &&
    ['P1', 'P2', 'P3'].every((k) => typeof open[k] === 'number') &&
    Array.isArray(v.statusList) &&
    v.statusList.every((s: unknown) => typeof s === 'string') &&
    Array.isArray(v.checks) &&
    v.checks.every(
      (c: unknown) =>
        isRecord(c) &&
        typeof c.checkId === 'string' &&
        typeof c.group === 'string' &&
        typeof c.status === 'string' &&
        isTextOrNull(c.lastRun) &&
        (c.findings === null || typeof c.findings === 'number'),
    )
  );
}

export function isIncidents(v: unknown): v is WatcherIncident[] {
  return (
    Array.isArray(v) &&
    v.every(
      (i: unknown) =>
        isRecord(i) &&
        typeof i.id === 'number' &&
        typeof i.checkId === 'string' &&
        typeof i.severity === 'string' &&
        typeof i.message === 'string' &&
        typeof i.occurrences === 'number' &&
        isTextOrNull(i.mode) &&
        isTextOrNull(i.createdAt) &&
        isTextOrNull(i.lastSeen),
    )
  );
}

export function isFixRequests(v: unknown): v is WatcherFixRequest[] {
  return (
    Array.isArray(v) &&
    v.every(
      (r: unknown) =>
        isRecord(r) &&
        typeof r.id === 'number' &&
        typeof r.action === 'string' &&
        typeof r.status === 'string' &&
        isTextOrNull(r.createdAt),
    )
  );
}

export function isCoverage(v: unknown): v is WatcherCoverage {
  const isCounts = (c: unknown) =>
    isRecord(c) && ['watched', 'partial', 'notWatched'].every((k) => typeof c[k] === 'number');
  return (
    isRecord(v) &&
    typeof v.enabled === 'boolean' &&
    isCounts(v.totals) &&
    isRecord(v.counts) &&
    Object.values(v.counts).every(isCounts) &&
    isRecord(v.notWatched) &&
    Object.values(v.notWatched).every(
      (list) =>
        Array.isArray(list) &&
        list.every(
          (it: unknown) =>
            isRecord(it) &&
            typeof it.name === 'string' &&
            isTextOrNull(it.reason) &&
            isTextOrNull(it.note),
        ),
    )
  );
}
