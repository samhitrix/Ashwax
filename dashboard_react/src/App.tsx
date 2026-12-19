import { useEffect, lazy, Suspense } from 'react';
import { Layout } from './components/Layout';
import { ErrorBoundary } from './components/ErrorBoundary';

// Overview is the default tab, so it stays in the main bundle — lazy-loading the
// landing view would only add a spinner to the very first paint.
import { Overview } from './components/Overview';
import { useTradingStore } from './store/tradingStore';
import { useAdvancedStore } from './store/advancedStore';

// Every other tab is code-split. All 22 were previously imported eagerly, so the
// browser parsed the entire dashboard (870kB of JS) before it could render the one
// tab actually being viewed. `lazy` needs a default export; these are named, hence
// the .then() unwrap.
const OrderMonitor = lazy(() => import('./components/OrderMonitor').then((m) => ({ default: m.OrderMonitor })));
const Alerts = lazy(() => import('./components/Alerts').then((m) => ({ default: m.Alerts })));
const NewsSentiment = lazy(() => import('./components/NewsSentiment').then((m) => ({ default: m.NewsSentiment })));
const AIInsights = lazy(() => import('./components/AIInsights').then((m) => ({ default: m.AIInsights })));
const AgentStatus = lazy(() => import('./components/AgentStatus').then((m) => ({ default: m.AgentStatus })));
const Configuration = lazy(() => import('./components/Configuration').then((m) => ({ default: m.Configuration })));
const AdvancedOrderMonitor = lazy(() => import('./components/AdvancedOrderMonitor').then((m) => ({ default: m.AdvancedOrderMonitor })));
const RealTimeNews = lazy(() => import('./components/RealTimeNews').then((m) => ({ default: m.RealTimeNews })));
const Watcher = lazy(() => import('./components/Watcher').then((m) => ({ default: m.Watcher })));
const Intelligence = lazy(() => import('./components/Intelligence').then((m) => ({ default: m.Intelligence })));
const Learning = lazy(() => import('./components/Learning'));
const StrategyStudio = lazy(() => import('./components/StrategyStudio').then((m) => ({ default: m.StrategyStudio })));
const SystemHealth = lazy(() => import('./components/SystemHealth').then((m) => ({ default: m.SystemHealth })));
const Trades = lazy(() => import('./components/Trades').then((m) => ({ default: m.Trades })));
const PaperTrades = lazy(() => import('./components/PaperTrades').then((m) => ({ default: m.PaperTrades })));
const OptionsTrading = lazy(() => import('./components/OptionsTrading').then((m) => ({ default: m.OptionsTrading })));
const Reports = lazy(() => import('./components/Reports').then((m) => ({ default: m.Reports })));
const SignalScanner = lazy(() => import('./components/SignalScanner').then((m) => ({ default: m.SignalScanner })));
const Logs = lazy(() => import('./components/Logs').then((m) => ({ default: m.Logs })));

// Same module paths as the lazy() calls above — the bundler maps each to the same
// chunk, so calling these just warms the module cache that lazy() then resolves from.
const TAB_CHUNKS: Array<() => Promise<unknown>> = [
  () => import('./components/OrderMonitor'),
  () => import('./components/Alerts'),
  () => import('./components/NewsSentiment'),
  () => import('./components/AIInsights'),
  () => import('./components/AgentStatus'),
  () => import('./components/Configuration'),
  () => import('./components/AdvancedOrderMonitor'),
  () => import('./components/RealTimeNews'),
  () => import('./components/Watcher'),
  () => import('./components/Intelligence'),
  () => import('./components/Learning'),
  () => import('./components/StrategyStudio'),
  () => import('./components/SystemHealth'),
  () => import('./components/Trades'),
  () => import('./components/PaperTrades'),
  () => import('./components/OptionsTrading'),
  () => import('./components/Reports'),
  () => import('./components/SignalScanner'),
  () => import('./components/Logs'),
];

