import { Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { fmtSigned } from './format';
import type { PayoffPoint } from './types';

const price = (v: number) => Math.round(v).toLocaleString('en-IN');

/** Prices where the straight-line payoff crosses zero. */
function crossings(points: PayoffPoint[]): number[] {
  const out: number[] = [];
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1];
    const b = points[i];
    if ((a.pnl < 0 && b.pnl > 0) || (a.pnl > 0 && b.pnl < 0)) out.push(a.price - (a.pnl * (b.price - a.price)) / (b.pnl - a.pnl));
  }
  return out;
}

/** P&L at expiry of one open position, with breakevens and the current spot. */
export function PayoffChart({ points, spot }: { points: PayoffPoint[]; spot: number | null }) {
  return (
    <div className="mt-3">
      <div className="h-56">
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={points} margin={{ top: 18, right: 12, bottom: 4, left: 8 }}>
            <XAxis dataKey="price" type="number" domain={['dataMin', 'dataMax']} tickFormatter={price} stroke="#6b7280" fontSize={11} />
            <YAxis tickFormatter={price} stroke="#6b7280" fontSize={11} width={64} />
            <Tooltip
              formatter={(v) => [fmtSigned(Number(v)), 'P&L at expiry']}
              labelFormatter={(v) => price(Number(v))}
              contentStyle={{ background: '#0d1117', border: '1px solid #374151', fontSize: 12 }}
            />
            <ReferenceLine y={0} stroke="#4b5563" />
            {crossings(points).map((x) => (
              <ReferenceLine key={x} x={x} stroke="#22d3ee" strokeDasharray="3 3" label={{ value: price(x), position: 'top', fill: '#22d3ee', fontSize: 11 }} />
            ))}
            {spot != null && (
              <ReferenceLine x={spot} stroke="#f59e0b" label={{ value: `spot ${price(spot)}`, position: 'insideTopLeft', fill: '#f59e0b', fontSize: 11 }} />
            )}
            <Line type="linear" dataKey="pnl" stroke="#e5e7eb" strokeWidth={1.6} dot={false} isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      </div>
      <p className="text-[11px] text-gray-500">At expiry, including P&amp;L already booked. Before expiry the live P&amp;L differs.</p>
    </div>
  );
}
