import { useState } from 'react';
import type { WatcherIncident, WatcherStatus } from '../../types/watcher';
import { cn } from '../../utils/cn';
import {
  SEGMENTS,
  findingSegments,
  fixOffer,
  segmentOf,
  severityClasses,
} from '../../utils/watcherStatus';
import { ago, postAction } from './polling';
import { btnPlain, btnPrimary } from './styles';
import { Card, Evidence, StaleNote } from './ui';

function IncidentActions({
  incident,
  status,
  stale,
  onDone,
}: {
  incident: WatcherIncident;
  status: WatcherStatus | null;
  stale: boolean;
  onDone: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [requested, setRequested] = useState(false);
  const [muting, setMuting] = useState(false);
  const [reason, setReason] = useState('');
  const [days, setDays] = useState('7');
  const base = `/api/watcher/incidents/${incident.id}`;

  const run = async (path: string, body?: unknown): Promise<boolean> => {
    setBusy(true);
    setError(null);
    setRequested(false);
    try {
      await postAction(path, body);
      await onDone(); // stay busy until the list has been reloaded
      return true;
    } catch (e) {
      setError(e instanceof Error ? e.message : 'request failed');
      return false;
    } finally {
      setBusy(false);
    }
  };

  // Same rules as the API: a reason, and a whole number of days from 1 to 90.
  const daysNum = Number(days);
  const daysOk = /^\d+$/.test(days.trim()) && daysNum >= 1 && daysNum <= 90;
  const reasonOk = reason.trim().length > 0;

  const offer = fixOffer(incident.checkId, status, stale);
  return (
    <div>
      <div className="mt-3 flex flex-wrap gap-2 items-center">
        {'fixNow' in offer ? (
          <button
            disabled={busy}
            onClick={() => void run(`${base}/fix`).then(setRequested)}
            className={btnPrimary}
          >
            Fix now: {offer.fixNow.label}
          </button>
        ) : (
          <span className="text-xs text-gray-400">{offer.hint}</span>
        )}
        {requested && (
          <span className="text-xs text-blue-400">
            Fix requested. The result shows in the fix log and is sent on Telegram.
          </span>
        )}
      </div>
      <div className="mt-2 flex flex-wrap gap-2">
        <button
          disabled={busy || Boolean(incident.acknowledgedAt)}
          onClick={() => void run(`${base}/ack`)}
          className={btnPlain}
        >
          {incident.acknowledgedAt ? 'Acknowledged' : 'Acknowledge'}
        </button>
        <button
          disabled={busy}
          onClick={() => {
            if (window.confirm('Mark this finding resolved? If the fault is still there the watcher opens a new one.')) {
              void run(`${base}/resolve`);
            }
          }}
          className={btnPlain}
        >
          Resolve
        </button>
        <button disabled={busy} onClick={() => setMuting((m) => !m)} className={btnPlain}>
          Not a bug
        </button>
      </div>
      {muting && (
        <div className="mt-3 flex flex-wrap items-end gap-3">
          <label className="text-xs text-gray-400">
            Reason (required)
            <input
              value={reason}
              maxLength={500}
              placeholder="why this is expected"
              onChange={(e) => setReason(e.target.value)}
              className="block mt-1 w-64 max-w-full px-2 py-1.5 rounded-lg bg-[#161b22] border border-gray-700 text-sm text-gray-200"
            />
          </label>
          <label className="text-xs text-gray-400">
            Days (1 to 90)
            <input
              value={days}
              inputMode="numeric"
              onChange={(e) => setDays(e.target.value)}
              className="block mt-1 w-20 px-2 py-1.5 rounded-lg bg-[#161b22] border border-gray-700 text-sm text-gray-200"
            />
          </label>
          <button
            disabled={busy || !reasonOk || !daysOk}
            onClick={() => void run(`${base}/not-a-bug`, { reason: reason.trim(), days: daysNum })}
            className={btnPrimary}
          >
            Mute
          </button>
          <button disabled={busy} onClick={() => setMuting(false)} className={btnPlain}>
            Cancel
          </button>
          {!daysOk && <span className="text-xs text-amber-400">days must be a whole number from 1 to 90</span>}
          {daysOk && !reasonOk && <span className="text-xs text-amber-400">a reason is required</span>}
        </div>
      )}
      {error && (
        <div role="alert" className="mt-2 text-xs text-red-400">
          {error}
        </div>
      )}
    </div>
  );
}

function borderFor(severity: string): string {
  if (severity === 'P1') return 'shadow-[inset_4px_0_0_0_var(--color-red-500)]';
  if (severity === 'P3') return 'shadow-[inset_4px_0_0_0_var(--color-blue-500)]';
  return 'shadow-[inset_4px_0_0_0_var(--color-amber-500)]';
}

function IncidentCard({
  incident,
  status,
  stale,
  onDone,
}: {
  incident: WatcherIncident;
  status: WatcherStatus | null;
  stale: boolean;
  onDone: () => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const segments = findingSegments(incident, status?.checks ?? []);
  return (
    <div
      className={cn(
        'bg-[#0d1117] rounded-lg border border-gray-800 px-3.5 py-3',
        borderFor(incident.severity),
      )}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className={cn('px-2 py-0.5 rounded-full text-xs font-semibold', severityClasses(incident.severity))}>
          {incident.severity}
        </span>
        {segments.map((s) => (
          <span key={s} className="px-2 py-0.5 rounded-full text-xs font-semibold bg-gray-500/20 text-gray-400">
            {s}
          </span>
        ))}
        <span className="px-2 py-0.5 rounded-full text-xs bg-gray-500/20 text-gray-400">
          {(incident.mode ?? 'unknown').toUpperCase()}
        </span>
        <span className="text-sm font-semibold text-gray-200 break-words min-w-0">{incident.message}</span>
        {incident.acknowledgedAt && (
          <span className="px-2 py-0.5 rounded-full text-xs bg-gray-500/20 text-gray-400">acknowledged</span>
        )}
      </div>
      <div className="mt-1 text-xs text-gray-500">
        <span className="font-mono">{incident.checkId}</span> · first seen {ago(incident.createdAt)} · seen{' '}
        {incident.occurrences} time(s), last {ago(incident.lastSeen)}{' '}
        <button onClick={() => setOpen((o) => !o)} aria-expanded={open} className="ml-1 text-blue-400">
          {open ? 'Hide evidence' : 'Show evidence'}
        </button>
      </div>
      {open && <Evidence value={incident.evidence} />}
      <IncidentActions incident={incident} status={status} stale={stale} onDone={onDone} />
    </div>
  );
}

export function Findings({
  incidents,
  error,
  updatedAt,
  status,
  statusStale,
  onDone,
}: {
  incidents: WatcherIncident[] | null;
  error: string | null;
  updatedAt: Date | null;
  status: WatcherStatus | null;
  statusStale: boolean;
  onDone: () => Promise<void>;
}) {
  // The headline count is the API's top-level `open`: one finding can sit under three tiles.
  const openCount = status ? status.open.P1 + status.open.P2 + status.open.P3 : null;
  const fresh = status !== null && !statusStale && error === null;
  const allClear =
    fresh &&
    status.enabled &&
    status.alive &&
    openCount === 0 &&
    SEGMENTS.every((s) => segmentOf(status, s).status === 'OK');
  let countClasses = 'bg-gray-500/20 text-gray-400';
  if (fresh && openCount !== null && openCount > 0) countClasses = 'bg-amber-500/20 text-amber-400';
  else if (allClear) countClasses = 'bg-green-500/20 text-green-400';
  return (
    <Card
      grey={error !== null}
      title={
        <>
          Open findings
          {openCount !== null && (
            <span className={cn('px-2 py-0.5 rounded-full text-xs font-semibold', countClasses)}>
              {openCount}
            </span>
          )}
        </>
      }
    >
      <StaleNote what="open findings" error={error} updatedAt={updatedAt} />
      {incidents === null ? (
        <div className="text-sm text-gray-500">{error ? 'Findings unavailable.' : 'Loading...'}</div>
      ) : incidents.length === 0 ? (
        allClear ? (
          <div className="p-4 text-center text-sm font-semibold rounded-lg bg-green-500/20 text-green-400">
            No open findings. Everything the watcher checks is OK.
          </div>
        ) : (
          <div className="text-sm text-gray-500">No open findings listed.</div>
        )
      ) : (
        <div className="space-y-2.5">
          {incidents.map((i) => (
            <IncidentCard
              key={i.id}
              incident={i}
              status={status}
              stale={statusStale || error !== null}
              onDone={onDone}
            />
          ))}
        </div>
      )}
      <p className="mt-2 text-xs text-gray-500">
        Acknowledge, Resolve and Not a bug only change the watcher's own incident rows. They never touch
        orders, stops or the engine.
      </p>
    </Card>
  );
}
