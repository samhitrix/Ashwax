import { useEffect, useMemo, useState } from 'react';
import { cn } from '../utils/cn';
import { fmtSigned, pnlClass } from './options/format';

export interface KillRow {
  tradeId: string;
  symbol: string;
  strategy: string;
  paper: boolean;
  kind: 'INTRADAY' | 'SWING';
  pnl: number;
}

type Tab = 'live' | 'paper' | 'all';
const TABS: { key: Tab; label: string }[] = [
  { key: 'live', label: 'Live' },
  { key: 'paper', label: 'Paper' },
  { key: 'all', label: 'All' },
];

/** EQUITY KILL SWITCH: tick open intraday + swing positions (paper or live), type EXIT. Each becomes a market exit on
 * the same channel as the per-order Market Exit button (src/execution/equity_kill_switch.py). Close only: it never
 * pauses new entries. Only positions the agent opened are listed; a failed exit stays open and tracked. */
export function EquityKillSwitch({ rows }: { rows: KillRow[] }) {
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<Tab>('live');
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirm, setConfirm] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sent, setSent] = useState<string[]>([]);
  const [status, setStatus] = useState<Record<string, string>>({});

  const list = useMemo(
    () => rows.filter((r) => tab === 'all' || r.paper === (tab === 'paper')),
    [rows, tab],
  );
  const chosen = rows.filter((r) => selected.has(r.tradeId));
  const chosenMtm = chosen.reduce((s, r) => s + r.pnl, 0);
  const listTicked = list.filter((r) => selected.has(r.tradeId)).length;

  // After a press, follow each queued exit until the orchestrator reports it (DONE / FAILED).
  useEffect(() => {
    if (sent.length === 0) return;
    let stop = false;
    const poll = async () => {
      const next: Record<string, string> = {};
      for (const id of sent) {
        try {
          const j = await (await fetch(`/api/orders/${encodeURIComponent(id)}/action-status`)).json();
          next[id] = j.status === 'DONE' ? 'closed' : j.status === 'FAILED' ? `FAILED: ${j.result ?? ''}` : 'closing…';
        } catch {
          next[id] = 'unknown';
        }
      }
      if (!stop) setStatus(next);
    };
    poll();
    const t = setInterval(poll, 2000);
    return () => {
      stop = true;
      clearInterval(t);
    };
  }, [sent]);

  const show = () => {
    setConfirm('');
    setError(null);
    setSent([]);
    setStatus({});
    setTab('live');
    setSelected(new Set()); // nothing ticked by default
    setOpen(true);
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
      list.forEach((r) => (all ? next.delete(r.tradeId) : next.add(r.tradeId)));
      return next;
    });

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch('/api/positions/kill_switch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tradeIds: chosen.map((r) => r.tradeId), confirm }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail ?? `HTTP ${res.status}`);
      setSent(body.tradeIds ?? []);
      setConfirm('');
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const chosenLive = chosen.filter((r) => !r.paper).length;
  const done = sent.length > 0;

  return (
    <>
      <button
        onClick={show}
        className="px-4 min-h-[44px] rounded-lg bg-red-700 hover:bg-red-600 text-white text-sm font-bold tracking-wide"
      >
        EQUITY KILL SWITCH
      </button>
      {open && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4" role="dialog" aria-modal="true">
          <div className="w-full max-w-2xl bg-[#161b22] border border-red-800 rounded-xl p-5 space-y-4">
            <div className="flex items-center justify-between">
              <h3 className="text-lg font-bold text-red-400">EQUITY KILL SWITCH</h3>
              <button onClick={() => setOpen(false)} className="px-4 py-2 rounded-lg border border-gray-500 bg-gray-800 text-gray-100 text-sm font-semibold hover:bg-gray-700">
                {done ? 'Close' : 'Cancel'}
              </button>
            </div>
            {!done && (
              <>
                <div className="flex items-center gap-2">
                  {TABS.map((t) => (
                    <button
                      key={t.key}
                      onClick={() => setTab(t.key)}
                      className={cn(
                        'px-4 py-2 rounded-lg text-sm border',
                        tab === t.key ? 'border-red-600 bg-red-900/40 text-white' : 'border-gray-700 text-gray-400',
                      )}
                    >
                      {t.label}
                    </button>
                  ))}
                  <span className="text-xs text-gray-500 ml-2">Tabs only filter the list; ticks are kept across tabs.</span>
                </div>
                <div className="max-h-72 overflow-y-auto border border-gray-800 rounded-lg divide-y divide-gray-800">
                  {list.length === 0 && <div className="p-3 text-sm text-gray-500">No open agent equity positions in this tab.</div>}
                  {list.map((r) => (
                    <label key={r.tradeId} className="flex items-center gap-3 p-2.5 text-sm cursor-pointer hover:bg-gray-800/40">
                      <input type="checkbox" checked={selected.has(r.tradeId)} onChange={() => toggle(r.tradeId)} />
                      <span className={cn('text-[11px] px-2 py-0.5 rounded', r.paper ? 'text-gray-400 bg-gray-500/15' : 'font-bold text-green-400 bg-green-500/15')}>
                        {r.paper ? 'PAPER' : 'LIVE'}
                      </span>
                      <span className="text-gray-100 font-semibold">{r.symbol}</span>
                      <span className="text-gray-500 text-xs">{r.kind}</span>
                      <span className="text-gray-400 truncate flex-1">{r.strategy}</span>
                      <span className={cn('tabular-nums w-24 text-right', pnlClass(r.pnl))}>{fmtSigned(r.pnl)}</span>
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
                <p className="text-sm text-amber-300">
                  {chosen.length === 0
                    ? 'Tick positions to close.'
                    : `Market-exits ${chosenLive} LIVE + ${chosen.length - chosenLive} PAPER position(s). Strategies keep trading and can open new positions on their next signal.`}
                </p>
                <p className="text-xs text-gray-500">
                  Closes only positions the agent opened (never your own broker positions). Works during market hours only.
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
                    disabled={confirm !== 'EXIT' || busy || chosen.length === 0}
                    className="px-4 py-2 rounded-lg bg-red-700 text-white font-bold text-sm disabled:opacity-40 disabled:cursor-not-allowed"
                  >
                    {busy ? 'Sending…' : 'CONFIRM KILL'}
                  </button>
                </div>
              </>
            )}
            {done && (
              <div className="border border-gray-800 rounded-lg divide-y divide-gray-800">
                {sent.map((id) => {
                  const r = rows.find((x) => x.tradeId === id);
                  const s = status[id] ?? 'queued';
                  return (
                    <div key={id} className="flex items-center gap-3 p-2.5 text-sm">
                      <span className="text-gray-100 font-semibold">{r?.symbol ?? id}</span>
                      <span className="text-gray-400 flex-1">{r?.strategy}</span>
                      <span className={cn(s === 'closed' ? 'text-green-400' : s.startsWith('FAILED') ? 'text-red-400' : 'text-amber-300')}>{s}</span>
                    </div>
                  );
                })}
              </div>
            )}
            {error && <div className="text-sm text-red-400">{error}</div>}
          </div>
        </div>
      )}
    </>
  );
}
