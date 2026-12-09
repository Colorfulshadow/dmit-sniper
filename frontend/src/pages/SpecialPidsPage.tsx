import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import {
  Bell,
  BellOff,
  Compass,
  ExternalLink,
  Eye,
  LayoutGrid,
  List,
  Plus,
  Radar,
  Search,
  Settings2,
  Zap,
} from 'lucide-react';
import { api } from '@/api/client';
import type { Product, ProductFilters } from '@/api/types';
import { useGlobalActions } from '@/context/GlobalActionsContext';
import { useSseStatus } from '@/hooks/useSseSync';
import {
  Badge,
  Button,
  GradeBadge,
  LineTierBadge,
  Skeleton,
  StockBadge,
} from '@/components/ui/Primitives';
import {
  cn,
  formatCycle,
  formatProductHardware,
  formatRelativeTime,
  formatUsd,
  isHighFreqWatched,
} from '@/lib/utils';

const DISCOVERY_LABELS: Record<string, string> = {
  seed: '经典种子',
  manual: '手动录入',
  frontier: '前向嗅探',
  announcement: '公告提取',
  catalog: '公开目录',
};

const PROBE_TIER_LABELS: Record<string, string> = {
  snipe: '重点高频盯盘',
  frontier: '重点高频盯盘',
  watchlist: '特殊款低频巡航',
  special_low: '特殊款低频巡航',
  regular: '日常款闲时巡航',
  catalog: '日常款闲时巡航',
};

function resolveProbeLane(p: Product): {
  label: string;
  isFastLane: boolean;
  hint: string;
} {
  if (isHighFreqWatched(p) || p.probe_tier === 'frontier') {
    return {
      label: '重点高频盯盘',
      isFastLane: true,
      hint: '已进入最高优先级快车道（与未开放前向连号共享高频直连探测）',
    };
  }
  if (p.is_special) {
    return {
      label: '特殊款低频巡航',
      isFastLane: false,
      hint: '点击「开启提醒」即可一键提权至最高频快车道',
    };
  }
  return {
    label: PROBE_TIER_LABELS[p.probe_tier] || '日常款闲时巡航',
    isFastLane: false,
    hint: '日常补货常规套餐，仅在闲时最低频分片巡航；点击「开启提醒」可提权至快车道',
  };
}

