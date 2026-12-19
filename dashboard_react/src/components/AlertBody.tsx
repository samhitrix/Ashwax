import type { AlertItem } from '../store/tradingStore';
import { cn } from '../utils/cn';

// text-[#fff], not text-white: the light theme remaps text-white to black.
const MODE_STYLE: Record<NonNullable<AlertItem['mode']>, string> = {
  LIVE: 'bg-[#16a34a] text-[#fff]',
  PAPER: 'bg-[#59636f] text-[#fff]',
  SYSTEM: 'bg-purple-500/20 text-purple-300',
};

/** Tags + severity + time on the first line, the alert in plain words on the second.
 * Alerts without display fields (older rows, sources not yet tagged) show their raw message. */
export function AlertBody({ alert, badge, time }: { alert: AlertItem; badge: string; time?: string }) {
  const details = Object.entries(alert.details ?? {});
  return (
    <div className="flex-1 min-w-0">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 mb-1">
        {alert.mode && (
          <span className={cn('text-xs font-bold px-2 py-0.5 rounded', MODE_STYLE[alert.mode])}>{alert.mode}</span>
        )}
        {alert.segment && (
          <span className="text-xs font-semibold px-1.5 rounded border border-gray-700 text-gray-400">{alert.segment}</span>
        )}
        <span className={cn('text-xs font-semibold px-2 py-0.5 rounded-full', badge)}>{alert.tier}</span>
        {time && <span className="text-xs text-gray-500">{time}</span>}
      </div>
      {alert.title ? (
        <p className="text-sm text-gray-200 break-words">
          <b className="font-semibold text-white">{alert.title}.</b>
          {alert.reason && ` ${alert.reason}`}
          {alert.action && <b className="font-semibold text-red-400"> {alert.action}</b>}
          {details.map(([label, value]) => (
            <span key={label} className="text-gray-500">
              {' · '}{label} <b className="font-semibold text-gray-200">{value}</b>
            </span>
          ))}
        </p>
      ) : (
        <p className="text-sm text-gray-200 break-words whitespace-pre-line">{alert.message}</p>
      )}
    </div>
  );
}
