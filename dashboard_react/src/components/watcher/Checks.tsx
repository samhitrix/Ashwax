import { useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import type { WatcherCheck, WatcherIncident, WatcherStatus } from '../../types/watcher';
import { cn } from '../../utils/cn';
import {
  SEGMENTS,
  checkSegments,
  checkWords,
  groupName,
  groupRank,
  statusClasses,
  statusWord,
} from '../../utils/watcherStatus';
import { ago } from './polling';
import { Card, Evidence } from './ui';

function CheckRow({ check, severity }: { check: WatcherCheck; severity?: string }) {
  const [open, setOpen] = useState(false);
  const words = checkWords(check.checkId);
  const segments = checkSegments(check);
  return (
    <div className="bg-[#0d1117] rounded-lg">
      <button
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="w-full flex items-center gap-3 px-3 py-2 text-left text-sm"
      >
        {open ? <ChevronDown className="w-4 h-4 shrink-0" /> : <ChevronRight className="w-4 h-4 shrink-0" />}
        <span className="flex-1 min-w-0">
          <span className="font-mono text-[12.5px] text-gray-200">{check.checkId}</span>
          {words && <span className="text-[13px] text-gray-400"> · {words}</span>}
          {segments.length > 0 && (
            <span className="block text-[11px] text-gray-500">{segments.join(' · ')}</span>
          )}
        </span>
        <span className={cn('px-2 py-0.5 rounded-full text-xs font-semibold', statusClasses(check.status, severity))}>
          {statusWord(check.status)}
          {check.status === 'FINDING' && severity ? ` ${severity}` : ''}
        </span>
        <span className="w-28 text-right text-xs text-gray-500">{ago(check.lastRun, 'never')}</span>
      </button>
      {open && (
        <div className="px-4 pb-3 text-xs text-gray-400">
          Raw status: {check.status}. Findings on last run: {check.findings ?? 'n/a'}.
          {check.detail !== null && check.detail !== undefined && <Evidence value={check.detail} />}
        </div>
      )}
    </div>
  );
}

export function Checks({
  status,
  incidents,
  stale,
  segment,
  onSegment,
}: {
  status: WatcherStatus;
  incidents: WatcherIncident[] | null;
  stale: boolean;
  segment: string | null;
  onSegment: (segment: string | null) => void;
}) {
  const checks = segment
    ? status.checks.filter((c) => checkSegments(c).includes(segment))
    : status.checks;
  // Worst open severity per check: P1 turns a FINDING red, anything else amber.
  const worst = new Map<string, string>();
  for (const i of incidents ?? []) {
    const cur = worst.get(i.checkId);
    if (cur === undefined || i.severity < cur) worst.set(i.checkId, i.severity);
  }
  const groups = new Map<string, WatcherCheck[]>();
  for (const c of [...checks].sort((a, b) => groupRank(a.group) - groupRank(b.group))) {
    groups.set(c.group, [...(groups.get(c.group) ?? []), c]);
  }

  return (
    <Card
      grey={stale}
      title={
        <>
          Checks
          <span className="font-normal text-sm text-gray-400">
            {checks.length} {segment ? `of ${status.checks.length} shown` : 'checks'}
          </span>
        </>
      }
    >
      <div className="flex flex-wrap gap-1.5 mb-3">
        {['All', ...SEGMENTS].map((s) => {
          const on = (segment ?? 'All') === s;
          return (
            <button
              key={s}
              aria-pressed={on}
              onClick={() => onSegment(s === 'All' ? null : s)}
              className={cn(
                'px-3 py-0.5 rounded-full border text-[13px]',
                on
                  ? 'bg-blue-500/20 border-blue-500 text-blue-400 font-semibold'
                  : 'border-gray-700 text-gray-300',
              )}
            >
              {s}
            </button>
          );
        })}
      </div>
      <div className="mb-3 text-xs text-gray-500">
        Only OK is green. While the watcher is down every check reads "no fresh run", including one
        that last found something. Statuses:{' '}
        {status.statusList.map((s, idx) => (
          <span key={s}>
            {idx > 0 && ', '}
            <span className={cn('px-1.5 py-0.5 rounded', statusClasses(s))}>{statusWord(s)}</span>
          </span>
        ))}
      </div>
      <div className="space-y-4">
        {checks.length === 0 && (
          <div className="text-sm text-gray-500">
            {segment ? `No checks reported for ${segment}.` : 'No checks reported.'}
          </div>
        )}
        {[...groups.entries()].map(([group, inGroup]) => (
          <div key={group}>
            <div className="mb-1 text-xs uppercase tracking-wide text-gray-500">{groupName(group)}</div>
            <div className="space-y-1">
              {inGroup.map((c) => (
                <CheckRow key={c.checkId} check={c} severity={worst.get(c.checkId)} />
              ))}
            </div>
          </div>
        ))}
      </div>
    </Card>
  );
}
