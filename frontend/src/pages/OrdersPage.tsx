import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  CheckCircle2,
  Clock,
  ExternalLink,
  RotateCcw,
  ShieldAlert,
  ShoppingBag,
} from 'lucide-react';
import { api } from '@/api/client';
import type { Order } from '@/api/types';
import { Badge, Button, Skeleton } from '@/components/ui/Primitives';
import { useConfirm } from '@/components/ui/ConfirmDialog';
import { useToast } from '@/components/ui/Toast';
import {
  cn,
  formatCycle,
  formatDateTime,
  formatUsd,
  toEpochMs,
} from '@/lib/utils';

const TRIGGER_LABELS: Record<string, string> = {
  pid_rule: '单 PID 规则',
  value_rule: '性价比条件规则',
  tg_command: 'Telegram 指令',
  webhook_trigger: '入站 Webhook 触发',
};

const PAYMENT_LABELS: Record<string, string> = {
  credit: '账户余额全额抵扣',
  manual_invoice: '锁单生成待付账单',
  none: '演练未扣款 / 无支付',
};

const PIPELINE_STEPS = [
  { key: 'queued', label: '入队待命' },
  { key: 'verifying', label: '清车与核价' },
  { key: 'submitting', label: '提交结账' },
  { key: 'completed', label: '锁单完成' },
] as const;

function OrderStatusBadge({ status }: { status: string }) {
  const s = (status || '').toLowerCase();
  if (s === 'completed') {
    return <Badge tone="emerald">已完成锁单</Badge>;
  }
  if (s === 'needs_review') {
    return <Badge tone="crimson">待人工复核 (硬熔断)</Badge>;
  }
  if (s === 'failed') {
    return <Badge tone="crimson">已阻断 / 失败</Badge>;
  }
  if (s === 'submitting' || s === 'verifying' || s === 'queued') {
    return <Badge tone="amber">执行中 · {s}</Badge>;
  }
  return <Badge tone="neutral">{status}</Badge>;
}

function calcElapsedText(order: Order): string | null {
  const start = toEpochMs(order.created_at);
  const end = toEpochMs(order.finished_at);
  if (!start || !end || end < start) return null;
  const diffMs = end - start;
  if (diffMs < 1000) return `${diffMs}ms`;
  return `${(diffMs / 1000).toFixed(1)}s`;
}