export function SpecialPidsPage() {
  const {
    openBatchAddModal,
    openFrontierDrawer,
    openPidRuleDrawer,
    triggerInstantProbe,
    toggleWatchProduct,
    probingPids,
    watchingPendingPids,
  } = useGlobalActions();
  const { pulsingPids } = useSseStatus();

  const [viewMode, setViewMode] = useState<'cards' | 'table'>('cards');
  const [scopeMode, setScopeMode] = useState<'special' | 'all' | 'regular'>('special');
  const [stockFilter, setStockFilter] = useState<string>('all');
  const [regionFilter, setRegionFilter] = useState<string>('all');
  const [tierFilter, setTierFilter] = useState<string>('all');
  const [minScoreFilter, setMinScoreFilter] = useState<number>(0);
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const t = window.setInterval(() => setNowMs(Date.now()), 5000);
    return () => window.clearInterval(t);
  }, []);

  const filters: ProductFilters = useMemo(
    () => ({
      is_special:
        scopeMode === 'special'
          ? true
          : scopeMode === 'regular'
            ? false
            : undefined,
      stock_status: stockFilter !== 'all' ? stockFilter : undefined,
      region_code: regionFilter !== 'all' ? regionFilter : undefined,
      line_tier: tierFilter !== 'all' ? tierFilter : undefined,
      min_score: minScoreFilter > 0 ? minScoreFilter : undefined,
      q: searchQuery.trim() || undefined,
    }),
    [scopeMode, stockFilter, regionFilter, tierFilter, minScoreFilter, searchQuery],
  );

  const productsQuery = useQuery({
    queryKey: ['products', filters],
    queryFn: () => api.getProducts(filters),
  });

  const frontierQuery = useQuery({
    queryKey: ['frontier'],
    queryFn: api.getFrontier,
    staleTime: 30000,
  });

  const items = productsQuery.data?.items || [];

  const stats = useMemo(() => {
    let inStock = 0;
    let sGrade = 0;
    let watchedCount = 0;
    for (const p of items) {
      if (p.stock_status === 'in_stock') inStock++;
      if (p.value_grade === 'S' || (p.value_score ?? 0) >= 88) sGrade++;
      if (isHighFreqWatched(p)) watchedCount++;
    }
    return { total: items.length, inStock, sGrade, watchedCount };
  }, [items]);

  return (
    <div className="space-y-4">
      {/* Page Header & Top Actions */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold text-fg leading-tight">
            特殊 PID 直连盯盘池
          </h1>
          <p className="text-xs text-fg-muted mt-0.5 num-tabular">
            点击「开启提醒」即可一键加入最高频监控 · 当前显示 {stats.total} 款 ·{' '}
            <span className={stats.inStock > 0 ? 'text-[var(--emerald-fg)] font-semibold' : ''}>
              现货 {stats.inStock} 款
            </span>{' '}
            · S级神机 {stats.sGrade} 款 · 已开启重点监控 {stats.watchedCount} 款
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Link
            to="/watching"
            className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg bg-surface-subtle hover:bg-surface-muted border border-border text-xs font-medium text-fg transition-colors num-tabular"
          >
            <Eye className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
            重点监控与探测日志 ({stats.watchedCount})
          </Link>
          <Button variant="outline" size="sm" onClick={openFrontierDrawer}>
            <Compass className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
            未上新连号 PID 嗅探器
            {frontierQuery.data?.max_known_valid_pid && (
              <span className="text-fg-muted num-tabular">
                (#{frontierQuery.data.max_known_valid_pid}+)
              </span>
            )}
          </Button>
          <Button variant="primary" size="sm" onClick={() => openBatchAddModal('')}>
            <Plus className="w-3.5 h-3.5" />
            批量添加特殊 PID
          </Button>
        </div>
      </div>

      {/* High-Density Filter & View Mode Toolbar */}
      <div className="p-3 rounded-xl bg-surface border border-border space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          {/* Search + Scope */}
          <div className="flex flex-wrap items-center gap-2 flex-1 min-w-[220px]">
            <div className="relative flex-1 min-w-[180px] max-w-xs">
              <Search className="w-3.5 h-3.5 text-fg-muted absolute left-2.5 top-1/2 -translate-y-1/2" />
              <input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="搜 PID / MALIBU / WEE / 规格..."
                className="w-full h-8 pl-8 pr-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
              />
            </div>

            <div className="inline-flex rounded-lg bg-surface-subtle p-0.5 border border-border">
              <button
                type="button"
                onClick={() => setScopeMode('special')}
                className={cn(
                  'h-7 px-2.5 rounded-md text-xs font-medium transition-colors cursor-pointer',
                  scopeMode === 'special'
                    ? 'bg-surface text-fg font-semibold'
                    : 'text-fg-muted hover:text-fg',
                )}
              >
                特殊隐藏款
              </button>
              <button
                type="button"
                onClick={() => setScopeMode('all')}
                className={cn(
                  'h-7 px-2.5 rounded-md text-xs font-medium transition-colors cursor-pointer',
                  scopeMode === 'all'
                    ? 'bg-surface text-fg font-semibold'
                    : 'text-fg-muted hover:text-fg',
                )}
              >
                全量目录
              </button>
              <button
                type="button"
                onClick={() => setScopeMode('regular')}
                className={cn(
                  'h-7 px-2.5 rounded-md text-xs font-medium transition-colors cursor-pointer',
                  scopeMode === 'regular'
                    ? 'bg-surface text-fg font-semibold'
                    : 'text-fg-muted hover:text-fg',
                )}
              >
                日常常规款
              </button>
            </div>
          </div>

          {/* Dropdown filters + View Switcher */}
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="按地区筛选"
              value={regionFilter}
              onChange={(e) => setRegionFilter(e.target.value)}
              className="h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
            >
              <option value="all">全部地区</option>
              <option value="LAX">美西 LAX</option>
              <option value="HKG">香港 HKG</option>
              <option value="TYO">东京 TYO</option>
              <option value="SJC">圣何塞 SJC</option>
              <option value="OTHER">其他 OTHER</option>
            </select>

            <select
              aria-label="按线路等级筛选"
              value={tierFilter}
              onChange={(e) => setTierFilter(e.target.value)}
              className="h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
            >
              <option value="all">全部线路</option>
              <option value="pro">CN2 GIA (Pro)</option>
              <option value="eb">CMIN2 (EB)</option>
              <option value="t1">Tier 1 (Intl)</option>
            </select>

            <select
              aria-label="按最低性价比评分筛选"
              value={minScoreFilter}
              onChange={(e) => setMinScoreFilter(Number(e.target.value))}
              className="h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
            >
              <option value={0}>不限评分</option>
              <option value={88}>S级神机 (≥88分)</option>
              <option value={75}>A级超值+ (≥75分)</option>
              <option value={60}>B级均衡+ (≥60分)</option>
            </select>

            <div
              role="group"
              aria-label="视图切换"
              className="inline-flex rounded-lg bg-surface-subtle p-0.5 border border-border"
            >
              <button
                type="button"
                onClick={() => setViewMode('cards')}
                title="卡片矩阵视图"
                className={cn(
                  'h-7 px-2 rounded-md inline-flex items-center gap-1 text-xs font-medium cursor-pointer',
                  viewMode === 'cards'
                    ? 'bg-surface text-fg font-semibold'
                    : 'text-fg-muted hover:text-fg',
                )}
              >
                <LayoutGrid className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">卡片</span>
              </button>
              <button
                type="button"
                onClick={() => setViewMode('table')}
                title="高密度表格视图"
                className={cn(
                  'h-7 px-2 rounded-md inline-flex items-center gap-1 text-xs font-medium cursor-pointer',
                  viewMode === 'table'
                    ? 'bg-surface text-fg font-semibold'
                    : 'text-fg-muted hover:text-fg',
                )}
              >
                <List className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">表格</span>
              </button>
            </div>
          </div>
        </div>

        {/* Stock Status Filter Pills */}
        <div className="flex flex-wrap items-center gap-1.5 pt-1 border-t border-border-subtle">
          {[
            { id: 'all', label: '全部状态' },
            { id: 'in_stock', label: '现货可买' },
            { id: 'out_of_stock', label: '缺货盯盘' },
            { id: 'not_found', label: '未开放空号' },
            { id: 'gated', label: '门禁拦截' },
            { id: 'unknown', label: '待首次探测' },
          ].map((st) => (
            <button
              key={st.id}
              type="button"
              onClick={() => setStockFilter(st.id)}
              className={cn(
                'px-2.5 py-1 rounded-md text-xs font-medium transition-colors cursor-pointer',
                stockFilter === st.id
                  ? 'bg-surface-muted text-fg font-semibold border border-border'
                  : 'text-fg-muted hover:text-fg hover:bg-surface-subtle border border-transparent',
              )}
            >
              {st.label}
            </button>
          ))}
        </div>
      </div>

      {/* Loading / Empty / Content */}
      {productsQuery.isLoading ? (
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3.5">
          {Array.from({ length: 6 }).map((_, idx) => (
            <Skeleton key={idx} className="h-48 w-full rounded-xl" />
          ))}
        </div>
      ) : items.length === 0 ? (
        <div className="p-10 rounded-xl bg-surface border border-border text-center space-y-3">
          <div className="text-sm font-semibold text-fg">当前筛选条件下暂无监控套餐</div>
          <p className="text-xs text-fg-muted max-w-md mx-auto leading-relaxed">
            您可以清空筛选条件查看内置 11 款经典传家宝特殊套餐（如 PID 186 MALIBU、PID 183 WEE），或直接添加任意自定义隐藏 PID。
          </p>
          <div className="flex items-center justify-center gap-2 pt-1">
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                setStockFilter('all');
                setRegionFilter('all');
                setTierFilter('all');
                setMinScoreFilter(0);
                setSearchQuery('');
              }}
            >
              重置筛选条件
            </Button>
            <Button variant="primary" size="sm" onClick={() => openBatchAddModal('')}>
              <Plus className="w-3.5 h-3.5" />
              手动添加特殊 PID
            </Button>
          </div>
        </div>
      ) : viewMode === 'cards' ? (
        /* Card Matrix View */
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3.5">
          {items.map((p) => {
            const isPulsing = Boolean(pulsingPids[p.pid]);
            const isProbing = Boolean(probingPids[p.pid]);
            const isWatchPending = Boolean(watchingPendingPids[p.pid]);
            const watched = isHighFreqWatched(p);
            const rule = p.pid_rule;
            const hasAutoBuy =
              Boolean(rule && rule.mode === 'auto_buy' && rule.status !== 'paused');
            const lane = resolveProbeLane(p);

            return (
              <article
                key={p.pid}
                className={cn(
                  'rounded-xl bg-surface border p-4 flex flex-col justify-between gap-3.5 transition-colors',
                  p.stock_status === 'in_stock'
                    ? 'border-[var(--emerald-border)]'
                    : p.stock_status === 'gated'
                      ? 'border-[var(--crimson-border)]'
                      : watched
                        ? 'border-fg-muted/60'
                        : 'border-border',
                  isPulsing && 'animate-sse-pulse',
                )}
              >
                <div className="space-y-2.5">
                  {/* Top Row: Model + PID Capsule + Stock Status */}
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="px-1.5 py-0.5 text-[11px] font-mono font-semibold rounded bg-surface-subtle border border-border text-fg num-tabular">
                          PID #{p.pid}
                        </span>
                        <Badge tone="neutral" className="font-semibold">
                          {p.region_code}
                        </Badge>
                        <LineTierBadge tier={p.line_tier} />
                        {scopeMode === 'all' && (
                          <Badge tone="neutral" className="text-[11px]">
                            {p.is_special ? '特殊款' : '日常款'}
                          </Badge>
                        )}
                      </div>
                      <h2 className="mt-1.5 text-sm font-semibold text-fg truncate" title={p.name}>
                        {p.name}
                      </h2>
                    </div>
                    <div className="shrink-0">
                      <StockBadge status={p.stock_status} />
                    </div>
                  </div>

                  {/* Hardware Specs Strip */}
                  <div className="text-xs text-fg-secondary num-tabular truncate" title={p.raw_specs || undefined}>
                    {formatProductHardware(p)}
                  </div>

                  {/* Annualized Price & Score Ring/Badge */}
                  <div className="flex items-center justify-between gap-2 pt-2 border-t border-border-subtle">
                    <div className="num-tabular">
                      <span className="text-base font-semibold text-fg">
                        {formatUsd(p.min_annual_usd)}
                      </span>
                      <span className="text-xs text-fg-muted ml-1">
                        / 年折算
                        {p.best_cycle ? ` (${formatCycle(p.best_cycle)})` : ''}
                      </span>
                    </div>
                    <GradeBadge score={p.value_score} grade={p.value_grade} />
                  </div>

                  {/* Telemetry + Lane Badge + Active Rule Tag */}
                  <div className="flex flex-wrap items-center justify-between gap-1.5 text-[11px] text-fg-muted num-tabular">
                    <span className="inline-flex items-center gap-1.5 flex-wrap">
                      <span>
                        {formatRelativeTime(p.last_probed_at, nowMs)}
                        {p.last_probe_ms ? ` · ${p.last_probe_ms}ms` : ''}
                      </span>
                      <span
                        title={lane.hint}
                        className={cn(
                          'px-1.5 py-0.5 rounded border text-[11px] leading-tight',
                          lane.isFastLane
                            ? 'bg-surface-muted border-fg-secondary text-fg font-semibold'
                            : 'bg-surface-subtle border-border text-fg-secondary',
                        )}
                      >
                        {lane.label}
                      </span>
                      <span>· {DISCOVERY_LABELS[p.discovery_source] || p.discovery_source}</span>
                    </span>

                    {rule && (
                      <Badge
                        tone={
                          rule.status === 'needs_review'
                            ? 'crimson'
                            : rule.status === 'paused'
                              ? 'neutral'
                              : rule.mode === 'auto_buy'
                                ? 'amber'
                                : 'neutral'
                        }
                        className="num-tabular"
                      >
                        {rule.mode === 'auto_buy'
                          ? `自动抢 ≤${formatUsd(rule.max_order_usd)}`
                          : rule.mode === 'dry_run'
                            ? `演练 ≤${formatUsd(rule.max_order_usd)}`
                            : '补货提醒中'}
                      </Badge>
                    )}
                  </div>
                </div>

                {/* 1-Click Actions Row */}
                <div className="flex items-center justify-between gap-1.5 pt-2.5 border-t border-border-subtle">
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <Button
                      type="button"
                      variant="outline"
                      size="xs"
                      loading={isProbing}
                      onClick={() => triggerInstantProbe(p.pid)}
                    >
                      <Radar className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
                      立即探测
                    </Button>
                    <Button
                      type="button"
                      variant={watched ? 'secondary' : 'outline'}
                      size="xs"
                      loading={isWatchPending}
                      onClick={() => void toggleWatchProduct(p.pid, p)}
                      className={cn(
                        watched && 'badge-amber hover:opacity-90 font-semibold',
                      )}
                      title={
                        watched
                          ? '点击一键取消高频监控提醒'
                          : '点击一键加入最高频监控并开启补货提醒'
                      }
                    >
                      {watched ? (
                        <>
                          <BellOff className="w-3.5 h-3.5" />
                          取消提醒
                        </>
                      ) : (
                        <>
                          <Bell className="w-3.5 h-3.5" />
                          开启提醒
                        </>
                      )}
                    </Button>
                    <Button
                      type="button"
                      variant={p.stock_status === 'in_stock' ? 'emerald' : 'primary'}
                      size="xs"
                      onClick={() =>
                        openPidRuleDrawer({
                          pid: p.pid,
                          product: p,
                          existingRule: p.pid_rule,
                          initialMode: 'auto_buy',
                        })
                      }
                    >
                      {hasAutoBuy ? (
                        <>
                          <Settings2 className="w-3.5 h-3.5" />
                          抢购配置
                        </>
                      ) : (
                        <>
                          <Zap className="w-3.5 h-3.5" />
                          自动抢购
                        </>
                      )}
                    </Button>
                  </div>

                  <a
                    href={`https://www.dmit.io/cart.php?a=add&pid=${p.pid}&language=english`}
                    target="_blank"
                    rel="noopener noreferrer"
                    title="打开 DMIT 官方购物车直连页"
                    className="p-1.5 rounded-md text-fg-muted hover:text-fg hover:bg-surface-subtle transition-colors"
                  >
                    <ExternalLink className="w-3.5 h-3.5" />
                  </a>
                </div>
              </article>
            );
          })}
        </div>
      ) : (
        /* High-Density Table View */
        <div className="rounded-xl bg-surface border border-border overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="bg-surface-subtle border-b border-border text-fg-secondary font-semibold">
                  <th className="py-2.5 px-3 whitespace-nowrap">PID</th>
                  <th className="py-2.5 px-3 whitespace-nowrap">型号与来源</th>
                  <th className="py-2.5 px-3 whitespace-nowrap">地区 / 线路</th>
                  <th className="py-2.5 px-3 whitespace-nowrap">硬件规格</th>
                  <th className="py-2.5 px-3 whitespace-nowrap">最低折算年价</th>
                  <th className="py-2.5 px-3 whitespace-nowrap">性价比分</th>
                  <th className="py-2.5 px-3 whitespace-nowrap">直连状态 / 延迟</th>
                  <th className="py-2.5 px-3 text-right whitespace-nowrap">快捷操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border-subtle">
                {items.map((p) => {
                  const isPulsing = Boolean(pulsingPids[p.pid]);
                  const isProbing = Boolean(probingPids[p.pid]);
                  const isWatchPending = Boolean(watchingPendingPids[p.pid]);
                  const watched = isHighFreqWatched(p);
                  const hasAutoBuy = Boolean(
                    p.pid_rule && p.pid_rule.mode === 'auto_buy' && p.pid_rule.status !== 'paused',
                  );
                  const lane = resolveProbeLane(p);
                  return (
                    <tr
                      key={p.pid}
                      className={cn(
                        'hover:bg-surface-subtle/60 transition-colors',
                        isPulsing && 'animate-sse-pulse',
                      )}
                    >
                      <td className="py-2.5 px-3 font-mono font-semibold text-fg num-tabular whitespace-nowrap">
                        #{p.pid}
                      </td>
                      <td className="py-2.5 px-3">
                        <div className="font-semibold text-fg flex items-center gap-1.5">
                          <span>{p.name}</span>
                          {scopeMode === 'all' && (
                            <span className="text-[10px] font-normal px-1.5 py-0.2 rounded bg-surface-subtle border border-border text-fg-muted">
                              {p.is_special ? '特殊款' : '日常款'}
                            </span>
                          )}
                        </div>
                        <div
                          className="text-[11px] text-fg-muted num-tabular"
                          title={lane.hint}
                        >
                          {DISCOVERY_LABELS[p.discovery_source] || p.discovery_source} ·{' '}
                          <span className={lane.isFastLane ? 'text-fg font-semibold' : ''}>
                            {lane.label}
                          </span>
                          {p.pid_rule ? ` · 规则:${p.pid_rule.mode}` : ''}
                        </div>
                      </td>
                      <td className="py-2.5 px-3 whitespace-nowrap">
                        <div className="flex items-center gap-1.5">
                          <Badge tone="neutral">{p.region_code}</Badge>
                          <LineTierBadge tier={p.line_tier} />
                        </div>
                      </td>
                      <td className="py-2.5 px-3 text-fg-secondary num-tabular max-w-[240px] truncate">
                        {formatProductHardware(p)}
                      </td>
                      <td className="py-2.5 px-3 font-semibold text-fg num-tabular whitespace-nowrap">
                        {formatUsd(p.min_annual_usd)}
                        {p.best_cycle && (
                          <span className="text-fg-muted font-normal ml-1">
                            ({formatCycle(p.best_cycle)})
                          </span>
                        )}
                      </td>
                      <td className="py-2.5 px-3 whitespace-nowrap">
                        <GradeBadge score={p.value_score} grade={p.value_grade} compact />
                      </td>
                      <td className="py-2.5 px-3 whitespace-nowrap num-tabular">
                        <div className="flex flex-col gap-0.5">
                          <div>
                            <StockBadge status={p.stock_status} />
                          </div>
                          <span className="text-[11px] text-fg-muted">
                            {formatRelativeTime(p.last_probed_at, nowMs)}
                            {p.last_probe_ms ? ` · ${p.last_probe_ms}ms` : ''}
                          </span>
                        </div>
                      </td>
                      <td className="py-2.5 px-3 text-right whitespace-nowrap">
                        <div className="inline-flex items-center gap-1.5">
                          <Button
                            type="button"
                            variant="outline"
                            size="xs"
                            loading={isProbing}
                            onClick={() => triggerInstantProbe(p.pid)}
                          >
                            探测
                          </Button>
                          <Button
                            type="button"
                            variant={watched ? 'secondary' : 'outline'}
                            size="xs"
                            loading={isWatchPending}
                            onClick={() => void toggleWatchProduct(p.pid, p)}
                            className={cn(watched && 'badge-amber font-semibold')}
                          >
                            {watched ? '取消提醒' : '开启提醒'}
                          </Button>
                          <Button
                            type="button"
                            variant="primary"
                            size="xs"
                            onClick={() =>
                              openPidRuleDrawer({
                                pid: p.pid,
                                product: p,
                                existingRule: p.pid_rule,
                                initialMode: 'auto_buy',
                              })
                            }
                          >
                            {hasAutoBuy ? '抢购配置' : '抢购'}
                          </Button>
                          <a
                            href={`https://www.dmit.io/cart.php?a=add&pid=${p.pid}&language=english`}
                            target="_blank"
                            rel="noopener noreferrer"
                            title="官方购买页"
                            className="p-1.5 rounded text-fg-muted hover:text-fg"
                          >
                            <ExternalLink className="w-3.5 h-3.5" />
                          </a>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
