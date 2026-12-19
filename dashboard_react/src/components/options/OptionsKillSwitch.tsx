import { useMemo, useState } from 'react';
import { useApi } from '../../hooks/useApi';
import { cn } from '../../utils/cn';
import { fmtSigned, pnlClass } from './format';
import { ModeBadge } from './widgets';
import type { KillSwitchPress, KillSwitchState, OptionPosition } from './types';

type Scope = 'live' | 'paper' | 'all';
type Mode = 'live' | 'paper';
const SCOPES: { key: Scope; label: string }[] = [
  { key: 'live', label: 'Live' },
  { key: 'paper', label: 'Paper' },
  { key: 'all', label: 'All' },
];
const SCOPE_LABEL: Record<Scope, string> = { live: 'LIVE', paper: 'PAPER', all: 'LIVE + PAPER' };

const inScope = (p: OptionPosition, s: Scope) => s === 'all' || p.isPaper === (s === 'paper');
const covers = (scope: Scope, m: Mode) => scope === 'all' || scope === m;
const hhmm = (iso: string) =>
  new Date(iso).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false });

/** The pause scope of a press = the modes of the positions being closed (same rule as the server's
 * options_kill_switch.validate_request); with nothing ticked, the tab chosen. */
function pauseScopeOf(chosen: OptionPosition[], tab: Scope): Scope {
  if (chosen.length === 0) return tab;
  const paper = chosen.some((p) => p.isPaper);
  const live = chosen.some((p) => !p.isPaper);
  return paper && live ? 'all' : paper ? 'paper' : 'live';
}

/** OPTIONS KILL SWITCH (src/options/options_kill_switch.py): tick positions from any tab, type EXIT. Closes only
 * agent-opened options positions and pauses new options entries of the modes closed until that mode is enabled
 * again or 00:00 IST. */
