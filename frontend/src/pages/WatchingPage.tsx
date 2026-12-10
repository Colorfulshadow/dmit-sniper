import React, { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import {
  BellOff,
  Compass,
  ExternalLink,
  Eye,
  Pause,
  Play,
  Plus,
  Radar,
  Settings2,
  Trash2,
} from 'lucide-react';
import { api } from '@/api/client';
import type { Product } from '@/api/types';
import { useGlobalActions } from '@/context/GlobalActionsContext';
import { useSseStatus } from '@/hooks/useSseSync';
import { LiveProbeLogPanel } from '@/components/telemetry/LiveProbeLogPanel';
import {
  Badge,
  Button,
  GradeBadge,
  LineTierBadge,
  Skeleton,
  StockBadge,
} from '@/components/ui/Primitives';
import { useConfirm } from '@/components/ui/ConfirmDialog';
import { useToast } from '@/components/ui/Toast';
import {
  cn,
  extractSinglePidCommand,
  formatCycle,
  formatProductHardware,
  formatRelativeTime,
  formatUsd,
  isHighFreqWatched,
} from '@/lib/utils';

const QUICK_CLASSIC_SEEDS = [
  { pid: 186, label: 'MALIBU #186 (LAX GIA)' },
  { pid: 183, label: 'Pro.WEE #183 (LAX GIA)' },
  { pid: 188, label: 'EB.WEE #188 (LAX CMIN2)' },
  { pid: 189, label: 'EB.CORONA #189 (LAX CMIN2)' },
] as const;

function WatchedModeBadge({ p }: { p: Product }) {
  const r = p.pid_rule;
  if (r && r.status !== 'paused') {
    if (r.mode === 'auto_buy') {
      return (
        <Badge tone="amber" className="num-tabular">
          自动抢购 ≤{formatUsd(r.max_order_usd)}
        </Badge>
      );
    }
    if (r.mode === 'dry_run') {
      return (
        <Badge tone="neutral" className="num-tabular">
          结账演练 ≤{formatUsd(r.max_order_usd)}
        </Badge>
      );
    }
    return <Badge tone="emerald">高频补货提醒</Badge>;
  }
  return <Badge tone="indigo">前向新发现特护</Badge>;
}

export function WatchingPage() {
  const {
    openFrontierDrawer,
    openPidRuleDrawer,
    triggerInstantProbe,
    watchProductDirect,
    unwatchProductDirect,
    probingPids,
    watchingPendingPids,
    schedulerPaused,
    togglingSchedulerPause,
    toggleSchedulerPause,
  } = useGlobalActions();
  const { pulsingPids } = useSseStatus();
  const confirm = useConfirm();
  const { pushToast } = useToast();

  const [quickInput, setQuickInput] = useState('');
  const [quickAdding, setQuickAdding] = useState(false);
  const [batchClearing, setBatchClearing] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 4000);
    return () => window.clearInterval(timer);
  }, []);

  const productsQuery = useQuery({
    queryKey: ['products', {}],
    queryFn: () => api.getProducts({}),
  });

  const frontierQuery = useQuery({
    queryKey: ['frontier'],
    queryFn: api.getFrontier,
    refetchInterval: 15000,
  });

  const recentProbesQuery = useQuery({
    queryKey: ['probes', 'recent'],
    queryFn: () => api.getRecentProbes(100),
    staleTime: 15000,
  });

  const watchedProducts = useMemo(() => {
    return (productsQuery.data?.items || []).filter((p) => isHighFreqWatched(p));
  }, [productsQuery.data?.items]);

  const maxKnown = frontierQuery.data?.max_known_valid_pid ?? 274;
  const windowSize = frontierQuery.data?.frontier_window_size ?? 15;

  const frontierPills = useMemo(() => {
    const emptyMap =
      frontierQuery.data?.probed_empty_pids || frontierQuery.data?.probe_timestamps || {};
    const probeMap = new Map<number, { ts: number | string; status: string }>();
    for (const [pidStr, ts] of Object.entries(emptyMap)) {
      probeMap.set(Number(pidStr), { ts, status: 'not_found' });
    }
    for (const scan of frontierQuery.data?.recent_scans || []) {
      if (scan.probed_at) {
        probeMap.set(scan.pid, {
          ts: scan.probed_at,
          status: scan.stock_status || scan.state || 'not_found',
        });
      }
    }
    for (const entry of recentProbesQuery.data?.items || []) {
      if (entry.pid > maxKnown && !probeMap.has(entry.pid)) {
        probeMap.set(entry.pid, {
          ts: entry.probed_at,
          status: entry.stock_status,
        });
      }
    }

    const list: Array<{
      pid: number;
      isHotHead: boolean;
      probedAt: number | string | null;
      status: string;
    }> = [];
    const cap = Math.min(30, Math.max(1, windowSize));
    for (let offset = 1; offset <= cap; offset++) {
      const pid = maxKnown + offset;
      const hit = probeMap.get(pid);
      list.push({
        pid,
        isHotHead: offset <= 3,
        probedAt: hit?.ts ?? null,
        status: hit?.status ?? 'not_found',
      });
    }
    return list;
  }, [frontierQuery.data, recentProbesQuery.data?.items, maxKnown, windowSize]);

  const handleQuickAddSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const pid = extractSinglePidCommand(quickInput);
    if (!pid || pid <= 0) {
      pushToast({
        tone: 'warning',
        title: '请输入有效的 PID 数字或官方购买链接',
        description: '例如输入 186 或粘贴 https://www.dmit.io/cart.php?a=add&pid=186',
      });
      return;
    }
    setQuickAdding(true);
    try {
      const ok = await watchProductDirect(pid, { probeNow: true });
      if (ok) {
        setQuickInput('');
      }
    } finally {
      setQuickAdding(false);
    }
  };

  const handleClearAllWatched = async () => {
    if (watchedProducts.length === 0) return;
    const autoBuyCount = watchedProducts.filter(
      (p) => p.pid_rule?.mode === 'auto_buy' && p.pid_rule.status !== 'paused',
    ).length;
    const ok = await confirm({
      title: `确认批量取消全部 ${watchedProducts.length} 款重点高频监控？`,
      description:
        autoBuyCount > 0
          ? `其中包含 ${autoBuyCount} 款已配置「自动抢购」的套餐，取消后所有套餐将移出高频监控快车道并退回常规低频巡航。`
          : '取消后这些套餐将移出最高频监控快车道，退回常规低频分片巡航。',
      confirmText: '确认全部取消监控',
      tone: 'danger',
    });
    if (!ok) return;

    setBatchClearing(true);
    try {
      for (const p of watchedProducts) {
        await unwatchProductDirect(p.pid, p, { skipAutoBuyConfirm: true });
      }
      pushToast({
        tone: 'success',
        title: `已清空全部 ${watchedProducts.length} 款重点高频监控`,
      });
    } finally {
      setBatchClearing(false);
    }
  };

  return (
    <div className="space-y-5">
      {/* Header + Quick 1-Click Add Bar */}
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold text-fg leading-tight flex items-center gap-2">
            <Eye className="w-5 h-5 text-[var(--emerald-fg)]" />
            重点高频监控与实时探测中心
          </h1>
          <p className="text-xs text-fg-muted mt-0.5 num-tabular">
            集中管理已加入最高频快车道的重点套餐、前哨未分配连号 (#{maxKnown + 1}..#{maxKnown + windowSize}) 与实时探测流水
          </p>
        </div>

        <form
          onSubmit={handleQuickAddSubmit}
          className="flex flex-wrap sm:flex-nowrap items-center gap-2 w-full lg:w-auto"
        >
          <input
            type="text"
            value={quickInput}
            onChange={(e) => setQuickInput(e.target.value)}
            placeholder="输入 PID (如 186) 或粘贴购买链接..."
            className="flex-1 sm:w-64 h-9 px-3 rounded-lg bg-surface border border-border text-xs text-fg num-tabular"
          />
          <Button
            type="submit"
            variant="primary"
            size="md"
            loading={quickAdding}
            className="shrink-0"
          >
            <Plus className="w-3.5 h-3.5" />
            一键加入高频监控
          </Button>
          <Button
            type="button"
            variant={schedulerPaused ? 'emerald' : 'outline'}
            size="md"
            loading={togglingSchedulerPause}
            onClick={() => void toggleSchedulerPause()}
            className="shrink-0"
          >
            {schedulerPaused ? (
              <>
                <Play className="w-3.5 h-3.5" />
                恢复监控
              </>
            ) : (
              <>
                <Pause className="w-3.5 h-3.5 text-[var(--amber-fg)]" />
                暂停监控
              </>
            )}
          </Button>
        </form>
      </div>

      {/* Section 1: Currently Watched High-Frequency Plans */}
      <section className="rounded-xl bg-surface border border-border overflow-hidden">
        <div className="px-4 py-3.5 bg-surface-subtle/60 border-b border-border flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex items-center gap-2">
            <h2 className="text-sm font-semibold text-fg">
              已加入重点高频监控的套餐
            </h2>
            <Badge tone={watchedProducts.length > 0 ? 'emerald' : 'neutral'} className="num-tabular">
              {watchedProducts.length} 款盯盘中
            </Badge>
          </div>

          <div className="flex items-center gap-2">
            <Link
              to="/"
              className="text-xs font-medium text-fg-secondary hover:text-fg transition-colors"
            >
              去盯盘池挑选更多 →
            </Link>
            {watchedProducts.length > 0 && (
              <Button
                type="button"
                variant="outline"
                size="xs"
                loading={batchClearing}
                onClick={handleClearAllWatched}
              >
                <Trash2 className="w-3.5 h-3.5 text-[var(--crimson-fg)]" />
                批量取消全部监控
              </Button>
            )}
          </div>
        </div>

        {productsQuery.isLoading ? (
          <div className="p-4 grid grid-cols-1 md:grid-cols-2 gap-3">
            <Skeleton className="h-36 w-full rounded-xl" />
            <Skeleton className="h-36 w-full rounded-xl" />
          </div>
        ) : watchedProducts.length === 0 ? (
          <div className="p-8 text-center space-y-3.5">
            <div className="text-sm font-semibold text-fg">
              当前尚未添加单品重点高频监控
            </div>
            <p className="text-xs text-fg-muted max-w-lg mx-auto leading-relaxed">
              您只需在盯盘池点击任意套餐的「开启提醒」，或在下方一键点选经典传家宝型号，系统即默认将其提权至最高频快车道并自动推送补货通知。
            </p>
            <div className="flex flex-wrap items-center justify-center gap-2 pt-1">
              {QUICK_CLASSIC_SEEDS.map((seed) => (
                <Button
                  key={seed.pid}
                  type="button"
                  variant="secondary"
                  size="sm"
                  loading={Boolean(watchingPendingPids[seed.pid])}
                  onClick={() => void watchProductDirect(seed.pid)}
                  className="num-tabular"
                >
                  <Plus className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
                  盯盘 {seed.label}
                </Button>
              ))}
            </div>
          </div>
        ) : (
          <div className="p-4 grid grid-cols-1 md:grid-cols-2 gap-3.5">
            {watchedProducts.map((p) => {
              const isPulsing = Boolean(pulsingPids[p.pid]);
              const isProbing = Boolean(probingPids[p.pid]);
              const isWatchPending = Boolean(watchingPendingPids[p.pid]);

              return (
                <article
                  key={p.pid}
                  className={cn(
                    'p-4 rounded-xl bg-surface-subtle/40 border flex flex-col justify-between gap-3 transition-colors',
                    p.stock_status === 'in_stock'
                      ? 'border-[var(--emerald-border)]'
                      : 'border-border',
                    isPulsing && 'animate-sse-pulse',
                  )}
                >
                  <div className="space-y-2">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <span className="px-1.5 py-0.5 text-[11px] font-mono font-semibold rounded bg-surface border border-border text-fg num-tabular">
                            PID #{p.pid}
                          </span>
                          <Badge tone="neutral" className="font-semibold">
                            {p.region_code}
                          </Badge>
                          <LineTierBadge tier={p.line_tier} />
                          <WatchedModeBadge p={p} />
                        </div>
                        <h3 className="mt-1.5 text-sm font-semibold text-fg truncate">
                          {p.name}
                        </h3>
                      </div>
                      <StockBadge status={p.stock_status} />
                    </div>

                    <div className="text-xs text-fg-secondary num-tabular truncate">
                      {formatProductHardware(p)}
                    </div>

                    <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-border-subtle text-xs num-tabular">
                      <div>
                        <span className="font-semibold text-fg">
                          {formatUsd(p.min_annual_usd)}
                        </span>
                        <span className="text-fg-muted ml-1">
                          / 年折算
                          {p.best_cycle ? ` (${formatCycle(p.best_cycle)})` : ''}
                        </span>
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="text-[11px] text-fg-muted">
                          最近探测: {formatRelativeTime(p.last_probed_at, nowMs)}
                          {p.last_probe_ms ? ` · ${p.last_probe_ms}ms` : ''}
                        </span>
                        <GradeBadge score={p.value_score} grade={p.value_grade} compact />
                      </div>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-2 pt-2.5 border-t border-border-subtle">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        loading={isProbing}
                        onClick={() => void triggerInstantProbe(p.pid)}
                      >
                        <Radar className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
                        立即探测
                      </Button>

                      <Button
                        type="button"
                        variant="secondary"
                        size="xs"
                        onClick={() =>
                          openPidRuleDrawer({
                            pid: p.pid,
                            product: p,
                            existingRule: p.pid_rule,
                            initialMode:
                              p.pid_rule?.mode === 'auto_buy' ? 'auto_buy' : 'auto_buy',
                          })
                        }
                      >
                        <Settings2 className="w-3.5 h-3.5" />
                        自动抢购设置
                      </Button>

                      <Button
                        type="button"
                        variant="danger"
                        size="xs"
                        loading={isWatchPending}
                        onClick={() => void unwatchProductDirect(p.pid, p)}
                      >
                        <BellOff className="w-3.5 h-3.5" />
                        取消监控
                      </Button>
                    </div>

                    <a
                      href={`https://www.dmit.io/cart.php?a=add&pid=${p.pid}&language=english`}
                      target="_blank"
                      rel="noopener noreferrer"
                      title="打开官方购物车直连页"
                      className="p-1.5 rounded-md text-fg-muted hover:text-fg hover:bg-surface transition-colors"
                    >
                      <ExternalLink className="w-3.5 h-3.5" />
                    </a>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>

      {/* Section 2: Unallocated Sequential Frontier Window (#maxKnown+1 .. +window) */}
      <section className="rounded-xl bg-surface border border-border p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="flex items-center gap-2 flex-wrap">
              <Compass className="w-4 h-4 text-[var(--emerald-fg)]" />
              <h2 className="text-sm font-semibold text-fg num-tabular">
                未开放前向新连号特护窗口 (#{maxKnown + 1} ~ #{maxKnown + windowSize})
              </h2>
              <Badge tone="indigo">快车道自动轮转</Badge>
            </div>
            <p className="text-xs text-fg-muted mt-0.5 num-tabular">
              前哨首段 (#{maxKnown + 1}..#{maxKnown + 3}) 高频直探 + 后续窗口分片轮转；一旦发现预建或放货新 PID 自动升入上方重点监控池
            </p>
          </div>

          <Button variant="outline" size="xs" onClick={openFrontierDrawer}>
            手动指定区间扫描
          </Button>
        </div>

        <div className="grid grid-cols-3 sm:grid-cols-5 lg:grid-cols-8 xl:grid-cols-15 gap-2">
          {frontierPills.map((fp) => (
            <button
              key={fp.pid}
              type="button"
              onClick={() => void triggerInstantProbe(fp.pid)}
              title={`点击立即探测前哨连号 #${fp.pid} · 最近: ${formatRelativeTime(fp.probedAt, nowMs)}`}
              className={cn(
                'p-2 rounded-lg border text-left transition-colors cursor-pointer num-tabular',
                fp.isHotHead
                  ? 'bg-surface-muted/70 border-fg-muted/60 hover:border-fg'
                  : 'bg-surface-subtle/50 border-border-subtle hover:border-border',
              )}
            >
              <div className="flex items-center justify-between gap-1">
                <span className="font-mono text-xs font-semibold text-fg">
                  #{fp.pid}
                </span>
                {fp.isHotHead && (
                  <span className="w-1.5 h-1.5 rounded-full bg-[#10b981]" title="前哨热区" />
                )}
              </div>
              <div className="text-[10px] text-fg-muted truncate mt-0.5">
                {fp.probedAt ? formatRelativeTime(fp.probedAt, nowMs) : '待轮转'}
              </div>
            </button>
          ))}
        </div>
      </section>

      {/* Section 3: Live "Who Was Probed" Stream */}
      <LiveProbeLogPanel maxHeightClass="max-h-[520px]" />
    </div>
  );
}
