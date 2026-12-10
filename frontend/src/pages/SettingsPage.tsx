import React, { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Download,
  KeyRound,
  Monitor,
  Pause,
  Play,
  RefreshCw,
  Save,
  Send,
  ShieldCheck,
  Upload,
} from 'lucide-react';
import { api } from '@/api/client';
import type { SettingEntry } from '@/api/types';
import { useGlobalActions } from '@/context/GlobalActionsContext';
import { DEFAULT_NOVNC_PATH } from '@/components/modals/NoVncModal';
import {
  Badge,
  Button,
  HealthBadge,
  Skeleton,
  Switch,
} from '@/components/ui/Primitives';
import { useConfirm } from '@/components/ui/ConfirmDialog';
import { useToast } from '@/components/ui/Toast';
import { formatDateTime, formatUsd } from '@/lib/utils';

interface FieldDef {
  key: string;
  label: string;
  description: string;
  type: 'number' | 'boolean' | 'text' | 'select' | 'secret';
  min?: number;
  options?: Array<{ value: string; label: string }>;
  defaultValue: string | number | boolean;
  onlyIfPresent?: boolean;
}

const SCHEDULER_FIELDS: FieldDef[] = [
  {
    key: 'SNIPE_POLL_SECONDS',
    label: '最高优快车道直连轮询间隔 (秒)',
    description:
      '覆盖「未开放前向新连号」与「已设补货提醒 / 自动抢购的重点 PID」，温和防 WAF 默认 60s（叠加 ±25% 抖动，相邻请求随机间隔 4.5~8.5s，安全下限 ≥ 15s）',
    type: 'number',
    min: 15,
    defaultValue: 60,
  },
  {
    key: 'SPECIAL_LOW_POLL_SECONDS',
    label: '已有特殊 PID 低频分片巡航周期 (秒)',
    description:
      '未单设提醒的历史特殊款（如 MALIBU）温和低频分片巡航间隔（默认 1800s = 30 分钟，每轮仅穿插 1 个到期 PID 绝不拖慢快车道）',
    type: 'number',
    min: 60,
    defaultValue: 1800,
  },
  {
    key: 'WATCHLIST_POLL_SECONDS',
    label: '观察池辅助调度检查周期 (秒)',
    description: '后台低频分片调度器唤醒与候选池检查基准间隔',
    type: 'number',
    min: 30,
    defaultValue: 90,
  },
  {
    key: 'REGULAR_POLL_SECONDS',
    label: '日常补货常规套餐闲时巡航周期 (秒)',
    description: '日常常规款仅在闲时最低频分片巡航（默认 7200s = 2 小时，每轮最多 1 个到期 PID），完全让路前向新连号与特殊款',
    type: 'number',
    min: 300,
    defaultValue: 7200,
    onlyIfPresent: true,
  },
  {
    key: 'ANNOUNCEMENT_POLL_SECONDS',
    label: '官网公告与活动页提取间隔 (秒)',
    description: '扫描官方公告促销帖提取隐藏新 PID 的周期（默认 900s = 15 分钟）',
    type: 'number',
    min: 60,
    defaultValue: 900,
  },
  {
    key: 'CATALOG_POLL_SECONDS',
    label: '日常常规款闲时巡航与公开目录同步间隔 (秒)',
    description: '闲时最低频巡航常规目录（默认 7200s = 2 小时），绝不覆盖特殊 PID 直连真相',
    type: 'number',
    min: 300,
    defaultValue: 7200,
  },
  {
    key: 'ENABLE_FRONTIER_EXPLORER',
    label: '启用未开放前向连号 PID 快车道嗅探',
    description: '对 max_known_valid_pid 之后的未分配新连号实施最高优先级前哨直探与窗口分片轮转',
    type: 'boolean',
    defaultValue: true,
  },
  {
    key: 'FRONTIER_WINDOW_SIZE',
    label: '前向连号特护嗅探窗口大小 (N)',
    description: '向后重点关照 max_known_valid_pid + 1..N（推荐 15）',
    type: 'number',
    min: 1,
    defaultValue: 15,
  },
];

