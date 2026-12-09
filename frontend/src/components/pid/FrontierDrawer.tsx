import React, { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Compass, Play, RefreshCw } from 'lucide-react';
import { api } from '@/api/client';
import { Drawer } from '@/components/ui/Overlay';
import { Badge, Button, Skeleton, StockBadge } from '@/components/ui/Primitives';
import { useToast } from '@/components/ui/Toast';
import { formatRelativeTime } from '@/lib/utils';

export function FrontierDrawer({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  const frontierQuery = useQuery({
    queryKey: ['frontier'],
    queryFn: api.getFrontier,
    enabled: open,
    refetchInterval: open ? 10000 : false,
  });

  const maxKnown = frontierQuery.data?.max_known_valid_pid ?? 280;
  const windowSize = frontierQuery.data?.frontier_window_size ?? 15;
  const explorerEnabled =
    frontierQuery.data?.enable_frontier_explorer ?? frontierQuery.data?.enabled ?? true;

  const [startPid, setStartPid] = useState<string>('');
  const [endPid, setEndPid] = useState<string>('');
  const [scanning, setScanning] = useState(false);

  useEffect(() => {
    if (open && frontierQuery.data) {
      const base = frontierQuery.data.max_known_valid_pid || 280;
      setStartPid((prev) => prev || String(base + 1));
      setEndPid((prev) => prev || String(base + Math.min(20, frontierQuery.data.frontier_window_size || 15)));
    }
  }, [open, frontierQuery.data]);

  const sNum = Number(startPid);
  const eNum = Number(endPid);
  const spanCount =
    Number.isInteger(sNum) && Number.isInteger(eNum) && sNum > 0 && eNum >= sNum
      ? eNum - sNum + 1
      : 0;
  const isRangeValid = spanCount >= 1 && spanCount <= 50;

  const applyQuickRange = (count: number) => {
    const start = maxKnown + 1;
    setStartPid(String(start));
    setEndPid(String(start + count - 1));
  };

  const handleScan = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isRangeValid) {
      pushToast({
        tone: 'warning',
        title: '区间范围不合法',
        description: '请确保起始 PID ≤ 结束 PID，且单次闭区间跨度不超过 50 个 PID。',
      });
      return;
    }

    setScanning(true);
    try {
      await api.scanFrontier(sNum, eNum);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['frontier'] }),
        queryClient.invalidateQueries({ queryKey: ['products'] }),
      ]);
      pushToast({
        tone: 'success',
        title: `已提交连号嗅探任务 (#${sNum} ~ #${eNum})`,
        description: `共 ${spanCount} 个 PID 已按随机退避排队直连探测，发现预建新 PID 将自动升入重点盯盘池。`,
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '启动前向嗅探失败',
        description: err instanceof Error ? err.message : '请检查参数或浏览器状态',
      });
    } finally {
      setScanning(false);
    }
  };

  const recentEntries: Array<{
    pid: number;
    state?: string;
    stock_status?: string;
    probed_at?: number | string | null;
  }> = (() => {
    if (frontierQuery.data?.recent_scans && frontierQuery.data.recent_scans.length > 0) {
      return frontierQuery.data.recent_scans;
    }
    const mapSource =
      frontierQuery.data?.probed_empty_pids || frontierQuery.data?.probe_timestamps;
    if (mapSource) {
      return Object.entries(mapSource)
        .map(([pidStr, ts]) => ({
          pid: Number(pidStr),
          state: 'not_found',
          stock_status: 'not_found',
          probed_at: ts,
        }))
        .sort((a, b) => b.pid - a.pid)
        .slice(0, 25);
    }
    return [];
  })();

  return (
    <Drawer
      open={open}
      onClose={onClose}
      title="未上新连号 PID 前向嗅探器"
      description="特别关照尚未分配 PID 的前向连号区间，高频直连探测 cart.php?a=add&pid=<ID>，第一时间捕获突袭上新与预建隐藏特价款。"
      footer={
        <div className="w-full flex items-center justify-between">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => frontierQuery.refetch()}
          >
            <RefreshCw className="w-3.5 h-3.5" />
            刷新游标
          </Button>
          <Button type="button" variant="outline" size="sm" onClick={onClose}>
            关闭
          </Button>
        </div>
      }
    >
      <div className="space-y-5">
        {/* Frontier Telemetry */}
        <div className="grid grid-cols-3 gap-2.5">
          <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
            <div className="text-[11px] text-fg-muted">当前最高有效 PID</div>
            <div className="mt-1 text-lg font-semibold text-fg num-tabular">
              #{frontierQuery.isLoading ? '—' : maxKnown}
            </div>
          </div>
          <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
            <div className="text-[11px] text-fg-muted">前向特护窗口</div>
            <div className="mt-1 text-lg font-semibold text-fg num-tabular">
              #{maxKnown + 1}..+{windowSize}
            </div>
          </div>
          <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
            <div className="text-[11px] text-fg-muted">前哨快车道状态</div>
            <div className="mt-1.5">
              {explorerEnabled ? (
                <Badge tone="emerald">最高优快车道</Badge>
              ) : (
                <Badge tone="neutral">已关闭</Badge>
              )}
            </div>
          </div>
        </div>

        {/* 4-Tier Anti-Dilution Priority Hierarchy Strip */}
        <div className="p-3.5 rounded-xl bg-surface-subtle border border-border space-y-2 text-xs">
          <div className="font-semibold text-fg">
            四级错峰嗅探优先级与防稀释分片机制
          </div>
          <div className="p-2.5 rounded-lg bg-surface border border-border-subtle text-fg font-medium leading-relaxed num-tabular">
            ① 未开放前向新连号 &amp; 已设补货提醒/抢购 PID（最高频快车道）{' '}
            <span className="text-[var(--emerald-fg)] font-bold">&gt;&gt;</span>{' '}
            ② 已有 PID 的历史特殊款如 MALIBU（低频分片巡航）{' '}
            <span className="text-fg-muted font-bold">&gt;</span>{' '}
            ③ 日常补货常规款（闲时最低频巡航）
          </div>
          <p className="text-[11px] text-fg-secondary leading-relaxed">
            调度器采用有界时间分片轮转：每轮低频周期仅穿插探测 1~2 个到期旧款并立即释放浏览器锁，确保即使库内收录数百个历史套餐，也绝不会稀释或拖慢未开放新连号与重点目标的高频嗅探频率。
          </p>
        </div>

        {/* Discovery Logic Notice */}
        <div className="p-3.5 rounded-lg bg-surface-subtle/70 border border-border-subtle text-xs text-fg-secondary space-y-1.5 leading-relaxed">
          <div className="font-semibold text-fg flex items-center gap-1.5">
            <Compass className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
            未分配新连号识别与自动捕获机制
          </div>
          <p className="num-tabular">
            DMIT 尚未分配的新连号（<code className="font-mono">not_found</code> 待上新空号，如{' '}
            <code className="font-mono">#{maxKnown + 1}+</code>）不会简单退回站点主页，而是呈现无有效商品配置表单的默认商店 / 无效商品态。系统对前向未分配区间{' '}
            <code className="font-mono">#{maxKnown + 1}..#{maxKnown + windowSize}</code>{' '}
            实施<strong>最高优先级特别关照</strong>（紧邻前哨连号高频直探 + 窗口分片轮转）：一旦某个未分配连号转变为{' '}
            <strong className="text-fg">缺货预建态 (out_of_stock)</strong> 或{' '}
            <strong className="text-[var(--emerald-fg)]">现货 (in_stock)</strong>，立即自动建档提取规格、锁定快车道盯盘并触发抢购/提醒规则。
          </p>
        </div>

        {/* Manual Interval Scan Form */}
        <form
          onSubmit={handleScan}
          className="p-4 rounded-xl bg-surface border border-border space-y-3.5"
        >
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-sm font-semibold text-fg">手动触发闭区间连号扫描</h3>
            <span
              className={`text-xs num-tabular font-medium ${
                spanCount > 50
                  ? 'text-[var(--crimson-fg)]'
                  : spanCount > 0
                    ? 'text-[var(--emerald-fg)]'
                    : 'text-fg-muted'
              }`}
            >
              {spanCount > 0 ? `已选 ${spanCount} / 50 个 PID` : '单次上限 50 个'}
            </span>
          </div>

          <div className="flex flex-wrap gap-1.5">
            <Button
              type="button"
              variant="secondary"
              size="xs"
              onClick={() => applyQuickRange(15)}
            >
              向后 +1..+15
            </Button>
            <Button
              type="button"
              variant="secondary"
              size="xs"
              onClick={() => applyQuickRange(30)}
            >
              向后 +1..+30
            </Button>
            <Button
              type="button"
              variant="secondary"
              size="xs"
              onClick={() => applyQuickRange(50)}
            >
              最大窗口 +1..+50
            </Button>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label
                htmlFor="frontier-start-pid"
                className="block text-xs font-medium text-fg-secondary mb-1"
              >
                起始 PID (start_pid)
              </label>
              <input
                id="frontier-start-pid"
                type="number"
                min={1}
                max={999999}
                value={startPid}
                onChange={(e) => setStartPid(e.target.value)}
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-sm text-fg num-tabular"
              />
            </div>
            <div>
              <label
                htmlFor="frontier-end-pid"
                className="block text-xs font-medium text-fg-secondary mb-1"
              >
                结束 PID (end_pid)
              </label>
              <input
                id="frontier-end-pid"
                type="number"
                min={1}
                max={999999}
                value={endPid}
                onChange={(e) => setEndPid(e.target.value)}
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-sm text-fg num-tabular"
              />
            </div>
          </div>

          {spanCount > 50 && (
            <p className="text-xs text-[var(--crimson-fg)] num-tabular">
              当前跨度为 {spanCount} 个 PID，超出防风控单次上限（最多 50 个），请缩小结束 PID。
            </p>
          )}

          <Button
            type="submit"
            variant="primary"
            size="md"
            loading={scanning}
            disabled={!isRangeValid}
            className="w-full"
          >
            <Play className="w-3.5 h-3.5" />
            排队执行连号区间直连嗅探
          </Button>
        </form>

        {/* Recent Frontier Cursor Log */}
        <div>
          <h3 className="text-xs font-semibold text-fg-secondary mb-2">
            最近前向嗅探游标记录
          </h3>
          {frontierQuery.isLoading ? (
            <div className="space-y-2">
              <Skeleton className="h-9 w-full" />
              <Skeleton className="h-9 w-full" />
            </div>
          ) : recentEntries.length === 0 ? (
            <div className="p-4 rounded-lg bg-surface-subtle border border-border-subtle text-xs text-fg-muted text-center">
              暂无前向空号记录，后台巡航或手动提交区间后将在此展示探测进度。
            </div>
          ) : (
            <div className="rounded-lg border border-border divide-y divide-border-subtle overflow-hidden">
              {recentEntries.map((entry) => (
                <div
                  key={entry.pid}
                  className="px-3 py-2 bg-surface flex items-center justify-between text-xs num-tabular"
                >
                  <span className="font-mono font-medium text-fg">PID #{entry.pid}</span>
                  <div className="flex items-center gap-2.5">
                    <StockBadge status={entry.stock_status || entry.state || 'not_found'} />
                    <span className="text-fg-muted">
                      {formatRelativeTime(entry.probed_at)}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </Drawer>
  );
}
