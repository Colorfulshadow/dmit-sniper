import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, NavLink, useLocation } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  AlertTriangle,
  Command,
  Crosshair,
  Eye,
  LogOut,
  Menu,
  Monitor,
  Moon,
  Pause,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Settings,
  ShieldAlert,
  ShoppingBag,
  Sliders,
  Sun,
  Wallet,
  X,
} from 'lucide-react';
import { api, normalizeProduct } from '@/api/client';
import type { DashboardResponse, Product, ProductsListResponse } from '@/api/types';
import {
  GlobalActionsContext,
  type PidRuleDrawerTarget,
} from '@/context/GlobalActionsContext';
import { useSseStatus } from '@/hooks/useSseSync';
import { useTheme } from '@/lib/theme';
import { cn, formatUsd, isHighFreqWatched, toEpochMs } from '@/lib/utils';
import { Badge, Button, HealthBadge, Switch } from '@/components/ui/Primitives';
import { useConfirm } from '@/components/ui/ConfirmDialog';
import { useToast } from '@/components/ui/Toast';
import { CommandPalette } from './CommandPalette';
import { NoVncModal } from '@/components/modals/NoVncModal';
import { BatchAddPidModal } from '@/components/pid/BatchAddPidModal';
import { FrontierDrawer } from '@/components/pid/FrontierDrawer';
import { PidRuleDrawer } from '@/components/pid/PidRuleDrawer';

const NAV_ITEMS = [
  { to: '/', label: '特殊 PID 盯盘池', shortLabel: '盯盘池', icon: Crosshair },
  { to: '/watching', label: '重点监控', shortLabel: '重点监控', icon: Eye },
  { to: '/rules', label: '性价比直抢规则', shortLabel: '直抢规则', icon: Sliders },
  { to: '/orders', label: '抢购队列与战报', shortLabel: '订单战报', icon: ShoppingBag },
  { to: '/events', label: '动态流与通知审计', shortLabel: '实时动态', icon: Activity },
  { to: '/settings', label: '浏览器与系统设置', shortLabel: '系统设置', icon: Settings },
] as const;

const MINI_STOCK_LABELS: Record<string, string> = {
  in_stock: '现货',
  out_of_stock: '缺货',
  not_found: '空号',
  gated: '门禁',
};