const CHECKOUT_FIELDS: FieldDef[] = [
  {
    key: 'ENABLE_LIVE_ORDERS',
    label: '真实提交订单总开关 (ENABLE_LIVE_ORDERS)',
    description: '关闭时仅允许演练与提醒；开启前请确认旧系统已停机防双单',
    type: 'boolean',
    defaultValue: false,
  },
  {
    key: 'GLOBAL_DAILY_ORDER_LIMIT',
    label: '全局 24 小时最大自动成交笔数熔断',
    description: '达到上限后自动拒绝新自动下单并降级为强提醒（默认 1 笔）',
    type: 'number',
    min: 1,
    defaultValue: 1,
  },
  {
    key: 'AUTO_CLEAR_CART',
    label: '抢购结账前自动清空残留购物车',
    description: '防止账号购物车内旧残留商品随本次抢购被一并误结算',
    type: 'boolean',
    defaultValue: true,
  },
  {
    key: 'DEFAULT_PAYMENT_GATEWAY',
    label: '默认非信用卡支付网关策略',
    description: 'auto 按支付宝 → 微信 → Stripe → PayPal → Cryptomus 自动优选',
    type: 'select',
    defaultValue: 'auto',
    options: [
      { value: 'auto', label: 'auto (自动优选支付宝等非卡网关)' },
      { value: 'alipay', label: 'alipay (支付宝)' },
      { value: 'paypal', label: 'paypal (PayPal)' },
      { value: 'stripe', label: 'stripe (Stripe 跳转)' },
      { value: 'cryptomus', label: 'cryptomus (加密货币)' },
    ],
  },
  {
    key: 'DMIT_PROXY_URL',
    label: 'nodriver 出站代理地址 (支持 HTTP / SOCKS5 带账密)',
    description: '自动通过本机回环认证代理桥接持久化 Profile，Fernet 加密存储',
    type: 'secret',
    defaultValue: '',
  },
];

const NOTIFICATION_FIELDS: FieldDef[] = [
  {
    key: 'TELEGRAM_BOT_TOKEN',
    label: 'Telegram Bot Token',
    description: '来自 @BotFather 的机器人令牌（密文落盘）',
    type: 'secret',
    defaultValue: '',
  },
  {
    key: 'TELEGRAM_CHAT_ID',
    label: 'Telegram 目标 Chat ID',
    description: '接收推送的个人 User ID 或群组/频道 ID',
    type: 'text',
    defaultValue: '',
  },
  {
    key: 'TELEGRAM_THREAD_ID',
    label: 'Telegram 群组话题 Thread ID (可选)',
    description: 'Supergroup 开启 Topics 时指定子话题编号',
    type: 'text',
    defaultValue: '',
  },
  {
    key: 'TELEGRAM_ENABLE_COMMANDS',
    label: '启用 Telegram 双向抢购指令与内联按钮',
    description: '支持 /status /probe /watch /snipe 及转发含 pid= 链接自动识别',
    type: 'boolean',
    defaultValue: true,
  },
  {
    key: 'TELEGRAM_ALLOWED_IDS',
    label: 'Telegram 指令白名单 User/Chat ID 列表',
    description: '逗号分隔的数字 ID，非白名单消息 100% 静默拒绝',
    type: 'text',
    defaultValue: '',
  },
  {
    key: 'BARK_URL',
    label: 'iOS Bark 推送地址 (BARK_URL)',
    description: '如 https://api.day.app/<device_key>（密文落盘）',
    type: 'secret',
    defaultValue: '',
  },
  {
    key: 'BARK_LEVEL',
    label: 'Bark 时效穿透级别',
    description: 'timeSensitive 支持专注模式时效通知，critical 为紧急强响铃',
    type: 'select',
    defaultValue: 'timeSensitive',
    options: [
      { value: 'timeSensitive', label: 'timeSensitive (时效穿透 · 推荐)' },
      { value: 'critical', label: 'critical (重要警告强提示)' },
      { value: 'active', label: 'active (普通亮屏提醒)' },
      { value: 'passive', label: 'passive (静默投递)' },
    ],
  },
  {
    key: 'WEBHOOK_URL',
    label: '出站 Webhook URL (飞书/钉钉/Discord/Slack/ntfy/JSON)',
    description:
      'ntfy 请填写含主题完整路径（如 https://ntfy.example.com/your-topic）；飞书/钉钉/Discord/Slack 按域名自适应（密文落盘）',
    type: 'secret',
    defaultValue: '',
  },
  {
    key: 'WEBHOOK_FORMAT',
    label: '通用 Webhook 载荷格式',
    description: '标准 JSON 或 ntfy 纯文本主题格式',
    type: 'select',
    defaultValue: 'json',
    options: [
      { value: 'json', label: 'json (自适应飞书/钉钉/Discord/Slack/标准 JSON)' },
      { value: 'ntfy', label: 'ntfy (text/plain 推送协议)' },
    ],
  },
  {
    key: 'NTFY_TOKEN',
    label: 'ntfy 访问令牌 (可选)',
    description: '自建受保护 ntfy 服务的 Bearer Token（密文落盘）',
    type: 'secret',
    defaultValue: '',
  },
  {
    key: 'INBOUND_WEBHOOK_TOKEN',
    label: '入站快捷抢购触发令牌 (X-Trigger-Token)',
    description: '供 POST /api/v1/triggers/snipe（如 iOS 快捷指令）独立鉴权调用',
    type: 'secret',
    defaultValue: '',
  },
];

