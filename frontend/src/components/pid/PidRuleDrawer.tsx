import React, { useEffect, useMemo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  Bell,
  CheckCircle2,
  FlaskConical,
  Radar,
  Save,
  Trash2,
  Zap,
} from 'lucide-react';
import { api } from '@/api/client';
import type { CycleQuoteItem } from '@/api/types';
import type { PidRuleDrawerTarget } from '@/context/GlobalActionsContext';
import { useGlobalActions } from '@/context/GlobalActionsContext';
import { Drawer } from '@/components/ui/Overlay';
import {
  Badge,
  Button,
  GradeBadge,
  LineTierBadge,
  StockBadge,
} from '@/components/ui/Primitives';
import { useConfirm } from '@/components/ui/ConfirmDialog';
import { useToast } from '@/components/ui/Toast';
import { ALL_BILLING_CYCLES, formatCycle, formatUsd } from '@/lib/utils';

const CHANNELS = [
  { id: 'telegram', label: 'Telegram 机器人' },
  { id: 'bark', label: 'iOS Bark 时效推送' },
  { id: 'webhook', label: 'Webhook (飞书/钉钉/Discord/ntfy)' },
] as const;

export function PidRuleDrawer({
  target,
  onClose,
}: {
  target: PidRuleDrawerTarget | null;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const { pushToast } = useToast();
  const { triggerInstantProbe, probingPids } = useGlobalActions();

  const pid = target?.pid ?? 0;
  const product = target?.product ?? null;
  const existingRule = target?.existingRule ?? product?.pid_rule ?? null;

  const [mode, setMode] = useState<'watch_only' | 'dry_run' | 'auto_buy'>('watch_only');
  const [status, setStatus] = useState<'armed' | 'paused'>('armed');
  const [preferredCycles, setPreferredCycles] = useState<string[]>([
    'annually',
    'biennially',
    'semiannually',
    'quarterly',
  ]);
  const [maxOrderUsd, setMaxOrderUsd] = useState<string>('');
  const [paymentPolicy, setPaymentPolicy] = useState<
    'credit_or_manual' | 'manual_invoice' | 'credit_only'
  >('credit_or_manual');
  const [expectedName, setExpectedName] = useState<string>('');
  const [selectedOptions, setSelectedOptions] = useState<Record<string, string>>({});
  const [customOptionsJson, setCustomOptionsJson] = useState<string>('');
  const [channels, setChannels] = useState<string[]>(['telegram', 'bark', 'webhook']);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const cycleList = useMemo<CycleQuoteItem[]>(() => {
    if (!product?.cycles) return [];
    if (Array.isArray(product.cycles)) return product.cycles;
    return Object.entries(product.cycles).map(([cycleKey, val]) => ({
      ...val,
      cycle: val.cycle || cycleKey,
    }));
  }, [product]);

  useEffect(() => {
    if (!target) return;
    if (existingRule) {
      setMode(target.initialMode ?? existingRule.mode ?? 'watch_only');
      setStatus(existingRule.status === 'paused' ? 'paused' : 'armed');
      setPreferredCycles(
        existingRule.preferred_cycles?.length
          ? existingRule.preferred_cycles
          : ['annually', 'biennially', 'semiannually', 'quarterly'],
      );
      setMaxOrderUsd(existingRule.max_order_usd ?? '');
      setPaymentPolicy(existingRule.payment_policy || 'credit_or_manual');
      setExpectedName(existingRule.expected_name ?? '');
      setSelectedOptions(existingRule.custom_options || {});
      setCustomOptionsJson(
        existingRule.custom_options && Object.keys(existingRule.custom_options).length > 0
          ? JSON.stringify(existingRule.custom_options, null, 2)
          : '',
      );
      setChannels(
        existingRule.channels?.length
          ? existingRule.channels
          : ['telegram', 'bark', 'webhook'],
      );
    } else {
      setMode(target.initialMode ?? 'watch_only');
      setStatus('armed');
      setPreferredCycles(['annually', 'biennially', 'semiannually', 'quarterly']);
      // Suggest default budget cap from known quote (+5% safety headroom)
      if (product?.min_annual_usd) {
        const base = Number(product.min_annual_usd);
        if (Number.isFinite(base) && base > 0) {
          setMaxOrderUsd((Math.ceil(base * 1.05 * 100) / 100).toFixed(2));
        } else {
          setMaxOrderUsd('');
        }
      } else {
        setMaxOrderUsd('55.00');
      }
      setPaymentPolicy('credit_or_manual');
      setExpectedName('');
      setSelectedOptions({});
      setCustomOptionsJson('');
      setChannels(['telegram', 'bark', 'webhook']);
    }
  }, [target, existingRule, product]);

  const toggleCycle = (cycle: string) => {
    setPreferredCycles((prev) =>
      prev.includes(cycle) ? prev.filter((c) => c !== cycle) : [...prev, cycle],
    );
  };

  const toggleChannel = (ch: string) => {
    setChannels((prev) =>
      prev.includes(ch) ? prev.filter((c) => c !== ch) : [...prev, ch],
    );
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!pid) return;

    if ((mode === 'auto_buy' || mode === 'dry_run') && (!maxOrderUsd || Number(maxOrderUsd) <= 0)) {
      pushToast({
        tone: 'warning',
        title: '请填写单笔预算硬上限 (USD)',
        description: '自动抢购与结账演练必须设置 > 0 的美元上限以保障资金安全。',
      });
      return;
    }

    if (preferredCycles.length === 0) {
      pushToast({
        tone: 'warning',
        title: '请至少选择一个允许账期',
      });
      return;
    }

    let mergedCustomOptions: Record<string, string> = { ...selectedOptions };
    if (customOptionsJson.trim()) {
      try {
        const parsed = JSON.parse(customOptionsJson.trim());
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          mergedCustomOptions = {
            ...mergedCustomOptions,
            ...(parsed as Record<string, string>),
          };
        } else {
          throw new Error('必须为 JSON 对象格式');
        }
      } catch {
        pushToast({
          tone: 'error',
          title: '自定义配置项 JSON 格式有误',
          description: '示例: {"configoption[12]": "34", "hostname": "lax-node"}',
        });
        return;
      }
    }

    const payload: Record<string, unknown> = {
      pid,
      mode,
      status,
      preferred_cycles: preferredCycles,
      max_order_usd: maxOrderUsd.trim() ? Number(maxOrderUsd).toFixed(2) : null,
      expected_name: expectedName.trim() || null,
      payment_policy: paymentPolicy,
      custom_options: mergedCustomOptions,
      channels,
    };
    if (existingRule?.version !== undefined) {
      payload.version = existingRule.version;
    }

    setSaving(true);
    try {
      if (existingRule && existingRule.id > 0) {
        await api.updatePidRule(existingRule.id, payload);
      } else {
        await api.createPidRule(payload);
      }
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['products'] }),
        queryClient.invalidateQueries({ queryKey: ['pid-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
      ]);
      pushToast({
        tone: 'success',
        title: `PID #${pid} 规则已保存并生效`,
        description: `模式: ${mode} · 100% 绑定 cart.php?a=add&pid=${pid} 直连探针`,
      });
      onClose();
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '保存单品规则失败',
        description: err instanceof Error ? err.message : '请检查输入参数',
      });
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!existingRule?.id) return;
    const ok = await confirm({
      title: `删除 PID #${pid} 的单品监控规则？`,
      description: '删除后将停止针对该 PID 的专属单品提醒或自动抢购任务（商品仍保留在监控池中）。',
      confirmText: '确认删除规则',
      tone: 'danger',
    });
    if (!ok) return;

    setDeleting(true);
    try {
      await api.deletePidRule(existingRule.id);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['products'] }),
        queryClient.invalidateQueries({ queryKey: ['pid-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
      ]);
      pushToast({
        tone: 'success',
        title: `已移除 PID #${pid} 的单品规则`,
      });
      onClose();
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '删除规则失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    } finally {
      setDeleting(false);
    }
  };

  const discoveredOptions = product?.options ? Object.entries(product.options) : [];

  return (
    <Drawer
      open={Boolean(target)}
      onClose={onClose}
      title={`PID #${pid} 单品精确盯盘与抢购规则`}
      description={
        product?.name
          ? `${product.name} · ${product.raw_specs || '支持未知新品盲盯，首次放货自动补全官方名称与账期'}`
          : '支持未知名称新 PID 提前建规则盯盘，首次放货自动采纳官方配置页名称'
      }
      footer={
        <>
          <div>
            {existingRule && existingRule.id > 0 && (
              <Button
                type="button"
                variant="danger"
                size="sm"
                loading={deleting}
                onClick={handleDelete}
              >
                <Trash2 className="w-3.5 h-3.5" />
                删除规则
              </Button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Button type="button" variant="outline" size="sm" onClick={onClose}>
              取消
            </Button>
            <Button
              type="submit"
              form="pid-rule-form"
              variant="primary"
              size="sm"
              loading={saving}
            >
              <Save className="w-3.5 h-3.5" />
              {existingRule ? '更新单品规则' : '创建并启用规则'}
            </Button>
          </div>
        </>
      }
    >
      <form id="pid-rule-form" onSubmit={handleSave} className="space-y-5">
        {/* Product Snapshot Strip */}
        <div className="p-3.5 rounded-xl bg-surface-subtle border border-border-subtle flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone="neutral" className="font-mono num-tabular font-semibold">
              PID #{pid}
            </Badge>
            {product && (
              <>
                <StockBadge status={product.stock_status} />
                <LineTierBadge tier={product.line_tier} />
                <GradeBadge score={product.value_score} grade={product.value_grade} />
              </>
            )}
          </div>
          <Button
            type="button"
            variant="outline"
            size="xs"
            loading={Boolean(probingPids[pid])}
            onClick={() => triggerInstantProbe(pid)}
          >
            <Radar className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
            立即直连探测报价
          </Button>
        </div>

        {/* Known Cycle Quotes if probed */}
        {cycleList.length > 0 && (
          <div className="p-3 rounded-lg bg-surface-subtle/60 border border-border-subtle">
            <div className="text-xs font-medium text-fg-secondary mb-2">
              最近直连探测到的官方账期报价
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-3 gap-2">
              {cycleList.map((cq) => (
                <div
                  key={cq.cycle}
                  className="px-2.5 py-1.5 rounded-md bg-surface border border-border-subtle text-xs num-tabular"
                >
                  <div className="font-medium text-fg">{formatCycle(cq.cycle)}</div>
                  <div className="text-fg-secondary">
                    实付 {formatUsd(cq.order_usd)} · 年化 {formatUsd(cq.annual_usd)}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* 1. Execution Mode Selector */}
        <div>
          <label className="block text-xs font-semibold text-fg mb-2">
            触发执行模式 (Mode)
          </label>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <button
              type="button"
              onClick={() => setMode('watch_only')}
              className={`p-3 rounded-xl border text-left transition-colors cursor-pointer ${
                mode === 'watch_only'
                  ? 'bg-surface-muted border-fg-secondary text-fg'
                  : 'bg-surface-subtle/50 border-border text-fg-secondary hover:bg-surface-subtle'
              }`}
            >
              <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                <Bell className="w-3.5 h-3.5" />
                仅补货提醒
              </div>
              <p className="mt-1 text-[11px] text-fg-muted leading-snug">
                watch_only · 发现现货秒推通知与直购链接，不进入结账
              </p>
            </button>

            <button
              type="button"
              onClick={() => setMode('dry_run')}
              className={`p-3 rounded-xl border text-left transition-colors cursor-pointer ${
                mode === 'dry_run'
                  ? 'bg-surface-muted border-fg-secondary text-fg'
                  : 'bg-surface-subtle/50 border-border text-fg-secondary hover:bg-surface-subtle'
              }`}
            >
              <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                <FlaskConical className="w-3.5 h-3.5" />
                自动结账演练
              </div>
              <p className="mt-1 text-[11px] text-fg-muted leading-snug">
                dry_run · 完整执行清车、加购、核价与选网关，零最终提交
              </p>
            </button>

            <button
              type="button"
              onClick={() => setMode('auto_buy')}
              className={`p-3 rounded-xl border text-left transition-colors cursor-pointer ${
                mode === 'auto_buy'
                  ? 'bg-surface-muted border-fg-secondary text-fg'
                  : 'bg-surface-subtle/50 border-border text-fg-secondary hover:bg-surface-subtle'
              }`}
            >
              <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
                <Zap className="w-3.5 h-3.5 text-[var(--amber-fg)]" />
                自动锁单抢购
              </div>
              <p className="mt-1 text-[11px] text-fg-muted leading-snug">
                auto_buy · 现货抢占浏览器最高优锁，余额秒付或锁单出账单
              </p>
            </button>
          </div>

          {/* ALWAYS-VISIBLE 100% Direct cart.php Probe Guarantee across ALL modes (watch_only, dry_run, auto_buy) */}
          <div className="mt-2.5 px-3.5 py-2.5 rounded-lg badge-emerald border flex items-start gap-2.5 text-xs">
            <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="leading-relaxed num-tabular">
              <strong>100% 购物车直连探针已锁定开启</strong>（当前模式：
              <code className="font-mono mx-1">{mode}</code>）：无论是「仅补货提醒」、「结账演练」还是「自动抢购」，系统一律通过{' '}
              <code className="font-mono">
                cart.php?a=add&amp;pid={pid}&amp;language=english
              </code>{' '}
              高频直连轮询，彻底绕过不展示隐藏款的公开价格页缓存。
            </div>
          </div>
        </div>

        {/* 2. Rule Status & Budget Hard Cap */}
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          <div>
            <label
              htmlFor="pid-rule-max-usd"
              className="block text-xs font-semibold text-fg mb-1.5"
            >
              单笔订单预算硬上限 (USD)
              {(mode === 'auto_buy' || mode === 'dry_run') && (
                <span className="text-[var(--crimson-fg)] ml-1">*</span>
              )}
            </label>
            <div className="relative">
              <span className="absolute left-3 top-1/2 -translate-y-1/2 text-xs text-fg-muted font-mono">
                $
              </span>
              <input
                id="pid-rule-max-usd"
                type="number"
                step="0.01"
                min="0"
                value={maxOrderUsd}
                onChange={(e) => setMaxOrderUsd(e.target.value)}
                placeholder="如 55.00"
                className="w-full h-9 pl-7 pr-3 rounded-lg bg-surface-subtle border border-border text-sm text-fg num-tabular"
              />
            </div>
            <p className="mt-1 text-[11px] text-fg-muted">
              首期应付或续费超出此金额 1 美分即硬阻断提交
            </p>
          </div>

          <div>
            <label className="block text-xs font-semibold text-fg mb-1.5">
              规则运行状态
            </label>
            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                onClick={() => setStatus('armed')}
                className={`h-9 px-3 rounded-lg border text-xs font-medium cursor-pointer ${
                  status === 'armed'
                    ? 'badge-emerald font-semibold'
                    : 'bg-surface-subtle border-border text-fg-muted'
                }`}
              >
                启用待命 (armed)
              </button>
              <button
                type="button"
                onClick={() => setStatus('paused')}
                className={`h-9 px-3 rounded-lg border text-xs font-medium cursor-pointer ${
                  status === 'paused'
                    ? 'bg-surface-muted border-fg-secondary text-fg font-semibold'
                    : 'bg-surface-subtle border-border text-fg-muted'
                }`}
              >
                暂停 (paused)
              </button>
            </div>
          </div>
        </div>

        {/* 3. Preferred Billing Cycles (Ordered Priority) */}
        <div>
          <div className="flex items-center justify-between mb-1.5">
            <label className="text-xs font-semibold text-fg">
              优先选用账期顺序 (点击按先后顺序择优匹配预算)
            </label>
            <span className="text-[11px] text-fg-muted num-tabular">
              已选 {preferredCycles.length} 项
            </span>
          </div>
          <div className="flex flex-wrap gap-2">
            {ALL_BILLING_CYCLES.map((cycle) => {
              const orderIdx = preferredCycles.indexOf(cycle);
              const selected = orderIdx !== -1;
              return (
                <button
                  key={cycle}
                  type="button"
                  onClick={() => toggleCycle(cycle)}
                  className={`inline-flex items-center gap-1.5 h-8 px-2.5 rounded-lg border text-xs font-medium transition-colors cursor-pointer num-tabular ${
                    selected
                      ? 'bg-surface-muted border-fg-secondary text-fg'
                      : 'bg-surface-subtle/50 border-border text-fg-muted hover:text-fg'
                  }`}
                >
                  {selected && (
                    <span className="w-4 h-4 rounded-full bg-accent text-accent-fg text-[10px] inline-flex items-center justify-center font-semibold">
                      {orderIdx + 1}
                    </span>
                  )}
                  {formatCycle(cycle)}
                </button>
              );
            })}
          </div>
        </div>

        {/* 4. Payment Policy & Expected Official Name */}
        <div className="space-y-3.5">
          <div>
            <label
              htmlFor="pid-rule-payment"
              className="block text-xs font-semibold text-fg mb-1.5"
            >
              结账扣款与锁单策略
            </label>
            <select
              id="pid-rule-payment"
              value={paymentPolicy}
              onChange={(e) =>
                setPaymentPolicy(e.target.value as typeof paymentPolicy)
              }
              className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
            >
              <option value="credit_or_manual">
                余额优先，不足自动降级锁单生成待付账单 (credit_or_manual · 推荐)
              </option>
              <option value="manual_invoice">
                仅生成待付账单锁单，跳过账户余额抵扣 (manual_invoice)
              </option>
              <option value="credit_only">
                仅限全额账户余额秒付，余额不足则中止 (credit_only)
              </option>
            </select>
          </div>

          <div>
            <label
              htmlFor="pid-rule-expected-name"
              className="block text-xs font-semibold text-fg mb-1.5"
            >
              可选期望官方商品标题校验（留空则自动采纳官方标题）
            </label>
            <input
              id="pid-rule-expected-name"
              type="text"
              value={expectedName}
              onChange={(e) => setExpectedName(e.target.value)}
              placeholder="留空免填；若填写则结账前额外核对商品名包含此文本"
              className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
            />
          </div>
        </div>

        {/* 5. Discovered WHMCS Config Options & Custom JSON */}
        {discoveredOptions.length > 0 && (
          <div className="p-3.5 rounded-xl bg-surface-subtle border border-border-subtle space-y-2.5">
            <div className="text-xs font-semibold text-fg">
              已探测到的官方配置下拉项 (configoption)
            </div>
            {discoveredOptions.map(([fieldName, choices]) => (
              <div key={fieldName}>
                <label className="block text-[11px] font-mono text-fg-secondary mb-1">
                  {fieldName}
                </label>
                <select
                  value={selectedOptions[fieldName] || ''}
                  onChange={(e) =>
                    setSelectedOptions((prev) => ({
                      ...prev,
                      [fieldName]: e.target.value,
                    }))
                  }
                  className="w-full h-8 px-2.5 rounded-md bg-surface border border-border text-xs text-fg"
                >
                  <option value="">默认首个可用项</option>
                  {Array.isArray(choices) &&
                    choices.map((ch, i) => {
                      const val = Array.isArray(ch) ? ch[0] : ch.value;
                      const lbl = Array.isArray(ch) ? ch[1] : ch.label;
                      return (
                        <option key={`${val}-${i}`} value={val}>
                          {lbl} ({val})
                        </option>
                      );
                    })}
                </select>
              </div>
            ))}
          </div>
        )}

        <div>
          <label
            htmlFor="pid-rule-custom-json"
            className="block text-xs font-semibold text-fg mb-1.5"
          >
            附加 WHMCS 自定义字段 JSON（可选，如 hostname / customfield）
          </label>
          <textarea
            id="pid-rule-custom-json"
            rows={2}
            value={customOptionsJson}
            onChange={(e) => setCustomOptionsJson(e.target.value)}
            placeholder='{"hostname": "dmit-lax.local"}'
            className="w-full p-2.5 rounded-lg bg-surface-subtle border border-border text-xs font-mono text-fg"
          />
        </div>

        {/* 6. Notification Channels */}
        <div>
          <label className="block text-xs font-semibold text-fg mb-2">
            命中与成交推送渠道
          </label>
          <div className="flex flex-wrap gap-2">
            {CHANNELS.map((ch) => {
              const active = channels.includes(ch.id);
              return (
                <button
                  key={ch.id}
                  type="button"
                  onClick={() => toggleChannel(ch.id)}
                  className={`h-8 px-3 rounded-lg border text-xs font-medium transition-colors cursor-pointer ${
                    active
                      ? 'bg-surface-muted border-fg-secondary text-fg'
                      : 'bg-surface-subtle/40 border-border text-fg-muted hover:text-fg'
                  }`}
                >
                  {ch.label}
                </button>
              );
            })}
          </div>
        </div>
      </form>
    </Drawer>
  );
}
