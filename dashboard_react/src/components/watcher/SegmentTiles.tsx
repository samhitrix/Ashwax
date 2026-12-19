import type { WatcherStatus } from '../../types/watcher';
import { cn } from '../../utils/cn';
import { SEGMENTS, segmentOf, tileClasses, tileWord } from '../../utils/watcherStatus';
import { GREY } from './styles';

function subline(status: string, open: number, checks: number, live: number, waiting: number): string {
  const noun = checks === 1 ? 'check' : 'checks';
  if (open > 0) return `${open} open · ${checks} ${noun}`;
  if (status === 'OK' && waiting > 0) return `${checks - waiting} of ${checks} live · ${waiting} wait for market hours`;
  if (status === 'OK') return `${checks} ${noun}, none open`;
  if (status === 'NOT_JUDGED' && live > 0) return `${live} of ${checks} live · ${checks - live} paused`;
  return `${checks} ${noun}`;
}

/** Checks of one tile that looked on their last run (OK or FINDING). Paused ones (NOT_JUDGED) do not count. */
function liveChecks(status: WatcherStatus, name: string): number {
  return (status.checks ?? []).filter(
    (c) => (c.segments ?? []).includes(name) && (c.status === 'OK' || c.status === 'FINDING'),
  ).length;
}

export function SegmentTiles({
  status,
  stale,
  selected,
  onSelect,
}: {
  status: WatcherStatus;
  stale: boolean;
  selected: string | null;
  onSelect: (segment: string | null) => void;
}) {
  return (
    <div className={cn('grid grid-cols-2 md:grid-cols-3 xl:grid-cols-5 gap-3', stale && GREY)}>
      {SEGMENTS.map((name) => {
        const seg = segmentOf(status, name);
        const tone = tileClasses(seg.status);
        const live = liveChecks(status, name);
        return (
          <button
            key={name}
            aria-pressed={selected === name}
            onClick={() => onSelect(selected === name ? null : name)}
            className={cn(
              'text-left bg-[#161b22] rounded-xl border border-gray-800 p-3.5 flex flex-col gap-1',
              tone.accent,
              selected === name && 'outline-2 outline-blue-500',
            )}
          >
            <span className="text-[13px] text-gray-400">{name}</span>
            <span className={cn('text-lg font-bold', tone.text)}>{seg.status === 'NOT_JUDGED' && live > 0 ? 'Checking' : tileWord(seg.status)}</span>
            <span className="text-xs text-gray-500">{subline(seg.status, seg.open, seg.checks, live, seg.waiting)}</span>
          </button>
        );
      })}
    </div>
  );
}
