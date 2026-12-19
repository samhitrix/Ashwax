import { useEffect, useState } from 'react';
import { useMarketClock } from '../hooks/useMarketClock';
import { cn } from '../utils/cn';

const IST = 'Asia/Kolkata';
const time = new Intl.DateTimeFormat('en-GB', { timeZone: IST, hour: '2-digit', minute: '2-digit', second: '2-digit' });
const day = new Intl.DateTimeFormat('en-GB', { timeZone: IST, weekday: 'short', day: 'numeric', month: 'short' });
const weekday = new Intl.DateTimeFormat('en-GB', { timeZone: IST, weekday: 'short' });
const hhmm = new Intl.DateTimeFormat('en-GB', { timeZone: IST, hour: '2-digit', minute: '2-digit' });

/** "3h 02m", "12m", or "4m 09s" in the last ten minutes. */
function remaining(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const pad = (n: number) => String(n).padStart(2, '0');
  if (h) return `${h}h ${pad(m)}m`;
  return s < 600 ? `${m}m ${pad(s % 60)}s` : `${m}m`;
}

/** Bold IST time with the market state and the countdown to the next exchange event. */
export function HeaderClock() {
  const clock = useMarketClock();
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(id);
  }, []);

  let status: { text: string; tone: string; next: string } | null = null;
  if (clock) {
    const at = new Date(clock.next_at);
    const left = at.getTime() - now.getTime();
    // "opens" on another day reads "opens Mon 09:15"; everything else counts down.
    const next =
      clock.next_label === 'opens' && day.format(at) !== day.format(now)
        ? `opens ${weekday.format(at)} ${hhmm.format(at)}`
        : `${clock.next_label} in ${remaining(left)}`;
    const trading = clock.status === 'OPEN' || clock.status === 'F&O ONLY';
    const tone =
      clock.status === 'PRE-OPEN'
        ? 'bg-blue-500/20 text-blue-400'
        : !trading
          ? 'bg-gray-700 text-gray-300'
          : left <= 15 * 60_000
            ? 'bg-amber-500/20 text-amber-400'
            : 'bg-green-500/20 text-green-400';
    status = { text: clock.status, tone, next };
  }

  return (
    <div className="flex flex-col min-w-[190px] pl-4 border-l border-gray-800 whitespace-nowrap">
      <span className="leading-6">
        <span className="font-mono text-xl font-extrabold text-white tabular-nums">{time.format(now)}</span>
        <span className="ml-1.5 text-[11px] text-gray-400">IST · {day.format(now)}</span>
      </span>
      <span className="flex items-center gap-1.5 text-xs leading-4">
        {status ? (
          <>
            <span className={cn('px-1.5 rounded font-bold', status.tone)}>{status.text}</span>
            <span className="text-gray-400">{status.next}</span>
          </>
        ) : (
          <span className="text-gray-500">market status unavailable</span>
        )}
      </span>
    </div>
  );
}
