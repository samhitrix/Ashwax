import { useState } from 'react';
import { format } from 'date-fns';
import type { WatcherFixAction, WatcherFixRequest, WatcherStatus } from '../../types/watcher';
import { cn } from '../../utils/cn';
import { fixActions } from '../../utils/watcherStatus';
import { postAction } from './polling';
import { Card, StaleNote } from './ui';

function ActionRow({
  action,
  stale,
  onChanged,
}: {
  action: WatcherFixAction;
  stale: boolean;
  onChanged: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const on = action.on === true;

  const toggle = async () => {
    setBusy(true);
    setError(null);
    try {
      await postAction(`/api/watcher/fix_actions/${encodeURIComponent(action.key)}`, { on: !on });
      await onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'request failed');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="py-2.5 border-t border-gray-800 first:border-t-0">
      <div className="flex items-center gap-3">
        <div className="flex-1 min-w-0">
          <b className="block text-sm text-gray-200">{action.label}</b>
          {typeof action.hint === 'string' && <span className="text-xs text-gray-400">{action.hint}</span>}
        </div>
        {/* Switching off stays possible on stale data; switching on does not. */}
        <button
          role="switch"
          aria-checked={on}
          aria-label={action.label}
          disabled={busy || (stale && !on)}
          onClick={() => void toggle()}
          className={cn(
            'relative w-[42px] h-6 rounded-full border shrink-0 disabled:opacity-40',
            on ? 'bg-amber-500/20 border-amber-500' : 'bg-gray-500/20 border-gray-700',
          )}
        >
          <span
            className={cn(
              'absolute top-0.5 w-[18px] h-[18px] rounded-full transition-[left]',
              on ? 'left-5 bg-amber-500' : 'left-0.5 bg-gray-500',
            )}
          />
        </button>
      </div>
      {error && (
        <div role="alert" className="mt-1 text-xs text-red-400">
          {error}
        </div>
      )}
    </div>
  );
}

export function FixSettings({
  status,
  stale,
  onChanged,
}: {
  status: WatcherStatus | null;
  stale: boolean;
  onChanged: () => Promise<void>;
}) {
  const actions = fixActions(status);
  return (
    <Card title="Fix mode: what it may do" grey={stale}>
      {status?.fix?.master === false && (
        <p className="mb-2 text-xs text-gray-400">
          Fix mode is switched off in config/watcher.json on the server. Nothing here runs until that is
          switched on there.
        </p>
      )}
      {actions.length === 0 ? (
        <div className="text-sm text-gray-500">
          {status?.fix ? 'No fix actions reported.' : 'Fix settings unavailable.'}
        </div>
      ) : (
        actions.map((a) => <ActionRow key={a.key} action={a} stale={stale} onChanged={onChanged} />)
      )}
      <div className="mt-2 px-3 py-2.5 rounded-lg bg-red-500/10 text-red-400 text-[13px]">
        <b>Never automatic, in any mode:</b> placing, changing or cancelling orders, stops and targets,
        risk limits, config, and restarting the engine.
      </div>
      <p className="mt-2 text-xs text-gray-500">
        Every fix is off until you switch it on. Tries per issue per day are limited. After each try the
        watcher re-checks whether the problem is gone, and sends a Telegram message whether it worked or
        not.
      </p>
    </Card>
  );
}

// DONE only means the engine ran the action. Whether it helped is judged later, so it is not green.
const RESULT_WORDS: Record<string, [string, string]> = {
  PENDING: ['Waiting for the engine', 'bg-blue-500/20 text-blue-400'],
  RUNNING: ['Running', 'bg-blue-500/20 text-blue-400'],
  DONE: ['Ran', 'bg-gray-500/20 text-gray-400'],
  FAILED: ['Failed', 'bg-red-500/20 text-red-400'],
  REFUSED: ['Refused', 'bg-amber-500/20 text-amber-400'],
};

function when(iso: string | null): string {
  if (!iso) return '--';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '--';
  return format(d, d.toDateString() === new Date().toDateString() ? 'HH:mm' : 'd MMM HH:mm');
}

export function FixLog({
  requests,
  error,
  updatedAt,
  actions,
}: {
  requests: WatcherFixRequest[] | null;
  error: string | null;
  updatedAt: Date | null;
  actions: WatcherFixAction[];
}) {
  return (
    <Card title="Fix log" grey={error !== null}>
      <StaleNote what="fix log" error={error} updatedAt={updatedAt} />
      {requests === null ? (
        <div className="text-sm text-gray-500">{error ? 'Fix log unavailable.' : 'Loading...'}</div>
      ) : requests.length === 0 ? (
        <div className="text-sm text-gray-500">Nothing tried yet.</div>
      ) : (
        <div>
          {requests.map((r) => {
            const [word, cls] = RESULT_WORDS[r.status] ?? [r.status, 'bg-gray-500/20 text-gray-400'];
            const label = actions.find((a) => a.key === r.action)?.label ?? r.action;
            return (
              <div
                key={r.id}
                className="grid grid-cols-[auto_minmax(0,1fr)_auto] gap-2.5 items-center py-2 border-t border-gray-800 first:border-t-0"
              >
                <span className="font-mono text-xs text-gray-400">{when(r.createdAt)}</span>
                <span className="text-sm text-gray-200 min-w-0 break-words">
                  {label}
                  {typeof r.result === 'string' && r.result !== '' && (
                    <span className="block text-xs text-gray-500">{r.result}</span>
                  )}
                </span>
                <span className={cn('px-2 py-0.5 rounded-full text-xs font-semibold', cls)}>{word}</span>
              </div>
            );
          })}
        </div>
      )}
      <p className="mt-2 text-xs text-gray-500">
        Shown in both modes. "Ran" means the engine ran the fix; whether it worked is checked afterwards
        and reported on Telegram.
      </p>
    </Card>
  );
}
