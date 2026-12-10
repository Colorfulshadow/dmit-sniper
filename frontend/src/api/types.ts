export type StockStatus = 'in_stock' | 'out_of_stock' | 'not_found' | 'gated' | 'unknown';
export type RegionCode = 'LAX' | 'HKG' | 'TYO' | 'SJC' | 'OTHER';
export type LineTier = 'pro' | 'eb' | 't1' | 'other';
export type ProbeTier =
  | 'snipe'
  | 'frontier'
  | 'watchlist'
  | 'special_low'
  | 'regular'
  | 'catalog';
export type BillingCycle =
  | 'monthly'
  | 'quarterly'
  | 'semiannually'
  | 'annually'
  | 'biennially'
  | 'triennially';

export interface AuthMeResponse {
  authenticated: boolean;
  username: string;
}

export interface BrowserStatus {
  health_status:
    | 'healthy'
    | 'unconfigured'
    | 'cooldown_retrying'
    | 'challenge_gated'
    | 'login_expired'
    | 'proxy_error'
    | string;
  masked_email: string | null;
  credit_balance_usd: string | number | null;
  cart_item_count: number;
  available_gateways: string[];
  last_verified_at: number | string | null;
  last_gate_ray_id: string | null;
  last_error_message: string | null;
  platform: 'windows' | 'linux' | string;
  novnc_available: boolean;
  auto_recovery_enabled?: boolean;
  recovery_attempt?: number;
  next_auto_recovery_at?: number | string | null;
  gate_silent_cooldown?: boolean;
  gate_strike_count?: number;
}

export interface SchedulerStatus {
  paused: boolean;
  user_paused?: boolean;
  gate_paused?: boolean;
  next_snipe_poll_at: number | string | null;
  snipe_poll_seconds: number;
  special_low_poll_seconds?: number;
  regular_poll_seconds?: number;
  active_snipe_pids_count: number;
  active_watchlist_pids_count: number;
  active_regular_pids_count?: number;
  in_stock_special_count: number;
}

export interface SchedulerToggleResponse extends SchedulerStatus {
  ok: boolean;
  scheduler: SchedulerStatus;
}

export interface LimitsStatus {
  live_orders_enabled: boolean;
  global_daily_order_limit: number;
  daily_auto_orders_used: number;
  daily_auto_orders_remaining: number;
}

export interface NotificationDelivery {
  id: number;
  event_id?: number;
  channel: 'telegram' | 'bark' | 'webhook' | string;
  status: 'pending' | 'sending' | 'sent' | 'failed' | string;
  attempts: number;
  next_retry_at: number | string | null;
  error_summary: string | null;
}

export interface EventItem {
  id: number;
  ts: number | string;
  kind: 'restock' | 'new_pid' | 'snipe_order' | 'promo' | 'gate_alert' | 'system' | string;
  severity: 'info' | 'success' | 'warning' | 'critical' | string;
  pid: number | null;
  order_id: number | null;
  title: string;
  message: string;
  action_url: string | null;
  deliveries?: NotificationDelivery[];
}

export interface DashboardResponse {
  browser: BrowserStatus;
  scheduler: SchedulerStatus;
  limits: LimitsStatus;
  recent_events: EventItem[];
}

export interface CycleQuoteItem {
  cycle: BillingCycle | string;
  raw_label?: string;
  order_usd: string | number;
  annual_usd: string | number;
}

export interface PidWatchRule {
  id: number;
  pid: number;
  mode: 'watch_only' | 'dry_run' | 'auto_buy';
  status:
    | 'armed'
    | 'queued'
    | 'verifying'
    | 'submitting'
    | 'completed'
    | 'needs_review'
    | 'paused'
    | string;
  preferred_cycles: string[];
  max_order_usd: string | null;
  expected_name: string | null;
  payment_policy: 'credit_or_manual' | 'manual_invoice' | 'credit_only';
  custom_options: Record<string, string>;
  channels: string[];
  updated_at?: number | string | null;
  version?: number;
}

export interface Product {
  pid: number;
  name: string;
  is_special: boolean;
  probe_tier: ProbeTier | string;
  stock_status: StockStatus | string;
  region_code: RegionCode | string;
  line_tier: LineTier | string;
  cpu_cores: number | null;
  ram_gb: number | null;
  disk_gb: number | null;
  traffic_gb: number | null;
  port_gbps: number | null;
  raw_specs: string | null;
  cycles: Record<string, CycleQuoteItem> | CycleQuoteItem[] | null;
  options: Record<string, Array<[string, string] | { value: string; label: string }>> | null;
  min_annual_usd: number | string | null;
  best_cycle: string | null;
  value_score: number | null;
  value_grade: 'S' | 'A' | 'B' | 'C' | '-' | string | null;
  discovery_source: 'seed' | 'manual' | 'frontier' | 'announcement' | 'catalog' | string;
  first_seen_at: number | string | null;
  last_probed_at: number | string | null;
  last_probe_ms: number | null;
  last_in_stock_at: number | string | null;
  pid_rule: PidWatchRule | null;
}

export interface ProductsListResponse {
  items: Product[];
  total: number;
}

export interface ProductFilters {
  is_special?: boolean;
  stock_status?: string;
  region_code?: string;
  line_tier?: string;
  min_score?: number;
  q?: string;
}

export interface BatchAddProductsRequest {
  pids: number[];
  is_special: boolean;
  probe_tier: 'snipe' | 'watchlist';
  probe_now: boolean;
}

