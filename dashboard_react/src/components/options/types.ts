export interface OptionLegRow {
  tradingsymbol: string;
  instrumentType: string;
  strike: number;
  direction: string;
  lots: number;
  premium: number;
  ltp: number | null;
  exitPremium: number | null;
  pnl: number | null;
  // 'CLOSED' for a leg already stopped out/closed while its position is still OPEN (per-leg stops).
  state?: string;
  exitReason?: string;
  exitAt?: string;
}

export interface Breakeven {
  strike: number;
  pctFromSpot: number | null;
}

/** One kink of the expiry payoff line (server: compute_payoff). */
export interface PayoffPoint {
  price: number;
  pnl: number;
}

export interface OptionPosition {
  positionId: string;
  underlying: string;
  strategy: string;
  registryStrategy?: string;
  status: string;
  legs: OptionLegRow[];
  expiry: string;
  dte: number | null;
  netCredit: number;
  maxLoss: number;
  maxProfit: number;
  /** Best open P&L since entry (seller desk sweep); null when never recorded. */
  peakPnl?: number | null;
  entryMargin: number | null;
  pnl: number | null;
  pctOfMaxProfit: number | null;
  breakeven: Breakeven[];
  pop: number | null;
  targetAmount?: number | null;
  targetPct?: number | null;
  stopAmount?: number | null;
  stopPct?: number | null;
  /** Lock & Trail (index straddles only): Total MTM that arms the lock, and the locked floor (null until armed). */
  lockTrigger?: number;
  lockedPnl?: number | null;
  todayPnl: number | null;
  bookedPnl: number | null;
  unbookedPnl: number | null;
  spot: number | null;
  /** Open positions only; empty for calendars/diagonals. */
  payoff?: PayoffPoint[];
  exitReason: string;
  openedAt: string;
  closedAt: string;
  isPaper: boolean;
  product?: 'MIS' | 'NRML';
}

/** /api/options_daily_book_profit_exit — one book (paper or live). */
export interface DailyBookExitSide {
  enabled: boolean;
  mode: 'shadow' | 'live' | null;
  targetPct: number | null;
  peakMargin: number;
  touches: Record<string, { at: string; mtm: number; amount: number }>;
  targetHit: { at: string; mtm: number; target: number; mode: string } | null;
  exited: boolean;
  /** An enabled intraday options strategy runs in this mode (registry execution_mode). */
  hasStrategies: boolean;
  /** Profit-lock SHADOW today (src/options/book_giveback_lock.py); {} until the book trades. */
  lockToday: BookLockToday;
  /** Profit-lock SHADOW, last 30 days before today, one row per rule. */
  lock30d: BookLock30d[];
  /** Seller desk carry book levels (src/options/desk_book_levels.py); {} when nothing was recorded. */
  desk: DeskBookLevels;
  /** Today's highest book MTM from the minute samples; null before the first sample. */
  dayPeak?: { mtm: number; at: string } | null;
  /** First time today each level (key = %) was reached, all on the day's peak margin. */
  reached?: Record<string, string>;
}

/** One mode's desk carry book: open P&L vs levels of combined max profit, as of the last 5-minute sweep. */
export interface DeskBookLevels {
  ids?: string[];
  mtm?: number;
  max_profit?: number;
  peak?: number;
  touches?: Record<string, string>;
  at?: string;
}

export interface BookLockFire { armed_at: string; at: string; peak: number; mtm: number; exit_cost_est: number }
export interface BookLockToday { peak?: number; armed?: Record<string, string>; fired?: Record<string, BookLockFire> }
export interface BookLock30d { rule: string; days: number; firedDays: number; lockVsHold: number }
export interface BookLockRule { rule: string; armPct: number; givebackPct: number }

export interface DailyBookExitResponse {
  date: string;
  levelsPct: number[];
  bookStrategyTypes: string[];
  lockRules: BookLockRule[];
  /** Desk bar levels, % of the open carry positions' max profit; [] = desk_book_levels off. */
  deskLevelsPct: number[];
  paper: DailyBookExitSide;
  live: DailyBookExitSide;
}

export interface FundsMarginsSide {
  fundAvailable: number;
  marginAvailable: number;
  sharedRiskCeiling: number;
  /** Open worst-case loss counted against the ceiling (not margin). */
  sharedRiskUsed: number;
  /** Worst-case loss of every open position, own-slot strategies included. */
  totalRiskUsed?: number;
}

export interface FundsMarginsResponse {
  paper: FundsMarginsSide;
  live: FundsMarginsSide;
}

/** /api/options/desk_status -- seller desk why-no-trade line (DB options_desk_status, migration 096). */
export interface DeskStatusRow {
  underlying: string;
  book: 'paper' | 'live';
  refusedCycles: number;
  firstRefusedAt: string | null;
  lastReason: string | null;
  lastAt: string | null;
  lastEntryAt: string | null;
  alerted: boolean;
}

export interface DeskStatusResponse {
  date: string;
  rows: DeskStatusRow[];
}

/** OPTIONS KILL SWITCH (/api/options/kill_switch). */
export interface KillSwitchPress {
  id: number;
  scope: 'paper' | 'live' | 'all';
  status: 'PENDING' | 'RUNNING' | 'DONE';
  requestedAt: string;
  positionIds: string[];
  result: { closed?: string[]; skipped?: string[]; failed?: Record<string, string> };
  /** false = close-only press: pauses nothing (migration 102). */
  pause: boolean;
}

export interface KillSwitchState {
  blocked: { paper: { id: number; since: string } | null; live: { id: number; since: string } | null };
  presses: KillSwitchPress[];
  autoResumeAt: string;
  /** Outside the F&O session: closes wait for the 09:15 open (no AMO). */
  waitsForOpen?: boolean;
}

/** Multi-day giveback SHADOW (/api/options_giveback_shadow). */
export interface GivebackRuleStat {
  rule: string;
  openHits: number;
  closedHits: number;
  ruleVsHold: number;
}

export interface GivebackShadowSide {
  rules: GivebackRuleStat[];
  closedConsidered: number;
}

/** /api/options_giveback_shadow — per mode, never mixed. */
export interface GivebackShadowResponse {
  enabled: boolean;
  live: GivebackShadowSide;
  paper: GivebackShadowSide;
}

/** One order on the Options Trading Orders tab (/api/options/orders), derived from position legs. */
export interface OptionOrder {
  orderId: string;
  positionId: string;
  isPaper: boolean;
  kind: 'entry' | 'exit';
  side: 'BUY' | 'SELL';
  tradingsymbol: string;
  instrumentType: string;
  strike: number;
  qty: number;
  price: number;
  at: string;
  reason: string;
  exchange: 'NSE' | 'BSE';
  broker: string;
  legClosed: boolean;
  /** Gross rupee P&L of the leg -- exit orders only. */
  legPnl?: number;
  ltp: number | null;
  charges: { brokerage: number; stt: number; exchange: number; sebi: number; stamp: number; gst: number; dp: number; total: number };
}

export interface OptionOrdersResponse {
  orders: OptionOrder[];
  /** Positions with rolled legs, whose roll orders are not in `orders`. */
  adjusted: string[];
}
