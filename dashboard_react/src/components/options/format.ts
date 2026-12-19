const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** 1 -> "1st", 2 -> "2nd", 3 -> "3rd", 11..13 -> "th". */
function ordinal(n: number): string {
  const s = n % 100 >= 11 && n % 100 <= 13 ? 'th' : ({ 1: 'st', 2: 'nd', 3: 'rd' } as Record<number, string>)[n % 10] ?? 'th';
  return `${n}${s}`;
}

/** Contract label used across the dashboard -- e.g. "SENSEX 10th Dec 83900 CE". Built from the
 * position's own underlying/expiry + the leg's strike/type, not by parsing the raw Kite
 * tradingsymbol. The expiry day is always shown, weekly or monthly. */
export function legLabel(
  underlying: string,
  expiry: string,
  leg: { strike: number; instrumentType: string }
): string {
  const root = underlying.split(':').pop() ?? underlying;
  const d = new Date(`${expiry}T00:00:00Z`);
  if (isNaN(d.getTime())) return [root, leg.strike, leg.instrumentType].filter(Boolean).join(' ');
  return [root, ordinal(d.getUTCDate()), MONTHS[d.getUTCMonth()], leg.strike, leg.instrumentType].filter(Boolean).join(' ');
}

export function fmtTime(iso: string): string {
  if (!iso) return '—';
  const d = new Date(iso.replace(' ', 'T'));
  return isNaN(d.getTime()) ? '—' : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

export function fmtRupees(n: number): string {
  return `₹${Math.round(n).toLocaleString('en-IN')}`;
}

/** "+₹1,234" / "−₹1,234" / "₹0"; "—" when unknown (never a fake 0). */
export function fmtSigned(n: number | null | undefined): string {
  if (n == null) return '—';
  const r = Math.round(n);
  return `${r > 0 ? '+' : r < 0 ? '−' : ''}₹${Math.abs(r).toLocaleString('en-IN')}`;
}

/** Auto-exit level as a signed rupee amount, with its % when known: "+₹1,500 (50%)". */
export function exitText(amount: number | null | undefined, pct: number | null | undefined, sign: 1 | -1): string {
  if (amount == null) return '—';
  return `${fmtSigned(sign * Math.abs(amount))}${pct != null ? ` (${pct.toFixed(0)}%)` : ''}`;
}

export function pnlClass(n: number | null | undefined): string {
  if (n == null || Math.round(n) === 0) return 'text-gray-300';
  return n > 0 ? 'text-green-400' : 'text-red-400';
}

export function rootOf(underlying: string): string {
  return underlying.split(':').pop() ?? underlying;
}
