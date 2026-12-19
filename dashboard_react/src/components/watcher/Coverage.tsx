import { useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import type { WatcherCoverage } from '../../types/watcher';
import { Card, StaleNote } from './ui';

export function Coverage({
  coverage,
  error,
  updatedAt,
}: {
  coverage: WatcherCoverage | null;
  error: string | null;
  updatedAt: Date | null;
}) {
  const [openKind, setOpenKind] = useState<string | null>(null);
  return (
    <Card title="Coverage" grey={error !== null}>
      <StaleNote what="coverage list" error={error} updatedAt={updatedAt} />
      {coverage === null ? (
        <div className="text-sm text-gray-500">{error ? 'Coverage unavailable.' : 'Loading...'}</div>
      ) : (
        <>
          {!coverage.enabled && (
            <div className="mb-3 text-xs text-gray-400">
              The watcher is switched off, so nothing is being watched. The counts show what would be.
            </div>
          )}
          <div className="space-y-1">
            {Object.entries(coverage.counts).map(([kind, c]) => {
              const items = coverage.notWatched[kind] ?? [];
              const open = openKind === kind;
              return (
                <div key={kind} className="bg-[#0d1117] rounded-lg">
                  <button
                    disabled={items.length === 0}
                    onClick={() => setOpenKind(open ? null : kind)}
                    className="w-full flex items-center gap-3 px-3 py-2 text-left text-sm"
                  >
                    {open ? <ChevronDown className="w-4 h-4 shrink-0" /> : <ChevronRight className="w-4 h-4 shrink-0" />}
                    <span className="flex-1 text-gray-200">{kind}</span>
                    <span className="text-xs text-gray-400">
                      {c.watched} watched, {c.partial} partial, {c.notWatched} not watched
                    </span>
                  </button>
                  {open && (
                    <div className="px-4 pb-3 space-y-2">
                      {items.map((it) => (
                        <div key={it.name} className="text-xs">
                          <span className="font-mono text-gray-200">{it.name}</span>
                          <span className="text-gray-400">: {it.reason ?? 'no reason given'}</span>
                          {it.note && <div className="text-gray-500">{it.note}</div>}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
          <div className="mt-2 text-xs text-gray-500">
            Total: {coverage.totals.watched} watched, {coverage.totals.partial} partial,{' '}
            {coverage.totals.notWatched} not watched.
          </div>
        </>
      )}
    </Card>
  );
}
