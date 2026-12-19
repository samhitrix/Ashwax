import type { ReactNode } from 'react';
import { format } from 'date-fns';
import { cn } from '../../utils/cn';
import { GREY } from './styles';

// Text is rendered as React children only (escaped); evidence goes into <pre>, never as HTML.
export function Evidence({ value }: { value: unknown }) {
  const text =
    value === null || value === undefined
      ? '(none)'
      : typeof value === 'string'
        ? value
        : JSON.stringify(value, null, 2);
  return (
    <pre className="mt-2 p-3 bg-[#0d1117] border border-gray-800 rounded-lg text-xs text-gray-300 overflow-x-auto whitespace-pre-wrap break-words">
      {text}
    </pre>
  );
}

export function Card({
  title,
  children,
  grey = false,
}: {
  title: ReactNode;
  children: ReactNode;
  grey?: boolean;
}) {
  return (
    <section className={cn('bg-[#161b22] rounded-xl border border-gray-800 p-4', grey && GREY)}>
      <h3 className="font-semibold text-white mb-3 flex items-center gap-2 flex-wrap">{title}</h3>
      {children}
    </section>
  );
}

/** Shown while a poll is failing: says what is unreachable and how old the data on screen is. */
export function StaleNote({
  what,
  error,
  updatedAt,
}: {
  what: string;
  error: string | null;
  updatedAt: Date | null;
}) {
  if (!error) return null;
  const when = updatedAt ? `showing data from ${format(updatedAt, 'HH:mm')}` : 'no data yet';
  return (
    <div className="mb-3 p-3 rounded-lg bg-amber-500/10 border border-amber-500/40 text-amber-400 text-sm">
      Cannot reach the {what} ({when}). {error}
    </div>
  );
}
