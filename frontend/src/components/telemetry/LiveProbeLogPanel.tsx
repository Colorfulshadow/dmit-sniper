import { useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  Bell,
  BellOff,
  Pause,
  Play,
  Radar,
  Radio,
  RefreshCw,
} from 'lucide-react';
import { api } from '@/api/client';
import type { ProbeLogEntry, Product } from '@/api/types';
import { useGlobalActions } from '@/context/GlobalActionsContext';
import { useSseStatus } from '@/hooks/useSseSync';
import {
  Badge,
  Button,
  LineTierBadge,
  Skeleton,
  StockBadge,
} from '@/components/ui/Primitives';
import {
  cn,
  formatClockTime,
  formatRelativeTime,
  isHighFreqWatched,
} from '@/lib/utils';

function ProbeLaneCapsule({ lane, label }: { lane: string; label: string }) {
  const isFast = lane === 'fast_rule' || lane === 'manual';
  const isFrontier = lane === 'fast_frontier';
  return (
    <span
      className={cn(
        'inline-flex items-center px-2 py-0.5 rounded-md border text-[11px] font-medium leading-tight whitespace-nowrap select-none',
        isFast
          ? 'bg-surface-muted border-fg-secondary text-fg font-semibold'
          : isFrontier
            ? 'badge-indigo font-semibold'
            : 'bg-surface-subtle border-border text-fg-secondary',
      )}
    >
      {label}
    </span>
  );
}