export function OrdersPage() {
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const { pushToast } = useToast();

  const [filter, setFilter] = useState<'all' | 'auto_buy' | 'dry_run' | 'needs_review' | 'completed'>('all');
  const [resettingId, setResettingId] = useState<number | null>(null);

  const ordersQuery = useQuery({
    queryKey: ['orders'],
    queryFn: api.getOrders,
  });

  const allOrders = ordersQuery.data?.items || [];

  const needsReviewOrders = useMemo(
    () => allOrders.filter((o) => o.status === 'needs_review'),
    [allOrders],
  );

  const activeQueueOrders = useMemo(
    () =>
      allOrders.filter((o) =>
        ['queued', 'verifying', 'submitting'].includes(o.status),
      ),
    [allOrders],
  );

  const filteredOrders = useMemo(() => {
    return allOrders.filter((o) => {
      if (filter === 'all') return true;
      if (filter === 'auto_buy') return o.mode === 'auto_buy';
      if (filter === 'dry_run') return o.mode === 'dry_run';
      if (filter === 'needs_review') return o.status === 'needs_review';
      if (filter === 'completed') return o.status === 'completed';
      return true;
    });
  }, [allOrders, filter]);

  const handleResetOrder = async (order: Order) => {
    const isReview = order.status === 'needs_review';
    const ok = await confirm({
      title: isReview
        ? `确认已核实 DMIT 账单并重置订单 #${order.id}？`
        : `重置订单 #${order.id} 关联规则再次购买？`,
      description: isReview
        ? '请务必先登录 DMIT 客户中心确认该笔疑似中断订单是否已生成账单，避免重置后同一套餐重复下单扣款！确认无误后，对应规则将恢复为 armed 待命状态。'
        : '重置后关联的单品或性价比规则将解除成交停火限制，重新进入 armed 待命抢购状态。',
      detail: `PID #${order.pid} · ${order.product_name} · 幂等键: ${order.idempotency_key}`,
      confirmText: isReview ? '已核实官网账单，确认重置待命' : '确认重置再次购买',
      tone: isReview ? 'danger' : 'warning',
    });
    if (!ok) return;

    setResettingId(order.id);
    try {
      await api.resetOrder(order.id);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['orders'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['value-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['pid-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['products'] }),
      ]);
      pushToast({
        tone: 'success',
        title: `订单 #${order.id} 已核实重置，关联规则恢复待命`,
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '重置订单状态失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    } finally {
      setResettingId(null);
    }
  };

  return (
    <div className="space-y-5">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold text-fg leading-tight">
            抢购队列与订单战报
          </h1>
          <p className="text-xs text-fg-muted mt-0.5 num-tabular">
            全流程幂等防重锁单审计 · 累计记录 {allOrders.length} 笔 · 活跃执行队列{' '}
            {activeQueueOrders.length} 笔
          </p>
        </div>
        <a
          href="https://www.dmit.io/clientarea.php?action=invoices"
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg bg-surface border border-border hover:bg-surface-subtle text-xs font-medium text-fg transition-colors"
        >
          打开 DMIT 官方账单中心
          <ExternalLink className="w-3.5 h-3.5" />
        </a>
      </div>

      {/* 1. Crimson needs_review Circuit-Breaker Alert Cards */}
      {needsReviewOrders.length > 0 && (
        <section className="space-y-2.5">
          {needsReviewOrders.map((order) => (
            <div
              key={`review-${order.id}`}
              className="p-4 rounded-xl badge-crimson border space-y-3"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="flex items-start gap-2.5 min-w-0">
                  <ShieldAlert className="w-5 h-5 shrink-0 mt-0.5" />
                  <div className="space-y-1 min-w-0">
                    <div className="text-sm font-semibold leading-snug num-tabular">
                      异常硬熔断待复核 · 订单 #{order.id} · PID #{order.pid} ({order.product_name})
                    </div>
                    <p className="text-xs opacity-90 leading-relaxed">
                      系统在结账核验或提交阶段检测到异常中断（为防止重复扣款，已锁定该 PID 绝不自动重提）：
                      <strong className="ml-1">
                        {order.error_detail || '提交响应超时或服务重启保护'}
                      </strong>
                    </p>
                    <div className="text-[11px] opacity-80 num-tabular">
                      时间: {formatDateTime(order.created_at)} · 账期:{' '}
                      {formatCycle(order.billing_cycle)} · 金额:{' '}
                      {formatUsd(order.total_due_usd)}
                    </div>
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2 shrink-0">
                  {order.invoice_url && (
                    <a
                      href={order.invoice_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg btn-emerald-solid text-xs font-semibold transition-colors"
                    >
                      前往支付账单 ↗
                    </a>
                  )}
                  <Button
                    type="button"
                    variant="danger"
                    size="sm"
                    loading={resettingId === order.id}
                    onClick={() => handleResetOrder(order)}
                  >
                    <RotateCcw className="w-3.5 h-3.5" />
                    核实无误，重置待命
                  </Button>
                </div>
              </div>
            </div>
          ))}
        </section>
      )}

      {/* 2. Active Snipe Queue Pipeline */}
      {activeQueueOrders.length > 0 && (
        <section className="rounded-xl bg-surface border border-border p-4 space-y-3">
          <h2 className="text-xs font-semibold text-fg flex items-center gap-1.5">
            <Clock className="w-3.5 h-3.5 text-[var(--amber-fg)]" />
            正在抢占浏览器执行的抢购任务 ({activeQueueOrders.length})
          </h2>
          <div className="space-y-2.5">
            {activeQueueOrders.map((o) => {
              const currentIdx = PIPELINE_STEPS.findIndex((s) => s.key === o.status);
              return (
                <div
                  key={`active-${o.id}`}
                  className="p-3 rounded-lg bg-surface-subtle border border-border-subtle space-y-2.5"
                >
                  <div className="flex items-center justify-between text-xs num-tabular">
                    <span className="font-semibold text-fg">
                      #{o.id} · PID #{o.pid} {o.product_name}
                    </span>
                    <OrderStatusBadge status={o.status} />
                  </div>
                  <div className="grid grid-cols-4 gap-2">
                    {PIPELINE_STEPS.map((step, idx) => {
                      const done = currentIdx >= idx;
                      return (
                        <div
                          key={step.key}
                          className={cn(
                            'px-2 py-1.5 rounded text-[11px] font-medium text-center border',
                            done
                              ? 'badge-emerald font-semibold'
                              : 'bg-surface border-border-subtle text-fg-muted',
                          )}
                        >
                          {step.label}
                        </div>
                      );
                    })}
                  </div>
                </div>
              );
            })}
          </div>
        </section>
      )}

      {/* 3. Filter Pills */}
      <div className="flex flex-wrap items-center gap-1.5">
        {[
          { id: 'all', label: '全部记录' },
          { id: 'auto_buy', label: '真实抢购 (auto_buy)' },
          { id: 'dry_run', label: '结账演练 (dry_run)' },
          { id: 'completed', label: '已锁单完成' },
          { id: 'needs_review', label: '待人工复核' },
        ].map((tab) => (
          <button
            key={tab.id}
            type="button"
            onClick={() => setFilter(tab.id as typeof filter)}
            className={cn(
              'h-8 px-3 rounded-lg text-xs font-medium border transition-colors cursor-pointer',
              filter === tab.id
                ? 'bg-surface-muted border-fg-secondary text-fg font-semibold'
                : 'bg-surface border-border text-fg-secondary hover:bg-surface-subtle',
            )}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* 4. Historical Battle Report Timeline */}
      {ordersQuery.isLoading ? (
        <div className="space-y-3">
          <Skeleton className="h-28 w-full rounded-xl" />
          <Skeleton className="h-28 w-full rounded-xl" />
        </div>
      ) : filteredOrders.length === 0 ? (
        <div className="p-10 rounded-xl bg-surface border border-border text-center space-y-2">
          <ShoppingBag className="w-6 h-6 text-fg-muted mx-auto" />
          <div className="text-sm font-semibold text-fg">暂无抢购或演练订单记录</div>
          <p className="text-xs text-fg-muted max-w-md mx-auto leading-relaxed">
            建议先挑选任意一款当前有货套餐执行一次「结账演练 (dry_run)」，全流程验证加购、核价与非信用卡网关识别，确认无误后再开启真实下单总开关。
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {filteredOrders.map((order) => {
            const elapsed = calcElapsedText(order);
            return (
              <article
                key={order.id}
                className={cn(
                  'rounded-xl bg-surface border p-4 space-y-3',
                  order.status === 'needs_review'
                    ? 'border-[var(--crimson-border)]'
                    : order.status === 'completed'
                      ? 'border-[var(--emerald-border)]'
                      : 'border-border',
                )}
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="space-y-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-1.5 num-tabular">
                      <span className="font-mono text-xs font-semibold text-fg">
                        战报 #{order.id}
                      </span>
                      <span className="px-1.5 py-0.5 text-[11px] font-mono rounded bg-surface-subtle border border-border text-fg">
                        PID #{order.pid}
                      </span>
                      <OrderStatusBadge status={order.status} />
                      <Badge
                        tone={order.mode === 'auto_buy' ? 'amber' : 'neutral'}
                      >
                        {order.mode === 'auto_buy' ? '真实抢购' : '演练零提交'}
                      </Badge>
                      {order.is_paid && (
                        <Badge tone="emerald">
                          <CheckCircle2 className="w-3 h-3" />
                          账单已付清
                        </Badge>
                      )}
                    </div>

                    <h2 className="text-sm font-semibold text-fg">
                      {order.product_name || `DMIT PID #${order.pid}`}
                    </h2>
                  </div>

                  {/* Prominent Emerald Payment Button & Reset Action */}
                  <div className="flex flex-wrap items-center gap-2 shrink-0">
                    {order.invoice_url && (
                      <a
                        href={order.invoice_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1.5 h-9 px-4 rounded-lg btn-emerald-solid text-xs font-semibold transition-colors"
                      >
                        前往支付账单 ↗
                      </a>
                    )}

                    {(order.status === 'needs_review' || order.status === 'completed') && (
                      <Button
                        type="button"
                        variant={order.status === 'needs_review' ? 'danger' : 'outline'}
                        size="sm"
                        loading={resettingId === order.id}
                        onClick={() => handleResetOrder(order)}
                      >
                        <RotateCcw className="w-3.5 h-3.5" />
                        {order.status === 'needs_review'
                          ? '核实无误，重置待命'
                          : '重置规则再次购买'}
                      </Button>
                    )}
                  </div>
                </div>

                {/* Metadata Grid */}
                <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5 pt-2.5 border-t border-border-subtle text-xs num-tabular">
                  <div>
                    <div className="text-[11px] text-fg-muted">实付 / 待付金额</div>
                    <div className="font-semibold text-fg mt-0.5">
                      {formatUsd(order.total_due_usd)}{' '}
                      <span className="font-normal text-fg-secondary">
                        ({formatCycle(order.billing_cycle)})
                      </span>
                    </div>
                  </div>

                  <div>
                    <div className="text-[11px] text-fg-muted">结算方式 / 网关</div>
                    <div className="font-medium text-fg mt-0.5">
                      {PAYMENT_LABELS[order.payment_used] || order.payment_used}
                      {order.gateway_code ? ` (${order.gateway_code})` : ''}
                    </div>
                  </div>

                  <div>
                    <div className="text-[11px] text-fg-muted">DMIT 订单号 / 账单号</div>
                    <div className="font-mono text-fg mt-0.5">
                      {order.dmit_order_id ? `#${order.dmit_order_id}` : '—'} /{' '}
                      {order.dmit_invoice_id ? `INV-${order.dmit_invoice_id}` : '—'}
                    </div>
                  </div>

                  <div>
                    <div className="text-[11px] text-fg-muted">触发来源</div>
                    <div className="text-fg mt-0.5">
                      {TRIGGER_LABELS[order.trigger_source] || order.trigger_source}
                      {order.trigger_rule_id ? ` #${order.trigger_rule_id}` : ''}
                    </div>
                  </div>

                  <div>
                    <div className="text-[11px] text-fg-muted">创建时间</div>
                    <div className="text-fg-secondary mt-0.5">
                      {formatDateTime(order.created_at)}
                    </div>
                  </div>

                  <div>
                    <div className="text-[11px] text-fg-muted">执行耗时 / 幂等键</div>
                    <div className="text-fg-secondary mt-0.5 truncate" title={order.idempotency_key}>
                      {elapsed ? `${elapsed} · ` : ''}
                      <span className="font-mono">{order.idempotency_key}</span>
                    </div>
                  </div>
                </div>

                {order.error_detail && (
                  <div
                    className={cn(
                      'px-3 py-2 rounded-lg text-xs leading-relaxed num-tabular',
                      order.status === 'needs_review' || order.status === 'failed'
                        ? 'badge-crimson'
                        : 'bg-surface-subtle border border-border-subtle text-fg-secondary',
                    )}
                  >
                    诊断说明：{order.error_detail}
                  </div>
                )}
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
