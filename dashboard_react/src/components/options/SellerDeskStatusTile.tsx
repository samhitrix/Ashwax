import { useApi } from '../../hooks/useApi';
import { cn } from '../../utils/cn';
import { ModeBadge } from './widgets';
import type { DeskStatusResponse, DeskStatusRow } from './types';

type Mode = 'paper' | 'live';

const hhmm = (iso: string | null) =>
  iso ? new Date(iso).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false }) : '';

/** "reason=sizing_rejected detail=sized lots=1 ..." -> "sizing rejected · sized lots=1"; anything else trimmed. */
function shortReason(raw: string | null): string {
  if (!raw) return '';
  const reason = /reason=(\S+)/.exec(raw)?.[1];
  const detail = /detail=(\S+(?:\s+lots=\d+)?)/.exec(raw)?.[1];
  if (!reason) return raw.replace(/^seller_desk_/, '').slice(0, 120);
  return [reason.replace(/_/g, ' '), detail].filter(Boolean).join(' · ');
}

function Row({ r }: { r: DeskStatusRow }) {
  const entered = r.lastReason === 'entered';
  const name = r.underlying.replace(/^NSE:/, '');
  return (
    <span className="flex items-center gap-2 min-w-0 text-xs tabular-nums" title={r.lastReason ?? undefined}>
      <ModeBadge isPaper={r.book === 'paper'} />
      <span className="font-semibold text-gray-100">{name}</span>
      {entered ? (
        <span className="text-green-400">entered {hhmm(r.lastEntryAt)}</span>
      ) : (
        <>
          {r.refusedCycles > 0 && (
            <span className={cn(r.alerted ? 'text-amber-400' : 'text-gray-400')}>
              refused {r.refusedCycles}× since {hhmm(r.firstRefusedAt)}
            </span>
          )}
          <span className="truncate text-gray-500">{shortReason(r.lastReason)}</span>
        </>
      )}
    </span>
  );
}

/** Seller desk (NRML) why-no-trade line per index, from /api/options/desk_status (DB options_desk_status).
 * Shown ONLY for a real problem: an index alerted after 60+ min of refusals with a free slot. Entries, waits for an
 * expiry window and kill-switch pauses (own banner) never alert, so a normal day shows nothing. */
export function SellerDeskStatusTile({ modeFilter }: { modeFilter: 'all' | Mode }) {
  const { data } = useApi<DeskStatusResponse>('/api/options/desk_status', 30000);
  const rows = (data?.rows ?? []).filter((r) => r.alerted && (modeFilter === 'all' || r.book === modeFilter));
  if (rows.length === 0) return null;
  return (
    <div className="bg-[#161b22] border border-gray-800 rounded-xl px-4 py-2 min-w-0 flex flex-wrap items-center gap-x-6 gap-y-1">
      <span className="text-xs text-gray-500">Seller Desk today</span>
      {rows.map((r, i) => (
        <span key={`${r.underlying}-${r.book}`} className="flex items-center gap-x-6 min-w-0">
          {i > 0 && <span className="text-gray-700 select-none">|</span>}
          <Row r={r} />
        </span>
      ))}
    </div>
  );
}