export function LiveProbeLogPanel({
  maxHeightClass = 'max-h-[480px]',
  title = '实时探测流水日志 — 正在探测谁',
  subtitle = '通过 SSE 毫秒级展示后台调度器每一次直连探测的目标 PID、调度通道、库存结果与响应耗时',
}: {
  maxHeightClass?: string;
  title?: string;
  subtitle?: string;
}) {
  const { connectionState } = useSseStatus();
  const {
    triggerInstantProbe,
    toggleWatchProduct,
    probingPids,
    watchingPendingPids,
  } = useGlobalActions();

  const [laneFilter, setLaneFilter] = useState<'all' | 'fast' | 'known'>('all');
  const [paused, setPaused] = useState(false);
  const [frozenSnapshot, setFrozenSnapshot] = useState<ProbeLogEntry[] | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 3000);
    return () => window.clearInterval(timer);
  }, []);

  const probesQuery = useQuery({
    queryKey: ['probes', 'recent'],
    queryFn: () => api.getRecentProbes(100),
    refetchInterval: 30000,
  });

  // Read cached products so we know whether each PID is currently watched
  const productsCacheQuery = useQuery({
    queryKey: ['products', {}],
    queryFn: () => api.getProducts({}),
    staleTime: 15000,
  });

  const productByPid = useMemo(() => {
    const map = new Map<number, Product>();
    for (const p of productsCacheQuery.data?.items || []) {
      map.set(p.pid, p);
    }
    return map;
  }, [productsCacheQuery.data?.items]);

  const liveItems = probesQuery.data?.items || [];

  const handleTogglePause = () => {
    if (!paused) {
      setFrozenSnapshot(liveItems);
      setPaused(true);
    } else {
      setFrozenSnapshot(null);
      setPaused(false);
    }
  };

  const sourceItems = paused && frozenSnapshot ? frozenSnapshot : liveItems;

  const filteredItems = useMemo(() => {
    return sourceItems.filter((item) => {
      if (laneFilter === 'fast') {
        return (
          item.lane === 'fast_rule' ||
          item.lane === 'fast_frontier' ||
          item.lane === 'manual' ||
          item.lane === 'announcement'
        );
      }
      if (laneFilter === 'known') {
        return item.lane !== 'fast_frontier' && item.stock_status !== 'not_found';
      }
      return true;
    });
  }, [sourceItems, laneFilter]);

  return (
    <section className="rounded-xl bg-surface border border-border overflow-hidden">
      {/* Header Toolbar */}
      <div className="px-4 py-3.5 bg-surface-subtle/60 border-b border-border flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <Radio
              className={cn(
                'w-4 h-4 shrink-0',
                connectionState === 'connected' && !paused
                  ? 'text-[var(--emerald-fg)]'
                  : 'text-fg-muted',
              )}
            />
            <h2 className="text-sm font-semibold text-fg">{title}</h2>
            <Badge tone={paused ? 'amber' : connectionState === 'connected' ? 'emerald' : 'neutral'}>
              {paused
                ? '视图已暂停冻结'
                : connectionState === 'connected'
                  ? 'SSE 实时滚动'
                  : '连接中'}
            </Badge>
            <span className="text-xs text-fg-muted num-tabular">
              共 {filteredItems.length} 条
            </span>
          </div>
          {subtitle && (
            <p className="text-xs text-fg-muted mt-0.5 leading-relaxed">{subtitle}</p>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex rounded-lg bg-surface p-0.5 border border-border">
            {[
              { id: 'all', label: '全部通道' },
              { id: 'fast', label: '仅重点与前哨' },
              { id: 'known', label: '仅已有套餐' },
            ].map((tab) => (
              <button
                key={tab.id}
                type="button"
                onClick={() => setLaneFilter(tab.id as typeof laneFilter)}
                className={cn(
                  'h-7 px-2.5 rounded-md text-xs font-medium transition-colors cursor-pointer',
                  laneFilter === tab.id
                    ? 'bg-surface-muted text-fg font-semibold'
                    : 'text-fg-muted hover:text-fg',
                )}
              >
                {tab.label}
              </button>
            ))}
          </div>

          <Button
            type="button"
            variant="outline"
            size="xs"
            onClick={handleTogglePause}
          >
            {paused ? (
              <>
                <Play className="w-3.5 h-3.5" />
                恢复实时
              </>
            ) : (
              <>
                <Pause className="w-3.5 h-3.5" />
                暂停滚动
              </>
            )}
          </Button>

          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={() => void probesQuery.refetch()}
            title="刷新最近探测记录"
          >
            <RefreshCw className="w-3.5 h-3.5" />
          </Button>
        </div>
      </div>

      {/* Probe Log Stream */}
      {probesQuery.isLoading ? (
        <div className="p-4 space-y-2">
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-10 w-full" />
        </div>
      ) : filteredItems.length === 0 ? (
        <div className="p-8 text-center text-xs text-fg-muted space-y-1.5">
          <div className="font-semibold text-fg">等待新的探测流水...</div>
          <p>
            后台调度器或您点击任意套餐的「立即探测」后，探测目标与耗时将实时呈现在此处。
          </p>
        </div>
      ) : (
        <div className={cn('overflow-y-auto divide-y divide-border-subtle', maxHeightClass)}>
          {filteredItems.map((entry, idx) => {
            const matchedProd = productByPid.get(entry.pid) || null;
            const watched = matchedProd ? isHighFreqWatched(matchedProd) : false;
            const isProbing = Boolean(probingPids[entry.pid]);
            const isWatchPending = Boolean(watchingPendingPids[entry.pid]);
            const rowKey =
              entry.seq && entry.seq !== 0
                ? `seq-${entry.seq}`
                : `pid-${entry.pid}-${entry.probed_at}-${idx}`;

            return (
              <div
                key={rowKey}
                className="px-4 py-2.5 hover:bg-surface-subtle/50 transition-colors flex flex-wrap items-center justify-between gap-2.5 text-xs num-tabular"
              >
                {/* Left: Timestamp + Lane Capsule + PID & Model */}
                <div className="flex flex-wrap items-center gap-2 min-w-0">
                  <span className="font-mono text-fg-muted whitespace-nowrap">
                    {formatClockTime(entry.probed_at)}
                  </span>
                  <span className="text-[11px] text-fg-muted whitespace-nowrap w-14">
                    ({formatRelativeTime(entry.probed_at, nowMs)})
                  </span>
                  <ProbeLaneCapsule lane={entry.lane} label={entry.lane_label} />
                  <span className="px-1.5 py-0.5 font-mono font-semibold rounded bg-surface-subtle border border-border text-fg">
                    PID #{entry.pid}
                  </span>
                  <span className="font-semibold text-fg truncate max-w-[240px] sm:max-w-[320px]">
                    {entry.name}
                  </span>
                  {entry.region_code && entry.region_code !== 'OTHER' && (
                    <Badge tone="neutral">{entry.region_code}</Badge>
                  )}
                  {entry.line_tier && entry.line_tier !== 'other' && (
                    <LineTierBadge tier={entry.line_tier} />
                  )}
                </div>

                {/* Right: Stock Result + Latency + Quick Actions */}
                <div className="flex items-center gap-2 shrink-0 ml-auto">
                  <StockBadge status={entry.stock_status} />
                  <span className="font-mono text-fg-secondary w-16 text-right">
                    {entry.elapsed_ms > 0 ? `${entry.elapsed_ms}ms` : '—'}
                  </span>

                  <Button
                    type="button"
                    variant="ghost"
                    size="xs"
                    loading={isProbing}
                    onClick={() => void triggerInstantProbe(entry.pid)}
                    title={`立即重探 PID #${entry.pid}`}
                  >
                    <Radar className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
                    再探
                  </Button>

                  <Button
                    type="button"
                    variant={watched ? 'secondary' : 'outline'}
                    size="xs"
                    loading={isWatchPending}
                    onClick={() => void toggleWatchProduct(entry.pid, matchedProd)}
                  >
                    {watched ? (
                      <>
                        <BellOff className="w-3.5 h-3.5 text-[var(--amber-fg)]" />
                        取消提醒
                      </>
                    ) : (
                      <>
                        <Bell className="w-3.5 h-3.5" />
                        开启提醒
                      </>
                    )}
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
