// Display-only wording and number formats for the Paper Trades tab.

/** Broker/engine exit code -> words. The raw string stays available as a tooltip. */
export function exitLabel(raw: string): string {
  const code = raw.split(/[ :]/)[0];
  // Free-text reasons are already readable; only translate CODE_LIKE_THIS values.
  if (!/^[A-Z0-9]+(_[A-Z0-9]+)+$/.test(code)) return raw;
  // Order matters: TIME_EXIT / TRAIL_LOCK must win over the generic STOP and TARGET tests.
  if (code.includes('UNFILLED')) return 'Expired unfilled';
  if (code.includes('TIME_')) return 'Time exit';
  if (/EOD|EXIT_WINDOW|MIS_FORCE/.test(code)) return 'Day end';
  if (code.includes('TRAIL')) return 'Trailing stop';
  if (/DAILY_LOSS|BREAKER/.test(code)) return 'Loss limit';
  if (/TARGET|(^|_)TP(_|$)/.test(code)) return 'Target hit';
  if (/(^|_)(SL|STOP|STOPPED)(_|$)/.test(code)) return 'Stop hit';
  if (/OPERATOR|MANUAL/.test(code)) return 'Closed by you';
  const words = code.toLowerCase().replace(/_/g, ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function exitClass(label: string): string {
  if (label === 'Target hit') return 'text-green-400';
  if (label === 'Stop hit' || label === 'Loss limit') return 'text-red-400';
  if (label === 'Waiting to fill') return 'text-amber-400';
  return 'text-gray-400';
}

export function strategyName(raw: string): string {
  if (!raw) return '—';
  const words = raw.replace(/^options_/, '').replace(/_/g, ' ').replace(/\bllm\b/i, 'LLM');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function fmtPrice(v: number | null | undefined): string {
  if (!v) return '—';
  return v.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export function fmtMoney(v: number): string {
  const sign = v > 0 ? '+' : v < 0 ? '−' : '';
  return `${sign}₹${Math.abs(v).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`;
}

export function moneyClass(v: number): string {
  return v > 0 ? 'text-green-400' : v < 0 ? 'text-red-400' : 'text-gray-400';
}

// Timestamps arrive as "YYYY-MM-DD HH:MM:SS+00:00"; render in the browser's
// local time zone (IST for the operator).
function parse(iso: string): Date | null {
  if (!iso) return null;
  const d = new Date(iso.replace(' ', 'T'));
  return isNaN(d.getTime()) ? null : d;
}

export function fmtDay(iso: string): string {
  const d = parse(iso);
  return d ? d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' }) : '—';
}

/** Time of day, or the date when the stamp belongs to a different day than the row's group. */
export function fmtWhen(iso: string, groupDay: string): string {
  const d = parse(iso);
  if (!d) return '—';
  if (iso.slice(0, 10) !== groupDay) return fmtDay(iso);
  return d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
}
