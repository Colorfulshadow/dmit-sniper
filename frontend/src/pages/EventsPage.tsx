import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  Activity,
  Bell,
  Check,
  Copy,
  ExternalLink,
  Radio,
  Rss,
} from 'lucide-react';
import { api } from '@/api/client';
import type { EventItem, NotificationDelivery } from '@/api/types';
import { LiveProbeLogPanel } from '@/components/telemetry/LiveProbeLogPanel';
import { useSseStatus } from '@/hooks/useSseSync';
import { Badge, Button, Skeleton } from '@/components/ui/Primitives';
import { useToast } from '@/components/ui/Toast';
import {
  cn,
  copyTextSafe,
  formatDateTime,
  formatRelativeTime,
} from '@/lib/utils';

const KIND_LABELS: Record<string, string> = {
  restock: '现货补货',
  new_pid: '未上新发现',
  snipe_order: '抢购锁单',
  promo: '官网公告',
  gate_alert: '门禁熔断',
  system: '系统守护',
};

function EventKindBadge({ evt }: { evt: EventItem }) {
  const k = (evt.kind || 'system').toLowerCase();
  const sev = (evt.severity || 'info').toLowerCase();
  const label = KIND_LABELS[k] || evt.kind;

  if (k === 'gate_alert' || sev === 'critical') {
    return <Badge tone="crimson">{label}</Badge>;
  }
  if (k === 'restock' || k === 'snipe_order' || sev === 'success') {
    return <Badge tone="emerald">{label}</Badge>;
  }
  if (k === 'new_pid' || k === 'promo' || sev === 'warning') {
    return <Badge tone="amber">{label}</Badge>;
  }
  return <Badge tone="neutral">{label}</Badge>;
}

function DeliveryBadge({ d }: { d: NotificationDelivery }) {
  const s = (d.status || 'pending').toLowerCase();
  const chLabel =
    d.channel === 'telegram'
      ? 'Telegram'
      : d.channel === 'bark'
        ? 'Bark'
        : d.channel === 'webhook'
          ? 'Webhook'
          : d.channel;

  const tone =
    s === 'sent'
      ? 'emerald'
      : s === 'failed'
        ? 'crimson'
        : s === 'sending' || s === 'pending'
          ? 'amber'
          : 'neutral';

  const statusText =
    s === 'sent'
      ? '已送达'
      : s === 'failed'
        ? '失败'
        : `重试中 (${d.attempts}/5)`;

  return (
    <span
      title={d.error_summary ? `回执异常: ${d.error_summary}` : `${chLabel} · 尝试 ${d.attempts} 次`}
      className="inline-flex items-center gap-1"
    >
      <Badge tone={tone} className="num-tabular">
        <span>{chLabel}</span>
        <span className="opacity-65">·</span>
        <span>{statusText}</span>
        {d.attempts > 1 && s === 'sent' && (
          <span className="opacity-75">({d.attempts}次)</span>
        )}
      </Badge>
      {d.error_summary && (
        <span className="text-[11px] text-[var(--crimson-fg)] truncate max-w-[220px]">
          {d.error_summary}
        </span>
      )}
    </span>
  );
}