export interface FrontierStateResponse {
  max_known_valid_pid: number;
  frontier_window_size: number;
  cursor_pid?: number;
  last_frontier_scan_at?: number | string | null;
  enable_frontier_explorer?: boolean;
  enabled?: boolean;
  scanning?: boolean;
  queued_pids?: number[];
  recent_scans?: Array<{
    pid: number;
    state?: string;
    stock_status?: string;
    probed_at?: number | string | null;
  }>;
  probed_empty_pids?: Record<string, number>;
  probe_timestamps?: Record<string, number>;
}

export interface ValueRulePreset {
  code?: string;
  preset_code?: string;
  name: string;
  description?: string;
  scope?: 'special_and_new' | 'new_only' | 'all_catalog';
  regions: string[];
  tiers: string[];
  min_cpu?: number;
  min_ram_gb?: number;
  min_disk_gb?: number;
  min_traffic_gb?: number;
  min_value_score: number;
  max_annual_usd: string;
  max_order_usd: string;
  preferred_cycles?: string[];
  payment_policy?: 'credit_or_manual' | 'manual_invoice' | 'credit_only';
  max_orders?: number;
}

export interface ValueSnipeRule {
  id: number;
  name: string;
  preset_code: string | null;
  scope: 'special_and_new' | 'new_only' | 'all_catalog';
  action: 'notify_only' | 'dry_run' | 'auto_buy';
  status: 'armed' | 'matched' | 'paused' | string;
  regions: string[];
  tiers: string[];
  include_keyword: string | null;
  exclude_keyword: string | null;
  min_cpu: number;
  min_ram_gb: number;
  min_disk_gb: number;
  min_traffic_gb: number;
  min_value_score: number;
  max_annual_usd: string | null;
  max_order_usd: string | null;
  preferred_cycles: string[];
  payment_policy: 'credit_or_manual' | 'manual_invoice' | 'credit_only';
  max_orders: number;
  matched_orders_count: number;
  channels: string[];
  last_eval_note: string | null;
  updated_at: number | string | null;
  version?: number;
}

export interface ValueRulesResponse {
  items: ValueSnipeRule[];
  presets: ValueRulePreset[];
}

export interface PidRulesResponse {
  items: PidWatchRule[];
}

export interface SimulationCriteria {
  name?: string;
  scope: 'special_and_new' | 'new_only' | 'all_catalog';
  regions: string[];
  tiers: string[];
  include_keyword?: string;
  exclude_keyword?: string;
  min_cpu?: number;
  min_ram_gb?: number;
  min_disk_gb?: number;
  min_traffic_gb?: number;
  min_value_score: number;
  max_annual_usd?: string | null;
  max_order_usd?: string | null;
  preferred_cycles: string[];
}

export interface SimulatedMatchedItem {
  pid: number;
  name: string;
  stock_status?: string;
  region_code?: string;
  line_tier?: string;
  selected_cycle?: string;
  best_cycle?: string;
  order_usd?: string | number | null;
  annual_usd?: string | number | null;
  min_annual_usd?: string | number | null;
  value_score?: number | null;
  value_grade?: string | null;
}

export interface SimulatedRejectedItem {
  pid: number;
  name: string;
  region_code?: string;
  line_tier?: string;
  min_annual_usd?: string | number | null;
  value_score?: number | null;
  value_grade?: string | null;
  reasons: string[];
}

export interface SimulationResponse {
  elapsed_ms: number;
  matched: SimulatedMatchedItem[];
  rejected_samples: SimulatedRejectedItem[];
}

export interface Order {
  id: number;
  idempotency_key: string;
  pid: number;
  product_name: string;
  trigger_source: 'pid_rule' | 'value_rule' | 'tg_command' | 'webhook_trigger' | string;
  trigger_rule_id: number | null;
  mode: 'dry_run' | 'auto_buy';
  status: 'queued' | 'verifying' | 'submitting' | 'completed' | 'failed' | 'needs_review' | string;
  billing_cycle: string | null;
  total_due_usd: string | number | null;
  payment_used: 'credit' | 'manual_invoice' | 'none' | string;
  gateway_code: string | null;
  dmit_order_id: string | null;
  dmit_invoice_id: string | null;
  invoice_url: string | null;
  is_paid: boolean;
  error_detail: string | null;
  created_at: number | string;
  finished_at: number | string | null;
}

export interface OrdersListResponse {
  items: Order[];
  total: number;
}

export interface EventsListResponse {
  items: EventItem[];
  rss_feed_path: string;
}

export interface TakeoverResponse {
  mode: 'novnc' | 'local' | string;
  novnc_url?: string | null;
  target_url?: string | null;
  message?: string | null;
}

export interface SettingEntry {
  key: string;
  group_name?: string;
  value?: string | number | boolean | null;
  is_encrypted?: boolean;
  is_configured?: boolean;
  masked_value?: string | null;
  version?: number;
  updated_at?: number | string | null;
}

export interface NotificationTestResponse {
  ok?: boolean;
  success?: boolean;
  channel: string;
  message?: string;
  detail?: string;
  error?: string;
}

export interface ProbeLogEntry {
  seq: number;
  pid: number;
  name: string;
  lane:
    | 'fast_rule'
    | 'fast_frontier'
    | 'manual'
    | 'special_low'
    | 'regular_low'
    | 'announcement'
    | string;
  lane_label: string;
  stock_status: StockStatus | string;
  elapsed_ms: number;
  probed_at: number | string;
  region_code?: string;
  line_tier?: string;
  min_annual_usd?: number | string | null;
  value_score?: number | null;
  value_grade?: string | null;
}

export interface RecentProbesResponse {
  items: ProbeLogEntry[];
  total: number;
}

export interface WatchToggleResponse {
  ok: boolean;
  watching: boolean;
  product: Product | null;
  pid_rule?: PidWatchRule | null;
}
