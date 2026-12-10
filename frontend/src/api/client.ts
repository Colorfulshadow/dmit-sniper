import type {
  AuthMeResponse,
  BatchAddProductsRequest,
  BrowserStatus,
  CycleQuoteItem,
  DashboardResponse,
  EventsListResponse,
  FrontierStateResponse,
  NotificationTestResponse,
  OrdersListResponse,
  PidRulesResponse,
  PidWatchRule,
  ProbeLogEntry,
  Product,
  ProductFilters,
  ProductsListResponse,
  RecentProbesResponse,
  SchedulerStatus,
  SchedulerToggleResponse,
  SettingEntry,
  SimulationCriteria,
  SimulationResponse,
  TakeoverResponse,
  ValueRulesResponse,
  ValueSnipeRule,
  WatchToggleResponse,
} from './types';

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

type UnauthorizedListener = () => void;
const unauthorizedListeners = new Set<UnauthorizedListener>();

export function onUnauthorized(listener: UnauthorizedListener): () => void {
  unauthorizedListeners.add(listener);
  return () => {
    unauthorizedListeners.delete(listener);
  };
}

function notifyUnauthorized() {
  for (const fn of unauthorizedListeners) {
    fn();
  }
}

async function requestJson<T>(
  path: string,
  init: RequestInit & { suppress401Event?: boolean } = {},
): Promise<T> {
  const { suppress401Event, headers, ...rest } = init;
  const mergedHeaders: Record<string, string> = {
    Accept: 'application/json',
    ...(headers as Record<string, string> | undefined),
  };
  if (rest.body && !mergedHeaders['Content-Type']) {
    mergedHeaders['Content-Type'] = 'application/json';
  }

  const res = await fetch(path, {
    credentials: 'include',
    ...rest,
    headers: mergedHeaders,
  });

  if (res.status === 401) {
    if (!suppress401Event) notifyUnauthorized();
  }

  if (res.status === 204) {
    return undefined as T;
  }

  const text = await res.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }

  if (!res.ok) {
    const errObj = parsed as
      | { error?: { code?: string; message?: string }; detail?: string | Array<{ msg?: string }> }
      | null;
    let message = `请求失败 (HTTP ${res.status})`;
    let code = `HTTP_${res.status}`;
    if (errObj?.error?.message) {
      message = errObj.error.message;
      code = errObj.error.code || code;
    } else if (typeof errObj?.detail === 'string') {
      message = errObj.detail;
    } else if (Array.isArray(errObj?.detail) && errObj.detail.length > 0) {
      message = errObj.detail.map((d) => d.msg || '').filter(Boolean).join('; ') || message;
    }
    throw new ApiError(res.status, code, message);
  }

  return parsed as T;
}

function parseJsonSafe<T>(raw: unknown, fallback: T): T {
  if (raw === null || raw === undefined) return fallback;
  if (typeof raw === 'string') {
    try {
      return JSON.parse(raw) as T;
    } catch {
      return fallback;
    }
  }
  return raw as T;
}

export function normalizePidRule(raw: unknown): PidWatchRule | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  return {
    id: Number(r.id ?? 0),
    pid: Number(r.pid ?? 0),
    mode: (r.mode as PidWatchRule['mode']) || 'watch_only',
    status: String(r.status || 'armed'),
    preferred_cycles: parseJsonSafe<string[]>(
      r.preferred_cycles ?? r.preferred_cycles_json,
      ['annually', 'biennially', 'semiannually', 'quarterly'],
    ),
    max_order_usd:
      r.max_order_usd !== null && r.max_order_usd !== undefined && r.max_order_usd !== ''
        ? String(r.max_order_usd)
        : null,
    expected_name: (r.expected_name as string | null) ?? null,
    payment_policy:
      (r.payment_policy as PidWatchRule['payment_policy']) || 'credit_or_manual',
    custom_options: parseJsonSafe<Record<string, string>>(
      r.custom_options ?? r.custom_options_json,
      {},
    ),
    channels: parseJsonSafe<string[]>(r.channels ?? r.channels_json, [
      'telegram',
      'bark',
      'webhook',
    ]),
    updated_at: (r.updated_at as number | string | null) ?? null,
    version: typeof r.version === 'number' ? r.version : undefined,
  };
}

