import { useState } from 'react';
import type { WatcherStatus } from '../../types/watcher';
import { cn } from '../../utils/cn';
import { postAction } from './polling';
import { GREY, btnPlain, btnPrimary } from './styles';

export function ModeBar({
  status,
  stale,
  onChanged,
}: {
  status: WatcherStatus | null;
  stale: boolean;
  onChanged: () => Promise<void>;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Only what the API says is stored; a click never flips the toggle by itself.
  const mode = status?.mode === 'fix' ? 'fix' : status?.mode === 'alert' ? 'alert' : null;
  const master = status?.fix?.master === true;

  const send = async (body: { mode: 'alert' | 'fix'; confirm?: boolean }) => {
    setBusy(true);
    setError(null);
    try {
      await postAction('/api/watcher/mode', body);
      await onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'request failed');
    } finally {
      setConfirming(false);
      setBusy(false);
    }
  };

  const onFix = () => {
    setError(null);
    if (mode === 'fix') return;
    // With the config switch off the server refuses; ask it without `confirm` to show its words.
    if (!master) void send({ mode: 'fix' });
    else setConfirming(true);
  };

  const seg = 'px-3 py-1.5 text-sm disabled:opacity-40';
  const off = 'text-gray-300 hover:bg-gray-500/10';
  return (
    <div className="bg-[#161b22] rounded-xl border border-gray-800 px-4 py-3">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <div
          role="group"
          aria-label="Watcher mode"
          className={cn('inline-flex rounded-lg border border-gray-700 overflow-hidden', stale && GREY)}
        >
          {/* Alert only stays clickable on stale data: it is always the safe direction. */}
          <button
            disabled={busy}
            aria-pressed={mode === 'alert'}
            onClick={() => {
              setConfirming(false);
              void send({ mode: 'alert' });
            }}
            className={cn(seg, mode === 'alert' ? 'bg-blue-500/20 text-blue-400 font-semibold' : off)}
          >
            Alert only
          </button>
          <button
            disabled={busy || status === null || stale}
            aria-pressed={mode === 'fix'}
            onClick={onFix}
            className={cn(
              seg,
              'border-l border-gray-700',
              mode === 'fix' ? 'bg-amber-500/20 text-amber-400 font-semibold' : off,
            )}
          >
            Fix mode
          </button>
        </div>
        <div className="flex-1 min-w-[260px] text-sm text-gray-300">
          {mode === null || stale ? (
            <>
              <b className="text-white">Mode unknown.</b> The watcher's settings cannot be read right now.
            </>
          ) : mode === 'fix' ? (
            <>
              <b className="text-white">Fix mode.</b> Alerts you exactly the same, and also tries the safe
              fixes switched on below. Each fix is checked afterwards and reported on Telegram either way.
            </>
          ) : (
            <>
              <b className="text-white">Alert only.</b> Finds problems and tells you on Telegram. Changes
              nothing.
            </>
          )}
        </div>
      </div>
      {confirming && mode !== 'fix' && !stale && (
        <div className="mt-3 p-3 rounded-lg bg-amber-500/10 border border-amber-500/40">
          <div className="text-sm text-amber-400">
            Switch on Fix mode? The watcher will then also try, on its own, the safe fixes that are
            switched on below. It never touches orders, stops, targets, risk limits or config, and
            never restarts the engine.
          </div>
          <div className="mt-2 flex flex-wrap gap-2">
            <button
              disabled={busy}
              onClick={() => void send({ mode: 'fix', confirm: true })}
              className={btnPrimary}
            >
              Switch on Fix mode
            </button>
            <button disabled={busy} onClick={() => setConfirming(false)} className={btnPlain}>
              Cancel
            </button>
          </div>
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
