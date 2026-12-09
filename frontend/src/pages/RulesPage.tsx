import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  CheckCircle2,
  Edit3,
  Pause,
  Play,
  RotateCcw,
  Save,
  Sliders,
  Sparkles,
  Trash2,
  XCircle,
  Zap,
} from 'lucide-react';
import { api } from '@/api/client';
import type {
  SimulationCriteria,
  SimulationResponse,
  ValueRulePreset,
  ValueSnipeRule,
} from '@/api/types';
import { useGlobalActions } from '@/context/GlobalActionsContext';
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
  ALL_BILLING_CYCLES,
  cn,
  formatCycle,
  formatUsd,
} from '@/lib/utils';

const BUILTIN_PRESETS: Array<ValueRulePreset & { code: string; subtitle: string }> = [
  {
    code: 'lax_pro_god',
    name: '洛杉矶 CN2 GIA 特价神机',
    subtitle: '紧盯 MALIBU / WEE 等美西三网 GIA 传家宝放货与同级新品',
    scope: 'special_and_new',
    regions: ['LAX'],
    tiers: ['pro'],
    min_value_score: 85,
    max_annual_usd: '55.00',
    max_order_usd: '55.00',
    preferred_cycles: ['annually', 'biennially', 'semiannually', 'quarterly'],
    payment_policy: 'credit_or_manual',
    max_orders: 1,
  },
  {
    code: 'lax_eb_value',
    name: '洛杉矶 CMIN2 高性价比款',
    subtitle: '锁定 EB.WEE / CORONA 等大流量移动 CMIN2 回程特惠机型',
    scope: 'special_and_new',
    regions: ['LAX'],
    tiers: ['eb'],
    min_value_score: 82,
    max_annual_usd: '45.00',
    max_order_usd: '45.00',
    preferred_cycles: ['annually', 'biennially', 'semiannually', 'quarterly'],
    payment_policy: 'credit_or_manual',
    max_orders: 1,
  },
  {
    code: 'apac_pro_flash',
    name: '香港 / 东京 CN2 GIA 限量特价',
    subtitle: '捕捉 HKG / TYO Pro.TINY 等亚太低延迟精品闪购',
    scope: 'special_and_new',
    regions: ['HKG', 'TYO'],
    tiers: ['pro'],
    min_value_score: 82,
    max_annual_usd: '130.00',
    max_order_usd: '130.00',
    preferred_cycles: ['annually', 'biennially', 'semiannually', 'quarterly'],
    payment_policy: 'credit_or_manual',
    max_orders: 1,
  },
  {
    code: 'any_s_god',
    name: '全区 S 级传家宝神机捡漏',
    subtitle: '不限机房，仅在 GIA / CMIN2 出现 ≥90 分 S级骨折价时出手',
    scope: 'special_and_new',
    regions: [],
    tiers: ['pro', 'eb'],
    min_value_score: 90,
    max_annual_usd: '60.00',
    max_order_usd: '60.00',
    preferred_cycles: ['annually', 'biennially', 'semiannually', 'quarterly'],
    payment_policy: 'credit_or_manual',
    max_orders: 1,
  },
];

const REGIONS = ['LAX', 'HKG', 'TYO', 'SJC', 'OTHER'] as const;
const TIERS = [
  { id: 'pro', label: 'CN2 GIA (Pro)' },
  { id: 'eb', label: 'CMIN2 (EB)' },
  { id: 't1', label: 'Tier 1 (国际)' },
  { id: 'other', label: '其他线路' },
] as const;

const CHANNELS = [
  { id: 'telegram', label: 'Telegram' },
  { id: 'bark', label: 'Bark' },
  { id: 'webhook', label: 'Webhook' },
] as const;