const PROBE_LANE_LABELS: Record<string, string> = {
  fast_rule: '重点高频监控',
  fast_frontier: '前哨空号嗅探',
  manual: '手动即时探测',
  special_low: '特殊款低频巡航',
  regular_low: '日常款闲时巡航',
  announcement: '官方公告提取',
};

let fallbackProbeSeq = -1;

export function normalizeProbeLogEntry(raw: unknown): ProbeLogEntry {
  const r = (raw || {}) as Record<string, unknown>;
  const pid = Number(r.pid ?? 0);
  const lane = String(r.lane || 'manual');
  const stock = String(r.stock_status ?? r.state ?? 'unknown');
  const defaultName =
    stock === 'not_found' ? `未分配前哨连号 #${pid}` : `DMIT PID #${pid}`;
  return {
    seq: typeof r.seq === 'number' && r.seq > 0 ? r.seq : fallbackProbeSeq--,
    pid,
    name: String(r.name || defaultName),
    lane,
    lane_label: String(r.lane_label || PROBE_LANE_LABELS[lane] || lane),
    stock_status: stock,
    elapsed_ms: Number(r.elapsed_ms ?? r.last_probe_ms ?? 0),
    probed_at:
      (r.probed_at as number | string | undefined) ??
      (r.last_probed_at as number | string | undefined) ??
      (r.ts as number | string | undefined) ??
      Math.floor(Date.now() / 1000),
    region_code: r.region_code ? String(r.region_code) : undefined,
    line_tier: r.line_tier ? String(r.line_tier) : undefined,
    min_annual_usd:
      r.min_annual_usd !== undefined ? (r.min_annual_usd as number | string | null) : null,
    value_score:
      r.value_score !== null && r.value_score !== undefined ? Number(r.value_score) : null,
    value_grade: r.value_grade ? String(r.value_grade) : null,
  };
}

export function normalizeProduct(raw: unknown): Product {
  const p = (raw || {}) as Record<string, unknown>;
  const rawCycles = parseJsonSafe<Record<string, CycleQuoteItem> | CycleQuoteItem[] | null>(
    p.cycles ?? p.cycles_json,
    null,
  );
  const rawOptions = parseJsonSafe<Product['options']>(
    p.options ?? p.options_json,
    null,
  );
  return {
    pid: Number(p.pid ?? 0),
    name: String(p.name || `DMIT PID #${p.pid ?? ''}`),
    is_special: Boolean(p.is_special ?? true),
    probe_tier: String(p.probe_tier || 'watchlist'),
    stock_status: String(p.stock_status || 'unknown'),
    region_code: String(p.region_code || 'OTHER'),
    line_tier: String(p.line_tier || 'other'),
    cpu_cores: p.cpu_cores !== null && p.cpu_cores !== undefined ? Number(p.cpu_cores) : null,
    ram_gb: p.ram_gb !== null && p.ram_gb !== undefined ? Number(p.ram_gb) : null,
    disk_gb: p.disk_gb !== null && p.disk_gb !== undefined ? Number(p.disk_gb) : null,
    traffic_gb:
      p.traffic_gb !== null && p.traffic_gb !== undefined ? Number(p.traffic_gb) : null,
    port_gbps: p.port_gbps !== null && p.port_gbps !== undefined ? Number(p.port_gbps) : null,
    raw_specs: p.raw_specs ? String(p.raw_specs) : null,
    cycles: rawCycles,
    options: rawOptions,
    min_annual_usd:
      p.min_annual_usd !== null && p.min_annual_usd !== undefined
        ? (p.min_annual_usd as number | string)
        : null,
    best_cycle: p.best_cycle ? String(p.best_cycle) : null,
    value_score:
      p.value_score !== null && p.value_score !== undefined ? Number(p.value_score) : null,
    value_grade: p.value_grade ? String(p.value_grade) : null,
    discovery_source: String(p.discovery_source || 'manual'),
    first_seen_at: (p.first_seen_at as number | string | null) ?? null,
    last_probed_at: (p.last_probed_at as number | string | null) ?? null,
    last_probe_ms:
      p.last_probe_ms !== null && p.last_probe_ms !== undefined ? Number(p.last_probe_ms) : null,
    last_in_stock_at: (p.last_in_stock_at as number | string | null) ?? null,
    pid_rule: normalizePidRule(p.pid_rule),
  };
}

