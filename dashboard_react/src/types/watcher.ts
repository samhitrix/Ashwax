// Shapes returned by the watcher API (src/api/server.py, /api/watcher/*).

export type WatcherSeverity = 'P1' | 'P2' | 'P3';
export type WatcherMode = 'paper' | 'live' | 'system';

export interface WatcherCheck {
  checkId: string;
  group: string;
  /** One of WatcherStatus.statusList. Kept as string: the API owns the list. */
  status: string;
  lastRun: string | null;
  findings: number | null;
  detail: unknown;
  /** Dashboard tiles this check belongs to. */
  segments?: string[];
}

export interface WatcherSegment {
  /** OK, FINDING, ACTION, NOT_BUILT or a check status. Kept as string: the API owns the list. */
  status: string;
  open: number;
  checks: number;
  /** Market-hours-only checks that are outside their hours (not counted against OK). */
  waiting: number;
}

export interface WatcherFixAction {
  key: string;
  label: string;
  hint: string;
  on: boolean;
  /** Checks whose findings this action can be asked for. */
  checkIds?: string[];
}

export interface WatcherStatus {
  enabled: boolean;
  alive: boolean;
  heartbeatAgeS: number | null;
  statusList: string[];
  checks: WatcherCheck[];
  open: Record<WatcherSeverity, number>;
  segments?: Record<string, WatcherSegment>;
  mode?: string;
  fix?: { master: boolean; actions: WatcherFixAction[] };
}

export interface WatcherFixRequest {
  id: number;
  incidentId: number;
  action: string;
  requestedBy: string | null;
  status: string;
  createdAt: string | null;
  finishedAt: string | null;
  result: unknown;
  outcomeNotifiedAt: string | null;
}

export interface WatcherIncident {
  id: number;
  checkId: string;
  severity: string;
  mode: string;
  message: string;
  evidence: unknown;
  createdAt: string | null;
  lastSeen: string | null;
  occurrences: number;
  acknowledgedAt: string | null;
  lifecycle: string;
  notifiedAt: string | null;
}

export interface CoverageCounts {
  total: number;
  watched: number;
  partial: number;
  notWatched: number;
}

export interface CoverageNotWatched {
  name: string;
  reason: string | null;
  note: string | null;
}

export interface WatcherCoverage {
  enabled: boolean;
  counts: Record<string, CoverageCounts>;
  totals: CoverageCounts;
  notWatched: Record<string, CoverageNotWatched[]>;
}