const ALL_FIELDS = [...SCHEDULER_FIELDS, ...CHECKOUT_FIELDS, ...NOTIFICATION_FIELDS];

export function SettingsPage() {
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const { pushToast } = useToast();
  const {
    openNoVncModal,
    schedulerPaused,
    togglingSchedulerPause,
    toggleSchedulerPause,
  } = useGlobalActions();
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const browserQuery = useQuery({
    queryKey: ['browser', 'status'],
    queryFn: api.getBrowserStatus,
  });

  const settingsQuery = useQuery({
    queryKey: ['settings'],
    queryFn: api.getSettings,
  });

  const [formValues, setFormValues] = useState<Record<string, string | number | boolean>>({});
  const [editingSecrets, setEditingSecrets] = useState<Record<string, boolean>>({});
  const [secretDrafts, setSecretDrafts] = useState<Record<string, string>>({});

  const [verifying, setVerifying] = useState(false);
  const [takingOver, setTakingOver] = useState(false);
  const [savingSettings, setSavingSettings] = useState(false);
  const [testingChannel, setTestingChannel] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [importing, setImporting] = useState(false);

  // Hydrate non-secret values when settings load
  useEffect(() => {
    if (!settingsQuery.data) return;
    const map = settingsQuery.data;
    const nextVals: Record<string, string | number | boolean> = {};
    for (const def of ALL_FIELDS) {
      if (def.type === 'secret') continue;
      const entry = map[def.key];
      const raw = entry?.value;
      if (raw === undefined || raw === null) {
        nextVals[def.key] = def.defaultValue;
      } else if (def.type === 'boolean') {
        nextVals[def.key] =
          typeof raw === 'boolean'
            ? raw
            : String(raw).toLowerCase() === 'true' || String(raw) === '1';
      } else if (def.type === 'number') {
        const n = Number(raw);
        nextVals[def.key] = Number.isFinite(n) ? n : def.defaultValue;
      } else {
        nextVals[def.key] = String(raw);
      }
    }
    setFormValues(nextVals);
    setEditingSecrets({});
    setSecretDrafts({});
  }, [settingsQuery.data]);

  const handleVerifyBrowser = async () => {
    setVerifying(true);
    try {
      await api.verifyBrowser();
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['browser', 'status'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
      ]);
      pushToast({
        tone: 'success',
        title: '浏览器会话与账户余额核验成功',
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '会话核验未通过',
        description: err instanceof Error ? err.message : '请先在可见窗口登录 DMIT 账号',
      });
    } finally {
      setVerifying(false);
    }
  };

  const handleTakeoverBrowser = async () => {
    setTakingOver(true);
    try {
      const res = await api.takeoverBrowser();
      if (res.mode === 'novnc' || res.novnc_url || browserQuery.data?.novnc_available) {
        openNoVncModal(res.novnc_url || DEFAULT_NOVNC_PATH);
      } else {
        pushToast({
          tone: 'info',
          title: '已在本地唤起可见浏览器窗口',
          description:
            res.message ||
            '请切换到宿主机 Chrome/Chromium 窗口完成 DMIT 登录或验证，完成后点击「主动核验恢复」。',
        });
      }
    } catch (err) {
      if (browserQuery.data?.novnc_available) {
        openNoVncModal(DEFAULT_NOVNC_PATH);
      } else {
        pushToast({
          tone: 'error',
          title: '唤起接管窗口失败',
          description: err instanceof Error ? err.message : '请检查浏览器内核运行状态',
        });
      }
    } finally {
      setTakingOver(false);
    }
  };

  const handleFieldChange = async (def: FieldDef, nextVal: string | number | boolean) => {
    if (def.key === 'ENABLE_LIVE_ORDERS' && nextVal === true) {
      const ok = await confirm({
        title: '确认开启真实提交订单 (ENABLE_LIVE_ORDERS)？',
        description:
          '开启后命中 auto_buy 的规则将真实锁单或扣减账户余额。请确保旧版系统已停机，且已通过 dry_run 演练测试！',
        confirmText: '我已确认，开启真实下单',
        tone: 'danger',
      });
      if (!ok) return;
    }
    setFormValues((prev) => ({ ...prev, [def.key]: nextVal }));
  };

  const handleSaveSettings = async (e: React.FormEvent) => {
    e.preventDefault();
    const snipeSec = Number(formValues.SNIPE_POLL_SECONDS ?? 20);
    if (!Number.isFinite(snipeSec) || snipeSec < 15) {
      pushToast({
        tone: 'warning',
        title: '抢购轮询间隔不得低于 15 秒安全下限',
      });
      return;
    }

    const payload: Record<string, unknown> = {};
    for (const def of ALL_FIELDS) {
      if (def.onlyIfPresent && !(def.key in settingsMap)) {
        continue;
      }
      if (def.type === 'secret') {
        // ONLY send secret when explicitly edited by user!
        if (editingSecrets[def.key]) {
          payload[def.key] = (secretDrafts[def.key] ?? '').trim();
        }
      } else if (formValues[def.key] !== undefined) {
        payload[def.key] = formValues[def.key];
      }
    }

    setSavingSettings(true);
    try {
      await api.patchSettings(payload);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['settings'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['frontier'] }),
      ]);
      setEditingSecrets({});
      setSecretDrafts({});
      pushToast({
        tone: 'success',
        title: '系统配置已加密落盘并热更新生效',
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '保存系统配置失败',
        description: err instanceof Error ? err.message : '请检查参数格式',
      });
    } finally {
      setSavingSettings(false);
    }
  };

  const handleTestChannel = async (channel: 'telegram' | 'bark' | 'webhook') => {
    setTestingChannel(channel);
    try {
      const res = await api.testNotification(channel);
      const passed = res.ok !== false && res.success !== false && !res.error;
      pushToast({
        tone: passed ? 'success' : 'error',
        title: passed
          ? `${channel.toUpperCase()} 测试消息发送成功`
          : `${channel.toUpperCase()} 测试未通过`,
        description:
          res.message || res.detail || res.error || '请前往手机端或群组核对收到消息及跳转按钮',
      });
      queryClient.invalidateQueries({ queryKey: ['events'] });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: `${channel.toUpperCase()} 连通性测试失败`,
        description: err instanceof Error ? err.message : '请先保存对应渠道密钥后再测试',
      });
    } finally {
      setTestingChannel(null);
    }
  };

  const handleExportBackup = async () => {
    setExporting(true);
    try {
      const data = await api.exportBackup();
      const jsonText = JSON.stringify(data, null, 2);
      const blob = new Blob([jsonText], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      const d = new Date();
      const stamp = `${d.getFullYear()}${String(d.getMonth() + 1).padStart(2, '0')}${String(d.getDate()).padStart(2, '0')}`;
      a.href = url;
      a.download = `dmit-sniper-rules-backup-${stamp}.json`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      pushToast({
        tone: 'success',
        title: '规则与特殊 PID 备份 JSON 已导出',
        description: '备份文件不含任何敏感加密密钥，可安全跨机器迁移。',
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '导出备份失败',
        description: err instanceof Error ? err.message : '请稍后重试',
      });
    } finally {
      setExporting(false);
    }
  };

  const handleImportFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;

    try {
      const text = await file.text();
      const parsed = JSON.parse(text) as Record<string, unknown>;
      const prodCount = Array.isArray(parsed.products) ? parsed.products.length : 0;
      const pidRulesCount = Array.isArray(parsed.pid_rules) ? parsed.pid_rules.length : 0;
      const valRulesCount = Array.isArray(parsed.value_rules) ? parsed.value_rules.length : 0;

      const ok = await confirm({
        title: `确认导入配置备份「${file.name}」？`,
        description:
          '导入将幂等合并备份中的自定义特殊 PID 清单与双轨监控抢购规则（不会覆盖当前机器的加密通知密钥）。',
        detail: `识别内容：特殊商品 ${prodCount} 项 · 单品规则 ${pidRulesCount} 条 · 性价比规则 ${valRulesCount} 条`,
        confirmText: '确认导入并合并',
        tone: 'warning',
      });
      if (!ok) return;

      setImporting(true);
      await api.importBackup(parsed);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['products'] }),
        queryClient.invalidateQueries({ queryKey: ['pid-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['value-rules'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
      ]);
      pushToast({
        tone: 'success',
        title: '规则备份 JSON 导入成功',
      });
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '导入备份文件失败',
        description: err instanceof Error ? err.message : '请确认文件为合法的备份 JSON',
      });
    } finally {
      setImporting(false);
    }
  };

  const renderFieldRow = (def: FieldDef, settingsMap: Record<string, SettingEntry>) => {
    const entry = settingsMap[def.key];
    const isConfigured = Boolean(entry?.is_configured);
    const isEditingSecret = Boolean(editingSecrets[def.key]);

    return (
      <div
        key={def.key}
        className="py-3 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
      >
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-xs font-semibold text-fg">{def.label}</span>
            <code className="text-[11px] font-mono text-fg-muted">{def.key}</code>
            {def.type === 'secret' && isConfigured && !isEditingSecret && (
              <Badge tone="emerald">
                <KeyRound className="w-3 h-3" />
                已配置密文 ••••••••
              </Badge>
            )}
          </div>
          <p className="text-[11px] text-fg-muted mt-0.5 leading-relaxed">
            {def.description}
          </p>
        </div>

        <div className="sm:w-72 shrink-0 flex items-center justify-end gap-2">
          {def.type === 'boolean' && (
            <Switch
              checked={Boolean(formValues[def.key])}
              onChange={(next) => void handleFieldChange(def, next)}
              label={def.label}
            />
          )}

          {def.type === 'number' && (
            <input
              type="number"
              min={def.min}
              value={String(formValues[def.key] ?? def.defaultValue)}
              onChange={(e) =>
                void handleFieldChange(def, Number(e.target.value))
              }
              className="w-32 h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular text-right"
            />
          )}

          {def.type === 'text' && (
            <input
              type="text"
              value={String(formValues[def.key] ?? '')}
              onChange={(e) => void handleFieldChange(def, e.target.value)}
              className="w-full h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg num-tabular"
            />
          )}

          {def.type === 'select' && (
            <select
              value={String(formValues[def.key] ?? def.defaultValue)}
              onChange={(e) => void handleFieldChange(def, e.target.value)}
              className="w-full h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
            >
              {(def.options || []).map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          )}

          {def.type === 'secret' && (
            <div className="w-full flex items-center gap-1.5">
              {isConfigured && !isEditingSecret ? (
                <>
                  <input
                    type="text"
                    readOnly
                    disabled
                    value="已配置密文 ••••••••"
                    aria-label={`${def.label} 已配置密文`}
                    className="flex-1 h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg-muted cursor-not-allowed"
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    onClick={() => {
                      setEditingSecrets((prev) => ({ ...prev, [def.key]: true }));
                      setSecretDrafts((prev) => ({ ...prev, [def.key]: '' }));
                    }}
                  >
                    更换
                  </Button>
                </>
              ) : (
                <>
                  <input
                    type="password"
                    autoComplete="new-password"
                    value={secretDrafts[def.key] ?? ''}
                    onChange={(e) => {
                      setEditingSecrets((prev) => ({ ...prev, [def.key]: true }));
                      setSecretDrafts((prev) => ({
                        ...prev,
                        [def.key]: e.target.value,
                      }));
                    }}
                    placeholder={isConfigured ? '输入新密钥（留空保存将清空）' : '未配置，输入后加密保存'}
                    className="flex-1 h-8 px-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg"
                  />
                  {isConfigured && isEditingSecret && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="xs"
                      onClick={() => {
                        setEditingSecrets((prev) => {
                          const copy = { ...prev };
                          delete copy[def.key];
                          return copy;
                        });
                      }}
                    >
                      保留原密文
                    </Button>
                  )}
                </>
              )}
            </div>
          )}
        </div>
      </div>
    );
  };

  const b = browserQuery.data;
  const isSilentCooldown =
    Boolean(b?.gate_silent_cooldown) || b?.health_status === 'cooldown_retrying';
  const settingsMap = settingsQuery.data || {};

  return (
    <div className="space-y-6">
      {/* Header */}
      <div>
        <h1 className="text-lg font-semibold text-fg leading-tight">
          浏览器连接守护与系统设置
        </h1>
        <p className="text-xs text-fg-muted mt-0.5">
          管理 nodriver 持久化真实浏览器会话、跨平台可视化验证接管、三大通知渠道连通性测试与加密系统参数
        </p>
      </div>

      {/* 1. Nodriver Browser Session Guardian & Visual Takeover */}
      <section className="rounded-xl bg-surface border border-border p-4 sm:p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 pb-3 border-b border-border-subtle">
          <div className="flex items-center gap-2.5">
            <Monitor className="w-4 h-4 text-fg" />
            <h2 className="text-sm font-semibold text-fg">
              nodriver 持久化真实浏览器内核状态
            </h2>
            <HealthBadge
              status={b?.health_status}
              silentCooldown={isSilentCooldown}
            />
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              variant={schedulerPaused ? 'emerald' : 'outline'}
              size="sm"
              loading={togglingSchedulerPause}
              onClick={() => void toggleSchedulerPause()}
            >
              {schedulerPaused ? (
                <>
                  <Play className="w-3.5 h-3.5" />
                  恢复全局监控
                </>
              ) : (
                <>
                  <Pause className="w-3.5 h-3.5 text-[var(--amber-fg)]" />
                  暂停全局监控
                </>
              )}
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              loading={verifying}
              onClick={handleVerifyBrowser}
            >
              <RefreshCw className="w-3.5 h-3.5" />
              主动核验登录态与余额
            </Button>
            <Button
              type="button"
              variant="primary"
              size="sm"
              loading={takingOver}
              onClick={handleTakeoverBrowser}
            >
              <Monitor className="w-3.5 h-3.5" />
              唤起人工登录 / 验证接管窗口
            </Button>
            {b?.novnc_available && (
              <Button
                type="button"
                variant="emerald"
                size="sm"
                onClick={() => openNoVncModal(DEFAULT_NOVNC_PATH)}
              >
                打开内置 noVNC 远程桌面
              </Button>
            )}
          </div>
        </div>

        {browserQuery.isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : (
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3 text-xs num-tabular">
            <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
              <div className="text-[11px] text-fg-muted">运行平台</div>
              <div className="mt-1 font-semibold text-fg">
                {b?.platform || '未知'}{' '}
                {b?.novnc_available ? '(内置 noVNC)' : '(本地窗口)'}
              </div>
            </div>
            <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
              <div className="text-[11px] text-fg-muted">已登录 DMIT 账号</div>
              <div className="mt-1 font-semibold text-fg truncate">
                {b?.masked_email || '未登录 / 待核验'}
              </div>
            </div>
            <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
              <div className="text-[11px] text-fg-muted">账户可用余额</div>
              <div className="mt-1 font-semibold text-fg">
                {formatUsd(b?.credit_balance_usd)}
              </div>
            </div>
            <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
              <div className="text-[11px] text-fg-muted">当前购物车商品数</div>
              <div className="mt-1 font-semibold text-fg">
                {b?.cart_item_count ?? 0} 件
              </div>
            </div>
            <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
              <div className="text-[11px] text-fg-muted">可用非卡支付网关</div>
              <div className="mt-1 font-medium text-fg truncate">
                {b?.available_gateways?.length
                  ? b.available_gateways.join(', ')
                  : '结账时自动探测'}
              </div>
            </div>
            <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
              <div className="text-[11px] text-fg-muted">最近核验时间</div>
              <div className="mt-1 text-fg-secondary">
                {formatDateTime(b?.last_verified_at)}
              </div>
            </div>
          </div>
        )}

        {isSilentCooldown ? (
          <div className="px-3.5 py-2.5 rounded-lg bg-surface-subtle border border-border text-xs text-fg-secondary num-tabular">
            偶发波动静默冷却中：首次遇到挑战已自动静默等待 10s（未触发外部报警），10s 后自动复检通过将无缝恢复轮询。
          </div>
        ) : (
          (b?.last_error_message || b?.last_gate_ray_id) && (
            <div className="px-3.5 py-2.5 rounded-lg badge-crimson text-xs num-tabular">
              最近异常快照：{b.last_error_message || '安全门禁拦截'}
              {b.last_gate_ray_id ? ` (Cloudflare Ray ID: ${b.last_gate_ray_id})` : ''}
            </div>
          )
        )}

        <div className="px-3.5 py-2.5 rounded-lg bg-surface-subtle/70 border border-border-subtle text-xs text-fg-muted flex items-start gap-2 leading-relaxed num-tabular">
          <ShieldCheck className="w-4 h-4 text-[var(--emerald-fg)] shrink-0 mt-0.5" />
          <span>
            所有对 dmit.io 的请求均经由同一持久化 Chrome Profile 发出，相邻探测请求随机间隔 4.5~8.5s，不使用 requests/httpx 直连。<strong>首次遇到验证页时暂停轮询，10 秒后复检仍受阻才发送告警。</strong>此后按 60、180、300、600 秒的间隔复检，也可在可见窗口完成验证后立即恢复检测。
          </span>
        </div>
      </section>

      {/* 2. Notification Channels 1-Click Connectivity Tests */}
      <section className="rounded-xl bg-surface border border-border p-4 sm:p-5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold text-fg">
              三大通知渠道一键连通性测试
            </h2>
            <p className="text-xs text-fg-muted">
              修改下方渠道密钥后请先点击「保存全部设置」，再发送真实测试消息校验回执
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              loading={testingChannel === 'telegram'}
              onClick={() => handleTestChannel('telegram')}
            >
              <Send className="w-3.5 h-3.5" />
              测试 Telegram
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              loading={testingChannel === 'bark'}
              onClick={() => handleTestChannel('bark')}
            >
              <Send className="w-3.5 h-3.5" />
              测试 iOS Bark
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              loading={testingChannel === 'webhook'}
              onClick={() => handleTestChannel('webhook')}
            >
              <Send className="w-3.5 h-3.5" />
              测试 Webhook
            </Button>
          </div>
        </div>
      </section>

      {/* 3. Grouped System Settings & Fernet Encrypted Credentials Form */}
      <form onSubmit={handleSaveSettings} className="space-y-5">
        {settingsQuery.isLoading ? (
          <Skeleton className="h-64 w-full rounded-xl" />
        ) : (
          <>
            <section className="rounded-xl bg-surface border border-border p-4 sm:p-5">
              <div className="pb-3 border-b border-border-subtle">
                <h2 className="text-sm font-semibold text-fg">
                  分组一 · 四级错峰分片调度与前向未分配连号特护
                </h2>
                <p className="text-xs text-fg-muted mt-0.5 num-tabular">
                  优先级：未开放前向新连号 &amp; 已设提醒/抢购 PID（快车道） &gt;&gt; 已有特殊款低频分片巡航 &gt; 日常款闲时最低频巡航
                </p>
              </div>
              <div className="divide-y divide-border-subtle">
                {SCHEDULER_FIELDS.filter(
                  (def) => !def.onlyIfPresent || def.key in settingsMap,
                ).map((def) => renderFieldRow(def, settingsMap))}
              </div>
            </section>

            <section className="rounded-xl bg-surface border border-border p-4 sm:p-5">
              <h2 className="text-sm font-semibold text-fg pb-3 border-b border-border-subtle">
                分组二 · WHMCS 自动结账、资金安全熔断与出站代理
              </h2>
              <div className="divide-y divide-border-subtle">
                {CHECKOUT_FIELDS.map((def) => renderFieldRow(def, settingsMap))}
              </div>
            </section>

            <section className="rounded-xl bg-surface border border-border p-4 sm:p-5">
              <h2 className="text-sm font-semibold text-fg pb-3 border-b border-border-subtle">
                分组三 · Telegram / Bark / Webhook 加密凭据与双向抢购控制
              </h2>
              <div className="divide-y divide-border-subtle">
                {NOTIFICATION_FIELDS.map((def) => renderFieldRow(def, settingsMap))}
              </div>
            </section>

            <div className="flex items-center justify-end">
              <Button
                type="submit"
                variant="primary"
                size="md"
                loading={savingSettings}
              >
                <Save className="w-4 h-4" />
                保存全部系统参数与加密密钥
              </Button>
            </div>
          </>
        )}
      </form>

      {/* 4. Rules & Watchlist JSON Backup Export / Import */}
      <section className="rounded-xl bg-surface border border-border p-4 sm:p-5 flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold text-fg">
            特殊 PID 清单与抢购规则 JSON 备份迁移
          </h2>
          <p className="text-xs text-fg-muted mt-0.5">
            导出的 JSON 仅包含特殊套餐池与双轨抢购规则（已自动剥离全部敏感 Token 密文），便于在 Windows 与 Linux VPS 之间迁移规则。
          </p>
        </div>

        <div className="flex items-center gap-2">
          <input
            ref={fileInputRef}
            type="file"
            accept="application/json,.json"
            className="hidden"
            onChange={handleImportFileChange}
          />
          <Button
            type="button"
            variant="outline"
            size="sm"
            loading={exporting}
            onClick={handleExportBackup}
          >
            <Download className="w-3.5 h-3.5" />
            导出规则备份 (.json)
          </Button>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            loading={importing}
            onClick={() => fileInputRef.current?.click()}
          >
            <Upload className="w-3.5 h-3.5" />
            导入规则备份
          </Button>
        </div>
      </section>
    </div>
  );
}