export function normalizeValueRule(raw: unknown): ValueSnipeRule {
  const r = (raw || {}) as Record<string, unknown>;
  return {
    id: Number(r.id ?? 0),
    name: String(r.name || '未命名性价比规则'),
    preset_code: r.preset_code ? String(r.preset_code) : null,
    scope: (r.scope as ValueSnipeRule['scope']) || 'special_and_new',
    action: (r.action as ValueSnipeRule['action']) || 'notify_only',
    status: String(r.status || 'armed'),
    regions: parseJsonSafe<string[]>(r.regions ?? r.regions_json, []),
    tiers: parseJsonSafe<string[]>(r.tiers ?? r.tiers_json, []),
    include_keyword: r.include_keyword ? String(r.include_keyword) : null,
    exclude_keyword: r.exclude_keyword ? String(r.exclude_keyword) : null,
    min_cpu: Number(r.min_cpu ?? 0),
    min_ram_gb: Number(r.min_ram_gb ?? 0),
    min_disk_gb: Number(r.min_disk_gb ?? 0),
    min_traffic_gb: Number(r.min_traffic_gb ?? 0),
    min_value_score: Number(r.min_value_score ?? 80),
    max_annual_usd:
      r.max_annual_usd !== null && r.max_annual_usd !== undefined && r.max_annual_usd !== ''
        ? String(r.max_annual_usd)
        : null,
    max_order_usd:
      r.max_order_usd !== null && r.max_order_usd !== undefined && r.max_order_usd !== ''
        ? String(r.max_order_usd)
        : null,
    preferred_cycles: parseJsonSafe<string[]>(
      r.preferred_cycles ?? r.preferred_cycles_json,
      ['annually', 'biennially', 'semiannually', 'quarterly'],
    ),
    payment_policy:
      (r.payment_policy as ValueSnipeRule['payment_policy']) || 'credit_or_manual',
    max_orders: Number(r.max_orders ?? 1),
    matched_orders_count: Number(r.matched_orders_count ?? 0),
    channels: parseJsonSafe<string[]>(r.channels ?? r.channels_json, [
      'telegram',
      'bark',
      'webhook',
    ]),
    last_eval_note: r.last_eval_note ? String(r.last_eval_note) : null,
    updated_at: (r.updated_at as number | string | null) ?? null,
    version: typeof r.version === 'number' ? r.version : undefined,
  };
}

