import { useState } from 'react';
import { Activity } from 'lucide-react';
import { cn } from '../utils/cn';
import {
  fixActions,
  isCoverage,
  isFixRequests,
  isIncidents,
  isStatus,
} from '../utils/watcherStatus';
import type { WatcherStatus } from '../types/watcher';
import { Checks } from './watcher/Checks';
import { Coverage } from './watcher/Coverage';
import { Findings } from './watcher/Findings';
import { FixLog, FixSettings } from './watcher/FixCards';
import { ModeBar } from './watcher/ModeBar';
import { SegmentTiles } from './watcher/SegmentTiles';
import { age, usePolled } from './watcher/polling';
import { GREY } from './watcher/styles';
import { StaleNote } from './watcher/ui';

function RunningChip({ status, stale }: { status: WatcherStatus | null; stale: boolean }) {
  let dot = 'bg-gray-500';
  let text = 'Watcher status unknown';
  if (status !== null && !stale) {
    if (!status.enabled) {
      text = 'Watcher switched off';
    } else if (!status.alive) {
      dot = 'bg-red-500';
      text = 'Watcher down';
    } else {
      dot = 'bg-green-500';
      text =
        typeof status.heartbeatAgeS === 'number'
          ? `Watcher running · last heartbeat ${age(status.heartbeatAgeS)} ago`
          : 'Watcher running';
    }
  }
  return (
    <span className="ml-auto inline-flex items-center gap-1.5 text-xs text-gray-400">
      <i className={cn('w-2 h-2 rounded-full inline-block', dot)} />
      {text}
    </span>
  );
}

function Banner({ status }: { status: WatcherStatus }) {
  if (!status.enabled) {
    return (
      <div className="p-3 rounded-lg bg-gray-500/10 border border-gray-500/30 text-gray-300 text-sm">
        Watcher is switched off (config/watcher.json). Nothing below is being checked.
      </div>
    );
  }
  if (!status.alive) {
    return (
      <div className="p-3 rounded-lg bg-red-500/10 border border-red-500/40 text-red-400 text-sm font-semibold">
        {typeof status.heartbeatAgeS === 'number'
          ? `Watcher down. Last heartbeat: ${age(status.heartbeatAgeS)} ago.`
          : 'Watcher down. No heartbeat recorded.'}
      </div>
    );
  }
  return null;
}

export function Watcher() {
  const status = usePolled('/api/watcher/status', isStatus);
  const incidents = usePolled('/api/watcher/incidents?state=open', isIncidents);
  const coverage = usePolled('/api/watcher/coverage', isCoverage);
  const fixLog = usePolled('/api/watcher/fix_requests?limit=20', isFixRequests);
  const [segment, setSegment] = useState<string | null>(null);

  const refreshAfterAction = async () => {
    await Promise.all([incidents.reload(), status.reload(), fixLog.reload()]);
  };
  const statusStale = status.error !== null;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start gap-3">
        <Activity className="w-6 h-6 text-blue-400 mt-1" />
        <div>
          <h2 className="text-2xl font-bold text-white">Watcher</h2>
          <p className="text-gray-400">What the watcher found, what it checks, and what it does not</p>
        </div>
        <RunningChip status={status.data} stale={statusStale} />
      </div>

      <StaleNote what="watcher status" error={status.error} updatedAt={status.updatedAt} />
      {status.data && (
        <div className={statusStale ? GREY : undefined}>
          <Banner status={status.data} />
        </div>
      )}
      {!status.data && !status.error && <div className="text-sm text-gray-500">Loading...</div>}

      <ModeBar status={status.data} stale={statusStale} onChanged={status.reload} />
      {status.data && (
        <SegmentTiles status={status.data} stale={statusStale} selected={segment} onSelect={setSegment} />
      )}
      <Findings
        incidents={incidents.data}
        error={incidents.error}
        updatedAt={incidents.updatedAt}
        status={status.data}
        statusStale={statusStale}
        onDone={refreshAfterAction}
      />
      <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)] gap-4">
        <FixSettings status={status.data} stale={statusStale} onChanged={status.reload} />
        <FixLog
          requests={fixLog.data}
          error={fixLog.error}
          updatedAt={fixLog.updatedAt}
          actions={fixActions(status.data)}
        />
      </div>
      {status.data && (
        <Checks
          status={status.data}
          incidents={incidents.data}
          stale={statusStale}
          segment={segment}
          onSegment={setSegment}
        />
      )}
      <Coverage coverage={coverage.data} error={coverage.error} updatedAt={coverage.updatedAt} />

    </div>
  );
}