export function OptionsKillSwitch({ positions }: { positions: OptionPosition[] }) {
  const { data } = useApi<KillSwitchState>('/api/options/kill_switch', 5000);
  const [open, setOpen] = useState(false);
  const [resumeOpen, setResumeOpen] = useState(false);
  const [tab, setTab] = useState<Scope>('live');
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirm, setConfirm] = useState('');
  // Pause new entries is opt-in (operator decision): unticked = close only, strategies keep trading.
  const [pause, setPause] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const openPositions = useMemo(() => positions.filter((p) => p.status === 'OPEN'), [positions]);
  const list = useMemo(() => openPositions.filter((p) => inScope(p, tab)), [openPositions, tab]);
  // Ticks persist across tabs: the close list is every ticked open position, whichever tab is showing.
  const chosen = openPositions.filter((p) => selected.has(p.positionId));
  const chosenLive = chosen.filter((p) => !p.isPaper).length;
  const chosenPaper = chosen.length - chosenLive;
  const chosenMtm = chosen.reduce((s, p) => s + (p.unbookedPnl ?? p.pnl ?? 0), 0);
  const pauseScope = pauseScopeOf(chosen, tab);
  const listTicked = list.filter((p) => selected.has(p.positionId)).length;

  const show = () => {
    setConfirm('');
    setError(null);
    setTab('live');
    setSelected(new Set()); // nothing ticked by default (operator decision)
    setPause(false);
    setOpen(true);
  };
  const showResume = () => {
    setConfirm('');
    setError(null);
    setResumeOpen(true);
  };
  const toggle = (id: string) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const toggleTab = () =>
    setSelected((prev) => {
      const next = new Set(prev);
      const all = listTicked === list.length;
      list.forEach((p) => (all ? next.delete(p.positionId) : next.add(p.positionId)));
      return next;
    });

  const post = async (url: string, body: object, done: () => void) => {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const b = await res.json().catch(() => ({}));
        throw new Error(b.detail ?? `HTTP ${res.status}`);
      }
      done();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };
  const submit = () =>
    post('/api/options/kill_switch', { scope: tab, positionIds: chosen.map((p) => p.positionId), confirm, pause }, () =>
      setOpen(false),
    );
  const resume = (mode: Scope) =>
    post('/api/options/kill_switch/resume', { confirm: 'RESUME', mode }, () => setResumeOpen(false));

  const blocked: Mode[] = data ? (['live', 'paper'] as const).filter((m) => data.blocked[m]) : [];
  const presses: KillSwitchPress[] = data?.presses ?? [];
  const running = presses.filter((p) => p.status !== 'DONE');
  const failedIds = running.flatMap((p) => Object.keys(p.result?.failed ?? {}));
  const progress = running
    .map((p) => `${(p.result?.closed ?? []).length + (p.result?.skipped ?? []).length}/${p.positionIds.length}`)
    .join(', ');
  const modeInfo = (m: Mode) => {
    const mine = presses.filter((p) => p.pause !== false && covers(p.scope, m));
    return {
      since: data?.blocked[m]?.since,
      presses: mine.map((p) => `#${p.id}`).join(', '),
      closed: mine.reduce((s, p) => s + (p.result?.closed ?? []).length, 0),
      closing: mine.some((p) => p.status !== 'DONE'),
    };
  };

  const effect = !pause
    ? chosen.length === 0
      ? 'Nothing ticked and Pause off: nothing to do. Tick positions to close, or tick Pause.'
      : `Closes ${chosenLive} LIVE + ${chosenPaper} PAPER position(s) · NO pause: strategies keep trading and can open new positions on their next signal.`
    : chosen.length === 0
      ? `Nothing ticked: closes nothing, only pauses new ${SCOPE_LABEL[pauseScope]} options entries.`
      : `Closes ${chosenLive} LIVE + ${chosenPaper} PAPER position(s) · pauses new ${SCOPE_LABEL[pauseScope]} options entries` +
        (pauseScope === 'all' ? '.' : ` · ${pauseScope === 'live' ? 'paper' : 'live'} keeps trading.`);

  return (
    <div className="flex items-center gap-2">
      {(blocked.length > 0 || running.length > 0) && data && (
        <span
          className="flex items-center gap-2 px-3 min-h-[44px] rounded-lg border border-red-800 bg-red-950/40 text-xs text-red-300"
          title={failedIds.length ? `Close failed, retrying: ${failedIds.join(', ')}` : undefined}
        >
          {blocked.map((m) => (
            <span key={m}>
              {m.toUpperCase()} options paused since {hhmm(data.blocked[m]!.since)}
            </span>
          ))}
          {blocked.length > 0 && <span className="text-gray-400">· auto-resumes {data.autoResumeAt}</span>}
          {running.length > 0 && (
            <span className="text-amber-300">
              · closing {progress}
              {data.waitsForOpen && ' — market closed, closes at the 09:15 open'}
            </span>
          )}
          {failedIds.length > 0 && <span className="text-red-400 font-semibold">· {failedIds.length} failed</span>}
          {blocked.length > 0 && (
            <button onClick={showResume} className="ml-1 px-2 py-1 rounded bg-green-800 text-white hover:bg-green-700">
              RESUME…
            </button>
          )}
        </span>
      )}
      <button
        onClick={show}
        className="px-4 min-h-[44px] rounded-lg bg-red-700 hover:bg-red-600 text-white text-sm font-bold tracking-wide"
      >
        OPTIONS KILL SWITCH
      </button>

      {open && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4" role="dialog" aria-modal="true">
          <div className="w-full max-w-2xl bg-[#161b22] border border-red-800 rounded-xl p-5 space-y-4">
            <div className="flex items-center justify-between">
              <h3 className="text-lg font-bold text-red-400">OPTIONS KILL SWITCH</h3>
              <button onClick={() => setOpen(false)} className="px-4 py-2 rounded-lg border border-gray-500 bg-gray-800 text-gray-100 text-sm font-semibold hover:bg-gray-700 hover:border-gray-300">
                Cancel
              </button>
            </div>
            <div className="flex items-center gap-2">
              {SCOPES.map((s) => (
                <button
                  key={s.key}
                  onClick={() => setTab(s.key)}
                  className={cn(
                    'px-4 py-2 rounded-lg text-sm border',
                    tab === s.key ? 'border-red-600 bg-red-900/40 text-white' : 'border-gray-700 text-gray-400',
                  )}
                >
                  {s.label}
                </button>
              ))}
              <span className="text-xs text-gray-500 ml-2">Tabs only filter the list; ticks are kept across tabs.</span>
            </div>

            <div className="max-h-72 overflow-y-auto border border-gray-800 rounded-lg divide-y divide-gray-800">
              {list.length === 0 && <div className="p-3 text-sm text-gray-500">No open agent options positions in this tab.</div>}
              {list.map((p) => (
                <label key={p.positionId} className="flex items-center gap-3 p-2.5 text-sm cursor-pointer hover:bg-gray-800/40">
                  <input type="checkbox" checked={selected.has(p.positionId)} onChange={() => toggle(p.positionId)} />
                  <ModeBadge isPaper={p.isPaper} />
                  <span className="text-gray-100 truncate flex-1">{p.registryStrategy ?? p.strategy}</span>
                  <span className="text-gray-400">{p.underlying.replace(/^.*:/, '')}</span>
                  <span className="text-gray-500 text-xs">{p.legs.length} legs</span>
                  <span className={cn('tabular-nums w-24 text-right', pnlClass(p.unbookedPnl ?? p.pnl ?? 0))}>
                    {fmtSigned(p.unbookedPnl ?? p.pnl ?? 0)}
                  </span>
                </label>
              ))}
            </div>

            <div className="flex items-center justify-between text-sm">
              <button onClick={toggleTab} disabled={list.length === 0} className="text-gray-400 hover:text-gray-200 disabled:opacity-40">
                {list.length > 0 && listTicked === list.length ? 'Untick all in this tab' : 'Tick all in this tab'}
              </button>
              <span className="text-gray-300">
                Ticked {chosen.length} · MTM <span className={pnlClass(chosenMtm)}>{fmtSigned(chosenMtm)}</span>
              </span>
            </div>
            <label className="flex items-center gap-2 text-sm text-gray-200 cursor-pointer">
              <input type="checkbox" checked={pause} onChange={(e) => setPause(e.target.checked)} />
              Pause new {SCOPE_LABEL[pauseScope]} options entries too (until RESUME or 00:00 IST)
            </label>
            <p className="text-sm text-amber-300">{effect}</p>
            <p className="text-xs text-gray-500">
              Closes only positions the agent opened (never your own Kite positions). Paused entries stay paused until
              you enable that mode again with RESUME, or automatically at 00:00 IST.
            </p>
            <div className="flex items-center gap-3">
              <input
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
                placeholder="type EXIT to confirm"
                className="flex-1 px-3 py-2 rounded-lg bg-[#0d1117] border border-gray-700 text-gray-100 text-sm"
              />
              <button
                onClick={submit}
                disabled={confirm !== 'EXIT' || busy || (!pause && chosen.length === 0)}
                className="px-4 py-2 rounded-lg bg-red-700 text-white font-bold text-sm disabled:opacity-40 disabled:cursor-not-allowed"
              >
                {busy ? 'Sending…' : pause ? `CONFIRM KILL — PAUSE ${SCOPE_LABEL[pauseScope]}` : 'CONFIRM KILL — NO PAUSE'}
              </button>
            </div>
            {error && <div className="text-sm text-red-400">{error}</div>}
          </div>
        </div>
      )}

      {resumeOpen && data && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4" role="dialog" aria-modal="true">
          <div className="w-full max-w-xl bg-[#161b22] border border-green-800 rounded-xl p-5 space-y-4">
            <div className="flex items-center justify-between">
              <h3 className="text-lg font-bold text-green-400">RESUME OPTIONS TRADING</h3>
              <button onClick={() => setResumeOpen(false)} className="px-4 py-2 rounded-lg border border-gray-500 bg-gray-800 text-gray-100 text-sm font-semibold hover:bg-gray-700 hover:border-gray-300">
                Cancel
              </button>
            </div>
            {blocked.length === 0 && <div className="text-sm text-gray-400">Nothing is paused.</div>}
            <div className="space-y-2">
              {blocked.map((m) => {
                const i = modeInfo(m);
                return (
                  <div key={m} className="flex items-center justify-between gap-3 p-3 rounded-lg border border-gray-800">
                    <div className="text-sm">
                      <div className="text-gray-100 font-semibold">{m.toUpperCase()} options entries paused</div>
                      <div className="text-gray-400 text-xs">
                        since {i.since ? hhmm(i.since) : '?'} IST · press {i.presses} · closed {i.closed}
                        {i.closing && <span className="text-amber-300"> · still closing — enabling stops the remaining closes</span>}
                      </div>
                    </div>
                    <button
                      onClick={() => resume(m)}
                      disabled={confirm !== 'RESUME' || busy}
                      className="px-3 py-2 rounded-lg bg-green-700 text-white font-bold text-xs disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      ENABLE {m.toUpperCase()} OPTIONS TRADING
                    </button>
                  </div>
                );
              })}
            </div>
            {blocked.length === 2 && (
              <button
                onClick={() => resume('all')}
                disabled={confirm !== 'RESUME' || busy}
                className="w-full px-3 py-2 rounded-lg bg-green-700 text-white font-bold text-sm disabled:opacity-40 disabled:cursor-not-allowed"
              >
                ENABLE LIVE + PAPER OPTIONS TRADING
              </button>
            )}
            <p className="text-xs text-gray-500">
              Closed positions stay closed. Enabling one mode keeps the other paused. Takes effect within ~10 s.
            </p>
            <input
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
              placeholder="type RESUME to confirm"
              className="w-full px-3 py-2 rounded-lg bg-[#0d1117] border border-gray-700 text-gray-100 text-sm"
            />
            {error && <div className="text-sm text-red-400">{error}</div>}
          </div>
        </div>
      )}
    </div>
  );
}