export function normalizeSettingsMap(raw: unknown): Record<string, SettingEntry> {
  const map: Record<string, SettingEntry> = {};
  if (!raw || typeof raw !== 'object') return map;

  const ingestItem = (keyHint: string, val: unknown, groupHint?: string) => {
    if (Array.isArray(val)) {
      for (const item of val) {
        if (item && typeof item === 'object') {
          const k = String((item as Record<string, unknown>).key || '');
          if (k) ingestItem(k, item, keyHint);
        }
      }
      return;
    }
    if (val && typeof val === 'object') {
      const obj = val as Record<string, unknown>;
      if ('key' in obj || 'is_configured' in obj || 'value' in obj || 'is_encrypted' in obj) {
        const k = String(obj.key || keyHint);
        map[k] = {
          key: k,
          group_name: String(obj.group_name || groupHint || ''),
          value: (obj.value ?? obj.value_text ?? null) as SettingEntry['value'],
          is_encrypted: Boolean(obj.is_encrypted),
          is_configured: Boolean(obj.is_configured),
          masked_value: (obj.masked_value as string | null) ?? null,
          version: typeof obj.version === 'number' ? obj.version : undefined,
          updated_at: (obj.updated_at as number | string | null) ?? null,
        };
        return;
      }
      // Nested group dictionary
      for (const [subKey, subVal] of Object.entries(obj)) {
        ingestItem(subKey, subVal, keyHint);
      }
      return;
    }
    map[keyHint] = {
      key: keyHint,
      group_name: groupHint,
      value: (val ?? null) as SettingEntry['value'],
      is_encrypted: false,
      is_configured: val !== null && val !== undefined && val !== '',
    };
  };

  const root = raw as Record<string, unknown>;
  if (Array.isArray(root.items)) {
    for (const item of root.items) {
      if (item && typeof item === 'object') {
        const k = String((item as Record<string, unknown>).key || '');
        if (k) ingestItem(k, item);
      }
    }
  } else if (root.groups && typeof root.groups === 'object') {
    for (const [grp, entries] of Object.entries(root.groups as Record<string, unknown>)) {
      if (Array.isArray(entries)) {
        for (const item of entries) {
          if (item && typeof item === 'object') {
            const k = String((item as Record<string, unknown>).key || '');
            if (k) ingestItem(k, item, grp);
          }
        }
      } else {
        ingestItem(grp, entries, grp);
      }
    }
  } else if (root.settings && typeof root.settings === 'object') {
    ingestItem('settings', root.settings);
  } else {
    for (const [k, v] of Object.entries(root)) {
      ingestItem(k, v);
    }
  }

  return map;
}

