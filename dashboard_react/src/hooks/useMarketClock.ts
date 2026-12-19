import { useApi } from './useApi';

export interface MarketClock {
  status: 'PRE-OPEN' | 'OPEN' | 'F&O ONLY' | 'CLOSED' | 'HOLIDAY';
  next_label: string;
  next_at: string;
  equity_open: boolean;
}

/** /api/market_clock, or null when it can't be trusted: a failed fetch must not leave a stale "OPEN" on screen. */
export function useMarketClock(): MarketClock | null {
  const { data, error } = useApi<MarketClock>('/api/market_clock', 5000);
  return error ? null : data;
}