export function RulesPage() {
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const { pushToast } = useToast();
  const { openPidRuleDrawer } = useGlobalActions();

  const valueRulesQuery = useQuery({
    queryKey: ['value-rules'],
    queryFn: api.getValueRules,
  });

  const pidRulesQuery = useQuery({
    queryKey: ['pid-rules'],
    queryFn: api.getPidRules,
  });

  // Merge backend presets with rich display metadata
  const presets = useMemo(() => {
    const serverPresets = valueRulesQuery.data?.presets || [];
    return BUILTIN_PRESETS.map((bp) => {
      const found = serverPresets.find(
        (sp) => (sp.code || sp.preset_code) === bp.code,
      );
      return found ? { ...bp, ...found, code: bp.code, subtitle: bp.subtitle } : bp;
    });
  }, [valueRulesQuery.data?.presets]);

  // Rule Builder Form State
  const [editingRuleId, setEditingRuleId] = useState<number | null>(null);
  const [editingVersion, setEditingVersion] = useState<number | undefined>(undefined);
  const [presetCode, setPresetCode] = useState<string | null>('lax_pro_god');
  const [name, setName] = useState('洛杉矶 CN2 GIA 特价神机');
  const [scope, setScope] = useState<'special_and_new' | 'new_only' | 'all_catalog'>(
    'special_and_new',
  );
  const [action, setAction] = useState<'notify_only' | 'dry_run' | 'auto_buy'>('auto_buy');
  const [regions, setRegions] = useState<string[]>(['LAX']);
  const [tiers, setTiers] = useState<string[]>(['pro']);
  const [minCpu, setMinCpu] = useState<string>('0');
  const [minRam, setMinRam] = useState<string>('0');
  const [minDisk, setMinDisk] = useState<string>('0');
  const [minTraffic, setMinTraffic] = useState<string>('0');
  const [minScore, setMinScore] = useState<number>(85);
  const [maxAnnualUsd, setMaxAnnualUsd] = useState<string>('55.00');
  const [maxOrderUsd, setMaxOrderUsd] = useState<string>('55.00');
  const [preferredCycles, setPreferredCycles] = useState<string[]>([
    'annually',
    'biennially',
    'semiannually',
    'quarterly',
  ]);
  const [includeKeyword, setIncludeKeyword] = useState<string>('');
  const [excludeKeyword, setExcludeKeyword] = useState<string>('');
  const [paymentPolicy, setPaymentPolicy] = useState<
    'credit_or_manual' | 'manual_invoice' | 'credit_only'
  >('credit_or_manual');
  const [maxOrders, setMaxOrders] = useState<string>('1');
  const [channels, setChannels] = useState<string[]>(['telegram', 'bark', 'webhook']);

  const [applyingPreset, setApplyingPreset] = useState<string | null>(null);
  const [savingRule, setSavingRule] = useState(false);

  // Live Simulation State
  const [simResult, setSimResult] = useState<SimulationResponse | null>(null);
  const [simLoading, setSimLoading] = useState(false);
  const [simError, setSimError] = useState<string | null>(null);

  const currentCriteria = useMemo<SimulationCriteria>(
    () => ({
      name,
      scope,
      regions,
      tiers,
      include_keyword: includeKeyword.trim() || undefined,
      exclude_keyword: excludeKeyword.trim() || undefined,
      min_cpu: Number(minCpu) || 0,
      min_ram_gb: Number(minRam) || 0,
      min_disk_gb: Number(minDisk) || 0,
      min_traffic_gb: Number(minTraffic) || 0,
      min_value_score: minScore,
      max_annual_usd: maxAnnualUsd.trim() || null,
      max_order_usd: maxOrderUsd.trim() || null,
      preferred_cycles: preferredCycles,
    }),
    [
      name,
      scope,
      regions,
      tiers,
      includeKeyword,
      excludeKeyword,
      minCpu,
      minRam,
      minDisk,
      minTraffic,
      minScore,
      maxAnnualUsd,
      maxOrderUsd,
      preferredCycles,
    ],
  );

  const runSimulation = useCallback(async (criteria: SimulationCriteria) => {
    setSimLoading(true);
    setSimError(null);
    try {
      const res = await api.simulateValueRule(criteria);
      setSimResult(res);
    } catch (err) {
      setSimError(err instanceof Error ? err.message : '模拟评估请求失败');
    } finally {
      setSimLoading(false);
    }
  }, []);

  // Auto-run debounced simulation whenever builder criteria change
  useEffect(() => {
    const timer = window.setTimeout(() => {
      void runSimulation(currentCriteria);
    }, 320);
    return () => window.clearTimeout(timer);
  }, [currentCriteria, runSimulation]);

  const loadPresetIntoBuilder = (p: (typeof presets)[number]) => {
    setEditingRuleId(null);
    setEditingVersion(undefined);
    setPresetCode(p.code);
    setName(p.name);
    setScope(p.scope || 'special_and_new');
    setRegions(p.regions || []);
    setTiers(p.tiers || []);
    setMinCpu(String(p.min_cpu ?? 0));
    setMinRam(String(p.min_ram_gb ?? 0));
    setMinDisk(String(p.min_disk_gb ?? 0));
    setMinTraffic(String(p.min_traffic_gb ?? 0));
    setMinScore(p.min_value_score);
    setMaxAnnualUsd(String(p.max_annual_usd || '55.00'));
    setMaxOrderUsd(String(p.max_order_usd || '55.00'));
    setPreferredCycles(
      p.preferred_cycles || ['annually', 'biennially', 'semiannually', 'quarterly'],
    );
    setIncludeKeyword('');
    setExcludeKeyword('');
    setPaymentPolicy(p.payment_policy || 'credit_or_manual');
    setMaxOrders(String(p.max_orders ?? 1));
  };

  const loadRuleIntoBuilder = (r: ValueSnipeRule) => {
    setEditingRuleId(r.id);
    setEditingVersion(r.version);
    setPresetCode(r.preset_code);
    setName(r.name);
    setScope(r.scope);
    setAction(r.action);
    setRegions(r.regions);
    setTiers(r.tiers);
    setMinCpu(String(r.min_cpu));
    setMinRam(String(r.min_ram_gb));
    setMinDisk(String(r.min_disk_gb));
    setMinTraffic(String(r.min_traffic_gb));
    setMinScore(r.min_value_score);
    setMaxAnnualUsd(r.max_annual_usd || '');
    setMaxOrderUsd(r.max_order_usd || '');
    setPreferredCycles(r.preferred_cycles);
    setIncludeKeyword(r.include_keyword || '');
    setExcludeKeyword(r.exclude_keyword || '');
    setPaymentPolicy(r.payment_policy);
    setMaxOrders(String(r.max_orders));
    setChannels(r.channels);
    window.scrollTo({ top: 320, behavior: 'smooth' });
  };

  const handleQuickApplyPreset = async (
    p: (typeof presets)[number],
    presetAction: 'notify_only' | 'auto_buy',
  ) => {
    setApplyingPreset(`${p.code}-${presetAction}`);
    try {
      await api.createValueRule({
        name: p.name,
        preset_code: p.code,
        scope: p.scope || 'special_and_new',
        action: presetAction,
        status: 'armed',
        regions: p.regions,
        tiers: p.tiers,
        min_cpu: p.min_cpu ?? 0,
        min_ram_gb: p.min_ram_gb ?? 0,
        min_disk_gb: p.min_disk_gb ?? 0,
        min_traffic_gb: p.min_traffic_gb ?? 0,
        min_value_score: p.min_value_score,
        max_annual_usd: p.max_annual_usd,
        max_order_usd: p.max_order_usd,
        preferred_cycles:
          p.preferred_cycles || ['annually', 'biennially', 'semiannually', 'quarterly'],
        payment_policy: p.payment_policy || 'credit_or_manual',
        max_orders: p.max_orders ?? 1,
        channels: ['telegram', 'bark', 'webhook'],
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['value-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['products'] }),
      ]);
      pushToast({
        tone: 'success',
        title: `已激活神机预设「${p.name}」`,
        description:
          presetAction === 'auto_buy'
            ? '已纳入直抢队列，关联特殊种子 PID 已自动进入 cart.php 直连轮询'
            : '已开启高性价比补货与新品强提醒',
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '应用神机预设失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    } finally {
      setApplyingPreset(null);
    }
  };

  const handleSaveBuilder = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim()) {
      pushToast({ tone: 'warning', title: '请输入规则名称' });
      return;
    }
    if (preferredCycles.length === 0) {
      pushToast({ tone: 'warning', title: '请至少选择一个允许账期' });
      return;
    }

    const payload: Record<string, unknown> = {
      name: name.trim(),
      preset_code: presetCode,
      scope,
      action,
      status: 'armed',
      regions,
      tiers,
      include_keyword: includeKeyword.trim() || null,
      exclude_keyword: excludeKeyword.trim() || null,
      min_cpu: Number(minCpu) || 0,
      min_ram_gb: Number(minRam) || 0,
      min_disk_gb: Number(minDisk) || 0,
      min_traffic_gb: Number(minTraffic) || 0,
      min_value_score: minScore,
      max_annual_usd: maxAnnualUsd.trim() ? Number(maxAnnualUsd).toFixed(2) : null,
      max_order_usd: maxOrderUsd.trim() ? Number(maxOrderUsd).toFixed(2) : null,
      preferred_cycles: preferredCycles,
      payment_policy: paymentPolicy,
      max_orders: Math.max(1, Number(maxOrders) || 1),
      channels,
    };
    if (editingVersion !== undefined) {
      payload.version = editingVersion;
    }

    setSavingRule(true);
    try {
      if (editingRuleId) {
        await api.updateValueRule(editingRuleId, payload);
        pushToast({ tone: 'success', title: `规则「${name}」已更新并进入待命` });
      } else {
        await api.createValueRule(payload);
        pushToast({ tone: 'success', title: `规则「${name}」已创建并激活` });
      }
      setEditingRuleId(null);
      setEditingVersion(undefined);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['value-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['products'] }),
      ]);
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '保存性价比规则失败',
        description: err instanceof Error ? err.message : '请检查规则字段',
      });
    } finally {
      setSavingRule(false);
    }
  };

  const handleToggleValueRuleStatus = async (rule: ValueSnipeRule) => {
    const nextStatus = rule.status === 'armed' ? 'paused' : 'armed';
    try {
      await api.updateValueRule(rule.id, {
        status: nextStatus,
        ...(rule.version !== undefined ? { version: rule.version } : {}),
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['value-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
      ]);
      pushToast({
        tone: 'success',
        title:
          nextStatus === 'armed'
            ? `规则「${rule.name}」已恢复待命`
            : `规则「${rule.name}」已暂停`,
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '切换规则状态失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    }
  };

  const handleDeleteValueRule = async (rule: ValueSnipeRule) => {
    const ok = await confirm({
      title: `删除性价比规则「${rule.name}」？`,
      description: '删除后该条件规则将不再对补货特殊款与新发现套餐触发通知或自动抢购。',
      confirmText: '确认删除规则',
      tone: 'danger',
    });
    if (!ok) return;

    try {
      await api.deleteValueRule(rule.id);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['value-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
      ]);
      pushToast({ tone: 'success', title: `已删除规则「${rule.name}」` });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '删除失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    }
  };

  const handleDeletePidRule = async (id: number, pid: number) => {
    const ok = await confirm({
      title: `删除 PID #${pid} 的单品规则？`,
      description: '删除后该单品专属监控规则将立即移除。',
      confirmText: '确认删除',
      tone: 'danger',
    });
    if (!ok) return;

    try {
      await api.deletePidRule(id);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['pid-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['products'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
      ]);
      pushToast({ tone: 'success', title: `已移除 PID #${pid} 单品规则` });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '删除单品规则失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    }
  };

  const toggleItem = (arr: string[], item: string, setter: (v: string[]) => void) => {
    setter(arr.includes(item) ? arr.filter((x) => x !== item) : [...arr, item]);
  };

  const valueRules = valueRulesQuery.data?.items || [];
  const pidRules = pidRulesQuery.data?.items || [];

  return (
    <div className="space-y-6">
      {/* Header */}
      <div>
        <h1 className="text-lg font-semibold text-fg leading-tight">
          高性价比直抢规则中心
        </h1>
        <p className="text-xs text-fg-muted mt-0.5">
          免填英文商品名，按机房、CN2 GIA / CMIN2 线路、年化上限与评分组合拦截历史传家宝补货与全新特价上架（自动联动种子特殊 PID 直连探测）
        </p>
      </div>

      {/* 1. 4 God-Machine Preset Cards */}
      <section className="space-y-2.5">
        <h2 className="text-sm font-semibold text-fg flex items-center gap-1.5">
          <Sparkles className="w-4 h-4 text-[var(--amber-fg)]" />
          精选神机一键预设
        </h2>
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
          {presets.map((p) => (
            <div
              key={p.code}
              className="rounded-xl bg-surface border border-border p-4 flex flex-col justify-between gap-3"
            >
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-1.5 flex-wrap">
                  <div className="flex items-center gap-1">
                    {p.regions.length === 0 ? (
                      <Badge tone="neutral">全地区</Badge>
                    ) : (
                      p.regions.map((reg) => (
                        <Badge key={reg} tone="neutral">
                          {reg}
                        </Badge>
                      ))
                    )}
                    {p.tiers.map((t) => (
                      <LineTierBadge key={t} tier={t} />
                    ))}
                  </div>
                  <Badge
                    tone={p.min_value_score >= 88 ? 'amber' : 'neutral'}
                    className="num-tabular"
                  >
                    ≥{p.min_value_score}分
                  </Badge>
                </div>

                <h3 className="text-sm font-semibold text-fg">{p.name}</h3>
                <p className="text-xs text-fg-muted leading-relaxed">{p.subtitle}</p>

                <div className="text-xs text-fg-secondary num-tabular pt-1">
                  年付上限 <strong>${p.max_annual_usd}</strong> · 单笔上限{' '}
                  <strong>${p.max_order_usd}</strong> · 限购 {p.max_orders ?? 1} 台
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-1.5 pt-2.5 border-t border-border-subtle">
                <Button
                  type="button"
                  variant="primary"
                  size="xs"
                  loading={applyingPreset === `${p.code}-auto_buy`}
                  onClick={() => handleQuickApplyPreset(p, 'auto_buy')}
                >
                  <Zap className="w-3.5 h-3.5" />
                  一键直抢
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  size="xs"
                  loading={applyingPreset === `${p.code}-notify_only`}
                  onClick={() => handleQuickApplyPreset(p, 'notify_only')}
                >
                  仅开提醒
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  onClick={() => loadPresetIntoBuilder(p)}
                >
                  载入模拟
                </Button>
              </div>
            </div>
          ))}
        </div>
      </section>

      {/* 2. Active Dual-Track Rules Overview */}
      <section className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-sm font-semibold text-fg">
            当前已配置规则（性价比条件规则 {valueRules.length} 条 · 单 PID 精确规则 {pidRules.length} 条）
          </h2>
        </div>

        {valueRulesQuery.isLoading ? (
          <Skeleton className="h-24 w-full rounded-xl" />
        ) : valueRules.length === 0 && pidRules.length === 0 ? (
          <div className="p-5 rounded-xl bg-surface border border-border text-xs text-fg-muted">
            尚未启用任何抢购或提醒规则。可点击上方 4 张神机预设一键开启，或使用下方多维构建器自定义创建。
          </div>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            {valueRules.map((r) => (
              <div
                key={`vr-${r.id}`}
                className="p-3.5 rounded-xl bg-surface border border-border flex flex-col justify-between gap-2.5"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <Badge
                        tone={
                          r.status === 'armed'
                            ? 'emerald'
                            : r.status === 'matched'
                              ? 'amber'
                              : 'neutral'
                        }
                      >
                        {r.status === 'armed'
                          ? '待命盯盘'
                          : r.status === 'matched'
                            ? '已成交停火'
                            : '已暂停'}
                      </Badge>
                      <Badge
                        tone={r.action === 'auto_buy' ? 'amber' : 'neutral'}
                      >
                        {r.action === 'auto_buy'
                          ? '自动锁单'
                          : r.action === 'dry_run'
                            ? '结账演练'
                            : '仅强提醒'}
                      </Badge>
                      <span className="text-xs text-fg-muted num-tabular">
                        成交 {r.matched_orders_count}/{r.max_orders} 台
                      </span>
                    </div>
                    <h3 className="mt-1.5 text-sm font-semibold text-fg truncate">
                      {r.name}
                    </h3>
                  </div>

                  <div className="flex items-center gap-1 shrink-0">
                    <Button
                      type="button"
                      variant="ghost"
                      size="xs"
                      onClick={() => loadRuleIntoBuilder(r)}
                      title="载入下方构建器编辑"
                    >
                      <Edit3 className="w-3.5 h-3.5" />
                    </Button>
                    <Button
                      type="button"
                      variant="outline"
                      size="xs"
                      onClick={() => handleToggleValueRuleStatus(r)}
                    >
                      {r.status === 'armed' ? (
                        <>
                          <Pause className="w-3.5 h-3.5" />
                          暂停
                        </>
                      ) : (
                        <>
                          {r.status === 'matched' ? (
                            <RotateCcw className="w-3.5 h-3.5" />
                          ) : (
                            <Play className="w-3.5 h-3.5" />
                          )}
                          启用
                        </>
                      )}
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="xs"
                      onClick={() => handleDeleteValueRule(r)}
                      title="删除规则"
                    >
                      <Trash2 className="w-3.5 h-3.5 text-[var(--crimson-fg)]" />
                    </Button>
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-1.5 text-xs text-fg-secondary num-tabular">
                  <span>地区: {r.regions.length ? r.regions.join('/') : '全区'}</span>
                  <span>·</span>
                  <span>线路: {r.tiers.length ? r.tiers.join('/').toUpperCase() : '不限'}</span>
                  <span>·</span>
                  <span>≥{r.min_value_score}分</span>
                  {r.max_annual_usd && (
                    <>
                      <span>·</span>
                      <span>年付 ≤${r.max_annual_usd}</span>
                    </>
                  )}
                  {r.max_order_usd && (
                    <>
                      <span>·</span>
                      <span>单笔 ≤${r.max_order_usd}</span>
                    </>
                  )}
                </div>
              </div>
            ))}

            {pidRules.map((pr) => (
              <div
                key={`pr-${pr.id}`}
                className="p-3.5 rounded-xl bg-surface border border-border flex items-center justify-between gap-3"
              >
                <div className="min-w-0 space-y-1">
                  <div className="flex items-center gap-1.5 flex-wrap">
                    <span className="px-1.5 py-0.5 text-[11px] font-mono font-semibold rounded bg-surface-subtle border border-border text-fg num-tabular">
                      单品 PID #{pr.pid}
                    </span>
                    <Badge
                      tone={
                        pr.status === 'needs_review'
                          ? 'crimson'
                          : pr.status === 'armed'
                            ? 'emerald'
                            : 'neutral'
                      }
                    >
                      {pr.status}
                    </Badge>
                    <Badge tone={pr.mode === 'auto_buy' ? 'amber' : 'neutral'}>
                      {pr.mode}
                    </Badge>
                  </div>
                  <div className="text-xs text-fg-secondary num-tabular">
                    100% cart.php 直连 · 预算上限 {formatUsd(pr.max_order_usd)} · 优先{' '}
                    {pr.preferred_cycles.map(formatCycle).join(' > ')}
                  </div>
                </div>

                <div className="flex items-center gap-1 shrink-0">
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    onClick={() =>
                      openPidRuleDrawer({
                        pid: pr.pid,
                        existingRule: pr,
                        initialMode: pr.mode,
                      })
                    }
                  >
                    编辑
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="xs"
                    onClick={() => handleDeletePidRule(pr.id, pr.pid)}
                  >
                    <Trash2 className="w-3.5 h-3.5 text-[var(--crimson-fg)]" />
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {/* 3. Visual Multi-Dimensional Rule Builder */}
      <section className="rounded-xl bg-surface border border-border p-4 sm:p-5 space-y-5">
        <div className="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-border-subtle">
          <div className="flex items-center gap-2">
            <Sliders className="w-4 h-4 text-fg" />
            <h2 className="text-sm font-semibold text-fg">
              {editingRuleId
                ? `编辑性价比规则 #${editingRuleId}`
                : '可视化多维条件规则构建器'}
            </h2>
          </div>
          {editingRuleId && (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              onClick={() => {
                setEditingRuleId(null);
                setEditingVersion(undefined);
              }}
            >
              取消编辑，切换为新建
            </Button>
          )}
        </div>

        <form onSubmit={handleSaveBuilder} className="space-y-4">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3.5">
            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                规则名称
              </label>
              <input
                type="text"
                value={name}
                onChange={(e) => {
                  setName(e.target.value);
                  setPresetCode(null);
                }}
                placeholder="如：美西 GIA 55刀以内直抢"
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
              />
            </div>

            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                监控覆盖范围 (Scope)
              </label>
              <select
                value={scope}
                onChange={(e) => setScope(e.target.value as typeof scope)}
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
              >
                <option value="special_and_new">
                  历史特殊款补货 + 未上新发现款 (自动直连轮询种子库)
                </option>
                <option value="new_only">仅首次发现的全新 PID (new_only)</option>
                <option value="all_catalog">全量商品目录含常规正价款 (all_catalog)</option>
              </select>
            </div>

            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                命中执行动作 (Action)
              </label>
              <select
                value={action}
                onChange={(e) => setAction(e.target.value as typeof action)}
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
              >
                <option value="auto_buy">自动锁单抢购 (auto_buy)</option>
                <option value="dry_run">自动结账演练 · 零真实提交 (dry_run)</option>
                <option value="notify_only">仅推送多渠道强提醒 (notify_only)</option>
              </select>
            </div>
          </div>

          {/* Regions & Line Tiers Multi-Select Capsules */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <div className="flex items-center justify-between mb-1.5">
                <label className="text-xs font-semibold text-fg">
                  目标机房地区（不选代表全地区不限）
                </label>
                {regions.length > 0 && (
                  <button
                    type="button"
                    onClick={() => setRegions([])}
                    className="text-[11px] text-fg-muted hover:text-fg cursor-pointer"
                  >
                    清空不限
                  </button>
                )}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {REGIONS.map((reg) => {
                  const active = regions.includes(reg);
                  return (
                    <button
                      key={reg}
                      type="button"
                      onClick={() => {
                        setPresetCode(null);
                        toggleItem(regions, reg, setRegions);
                      }}
                      className={cn(
                        'h-8 px-3 rounded-lg border text-xs font-medium transition-colors cursor-pointer',
                        active
                          ? 'bg-surface-muted border-fg-secondary text-fg font-semibold'
                          : 'bg-surface-subtle/50 border-border text-fg-muted hover:text-fg',
                      )}
                    >
                      {reg}
                    </button>
                  );
                })}
              </div>
            </div>

            <div>
              <div className="flex items-center justify-between mb-1.5">
                <label className="text-xs font-semibold text-fg">
                  目标回程线路等级（不选代表全线路）
                </label>
                {tiers.length > 0 && (
                  <button
                    type="button"
                    onClick={() => setTiers([])}
                    className="text-[11px] text-fg-muted hover:text-fg cursor-pointer"
                  >
                    清空不限
                  </button>
                )}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {TIERS.map((t) => {
                  const active = tiers.includes(t.id);
                  return (
                    <button
                      key={t.id}
                      type="button"
                      onClick={() => {
                        setPresetCode(null);
                        toggleItem(tiers, t.id, setTiers);
                      }}
                      className={cn(
                        'h-8 px-3 rounded-lg border text-xs font-medium transition-colors cursor-pointer',
                        active
                          ? t.id === 'pro'
                            ? 'badge-indigo font-semibold'
                            : t.id === 'eb'
                              ? 'badge-teal font-semibold'
                              : 'bg-surface-muted border-fg-secondary text-fg font-semibold'
                          : 'bg-surface-subtle/50 border-border text-fg-muted hover:text-fg',
                      )}
                    >
                      {t.label}
                    </button>
                  );
                })}
              </div>
            </div>
          </div>

          {/* Score Slider + Price Caps */}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4 pt-1">
            <div>
              <div className="flex items-center justify-between mb-1.5">
                <label className="text-xs font-semibold text-fg">
                  最低性价比评分门槛 (0~100)
                </label>
                <Badge
                  tone={minScore >= 88 ? 'amber' : 'neutral'}
                  className="num-tabular font-semibold"
                >
                  ≥ {minScore} 分 ({minScore >= 88 ? 'S级神机' : minScore >= 75 ? 'A级超值' : minScore >= 60 ? 'B级均衡' : '常规'})
                </Badge>
              </div>
              <input
                type="range"
                min={0}
                max={98}
                value={minScore}
                onChange={(e) => {
                  setPresetCode(null);
                  setMinScore(Number(e.target.value));
                }}
                className="w-full accent-emerald-600 cursor-pointer"
              />
              <div className="flex justify-between text-[10px] text-fg-muted num-tabular mt-0.5">
                <span>0 不限</span>
                <span>60 B级</span>
                <span>75 A级</span>
                <span>88 S级神机</span>
              </div>
            </div>

            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                最高等效折算年付上限 (USD / 年)
              </label>
              <input
                type="number"
                step="0.01"
                min="0"
                value={maxAnnualUsd}
                onChange={(e) => setMaxAnnualUsd(e.target.value)}
                placeholder="如 55.00"
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
              />
            </div>

            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                最高单笔结账实付上限 (USD / 单)
              </label>
              <input
                type="number"
                step="0.01"
                min="0"
                value={maxOrderUsd}
                onChange={(e) => setMaxOrderUsd(e.target.value)}
                placeholder="如 55.00（两年付特惠可适当放宽）"
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
              />
            </div>
          </div>

          {/* Hardware Minimums */}
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div>
              <label className="block text-[11px] font-medium text-fg-secondary mb-1">
                最低 vCPU (核)
              </label>
              <input
                type="number"
                step="0.5"
                min="0"
                value={minCpu}
                onChange={(e) => setMinCpu(e.target.value)}
                className="w-full h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
              />
            </div>
            <div>
              <label className="block text-[11px] font-medium text-fg-secondary mb-1">
                最低内存 (GB)
              </label>
              <input
                type="number"
                step="0.25"
                min="0"
                value={minRam}
                onChange={(e) => setMinRam(e.target.value)}
                className="w-full h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
              />
            </div>
            <div>
              <label className="block text-[11px] font-medium text-fg-secondary mb-1">
                最低 SSD 硬盘 (GB)
              </label>
              <input
                type="number"
                step="1"
                min="0"
                value={minDisk}
                onChange={(e) => setMinDisk(e.target.value)}
                className="w-full h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
              />
            </div>
            <div>
              <label className="block text-[11px] font-medium text-fg-secondary mb-1">
                最低月流量 (GB)
              </label>
              <input
                type="number"
                step="50"
                min="0"
                value={minTraffic}
                onChange={(e) => setMinTraffic(e.target.value)}
                className="w-full h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
              />
            </div>
          </div>

          {/* Preferred Cycles + Keywords */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                允许账期优先级顺序
              </label>
              <div className="flex flex-wrap gap-1.5">
                {ALL_BILLING_CYCLES.map((cycle) => {
                  const idx = preferredCycles.indexOf(cycle);
                  const active = idx !== -1;
                  return (
                    <button
                      key={cycle}
                      type="button"
                      onClick={() => toggleItem(preferredCycles, cycle, setPreferredCycles)}
                      className={cn(
                        'inline-flex items-center gap-1 h-8 px-2.5 rounded-lg border text-xs font-medium cursor-pointer num-tabular',
                        active
                          ? 'bg-surface-muted border-fg-secondary text-fg'
                          : 'bg-surface-subtle/50 border-border text-fg-muted hover:text-fg',
                      )}
                    >
                      {active && (
                        <span className="w-4 h-4 rounded-full bg-accent text-accent-fg text-[10px] inline-flex items-center justify-center font-semibold">
                          {idx + 1}
                        </span>
                      )}
                      {formatCycle(cycle)}
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="block text-xs font-semibold text-fg mb-1.5">
                  包含关键词 (可选)
                </label>
                <input
                  type="text"
                  value={includeKeyword}
                  onChange={(e) => setIncludeKeyword(e.target.value)}
                  placeholder="留空无需填写"
                  className="w-full h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
                />
              </div>
              <div>
                <label className="block text-xs font-semibold text-fg mb-1.5">
                  排除关键词 (可选)
                </label>
                <input
                  type="text"
                  value={excludeKeyword}
                  onChange={(e) => setExcludeKeyword(e.target.value)}
                  placeholder="如 Lite / Eyeball"
                  className="w-full h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
                />
              </div>
            </div>
          </div>

          {/* Payment Policy, Max Orders Ceiling, Channels & Submit */}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3.5 pt-2 border-t border-border-subtle">
            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                扣款与锁单策略
              </label>
              <select
                value={paymentPolicy}
                onChange={(e) =>
                  setPaymentPolicy(e.target.value as typeof paymentPolicy)
                }
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
              >
                <option value="credit_or_manual">
                  余额优先，不足自动锁单待付 (credit_or_manual)
                </option>
                <option value="manual_invoice">
                  仅锁单生成待付账单 (manual_invoice)
                </option>
                <option value="credit_only">仅全额余额抵扣 (credit_only)</option>
              </select>
            </div>

            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                防重购成交台数上限 (max_orders)
              </label>
              <input
                type="number"
                min={1}
                max={20}
                value={maxOrders}
                onChange={(e) => setMaxOrders(e.target.value)}
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
              />
            </div>

            <div>
              <label className="block text-xs font-semibold text-fg mb-1.5">
                推送渠道
              </label>
              <div className="flex flex-wrap gap-1.5">
                {CHANNELS.map((ch) => {
                  const active = channels.includes(ch.id);
                  return (
                    <button
                      key={ch.id}
                      type="button"
                      onClick={() => toggleItem(channels, ch.id, setChannels)}
                      className={cn(
                        'h-9 px-3 rounded-lg border text-xs font-medium cursor-pointer',
                        active
                          ? 'bg-surface-muted border-fg-secondary text-fg font-semibold'
                          : 'bg-surface-subtle/50 border-border text-fg-muted',
                      )}
                    >
                      {ch.label}
                    </button>
                  );
                })}
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-end gap-2.5 pt-2">
            <Button
              type="button"
              variant="outline"
              size="md"
              loading={simLoading}
              onClick={() => runSimulation(currentCriteria)}
            >
              立即重新模拟评估
            </Button>
            <Button
              type="submit"
              variant="primary"
              size="md"
              loading={savingRule}
            >
              <Save className="w-4 h-4" />
              {editingRuleId ? '保存修改并重新待命' : '保存并启用直抢规则'}
            </Button>
          </div>
        </form>
      </section>

      {/* 4. Two-Column Live Simulation Preview Panel */}
      <section className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold text-fg">
              双栏实时离线模拟预览 (Live Simulation)
            </h2>
            <p className="text-xs text-fg-muted">
              基于当前构建器参数对库内全部种子特殊款与已探测机型进行确定性评估（零外网请求）
            </p>
          </div>
          {simResult && (
            <Badge tone="neutral" className="num-tabular">
              评估耗时 {simResult.elapsed_ms} ms · 命中 {simResult.matched.length} 款
            </Badge>
          )}
        </div>

        {simError && (
          <div className="p-3 rounded-lg badge-crimson text-xs">{simError}</div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          {/* Left Column: Matched Candidates */}
          <div className="rounded-xl bg-surface border border-border overflow-hidden flex flex-col">
            <div className="px-4 py-3 bg-surface-subtle border-b border-border flex items-center justify-between">
              <span className="text-xs font-semibold text-fg flex items-center gap-1.5">
                <CheckCircle2 className="w-4 h-4 text-[var(--emerald-fg)]" />
                当前条件命中候选机型
              </span>
              <span className="text-xs text-fg-muted num-tabular">
                {simResult?.matched.length ?? 0} 款
              </span>
            </div>

            <div className="p-3 space-y-2.5 max-h-[420px] overflow-y-auto flex-1">
              {simLoading && !simResult ? (
                <Skeleton className="h-24 w-full" />
              ) : !simResult || simResult.matched.length === 0 ? (
                <div className="py-8 text-center text-xs text-fg-muted">
                  当前参数下暂无库内机型直接命中（可尝试放宽年付上限或评分门槛）。
                </div>
              ) : (
                simResult.matched.map((m) => (
                  <div
                    key={m.pid}
                    className="p-3 rounded-lg bg-surface-subtle/60 border border-border-subtle space-y-1.5"
                  >
                    <div className="flex items-center justify-between gap-2 flex-wrap">
                      <div className="flex items-center gap-1.5">
                        <span className="font-mono text-xs font-semibold text-fg num-tabular">
                          PID #{m.pid}
                        </span>
                        <span className="text-xs font-semibold text-fg">{m.name}</span>
                      </div>
                      <div className="flex items-center gap-1.5">
                        {m.line_tier && <LineTierBadge tier={m.line_tier} />}
                        <GradeBadge
                          score={m.value_score}
                          grade={m.value_grade}
                          compact
                        />
                        {m.stock_status && <StockBadge status={m.stock_status} />}
                      </div>
                    </div>
                    <div className="text-xs text-fg-secondary num-tabular">
                      采用账期:{' '}
                      <strong>
                        {formatCycle(m.selected_cycle || m.best_cycle)}
                      </strong>{' '}
                      · 实付 <strong>{formatUsd(m.order_usd ?? m.annual_usd ?? m.min_annual_usd)}</strong>{' '}
                      · 折算年价{' '}
                      <strong>{formatUsd(m.annual_usd ?? m.min_annual_usd)}</strong>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>

          {/* Right Column: Rejected Samples with Explicit Reasons */}
          <div className="rounded-xl bg-surface border border-border overflow-hidden flex flex-col">
            <div className="px-4 py-3 bg-surface-subtle border-b border-border flex items-center justify-between">
              <span className="text-xs font-semibold text-fg flex items-center gap-1.5">
                <XCircle className="w-4 h-4 text-fg-muted" />
                未达标淘汰机型与诊断原因
              </span>
              <span className="text-xs text-fg-muted num-tabular">
                {simResult?.rejected_samples.length ?? 0} 条样本
              </span>
            </div>

            <div className="p-3 space-y-2.5 max-h-[420px] overflow-y-auto flex-1">
              {simLoading && !simResult ? (
                <Skeleton className="h-24 w-full" />
              ) : !simResult || simResult.rejected_samples.length === 0 ? (
                <div className="py-8 text-center text-xs text-fg-muted">
                  暂无淘汰样本记录
                </div>
              ) : (
                simResult.rejected_samples.map((rej) => (
                  <div
                    key={rej.pid}
                    className="p-3 rounded-lg bg-surface-subtle/40 border border-border-subtle space-y-1.5"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-medium text-fg num-tabular">
                        <span className="font-mono font-semibold">PID #{rej.pid}</span> ·{' '}
                        {rej.name}
                      </span>
                      {rej.value_score !== undefined && rej.value_score !== null && (
                        <span className="text-[11px] text-fg-muted num-tabular">
                          {rej.value_score}分 · 年化 {formatUsd(rej.min_annual_usd)}
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {(rej.reasons || []).map((reason, idx) => (
                        <span
                          key={idx}
                          className="px-2 py-0.5 rounded bg-surface border border-border text-[11px] text-fg-secondary num-tabular"
                        >
                          {reason}
                        </span>
                      ))}
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      </section>
    </div>
  );
}