export function AppShell({
  username,
  onLoggedOut,
  children,
}: {
  username: string;
  onLoggedOut: () => void;
  children: React.ReactNode;
}) {
  const { theme, toggleTheme } = useTheme();
  const { connectionState, latestProbe } = useSseStatus();
  const confirm = useConfirm();
  const { pushToast } = useToast();
  const queryClient = useQueryClient();
  const location = useLocation();

  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [batchModalOpen, setBatchModalOpen] = useState(false);
  const [batchInitialText, setBatchInitialText] = useState('');
  const [frontierOpen, setFrontierOpen] = useState(false);
  const [ruleDrawerTarget, setRuleDrawerTarget] = useState<PidRuleDrawerTarget | null>(null);
  const [noVncOpen, setNoVncOpen] = useState(false);
  const [noVncUrl, setNoVncUrl] = useState<string | null>(null);
  const [probingPids, setProbingPids] = useState<Record<number, boolean>>({});
  const [watchingPendingPids, setWatchingPendingPids] = useState<Record<number, boolean>>({});
  const [togglingLive, setTogglingLive] = useState(false);
  const [togglingSchedulerPause, setTogglingSchedulerPause] = useState(false);
  const [takingOver, setTakingOver] = useState(false);
  const [verifyingSession, setVerifyingSession] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    setMobileMenuOpen(false);
  }, [location.pathname]);

  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  // Global Cmd/Ctrl + K shortcut
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const dashboardQuery = useQuery({
    queryKey: ['dashboard'],
    queryFn: api.getDashboard,
    refetchInterval: 30000,
  });

  // Preload catalog PIDs for Command Palette search (specials prioritized when query is empty)
  const specialProductsQuery = useQuery({
    queryKey: ['products', {}],
    queryFn: () => api.getProducts({}),
    staleTime: 15000,
  });

  const ordersQuery = useQuery({
    queryKey: ['orders'],
    queryFn: api.getOrders,
    staleTime: 20000,
  });

  const recentProbesMiniQuery = useQuery({
    queryKey: ['probes', 'recent'],
    queryFn: () => api.getRecentProbes(100),
    staleTime: 20000,
  });

  const dashboard = dashboardQuery.data;
  const browser = dashboard?.browser;
  const scheduler = dashboard?.scheduler;
  const limits = dashboard?.limits;
  const needsReviewCount =
    ordersQuery.data?.items.filter((o) => o.status === 'needs_review').length ?? 0;

  const watchedHighFreqCount = useMemo(() => {
    const all = specialProductsQuery.data?.items || [];
    if (all.length > 0) {
      return all.filter((p) => isHighFreqWatched(p)).length;
    }
    return scheduler?.active_snipe_pids_count ?? 0;
  }, [specialProductsQuery.data?.items, scheduler?.active_snipe_pids_count]);

  const activeTickerProbe =
    latestProbe || recentProbesMiniQuery.data?.items?.[0] || null;

  // Next snipe poll countdown calculation
  const isUserPaused = Boolean(scheduler?.user_paused);
  const nextPollMs = toEpochMs(scheduler?.next_snipe_poll_at);
  const countdownSec =
    nextPollMs !== null
      ? Math.max(0, Math.ceil((nextPollMs - nowMs) / 1000))
      : scheduler?.snipe_poll_seconds ?? null;

  const isSilentCooldown =
    Boolean(browser?.gate_silent_cooldown) ||
    browser?.health_status === 'cooldown_retrying';

  const isChallengeGated =
    !isSilentCooldown &&
    (browser?.health_status === 'challenge_gated' ||
      browser?.health_status === 'proxy_error');

  const isGatedOrExpired =
    !isSilentCooldown &&
    (isChallengeGated || browser?.health_status === 'login_expired');

  const nextAutoRecoveryMs = toEpochMs(browser?.next_auto_recovery_at);
  const autoRecoverySec =
    (isChallengeGated || isSilentCooldown) && nextAutoRecoveryMs !== null
      ? Math.max(0, Math.ceil((nextAutoRecoveryMs - nowMs) / 1000))
      : null;

  const triggerInstantProbe = useCallback(
    async (pid: number) => {
      if (!pid || probingPids[pid]) return;
      setProbingPids((prev) => ({ ...prev, [pid]: true }));
      try {
        const res = await api.probeProduct(pid);
        const rawProd =
          res && typeof res === 'object' && 'product' in res
            ? (res as { product: unknown }).product
            : res;
        if (rawProd && typeof rawProd === 'object' && 'pid' in rawProd) {
          const normalized = normalizeProduct(rawProd);
          queryClient.setQueriesData<ProductsListResponse>(
            { queryKey: ['products'] },
            (old) => {
              if (!old) return old;
              const exists = old.items.some((p) => p.pid === pid);
              return exists
                ? {
                    ...old,
                    items: old.items.map((p) => (p.pid === pid ? normalized : p)),
                  }
                : {
                    items: [normalized, ...old.items],
                    total: old.total + 1,
                  };
            },
          );
          pushToast({
            tone: normalized.stock_status === 'in_stock' ? 'success' : 'info',
            title: `PID #${pid} 直连探测完成 (${normalized.stock_status})`,
            description: `${normalized.name} · 耗时 ${normalized.last_probe_ms ?? '—'}ms · 年化 ${formatUsd(normalized.min_annual_usd)}`,
          });
        } else {
          await queryClient.invalidateQueries({ queryKey: ['products'] });
          pushToast({
            tone: 'success',
            title: `PID #${pid} 直连探测已完成`,
          });
        }
        queryClient.invalidateQueries({ queryKey: ['dashboard'] });
      } catch (err) {
        pushToast({
          tone: 'error',
          title: `PID #${pid} 探测失败`,
          description: err instanceof Error ? err.message : '请检查浏览器守护状态',
        });
      } finally {
        setProbingPids((prev) => {
          const next = { ...prev };
          delete next[pid];
          return next;
        });
      }
    },
    [probingPids, pushToast, queryClient],
  );

  const handleToggleLiveOrders = async (nextValue: boolean) => {
    const ok = await confirm({
      title: nextValue ? '开启真实自动锁单总开关？' : '关闭真实下单（切回演练保护）？',
      description: nextValue
        ? '开启 ENABLE_LIVE_ORDERS 后，命中 auto_buy 规则的商品将由 nodriver 真实提交 DMIT 订单（余额优先或生成待付账单锁单）。请确保旧版监控实例已停机或关闭真实下单，严禁双实例同时开启！'
        : '关闭后所有抢购规则将处于安全保护状态，不再向 DMIT 提交最终结账按钮。',
      detail: `当前 24h 全局自动成交限额：${limits?.daily_auto_orders_used ?? 0} / ${limits?.global_daily_order_limit ?? 1} 笔`,
      confirmText: nextValue ? '确认开启真实下单' : '确认切回安全保护',
      tone: nextValue ? 'danger' : 'default',
    });
    if (!ok) return;

    setTogglingLive(true);
    try {
      await api.patchSettings({ ENABLE_LIVE_ORDERS: nextValue });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['settings'] }),
      ]);
      pushToast({
        tone: nextValue ? 'warning' : 'success',
        title: nextValue ? '真实自动下单已激活' : '已切回演练保护模式',
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '切换真实下单开关失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    } finally {
      setTogglingLive(false);
    }
  };

  const handleTakeover = async () => {
    setTakingOver(true);
    try {
      const res = await api.takeoverBrowser();
      if (res.mode === 'novnc' || res.novnc_url || browser?.novnc_available) {
        setNoVncUrl(res.novnc_url || null);
        setNoVncOpen(true);
      } else {
        pushToast({
          tone: 'info',
          title: '已在宿主机唤起可见浏览器窗口',
          description:
            res.message ||
            '请在本地前置的 Chrome/Chromium 窗口中手动完成登录或验证，随后点击「验证恢复」。',
        });
      }
    } catch (err) {
      if (browser?.novnc_available) {
        setNoVncUrl(null);
        setNoVncOpen(true);
      } else {
        pushToast({
          tone: 'error',
          title: '唤起人工接管窗口失败',
          description: err instanceof Error ? err.message : '请检查浏览器内核状态',
        });
      }
    } finally {
      setTakingOver(false);
    }
  };

  const handleVerifySession = async () => {
    setVerifyingSession(true);
    try {
      await api.verifyBrowser();
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['browser', 'status'] }),
      ]);
      pushToast({
        tone: 'success',
        title: '浏览器会话与余额核验完成',
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '会话核验失败',
        description: err instanceof Error ? err.message : '请先在可见浏览器窗口完成登录',
      });
    } finally {
      setVerifyingSession(false);
    }
  };

  const handleLogout = async () => {
    try {
      await api.logout();
    } catch {
      // ignore
    }
    onLoggedOut();
  };

  const applyUpdatedProductInCache = useCallback(
    (pid: number, updated: Product | null) => {
      if (!updated) {
        void queryClient.invalidateQueries({ queryKey: ['products'] });
        return;
      }
      queryClient.setQueriesData<ProductsListResponse>(
        { queryKey: ['products'] },
        (old) => {
          if (!old) return old;
          const exists = old.items.some((p) => p.pid === pid);
          return exists
            ? {
                ...old,
                items: old.items.map((p) => (p.pid === pid ? updated : p)),
              }
            : {
                items: [updated, ...old.items],
                total: old.total + 1,
              };
        },
      );
    },
    [queryClient],
  );

  const watchProductDirect = useCallback(
    async (pid: number, opts?: { probeNow?: boolean }): Promise<boolean> => {
      if (!pid || watchingPendingPids[pid]) return false;
      setWatchingPendingPids((prev) => ({ ...prev, [pid]: true }));
      try {
        const res = await api.watchProduct(pid, {
          probe_now: Boolean(opts?.probeNow),
        });
        applyUpdatedProductInCache(pid, res.product);
        void Promise.all([
          queryClient.invalidateQueries({ queryKey: ['products'] }),
          queryClient.invalidateQueries({ queryKey: ['pid-rules'] }),
          queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        ]);
        pushToast({
          tone: 'success',
          title: `已开启高频补货提醒 (PID #${pid})`,
          description: '已默认加入最高频监控快车道，发现现货将立即推送通知',
        });
        return true;
      } catch (err) {
        pushToast({
          tone: 'error',
          title: `开启 PID #${pid} 提醒失败`,
          description: err instanceof Error ? err.message : '请稍后重试',
        });
        return false;
      } finally {
        setWatchingPendingPids((prev) => {
          const copy = { ...prev };
          delete copy[pid];
          return copy;
        });
      }
    },
    [watchingPendingPids, applyUpdatedProductInCache, queryClient, pushToast],
  );

  const unwatchProductDirect = useCallback(
    async (
      pid: number,
      product?: Product | null,
      opts?: { skipAutoBuyConfirm?: boolean },
    ): Promise<boolean> => {
      if (!pid || watchingPendingPids[pid]) return false;
      const resolvedProd =
        product ??
        specialProductsQuery.data?.items.find((item) => item.pid === pid) ??
        null;

      if (
        !opts?.skipAutoBuyConfirm &&
        resolvedProd?.pid_rule &&
        resolvedProd.pid_rule.mode === 'auto_buy' &&
        resolvedProd.pid_rule.status !== 'paused'
      ) {
        const ok = await confirm({
          title: `取消 PID #${pid} 的自动抢购与重点监控？`,
          description:
            '该套餐当前绑定了「自动锁单抢购 (auto_buy)」规则，确认取消后将移除该单品抢购规则并退回常规低频巡航。',
          confirmText: '确认取消监控',
          tone: 'warning',
        });
        if (!ok) return false;
      }

      setWatchingPendingPids((prev) => ({ ...prev, [pid]: true }));
      try {
        const res = await api.unwatchProduct(pid);
        applyUpdatedProductInCache(pid, res.product);
        void Promise.all([
          queryClient.invalidateQueries({ queryKey: ['products'] }),
          queryClient.invalidateQueries({ queryKey: ['pid-rules'] }),
          queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        ]);
        pushToast({
          tone: 'info',
          title: `已取消重点高频监控 (PID #${pid})`,
          description: '已退回常规低频分片巡航',
        });
        return true;
      } catch (err) {
        pushToast({
          tone: 'error',
          title: `取消 PID #${pid} 监控失败`,
          description: err instanceof Error ? err.message : '请稍后重试',
        });
        return false;
      } finally {
        setWatchingPendingPids((prev) => {
          const copy = { ...prev };
          delete copy[pid];
          return copy;
        });
      }
    },
    [
      watchingPendingPids,
      specialProductsQuery.data?.items,
      confirm,
      applyUpdatedProductInCache,
      queryClient,
      pushToast,
    ],
  );

  const toggleWatchProduct = useCallback(
    async (
      pid: number,
      product?: Product | null,
      opts?: { probeNow?: boolean },
    ): Promise<void> => {
      const resolvedProd =
        product ??
        specialProductsQuery.data?.items.find((item) => item.pid === pid) ??
        null;
      if (resolvedProd && isHighFreqWatched(resolvedProd)) {
        await unwatchProductDirect(pid, resolvedProd);
      } else {
        await watchProductDirect(pid, opts);
      }
    },
    [specialProductsQuery.data?.items, unwatchProductDirect, watchProductDirect],
  );

  const toggleSchedulerPause = useCallback(async () => {
    if (togglingSchedulerPause) return;
    setTogglingSchedulerPause(true);
    try {
      const res = isUserPaused
        ? await api.resumeScheduler()
        : await api.pauseScheduler();
      const nextSched = res.scheduler ?? res;
      queryClient.setQueryData<DashboardResponse>(['dashboard'], (old) => {
        if (!old) return old;
        return {
          ...old,
          scheduler: {
            ...old.scheduler,
            ...nextSched,
          },
        };
      });
      void Promise.all([
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['events'] }),
        queryClient.invalidateQueries({ queryKey: ['settings'] }),
      ]);
      pushToast(
        nextSched.user_paused
          ? {
              tone: 'warning',
              title: '已暂停全局自动监控',
              description:
                '后台定时探测与前哨连号嗅探已停止（防 CF 门禁），已有规则配置完整保留',
            }
          : {
              tone: 'success',
              title: '已恢复全局自动监控',
              description: '后台分级探测与前向连号嗅探已恢复运行',
            },
      );
    } catch (err) {
      pushToast({
        tone: 'error',
        title: isUserPaused ? '恢复监控失败' : '暂停监控失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    } finally {
      setTogglingSchedulerPause(false);
    }
  }, [isUserPaused, togglingSchedulerPause, queryClient, pushToast]);

  const actionsValue = {
    openCommandPalette: () => setPaletteOpen(true),
    openBatchAddModal: (initialText = '') => {
      setBatchInitialText(initialText);
      setBatchModalOpen(true);
    },
    openFrontierDrawer: () => setFrontierOpen(true),
    openPidRuleDrawer: (target: PidRuleDrawerTarget) => setRuleDrawerTarget(target),
    openNoVncModal: (url?: string | null) => {
      setNoVncUrl(url ?? null);
      setNoVncOpen(true);
    },
    triggerInstantProbe,
    toggleWatchProduct,
    watchProductDirect,
    unwatchProductDirect,
    probingPids,
    watchingPendingPids,
    schedulerPaused: isUserPaused,
    togglingSchedulerPause,
    toggleSchedulerPause,
  };

  return (
    <GlobalActionsContext.Provider value={actionsValue}>
      <div className="min-h-screen flex bg-bg text-fg overflow-x-hidden">
        {/* Desktop Left Compact Sidebar */}
        <aside className="hidden lg:flex lg:w-56 lg:flex-col lg:fixed lg:inset-y-0 bg-surface border-r border-border z-30">
          <div className="h-14 px-4 flex items-center gap-2.5 border-b border-border-subtle">
            <div className="w-7 h-7 rounded-lg bg-surface-subtle border border-border flex items-center justify-center text-[var(--emerald-fg)] shrink-0">
              <Crosshair className="w-4 h-4" />
            </div>
            <div className="min-w-0">
              <div className="text-sm font-semibold text-fg truncate leading-tight">
                DMIT Sniper
              </div>
              <div className="text-[11px] text-fg-muted truncate">直连盯盘与锁单台</div>
            </div>
          </div>

          <nav className="flex-1 px-2.5 py-3 space-y-1 overflow-y-auto">
            {NAV_ITEMS.map((item) => {
              const Icon = item.icon;
              return (
                <NavLink
                  key={item.to}
                  to={item.to}
                  end={item.to === '/'}
                  className={({ isActive }) =>
                    cn(
                      'flex items-center justify-between gap-2 px-3 py-2 rounded-lg text-xs font-medium transition-colors',
                      isActive
                        ? 'bg-surface-muted text-fg font-semibold'
                        : 'text-fg-secondary hover:text-fg hover:bg-surface-subtle',
                    )
                  }
                >
                  <span className="flex items-center gap-2.5 truncate">
                    <Icon className="w-4 h-4 shrink-0" />
                    <span className="truncate">{item.label}</span>
                  </span>
                  {item.to === '/' && (scheduler?.in_stock_special_count ?? 0) > 0 && (
                    <span className="px-1.5 py-0.5 text-[10px] rounded badge-emerald num-tabular">
                      {scheduler?.in_stock_special_count}
                    </span>
                  )}
                  {item.to === '/watching' && watchedHighFreqCount > 0 && (
                    <span className="px-1.5 py-0.5 text-[10px] rounded bg-surface-subtle border border-border text-fg font-semibold num-tabular">
                      {watchedHighFreqCount}
                    </span>
                  )}
                  {item.to === '/orders' && needsReviewCount > 0 && (
                    <span className="px-1.5 py-0.5 text-[10px] rounded badge-crimson num-tabular">
                      {needsReviewCount}
                    </span>
                  )}
                </NavLink>
              );
            })}
          </nav>

          <div className="p-3 border-t border-border-subtle space-y-2.5 bg-surface-subtle/40">
            <div className="flex items-center justify-between text-[11px] text-fg-muted">
              <span className="flex items-center gap-1.5">
                <span
                  className={cn(
                    'w-2 h-2 rounded-full',
                    connectionState === 'connected'
                      ? 'bg-[#10b981]'
                      : connectionState === 'reconnecting' || connectionState === 'connecting'
                        ? 'bg-[#f59e0b]'
                        : 'bg-[#94a3b8]',
                  )}
                />
                {connectionState === 'connected'
                  ? 'SSE 实时流在线'
                  : connectionState === 'reconnecting'
                    ? 'SSE 重连中...'
                    : 'SSE 连接中'}
              </span>
              <span className="num-tabular">
                盯盘 {(scheduler?.active_snipe_pids_count ?? 0) + (scheduler?.active_watchlist_pids_count ?? 0)}
              </span>
            </div>

            <div className="flex items-center justify-between pt-2 border-t border-border-subtle">
              <span className="text-xs text-fg-secondary truncate">{username || 'admin'}</span>
              <button
                type="button"
                onClick={handleLogout}
                title="退出登录"
                className="inline-flex items-center gap-1 text-xs text-fg-muted hover:text-fg cursor-pointer"
              >
                <LogOut className="w-3.5 h-3.5" />
                登出
              </button>
            </div>
          </div>
        </aside>

        {/* Mobile Drawer Navigation */}
        {mobileMenuOpen && (
          <div
            className="fixed inset-0 z-50 lg:hidden flex bg-black/60"
            onMouseDown={(e) => {
              if (e.target === e.currentTarget) setMobileMenuOpen(false);
            }}
          >
            <div className="w-64 max-w-[80vw] h-full bg-surface border-r border-border flex flex-col">
              <div className="h-14 px-4 flex items-center justify-between border-b border-border-subtle">
                <span className="text-sm font-semibold text-fg">DMIT Sniper 导航</span>
                <button
                  type="button"
                  onClick={() => setMobileMenuOpen(false)}
                  aria-label="关闭菜单"
                  className="p-1.5 rounded-lg text-fg-muted hover:text-fg"
                >
                  <X className="w-4 h-4" />
                </button>
              </div>
              <nav className="flex-1 p-3 space-y-1">
                {NAV_ITEMS.map((item) => {
                  const Icon = item.icon;
                  return (
                    <NavLink
                      key={item.to}
                      to={item.to}
                      end={item.to === '/'}
                      className={({ isActive }) =>
                        cn(
                          'flex items-center justify-between px-3 py-2.5 rounded-lg text-xs font-medium',
                          isActive
                            ? 'bg-surface-muted text-fg font-semibold'
                            : 'text-fg-secondary hover:bg-surface-subtle',
                        )
                      }
                    >
                      <span className="flex items-center gap-2.5">
                        <Icon className="w-4 h-4" />
                        {item.label}
                      </span>
                    </NavLink>
                  );
                })}
              </nav>
              <div className="p-3 border-t border-border-subtle flex items-center justify-between">
                <span className="text-xs text-fg-secondary">{username || 'admin'}</span>
                <Button variant="ghost" size="xs" onClick={handleLogout}>
                  <LogOut className="w-3.5 h-3.5" />
                  退出登录
                </Button>
              </div>
            </div>
          </div>
        )}

        {/* Main Content Column */}
        <div className="flex-1 flex flex-col min-w-0 lg:pl-56 pb-16 lg:pb-0">
          {/* Top Permanent Guardian Status Strip */}
          <header className="sticky top-0 z-20 bg-surface/95 backdrop-blur-sm border-b border-border">
            <div className="min-h-14 px-3 sm:px-5 py-2 flex flex-wrap items-center justify-between gap-2.5">
              {/* Left: Mobile Menu + Browser Health + Account Balance + Countdown */}
              <div className="flex flex-wrap items-center gap-2 sm:gap-3 min-w-0">
                <button
                  type="button"
                  onClick={() => setMobileMenuOpen(true)}
                  aria-label="打开导航菜单"
                  className="lg:hidden p-1.5 rounded-lg bg-surface-subtle border border-border text-fg"
                >
                  <Menu className="w-4 h-4" />
                </button>

                <HealthBadge
                  status={browser?.health_status}
                  silentCooldown={isSilentCooldown}
                />

                <div
                  title={browser?.masked_email ? `已登录账号: ${browser.masked_email}` : 'DMIT 账户可用余额'}
                  className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md bg-surface-subtle border border-border-subtle text-xs num-tabular"
                >
                  <Wallet className="w-3.5 h-3.5 text-fg-muted" />
                  <span className="text-fg-muted hidden sm:inline">余额</span>
                  <span className="font-semibold text-fg">
                    {formatUsd(browser?.credit_balance_usd)}
                  </span>
                  {browser?.masked_email && (
                    <span className="hidden xl:inline text-fg-muted">
                      ({browser.masked_email})
                    </span>
                  )}
                </div>

                {/* Live Orders Protection Switch */}
                <div className="hidden md:inline-flex items-center gap-2 px-2.5 py-1 rounded-md bg-surface-subtle border border-border-subtle text-xs">
                  <Switch
                    checked={Boolean(limits?.live_orders_enabled)}
                    disabled={togglingLive}
                    onChange={handleToggleLiveOrders}
                    label="真实下单保护总开关"
                  />
                  <span
                    className={cn(
                      'font-medium',
                      limits?.live_orders_enabled
                        ? 'text-[var(--emerald-fg)]'
                        : 'text-fg-secondary',
                    )}
                  >
                    {limits?.live_orders_enabled ? '真实锁单开启' : '演练保护中'}
                  </span>
                  <span className="text-fg-muted num-tabular">
                    ({limits?.daily_auto_orders_used ?? 0}/{limits?.global_daily_order_limit ?? 1})
                  </span>
                </div>

                {/* Next Snipe Poll Countdown */}
                <div className="hidden sm:inline-flex items-center gap-1.5 text-xs text-fg-secondary num-tabular">
                  {isUserPaused ? (
                    <Badge tone="amber">监控已手动暂停</Badge>
                  ) : isSilentCooldown ? (
                    <span className="px-2 py-1 rounded-md bg-surface-subtle border border-border-subtle">
                      静默冷却重验:{' '}
                      <strong className="text-fg">
                        {autoRecoverySec !== null ? `${autoRecoverySec}s` : '10s'}
                      </strong>
                    </span>
                  ) : scheduler?.paused || isChallengeGated ? (
                    <Badge tone="crimson">轮询已熔断暂停</Badge>
                  ) : (
                    <span className="px-2 py-1 rounded-md bg-surface-subtle border border-border-subtle">
                      下次高频探测:{' '}
                      <strong className="text-fg">
                        {countdownSec !== null ? `${countdownSec}s` : '待命'}
                      </strong>
                    </span>
                  )}
                </div>
                {/* Live Last-Probed Mini-Ticker on Desktop */}
                {activeTickerProbe && (
                  <Link
                    to="/watching"
                    title="点击查看重点监控与完整实时探测流水日志"
                    className="hidden xl:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md bg-surface-subtle hover:bg-surface-muted border border-border-subtle text-xs text-fg-secondary transition-colors max-w-[260px] num-tabular"
                  >
                    <Radio className="w-3 h-3 text-[var(--emerald-fg)] shrink-0" />
                    <span className="truncate">
                      最近探测:{' '}
                      <strong className="text-fg font-mono">
                        #{activeTickerProbe.pid}
                      </strong>{' '}
                      {activeTickerProbe.name}
                    </span>
                    <span className="shrink-0 opacity-70">·</span>
                    <span
                      className={cn(
                        'shrink-0 font-medium',
                        activeTickerProbe.stock_status === 'in_stock'
                          ? 'text-[var(--emerald-fg)]'
                          : 'text-fg-secondary',
                      )}
                    >
                      {MINI_STOCK_LABELS[activeTickerProbe.stock_status] ||
                        activeTickerProbe.stock_status}
                    </span>
                    {activeTickerProbe.elapsed_ms > 0 && (
                      <span className="shrink-0 text-fg-muted">
                        · {activeTickerProbe.elapsed_ms}ms
                      </span>
                    )}
                  </Link>
                )}
              </div>

              {/* Right: Quick Command Palette (Cmd+K) + Quick Add PID + Theme Toggle */}
              <div className="flex items-center gap-2 shrink-0">
                <button
                  type="button"
                  onClick={() => setPaletteOpen(true)}
                  className="inline-flex items-center gap-2 h-8 px-2.5 rounded-lg bg-surface-subtle hover:bg-surface-muted border border-border text-xs text-fg-secondary transition-colors cursor-pointer"
                  title="快捷命令与 PID 搜索 (Ctrl/Cmd + K)"
                >
                  <Command className="w-3.5 h-3.5" />
                  <span className="hidden sm:inline">快捷指令 / 搜 PID</span>
                  <kbd className="hidden md:inline px-1.5 py-0.2 text-[10px] font-mono rounded bg-surface border border-border text-fg-muted">
                    ⌘K
                  </kbd>
                </button>

                <Button
                  type="button"
                  variant={isUserPaused ? 'emerald' : 'outline'}
                  size="sm"
                  loading={togglingSchedulerPause}
                  onClick={() => void toggleSchedulerPause()}
                  aria-label={isUserPaused ? '恢复监控' : '暂停监控'}
                  title={
                    isUserPaused
                      ? '点击立即恢复后台自动探测与前哨连号嗅探'
                      : '一键暂停后台自动探测与前哨嗅探（防长时间空跑触发 CF 验证，无需停止 Docker）'
                  }
                  data-testid="toggle-scheduler-pause"
                >
                  {isUserPaused ? (
                    <>
                      <Play className="w-3.5 h-3.5" />
                      <span className="hidden sm:inline">恢复监控</span>
                      <span className="sm:hidden">恢复</span>
                    </>
                  ) : (
                    <>
                      <Pause className="w-3.5 h-3.5 text-[var(--amber-fg)]" />
                      <span className="hidden sm:inline">暂停监控</span>
                      <span className="sm:hidden">暂停</span>
                    </>
                  )}
                </Button>

                <Button
                  type="button"
                  variant="primary"
                  size="sm"
                  onClick={() => {
                    setBatchInitialText('');
                    setBatchModalOpen(true);
                  }}
                >
                  <Plus className="w-3.5 h-3.5" />
                  <span className="hidden sm:inline">快速添加/探测 PID</span>
                  <span className="sm:hidden">加 PID</span>
                </Button>

                <button
                  type="button"
                  onClick={toggleTheme}
                  aria-label={theme === 'dark' ? '切换到浅色模式' : '切换到深色模式'}
                  title={theme === 'dark' ? '切换到浅色模式 (Clean Neutral)' : '切换到深色模式 (Dark Slate)'}
                  className="h-8 w-8 inline-flex items-center justify-center rounded-lg bg-surface-subtle hover:bg-surface-muted border border-border text-fg-secondary hover:text-fg transition-colors cursor-pointer"
                >
                  {theme === 'dark' ? (
                    <Sun className="w-4 h-4" />
                  ) : (
                    <Moon className="w-4 h-4" />
                  )}
                </button>
              </div>
            </div>

            {/* Amber Banner when User Manually Paused Global Monitoring */}
            {isUserPaused && (
              <div className="px-3 sm:px-5 py-2 badge-amber border-t flex flex-wrap items-center justify-between gap-2 text-xs">
                <span className="flex items-center gap-2 min-w-0">
                  <Pause className="w-3.5 h-3.5 shrink-0" />
                  <span>
                    <strong>全局自动监控已暂停</strong> — 后台已停止向 DMIT 发送定时探测与前哨嗅探请求（防 CF 门禁），您的盯盘与抢购规则均已完整保留。
                  </span>
                </span>
                <Button
                  type="button"
                  variant="emerald"
                  size="xs"
                  loading={togglingSchedulerPause}
                  onClick={() => void toggleSchedulerPause()}
                >
                  <Play className="w-3.5 h-3.5" />
                  立即恢复监控
                </Button>
              </div>
            )}

            {/* Crimson Circuit-Breaker Banner when Gated or Login Expired */}
            {isGatedOrExpired && (
              <div className="px-3 sm:px-5 py-2.5 badge-crimson border-t flex flex-wrap items-center justify-between gap-2.5 text-xs">
                <div className="flex items-center gap-2 min-w-0">
                  <ShieldAlert className="w-4 h-4 shrink-0" />
                  <span className="font-semibold">
                    {browser?.health_status === 'challenge_gated'
                      ? '检测到官方安全验证门禁 — 已自动熔断暂停全部定时轮询'
                      : 'DMIT 账户登录态已过期 — 请在可见浏览器窗口重新登录'}
                  </span>
                  {browser?.last_gate_ray_id && (
                    <span className="num-tabular opacity-85">
                      (Ray ID: {browser.last_gate_ray_id})
                    </span>
                  )}
                  {autoRecoverySec !== null && (
                    <span className="num-tabular font-medium px-2 py-0.5 rounded bg-black/15 shrink-0">
                      {autoRecoverySec > 0
                        ? `自动冷却探活: ${autoRecoverySec}s`
                        : '正在自动探活...'}
                    </span>
                  )}
                  {browser?.last_error_message && (
                    <span className="truncate opacity-90 hidden md:inline">
                      · {browser.last_error_message}
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  <Button
                    variant="danger"
                    size="xs"
                    loading={takingOver}
                    onClick={handleTakeover}
                  >
                    <Monitor className="w-3.5 h-3.5" />
                    人工可视化接管
                  </Button>
                  <Button
                    variant="outline"
                    size="xs"
                    loading={verifyingSession}
                    onClick={handleVerifySession}
                  >
                    <RefreshCw className="w-3.5 h-3.5" />
                    已完成，验证恢复
                  </Button>
                </div>
              </div>
            )}

            {/* Needs Review Order Alert Strip */}
            {needsReviewCount > 0 && location.pathname !== '/orders' && (
              <div className="px-3 sm:px-5 py-2 badge-crimson border-t flex items-center justify-between gap-2 text-xs">
                <span className="flex items-center gap-2">
                  <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                  <span className="num-tabular">
                    存在 <strong>{needsReviewCount}</strong> 笔抢购订单处于「待人工复核 (needs_review)」硬熔断保护态，请核实官网账单。
                  </span>
                </span>
                <NavLink
                  to="/orders"
                  className="font-semibold underline underline-offset-2 shrink-0"
                >
                  前往核查战报 →
                </NavLink>
              </div>
            )}
          </header>

          {/* Main View Outlet */}
          <main className="flex-1 px-3 sm:px-5 py-4 sm:py-5 max-w-[1600px] w-full mx-auto min-w-0">
            {children}
          </main>
        </div>

        {/* Mobile Bottom Tab Bar (390x844 zero horizontal overflow) */}
        <nav
          aria-label="移动端底部主导航"
          className="lg:hidden fixed bottom-0 inset-x-0 z-30 h-14 bg-surface border-t border-border grid grid-cols-6"
        >
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to === '/'}
                className={({ isActive }) =>
                  cn(
                    'flex flex-col items-center justify-center gap-0.5 text-[10px] font-medium transition-colors min-w-0',
                    isActive ? 'text-fg font-semibold' : 'text-fg-muted',
                  )
                }
              >
                <Icon className="w-3.5 h-3.5 shrink-0" />
                <span className="truncate max-w-full px-0.5">{item.shortLabel}</span>
              </NavLink>
            );
          })}
        </nav>

        {/* Global Overlays */}
        <CommandPalette
          open={paletteOpen}
          onClose={() => setPaletteOpen(false)}
          products={specialProductsQuery.data?.items || []}
          onInstantProbe={(pid) => void triggerInstantProbe(pid)}
          onToggleWatch={(pid, product) => void toggleWatchProduct(pid, product)}
          onOpenPidRule={(pid, mode, product) =>
            setRuleDrawerTarget({
              pid,
              product,
              existingRule: product?.pid_rule ?? null,
              initialMode: mode,
            })
          }
          onOpenBatchAdd={(seed) => {
            setBatchInitialText(seed || '');
            setBatchModalOpen(true);
          }}
          onOpenFrontier={() => setFrontierOpen(true)}
          onVerifyBrowser={() => void handleVerifySession()}
          schedulerPaused={isUserPaused}
          onToggleSchedulerPause={() => void toggleSchedulerPause()}
        />

        <BatchAddPidModal
          open={batchModalOpen}
          initialText={batchInitialText}
          onClose={() => setBatchModalOpen(false)}
        />

        <FrontierDrawer
          open={frontierOpen}
          onClose={() => setFrontierOpen(false)}
        />

        <PidRuleDrawer
          target={ruleDrawerTarget}
          onClose={() => setRuleDrawerTarget(null)}
        />

        <NoVncModal
          open={noVncOpen}
          novncUrl={noVncUrl}
          onClose={() => setNoVncOpen(false)}
        />
      </div>
    </GlobalActionsContext.Provider>
  );
}