export function EventsPage() {
  const { connectionState } = useSseStatus();
  const { pushToast } = useToast();
  const [activeTab, setActiveTab] = useState<'probes' | 'events'>('probes');
  const [kindFilter, setKindFilter] = useState<string>('all');
  const [copiedRss, setCopiedRss] = useState(false);

  const eventsQuery = useQuery({
    queryKey: ['events'],
    queryFn: api.getEvents,
  });

  const allEvents = eventsQuery.data?.items || [];
  const rssFeedPath = eventsQuery.data?.rss_feed_path || '/feed.xml';

  const fullRssUrl = useMemo(() => {
    if (rssFeedPath.startsWith('http://') || rssFeedPath.startsWith('https://')) {
      return rssFeedPath;
    }
    const prefix = rssFeedPath.startsWith('/') ? '' : '/';
    return `${window.location.origin}${prefix}${rssFeedPath}`;
  }, [rssFeedPath]);

  const filteredEvents = useMemo(() => {
    if (kindFilter === 'all') return allEvents;
    return allEvents.filter((e) => e.kind === kindFilter);
  }, [allEvents, kindFilter]);

  const handleCopyRss = async () => {
    const ok = await copyTextSafe(fullRssUrl);
    if (ok) {
      setCopiedRss(true);
      pushToast({
        tone: 'success',
        title: 'RSS 2.0 只读订阅地址已复制',
        description: fullRssUrl,
      });
      window.setTimeout(() => setCopiedRss(false), 2500);
    } else {
      pushToast({
        tone: 'warning',
        title: '自动复制受限，请手动复制订阅链接',
        description: fullRssUrl,
      });
    }
  };

  return (
    <div className="space-y-4">
      {/* Header + 1-Click Copy RSS Feed Link */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <h1 className="text-lg font-semibold text-fg leading-tight">
              实时动态流与通知投递审计
            </h1>
            <Badge tone={connectionState === 'connected' ? 'emerald' : 'neutral'}>
              {connectionState === 'connected' ? 'SSE 流式同步中' : 'SSE 连接中'}
            </Badge>
          </div>
          <p className="text-xs text-fg-muted mt-0.5">
            实时记录现货跳变、未上新 PID 捕获、自动锁单与 Telegram / Bark / Webhook 渠道投递回执（最多 5 次指数退避重试）
          </p>
        </div>

        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={handleCopyRss}>
            {copiedRss ? (
              <>
                <Check className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
                已复制 RSS 链接
              </>
            ) : (
              <>
                <Rss className="w-3.5 h-3.5 text-[var(--amber-fg)]" />
                复制 RSS 2.0 订阅链接
                <Copy className="w-3 h-3 opacity-70" />
              </>
            )}
          </Button>
        </div>
      </div>

      {/* Top Tab Switcher: Live Probe Log vs State Events & Notification Deliveries */}
      <div className="inline-flex rounded-xl bg-surface p-1 border border-border gap-1">
        <button
          type="button"
          onClick={() => setActiveTab('probes')}
          className={cn(
            'h-8 px-3.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 transition-colors cursor-pointer',
            activeTab === 'probes'
              ? 'bg-surface-muted text-fg font-semibold'
              : 'text-fg-secondary hover:text-fg',
          )}
        >
          <Radio className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
          实时探测日志 (正在探谁)
        </button>
        <button
          type="button"
          onClick={() => setActiveTab('events')}
          className={cn(
            'h-8 px-3.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 transition-colors cursor-pointer num-tabular',
            activeTab === 'events'
              ? 'bg-surface-muted text-fg font-semibold'
              : 'text-fg-secondary hover:text-fg',
          )}
        >
          <Bell className="w-3.5 h-3.5" />
          状态事件与通知回执 ({allEvents.length})
        </button>
      </div>

      {activeTab === 'probes' ? (
        <LiveProbeLogPanel maxHeightClass="max-h-[620px]" />
      ) : (
        <>
          {/* Kind Filter Pills */}
          <div className="flex flex-wrap items-center gap-1.5">
            {[
              { id: 'all', label: '全部动态' },
              { id: 'restock', label: '现货补货' },
              { id: 'new_pid', label: '未上新发现' },
              { id: 'snipe_order', label: '抢购锁单' },
              { id: 'promo', label: '活动公告' },
              { id: 'gate_alert', label: '门禁熔断告警' },
              { id: 'system', label: '系统事件' },
            ].map((tab) => (
              <button
                key={tab.id}
                type="button"
                onClick={() => setKindFilter(tab.id)}
                className={cn(
                  'h-8 px-3 rounded-lg text-xs font-medium border transition-colors cursor-pointer',
                  kindFilter === tab.id
                    ? 'bg-surface-muted border-fg-secondary text-fg font-semibold'
                    : 'bg-surface border-border text-fg-secondary hover:bg-surface-subtle',
                )}
              >
                {tab.label}
              </button>
            ))}
          </div>

          {/* Event Stream */}
          {eventsQuery.isLoading ? (
            <div className="space-y-2.5">
              <Skeleton className="h-20 w-full rounded-xl" />
              <Skeleton className="h-20 w-full rounded-xl" />
              <Skeleton className="h-20 w-full rounded-xl" />
            </div>
          ) : filteredEvents.length === 0 ? (
            <div className="p-10 rounded-xl bg-surface border border-border text-center space-y-2">
              <Activity className="w-6 h-6 text-fg-muted mx-auto" />
              <div className="text-sm font-semibold text-fg">当前分类下暂无动态事件</div>
              <p className="text-xs text-fg-muted">
                当后台探针捕获现货跳变、发现新连号 PID 或执行通知测试时，事件流将通过 SSE 秒级推送至此处。
              </p>
            </div>
          ) : (
            <div className="rounded-xl bg-surface border border-border divide-y divide-border-subtle overflow-hidden">
              {filteredEvents.map((evt) => {
                const deliveries = evt.deliveries || [];
                const isInvoiceLink =
                  evt.action_url && evt.action_url.includes('viewinvoice.php');

                return (
                  <div
                    key={evt.id}
                    className="p-4 hover:bg-surface-subtle/40 transition-colors space-y-2"
                  >
                    <div className="flex flex-wrap items-start justify-between gap-2.5">
                      <div className="flex flex-wrap items-center gap-2 min-w-0">
                        <EventKindBadge evt={evt} />
                        {evt.pid && (
                          <span className="px-1.5 py-0.5 text-[11px] font-mono font-semibold rounded bg-surface-subtle border border-border text-fg num-tabular">
                            PID #{evt.pid}
                          </span>
                        )}
                        <h2 className="text-sm font-semibold text-fg">{evt.title}</h2>
                      </div>

                      <div className="flex items-center gap-2 shrink-0 text-xs text-fg-muted num-tabular">
                        <span>{formatRelativeTime(evt.ts)}</span>
                        <span>·</span>
                        <span>{formatDateTime(evt.ts)}</span>
                      </div>
                    </div>

                    <p className="text-xs text-fg-secondary leading-relaxed whitespace-pre-line break-words num-tabular">
                      {evt.message}
                    </p>

                    <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                      {/* Per-Channel Delivery Receipt Audit */}
                      <div className="flex flex-wrap items-center gap-2">
                        {deliveries.length > 0 ? (
                          deliveries.map((d) => <DeliveryBadge key={d.id} d={d} />)
                        ) : (
                          <span className="text-[11px] text-fg-muted">
                            本地事件记录（未触发外部渠道投递）
                          </span>
                        )}
                      </div>

                      {evt.action_url && (
                        <a
                          href={evt.action_url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className={cn(
                            'inline-flex items-center gap-1 h-7 px-2.5 rounded-md text-xs font-medium transition-colors',
                            isInvoiceLink
                              ? 'btn-emerald-solid font-semibold'
                              : 'bg-surface-subtle border border-border text-fg hover:bg-surface-muted',
                          )}
                        >
                          {isInvoiceLink ? '前往支付账单 ↗' : '打开关联页面'}
                          {!isInvoiceLink && <ExternalLink className="w-3 h-3" />}
                        </a>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}
    </div>
  );
}
