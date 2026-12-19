import { useCallback, useEffect, useRef, useState } from 'react';
import { formatDistanceToNowStrict } from 'date-fns';

export const POLL_MS = 15000;

/** The API's own error text (FastAPI `detail`, or our 503 `error`), never an invented one. */
export function apiErrorText(status: number, body: unknown): string {
  if (body !== null && typeof body === 'object') {
    const rec = body as Record<string, unknown>;
    const text = rec.detail ?? rec.error;
    if (typeof text === 'string') return `${status}: ${text}`;
    if (text !== undefined) return `${status}: ${JSON.stringify(text)}`;
  }
  return `HTTP ${status}`;
}

/** `isValid` must be a stable (module-level) function: a 200 it rejects counts as a failed poll. */
export function usePolled<T>(url: string, isValid: (body: unknown) => body is T) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null); // last SUCCESSFUL fetch
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // Resolves when the fetch has finished (it never rejects), so callers can wait for it.
  const load = useCallback(async () => {
    try {
      // A request that hangs must end as a failed poll, or old data would keep looking fresh.
      const res = await fetch(url, { signal: AbortSignal.timeout(POLL_MS) });
      const body: unknown = await res.json().catch(() => null);
      if (!res.ok) throw new Error(apiErrorText(res.status, body));
      if (!isValid(body)) throw new Error('unexpected response from the API');
      if (mounted.current) {
        setData(body);
        setUpdatedAt(new Date());
        setError(null);
      }
    } catch (e) {
      if (mounted.current) setError(e instanceof Error ? e.message : 'request failed');
    }
  }, [url, isValid]);

  useEffect(() => {
    void load();
    const id = setInterval(() => void load(), POLL_MS);
    return () => clearInterval(id);
  }, [load]);

  return { data, error, updatedAt, reload: load };
}

export async function postAction(path: string, body?: unknown): Promise<void> {
  const res = await fetch(path, {
    method: 'POST',
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (res.ok) return;
  const errBody: unknown = await res.json().catch(() => null);
  throw new Error(apiErrorText(res.status, errBody));
}

export function ago(iso: string | null | undefined, whenMissing = 'unknown'): string {
  if (!iso) return whenMissing;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return 'unknown';
  if (d.getTime() >= Date.now()) return 'just now'; // clock skew: never a negative age
  return `${formatDistanceToNowStrict(d)} ago`;
}

export function age(seconds: number): string {
  if (seconds < 120) return `${Math.round(seconds)} s`;
  if (seconds < 7200) return `${Math.round(seconds / 60)} min`;
  return `${Math.round(seconds / 3600)} h`;
}