// How often the two global store refreshes are kicked off. Was 2000ms, which was
// shorter than a cycle ever took to complete: a full cycle is 27 HTTP requests and
// measured 6.6-16.7s wall under real concurrency, so every tick landed on a cycle
// still in flight and the backlog never drained. Endpoints that answer in 0.21s on
// an idle server were taking 8-9s under that self-inflicted load — past the 8s
// client timeout, which is what flipped the agent badge to "Stopped".
const REFRESH_INTERVAL_MS = 5000;
const TOAST_POLL_MS = 1000;

function AppContent() {
  // Selector subscriptions, not `useTradingStore()`. A bare store call re-renders
  // this component — and therefore the whole active tab tree below it — on EVERY
  // store write, and one refresh cycle performs ~19 separate writes.
  const activeTab = useTradingStore((s) => s.activeTab);
  const refreshData = useTradingStore((s) => s.refreshData);
  const pollTradeToasts = useTradingStore((s) => s.pollTradeToasts);
  const refreshAdvancedData = useAdvancedStore((s) => s.refreshAdvancedData);

  useEffect(() => {
    // Warm BOTH stores globally so switching tabs shows populated data immediately
    // instead of a blank-then-load flash (each tab no longer waits for its own mount
    // to start fetching).
    refreshData();
    refreshAdvancedData();
    const interval = setInterval(() => {
      refreshData();
      refreshAdvancedData();
    }, REFRESH_INTERVAL_MS);
    return () => clearInterval(interval);
  }, [refreshData, refreshAdvancedData]);

  useEffect(() => {
    // Order toasts: own 1 s loop, so they arrive with Telegram, not with the 5 s refresh.
    void pollTradeToasts();
    const id = setInterval(() => void pollTradeToasts(), TOAST_POLL_MS);
    return () => clearInterval(id);
  }, [pollTradeToasts]);

  useEffect(() => {
    // Download every lazy tab chunk once the landing view is idle, so the FIRST visit
    // to a tab doesn't wait on a chunk fetch. The initial bundle stays split.
    const prefetch = () => TAB_CHUNKS.forEach((load) => load().catch(() => {}));
    if ('requestIdleCallback' in window) {
      const id = window.requestIdleCallback(prefetch, { timeout: 3000 });
      return () => window.cancelIdleCallback(id);
    }
    const id = setTimeout(prefetch, 1500);
    return () => clearTimeout(id);
  }, []);

  const renderContent = () => {
    switch (activeTab) {
      case 'overview':
        return <Overview />;
      case 'positions':
        return <OrderMonitor />;
      case 'alerts':
        return <Alerts />;
      case 'news':
        return <NewsSentiment />;
      case 'insights':
        return <AIInsights />;
      case 'agent':
        return <AgentStatus />;
      case 'config':
        return <Configuration />;
      // Advanced Features (Roadmap Implementations)
      case 'advanced-orders':
        return <AdvancedOrderMonitor />;
      case 'realtime-news':
        return <RealTimeNews />;
      case 'watcher':
        return <Watcher />;
      case 'intelligence':
        return <Intelligence />;
      case 'learning':
        return <Learning />;
      case 'strategy-studio':
        return <StrategyStudio />;
      case 'trades':
        return <Trades />;
      case 'paper-trades':
        return <PaperTrades />;
      case 'option-chain':
        return <OptionsTrading />;
      case 'signals':
        return <SignalScanner />;
      case 'system-health':
        return <SystemHealth />;
      case 'reports':
        return <Reports />;
      case 'logs':
        return <Logs />;
      default:
        return <Overview />;
    }
  };

  return (
    <Layout>
      <ErrorBoundary key={activeTab}>
        <Suspense fallback={<div className="p-6 text-sm opacity-60">Loading…</div>}>
          {renderContent()}
        </Suspense>
      </ErrorBoundary>
    </Layout>
  );
}

export default function App() {
  return <AppContent />;
}