export const api = {
  // Auth
  async getMe(): Promise<AuthMeResponse> {
    try {
      return await requestJson<AuthMeResponse>('/api/v1/auth/me', {
        suppress401Event: true,
      });
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        return { authenticated: false, username: '' };
      }
      throw err;
    }
  },

  async login(username: string, password: string): Promise<AuthMeResponse> {
    return requestJson<AuthMeResponse>('/api/v1/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
      suppress401Event: true,
    });
  },

  async logout(): Promise<void> {
    await requestJson('/api/v1/auth/logout', {
      method: 'POST',
      suppress401Event: true,
    });
  },

  // Dashboard & Scheduler Control
  async getDashboard(): Promise<DashboardResponse> {
    return requestJson<DashboardResponse>('/api/v1/dashboard');
  },

  async getSchedulerStatus(): Promise<SchedulerStatus> {
    return requestJson<SchedulerStatus>('/api/v1/scheduler/status');
  },

  async pauseScheduler(): Promise<SchedulerToggleResponse> {
    return requestJson<SchedulerToggleResponse>('/api/v1/scheduler/pause', {
      method: 'POST',
    });
  },

  async resumeScheduler(): Promise<SchedulerToggleResponse> {
    return requestJson<SchedulerToggleResponse>('/api/v1/scheduler/resume', {
      method: 'POST',
    });
  },

  // Products
  async getProducts(filters: ProductFilters = {}): Promise<ProductsListResponse> {
    const params = new URLSearchParams();
    if (filters.is_special !== undefined) {
      params.set('is_special', String(filters.is_special));
    }
    if (filters.stock_status && filters.stock_status !== 'all') {
      params.set('stock_status', filters.stock_status);
    }
    if (filters.region_code && filters.region_code !== 'all') {
      params.set('region_code', filters.region_code);
    }
    if (filters.line_tier && filters.line_tier !== 'all') {
      params.set('line_tier', filters.line_tier);
    }
    if (filters.min_score !== undefined && filters.min_score > 0) {
      params.set('min_score', String(filters.min_score));
    }
    if (filters.q && filters.q.trim()) {
      params.set('q', filters.q.trim());
    }
    const qs = params.toString();
    const res = await requestJson<{ items?: unknown[]; total?: number }>(
      `/api/v1/products${qs ? `?${qs}` : ''}`,
    );
    const items = (res.items || []).map(normalizeProduct);
    return {
      items,
      total: typeof res.total === 'number' ? res.total : items.length,
    };
  },

  async batchAddProducts(payload: BatchAddProductsRequest): Promise<{ items?: Product[]; added?: number }> {
    return requestJson('/api/v1/products/batch', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async probeProduct(pid: number): Promise<Product | Record<string, unknown>> {
    return requestJson(`/api/v1/products/${pid}/probe`, {
      method: 'POST',
    });
  },

  async watchProduct(
    pid: number,
    options: { channels?: string[]; probe_now?: boolean } = {},
  ): Promise<WatchToggleResponse> {
    const res = await requestJson<Record<string, unknown>>(
      `/api/v1/products/${pid}/watch`,
      {
        method: 'POST',
        body: JSON.stringify(options),
      },
    );
    return {
      ok: Boolean(res.ok ?? true),
      watching: Boolean(res.watching ?? true),
      product: res.product ? normalizeProduct(res.product) : null,
      pid_rule: res.pid_rule ? normalizePidRule(res.pid_rule) : null,
    };
  },

  async unwatchProduct(pid: number): Promise<WatchToggleResponse> {
    const res = await requestJson<Record<string, unknown>>(
      `/api/v1/products/${pid}/watch`,
      {
        method: 'DELETE',
      },
    );
    return {
      ok: Boolean(res.ok ?? true),
      watching: Boolean(res.watching ?? false),
      product: res.product ? normalizeProduct(res.product) : null,
      pid_rule: null,
    };
  },

  async getRecentProbes(limit = 100): Promise<RecentProbesResponse> {
    const res = await requestJson<{ items?: unknown[]; total?: number }>(
      `/api/v1/probes/recent?limit=${limit}`,
    );
    const items = (res.items || []).map(normalizeProbeLogEntry);
    return {
      items,
      total: typeof res.total === 'number' ? res.total : items.length,
    };
  },

  // Frontier Sniffer
  async getFrontier(): Promise<FrontierStateResponse> {
    return requestJson<FrontierStateResponse>('/api/v1/frontier');
  },

  async scanFrontier(startPid: number, endPid: number): Promise<Record<string, unknown>> {
    return requestJson('/api/v1/frontier/scan', {
      method: 'POST',
      body: JSON.stringify({ start_pid: startPid, end_pid: endPid }),
    });
  },

  // Single-PID Rules
  async getPidRules(): Promise<PidRulesResponse> {
    const res = await requestJson<{ items?: unknown[] }>('/api/v1/pid-rules');
    return {
      items: (res.items || [])
        .map(normalizePidRule)
        .filter((x): x is PidWatchRule => x !== null),
    };
  },

  async createPidRule(payload: Record<string, unknown>): Promise<PidWatchRule> {
    const res = await requestJson<unknown>('/api/v1/pid-rules', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    return normalizePidRule((res as { item?: unknown })?.item ?? res) as PidWatchRule;
  },

  async updatePidRule(id: number, payload: Record<string, unknown>): Promise<PidWatchRule> {
    try {
      const res = await requestJson<unknown>(`/api/v1/pid-rules/${id}`, {
        method: 'PATCH',
        body: JSON.stringify(payload),
      });
      return normalizePidRule((res as { item?: unknown })?.item ?? res) as PidWatchRule;
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
        const res = await requestJson<unknown>('/api/v1/pid-rules', {
          method: 'PATCH',
          body: JSON.stringify({ id, ...payload }),
        });
        return normalizePidRule((res as { item?: unknown })?.item ?? res) as PidWatchRule;
      }
      throw err;
    }
  },

  async deletePidRule(id: number): Promise<void> {
    try {
      await requestJson(`/api/v1/pid-rules/${id}`, {
        method: 'DELETE',
      });
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
        await requestJson(`/api/v1/pid-rules?id=${id}`, {
          method: 'DELETE',
        });
        return;
      }
      throw err;
    }
  },

  // Value Snipe Rules
  async getValueRules(): Promise<ValueRulesResponse> {
    const res = await requestJson<{ items?: unknown[]; presets?: unknown[] }>(
      '/api/v1/value-rules',
    );
    return {
      items: (res.items || []).map(normalizeValueRule),
      presets: (res.presets || []) as ValueRulesResponse['presets'],
    };
  },

  async createValueRule(payload: Record<string, unknown>): Promise<ValueSnipeRule> {
    const res = await requestJson<unknown>('/api/v1/value-rules', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    return normalizeValueRule((res as { item?: unknown })?.item ?? res);
  },

  async updateValueRule(id: number, payload: Record<string, unknown>): Promise<ValueSnipeRule> {
    try {
      const res = await requestJson<unknown>(`/api/v1/value-rules/${id}`, {
        method: 'PATCH',
        body: JSON.stringify(payload),
      });
      return normalizeValueRule((res as { item?: unknown })?.item ?? res);
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
        const res = await requestJson<unknown>('/api/v1/value-rules', {
          method: 'PATCH',
          body: JSON.stringify({ id, ...payload }),
        });
        return normalizeValueRule((res as { item?: unknown })?.item ?? res);
      }
      throw err;
    }
  },

  async deleteValueRule(id: number): Promise<void> {
    try {
      await requestJson(`/api/v1/value-rules/${id}`, {
        method: 'DELETE',
      });
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
        await requestJson(`/api/v1/value-rules?id=${id}`, {
          method: 'DELETE',
        });
        return;
      }
      throw err;
    }
  },

  async simulateValueRule(criteria: SimulationCriteria): Promise<SimulationResponse> {
    return requestJson<SimulationResponse>('/api/v1/value-rules/simulate', {
      method: 'POST',
      body: JSON.stringify(criteria),
    });
  },

  // Orders
  async getOrders(): Promise<OrdersListResponse> {
    const res = await requestJson<OrdersListResponse>('/api/v1/orders');
    return {
      items: res.items || [],
      total: typeof res.total === 'number' ? res.total : (res.items || []).length,
    };
  },

  async resetOrder(orderId: number): Promise<Record<string, unknown>> {
    return requestJson(`/api/v1/orders/${orderId}/reset`, {
      method: 'POST',
    });
  },

  // Events
  async getEvents(): Promise<EventsListResponse> {
    const res = await requestJson<EventsListResponse>('/api/v1/events');
    return {
      items: res.items || [],
      rss_feed_path: res.rss_feed_path || '/feed.xml',
    };
  },

  // Browser Guard
  async getBrowserStatus(): Promise<BrowserStatus> {
    const res = await requestJson<BrowserStatus | { browser: BrowserStatus }>(
      '/api/v1/browser/status',
    );
    if (res && typeof res === 'object' && 'browser' in res && res.browser) {
      return res.browser;
    }
    return res as BrowserStatus;
  },

  async verifyBrowser(): Promise<BrowserStatus | Record<string, unknown>> {
    return requestJson('/api/v1/browser/verify', {
      method: 'POST',
    });
  },

  async takeoverBrowser(targetUrl?: string): Promise<TakeoverResponse> {
    return requestJson<TakeoverResponse>('/api/v1/browser/takeover', {
      method: 'POST',
      body: JSON.stringify(targetUrl ? { target_url: targetUrl } : {}),
    });
  },

  // Settings & Notifications & Backup
  async getSettings(): Promise<Record<string, SettingEntry>> {
    const raw = await requestJson<unknown>('/api/v1/settings');
    return normalizeSettingsMap(raw);
  },

  async patchSettings(updates: Record<string, unknown>): Promise<Record<string, SettingEntry>> {
    const raw = await requestJson<unknown>('/api/v1/settings', {
      method: 'PATCH',
      body: JSON.stringify({ settings: updates, ...updates }),
    });
    return normalizeSettingsMap(raw);
  },

  async testNotification(
    channel: 'telegram' | 'bark' | 'webhook',
  ): Promise<NotificationTestResponse> {
    return requestJson<NotificationTestResponse>(`/api/v1/notifications/${channel}/test`, {
      method: 'POST',
    });
  },

  async exportBackup(): Promise<Record<string, unknown>> {
    return requestJson<Record<string, unknown>>('/api/v1/backup/export');
  },

  async importBackup(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
    return requestJson<Record<string, unknown>>('/api/v1/backup/import', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
};
