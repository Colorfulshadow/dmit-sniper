import React, { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import {
  Activity,
  Bell,
  BellOff,
  Compass,
  Crosshair,
  Eye,
  Moon,
  Pause,
  Play,
  Plus,
  Radar,
  Search,
  Settings,
  ShieldCheck,
  ShoppingBag,
  Sliders,
  Sun,
  Zap,
} from 'lucide-react';
import type { Product } from '@/api/types';
import { GradeBadge, LineTierBadge, StockBadge } from '@/components/ui/Primitives';
import { useTheme } from '@/lib/theme';
import { cn, extractSinglePidCommand, formatUsd, isHighFreqWatched } from '@/lib/utils';

interface CommandAction {
  id: string;
  group: string;
  label: string;
  subtitle?: string;
  icon: React.ReactNode;
  badge?: React.ReactNode;
  onSelect: () => void;
}

export function CommandPalette({
  open,
  onClose,
  products,
  onInstantProbe,
  onToggleWatch,
  onOpenPidRule,
  onOpenBatchAdd,
  onOpenFrontier,
  onVerifyBrowser,
  schedulerPaused = false,
  onToggleSchedulerPause,
}: {
  open: boolean;
  onClose: () => void;
  products: Product[];
  onInstantProbe: (pid: number) => void;
  onToggleWatch: (pid: number, product?: Product) => void;
  onOpenPidRule: (pid: number, mode: 'watch_only' | 'auto_buy', product?: Product) => void;
  onOpenBatchAdd: (initialText?: string) => void;
  onOpenFrontier: () => void;
  onVerifyBrowser: () => void;
  schedulerPaused?: boolean;
  onToggleSchedulerPause?: () => void;
}) {
  const [query, setQuery] = useState('');
  const [selectedIndex, setSelectedIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const navigate = useNavigate();
  const { theme, toggleTheme } = useTheme();

  useEffect(() => {
    if (open) {
      setQuery('');
      setSelectedIndex(0);
      window.setTimeout(() => inputRef.current?.focus(), 10);
    }
  }, [open]);

  const parsedPid = useMemo(() => extractSinglePidCommand(query), [query]);

  const commands = useMemo<CommandAction[]>(() => {
    const list: CommandAction[] = [];
    const q = query.trim().toLowerCase();

    // 1. Direct PID or pasted cart.php?a=add&pid=XXX quick actions
    if (parsedPid && parsedPid > 0) {
      const matchedProd = products.find((p) => p.pid === parsedPid);
      const watched = matchedProd ? isHighFreqWatched(matchedProd) : false;
      list.push(
        {
          id: `probe-${parsedPid}`,
          group: `PID #${parsedPid} 即时动作`,
          label: `立即直连探测 PID #${parsedPid}`,
          subtitle: `nodriver 最高优插队请求 cart.php?a=add&pid=${parsedPid}`,
          icon: <Radar className="w-4 h-4 text-[var(--emerald-fg)]" />,
          onSelect: () => {
            onClose();
            onInstantProbe(parsedPid);
          },
        },
        {
          id: `watch-${parsedPid}`,
          group: `PID #${parsedPid} 即时动作`,
          label: watched
            ? `一键取消 PID #${parsedPid} 高频补货提醒`
            : `一键开启 PID #${parsedPid} 高频补货提醒`,
          subtitle: watched
            ? '移出最高频监控快车道，退回常规低频巡航'
            : '默认加入最高频监控快车道，发现现货立即推送 TG/Bark/Webhook',
          icon: watched ? (
            <BellOff className="w-4 h-4 text-[var(--amber-fg)]" />
          ) : (
            <Bell className="w-4 h-4 text-fg-secondary" />
          ),
          onSelect: () => {
            onClose();
            onToggleWatch(parsedPid, matchedProd);
          },
        },
        {
          id: `snipe-${parsedPid}`,
          group: `PID #${parsedPid} 即时动作`,
          label: `配置 PID #${parsedPid} 自动锁单抢购 (auto_buy)`,
          subtitle: '设定预算上限与优先账期，现货秒级清车锁单',
          icon: <Zap className="w-4 h-4 text-[var(--amber-fg)]" />,
          onSelect: () => {
            onClose();
            onOpenPidRule(parsedPid, 'auto_buy', matchedProd);
          },
        },
      );
    }

    // 2. Search across Special PIDs
    const filteredProducts = products
      .filter((p) => {
        if (!q) return p.is_special;
        const hay = `${p.pid} ${p.name} ${p.region_code} ${p.line_tier} ${p.raw_specs || ''}`.toLowerCase();
        return hay.includes(q);
      })
      .slice(0, q ? 8 : 5);

    for (const p of filteredProducts) {
      list.push({
        id: `prod-${p.pid}`,
        group: '特殊 PID 盯盘池',
        label: `PID #${p.pid} · ${p.name}`,
        subtitle: `${p.region_code} · 年化 ${formatUsd(p.min_annual_usd)} · 点击打开盯盘/抢购抽屉`,
        icon: <Crosshair className="w-4 h-4 text-fg-secondary" />,
        badge: (
          <div className="flex items-center gap-1.5">
            <LineTierBadge tier={p.line_tier} />
            <GradeBadge score={p.value_score} grade={p.value_grade} compact />
            <StockBadge status={p.stock_status} />
          </div>
        ),
        onSelect: () => {
          onClose();
          onOpenPidRule(
            p.pid,
            p.pid_rule?.mode === 'auto_buy' ? 'auto_buy' : 'watch_only',
            p,
          );
        },
      });
    }

    // 3. View Navigation & Quick Operations
    const staticItems: CommandAction[] = [
      {
        id: 'nav-watching',
        group: '视图导航',
        label: '前往：重点监控与实时探测日志 (/watching)',
        subtitle: '集中查看/一键取消重点监控套餐，并实时查看正在探测谁',
        icon: <Eye className="w-4 h-4 text-[var(--emerald-fg)]" />,
        onSelect: () => {
          onClose();
          navigate('/watching');
        },
      },
      {
        id: 'nav-home',
        group: '视图导航',
        label: '前往：特殊 PID 盯盘池 (/)',
        subtitle: '传家宝监控矩阵、一键开启提醒与区间前向嗅探',
        icon: <Crosshair className="w-4 h-4" />,
        onSelect: () => {
          onClose();
          navigate('/');
        },
      },
      {
        id: 'nav-rules',
        group: '视图导航',
        label: '前往：性价比直抢规则 (/rules)',
        subtitle: '4 大神机预设、多维胶囊规则构建器与双栏离线模拟',
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => {
          onClose();
          navigate('/rules');
        },
      },
      {
        id: 'nav-orders',
        group: '视图导航',
        label: '前往：抢购队列与订单战报 (/orders)',
        subtitle: '查看锁单账单直链 viewinvoice.php 与异常单复核重置',
        icon: <ShoppingBag className="w-4 h-4" />,
        onSelect: () => {
          onClose();
          navigate('/orders');
        },
      },
      {
        id: 'nav-events',
        group: '视图导航',
        label: '前往：实时动态流与通知审计 (/events)',
        subtitle: 'SSE 现货跳变流、TG/Bark/Webhook 投递回执与 RSS 订阅源',
        icon: <Activity className="w-4 h-4" />,
        onSelect: () => {
          onClose();
          navigate('/events');
        },
      },
      {
        id: 'nav-settings',
        group: '视图导航',
        label: '前往：浏览器连接与系统设置 (/settings)',
        subtitle: 'nodriver 会话守护、人工接管窗口、加密令牌与备份导出',
        icon: <Settings className="w-4 h-4" />,
        onSelect: () => {
          onClose();
          navigate('/settings');
        },
      },
      ...(onToggleSchedulerPause
        ? [
            {
              id: 'op-toggle-scheduler-pause',
              group: '快捷操作',
              label: schedulerPaused
                ? '恢复全局后台自动监控轮询'
                : '暂停全局后台自动监控轮询（防 CF 门禁）',
              subtitle: schedulerPaused
                ? '重新启动后台分级探测与未开放连号前向嗅探'
                : '停止后台定时请求 DMIT，无需停止 Docker 容器，完整保留所有规则配置',
              icon: schedulerPaused ? (
                <Play className="w-4 h-4 text-[var(--emerald-fg)]" />
              ) : (
                <Pause className="w-4 h-4 text-[var(--amber-fg)]" />
              ),
              onSelect: () => {
                onClose();
                onToggleSchedulerPause();
              },
            },
          ]
        : []),
      {
        id: 'op-batch',
        group: '快捷操作',
        label: '批量添加特殊 PID / 粘贴购买链接',
        subtitle: '支持多条 cart.php 链接或连号 PID 一键入池探测',
        icon: <Plus className="w-4 h-4" />,
        onSelect: () => {
          const seed = query.trim();
          onClose();
          onOpenBatchAdd(seed);
        },
      },
      {
        id: 'op-frontier',
        group: '快捷操作',
        label: '打开未上新连号 PID 前向嗅探器',
        subtitle: '手动扫描指定闭区间 (单次最多 50 个连号 PID)',
        icon: <Compass className="w-4 h-4" />,
        onSelect: () => {
          onClose();
          onOpenFrontier();
        },
      },
      {
        id: 'op-verify',
        group: '快捷操作',
        label: '立即核验 nodriver 浏览器登录态与余额',
        subtitle: '检查客户中心会话有效性并在门禁解除后恢复轮询',
        icon: <ShieldCheck className="w-4 h-4" />,
        onSelect: () => {
          onClose();
          onVerifyBrowser();
        },
      },
      {
        id: 'op-theme',
        group: '快捷操作',
        label: theme === 'dark' ? '切换为浅色主题 (Clean Neutral)' : '切换为深色主题 (Dark Slate)',
        subtitle: '一键切换日间/夜间盯盘配色',
        icon: theme === 'dark' ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />,
        onSelect: () => {
          toggleTheme();
          onClose();
        },
      },
    ];

    for (const item of staticItems) {
      if (!q || `${item.label} ${item.subtitle || ''}`.toLowerCase().includes(q)) {
        list.push(item);
      }
    }

    return list;
  }, [
    query,
    parsedPid,
    products,
    theme,
    onClose,
    onInstantProbe,
    onToggleWatch,
    onOpenPidRule,
    onOpenBatchAdd,
    onOpenFrontier,
    onVerifyBrowser,
    schedulerPaused,
    onToggleSchedulerPause,
    navigate,
    toggleTheme,
  ]);

  useEffect(() => {
    setSelectedIndex(0);
  }, [query]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
      } else if (e.key === 'ArrowDown') {
        e.preventDefault();
        setSelectedIndex((prev) => (commands.length ? (prev + 1) % commands.length : 0));
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        setSelectedIndex((prev) =>
          commands.length ? (prev - 1 + commands.length) % commands.length : 0,
        );
      } else if (e.key === 'Enter' && commands[selectedIndex]) {
        e.preventDefault();
        commands[selectedIndex].onSelect();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, commands, selectedIndex, onClose]);

  if (!open) return null;

  return createPortal(
    <div
      className="fixed inset-0 z-[60] flex items-start justify-center pt-[10vh] px-4 bg-black/60 backdrop-blur-[1px]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="快捷命令与 PID 搜索面板"
        className="w-full max-w-2xl rounded-xl bg-surface border border-border overlay-elevation overflow-hidden flex flex-col max-h-[76vh]"
      >
        <div className="flex items-center gap-3 px-4 py-3 border-b border-border">
          <Search className="w-4 h-4 text-fg-muted shrink-0" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索特殊 PID / 型号，或直接粘贴 dmit.io/cart.php?a=add&pid=186 立即探测抢购..."
            className="flex-1 bg-transparent text-sm text-fg focus:outline-none num-tabular"
          />
          <kbd className="hidden sm:inline-flex items-center px-1.5 py-0.5 text-[11px] font-mono rounded bg-surface-subtle border border-border text-fg-muted">
            ESC
          </kbd>
        </div>

        <div className="overflow-y-auto p-2 flex-1">
          {commands.length === 0 ? (
            <div className="py-10 text-center text-xs text-fg-muted">
              未匹配到命令或套餐，可直接输入任意数字 PID（如 256）立即发起直连探测。
            </div>
          ) : (
            <div className="space-y-0.5">
              {commands.map((cmd, idx) => {
                const showGroupHeader =
                  idx === 0 || commands[idx - 1].group !== cmd.group;
                const active = idx === selectedIndex;
                return (
                  <React.Fragment key={cmd.id}>
                    {showGroupHeader && (
                      <div className="px-2.5 pt-2.5 pb-1 text-[11px] font-semibold text-fg-muted">
                        {cmd.group}
                      </div>
                    )}
                    <button
                      type="button"
                      onMouseEnter={() => setSelectedIndex(idx)}
                      onClick={cmd.onSelect}
                      className={cn(
                        'w-full flex items-center justify-between gap-3 px-3 py-2 rounded-lg text-left transition-colors cursor-pointer',
                        active
                          ? 'bg-surface-muted text-fg'
                          : 'text-fg-secondary hover:bg-surface-subtle',
                      )}
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <span className="shrink-0 text-fg-secondary">{cmd.icon}</span>
                        <div className="min-w-0">
                          <div className="text-xs font-medium text-fg truncate num-tabular">
                            {cmd.label}
                          </div>
                          {cmd.subtitle && (
                            <div className="text-[11px] text-fg-muted truncate num-tabular">
                              {cmd.subtitle}
                            </div>
                          )}
                        </div>
                      </div>
                      {cmd.badge && <div className="shrink-0 hidden sm:block">{cmd.badge}</div>}
                    </button>
                  </React.Fragment>
                );
              })}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between px-4 py-2 border-t border-border-subtle bg-surface-subtle/60 text-[11px] text-fg-muted">
          <span>↑↓ 选择 · Enter 执行 · 支持直接粘贴官方购买链接</span>
          <span className="num-tabular">共收录 {products.length} 款监控商品</span>
        </div>
      </div>
    </div>,
    document.body,
  );
}
