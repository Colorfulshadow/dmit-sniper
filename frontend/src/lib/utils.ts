import { clsx, type ClassValue } from 'clsx';
import { twMerge } from 'tailwind-merge';

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

export function toEpochMs(value: number | string | null | undefined): number | null {
  if (value === null || value === undefined || value === '') return null;
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || value <= 0) return null;
    // Unix seconds (< year 5138 in seconds) vs milliseconds
    return value < 1e11 ? value * 1000 : value;
  }
  const num = Number(value);
  if (Number.isFinite(num) && num > 0) {
    return num < 1e11 ? num * 1000 : num;
  }
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : parsed;
}

export function formatRelativeTime(
  value: number | string | null | undefined,
  nowMs: number = Date.now(),
): string {
  const ms = toEpochMs(value);
  if (!ms) return '尚未探测';
  const diffSec = Math.max(0, Math.floor((nowMs - ms) / 1000));
  if (diffSec < 3) return '刚刚';
  if (diffSec < 60) return `${diffSec}s 前`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m 前`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h 前`;
  const diffDay = Math.floor(diffHr / 24);
  return `${diffDay}d 前`;
}

export function formatDateTime(value: number | string | null | undefined): string {
  const ms = toEpochMs(value);
  if (!ms) return '—';
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function formatShortTime(value: number | string | null | undefined): string {
  const ms = toEpochMs(value);
  if (!ms) return '—';
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function formatClockTime(value: number | string | null | undefined): string {
  const ms = toEpochMs(value);
  if (!ms) return '—';
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function isHighFreqWatched(p: {
  pid_rule?: { status?: string } | null;
  probe_tier?: string | null;
}): boolean {
  return Boolean(
    (p.pid_rule && p.pid_rule.status !== 'paused') || p.probe_tier === 'snipe',
  );
}

export function formatProductHardware(p: {
  cpu_cores?: number | null;
  ram_gb?: number | null;
  disk_gb?: number | null;
  traffic_gb?: number | null;
  port_gbps?: number | null;
  raw_specs?: string | null;
  stock_status?: string | null;
}): string {
  const parts: string[] = [];
  if (p.cpu_cores && p.cpu_cores > 0) parts.push(`${p.cpu_cores}C`);
  if (p.ram_gb && p.ram_gb > 0) parts.push(`${p.ram_gb}G`);
  if (p.disk_gb && p.disk_gb > 0) parts.push(`${p.disk_gb}G SSD`);
  if (p.traffic_gb && p.traffic_gb > 0) {
    parts.push(
      p.traffic_gb >= 1000 && p.traffic_gb % 1000 === 0
        ? `${p.traffic_gb / 1000}TB 流量`
        : `${p.traffic_gb}G 流量`,
    );
  }
  if (p.port_gbps && p.port_gbps > 0) {
    parts.push(
      p.port_gbps >= 1
        ? `${p.port_gbps}Gbps`
        : `${Math.round(p.port_gbps * 1000)}Mbps`,
    );
  }
  const raw = (p.raw_specs || '').trim();
  if (parts.length >= 2) return parts.join(' · ');
  if (parts.length === 1) return raw ? `${parts[0]} · ${raw}` : parts[0];
  if (raw) return raw;
  if (p.stock_status === 'out_of_stock') {
    return '当前缺货（放货时自动提取实时规格）';
  }
  return '待首次放货提取硬件规格';
}

export function formatUsd(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '') return '—';
  const num = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(num)) return String(value);
  return `$${num.toFixed(2)}`;
}

export const CYCLE_LABELS: Record<string, string> = {
  monthly: '月付',
  quarterly: '季付',
  semiannually: '半年付',
  annually: '年付',
  biennially: '两年付',
  triennially: '三年付',
};

export function formatCycle(cycle: string | null | undefined): string {
  if (!cycle) return '—';
  const key = cycle.toLowerCase();
  return CYCLE_LABELS[key] ?? cycle;
}

export const ALL_BILLING_CYCLES = [
  'annually',
  'biennially',
  'triennially',
  'semiannually',
  'quarterly',
  'monthly',
] as const;

export const REGION_LABELS: Record<string, string> = {
  LAX: '美西洛杉矶 · LAX',
  HKG: '中国香港 · HKG',
  TYO: '日本东京 · TYO',
  SJC: '美西圣何塞 · SJC',
  OTHER: '其他地区 · OTHER',
};

export const LINE_TIER_LABELS: Record<string, { short: string; full: string }> = {
  pro: { short: 'CN2 GIA', full: 'CN2 GIA (Pro)' },
  eb: { short: 'CMIN2', full: 'CMIN2 (EB)' },
  t1: { short: 'Tier 1', full: 'Tier 1 (国际)' },
  other: { short: '常规线路', full: '常规线路 (Other)' },
};

/**
 * Extracts PID integer(s) from arbitrary user paste text:
 * - "https://www.dmit.io/cart.php?a=add&pid=186&language=english"
 * - "186, 188, 245-248"
 * - "pid 256"
 */
export function extractPidsFromText(raw: string): number[] {
  if (!raw.trim()) return [];
  const found = new Set<number>();

  // 1. Match pid=XXX in URLs
  const urlMatches = raw.matchAll(/[?&]pid=(\d{1,6})\b/gi);
  for (const m of urlMatches) {
    const pid = Number(m[1]);
    if (pid > 0 && pid <= 999999) found.add(pid);
  }

  // Strip URLs so port numbers or other query digits aren't double-parsed
  const stripped = raw.replace(/https?:\/\/\S+/gi, ' ');

  // 2. Match explicit ranges like 220-235 or 220..235 (capped at 100 span per range)
  const rangeMatches = stripped.matchAll(/\b(\d{1,6})\s*(?:-|\.\.|~)\s*(\d{1,6})\b/g);
  for (const m of rangeMatches) {
    const start = Number(m[1]);
    const end = Number(m[2]);
    if (start > 0 && end >= start && end - start <= 100) {
      for (let p = start; p <= end; p++) found.add(p);
    }
  }

  // 3. Match standalone integers
  const withoutRanges = stripped.replace(/\b\d{1,6}\s*(?:-|\.\.|~)\s*\d{1,6}\b/g, ' ');
  const numMatches = withoutRanges.matchAll(/\b(\d{1,6})\b/g);
  for (const m of numMatches) {
    const pid = Number(m[1]);
    if (pid > 0 && pid <= 999999) found.add(pid);
  }

  return Array.from(found).sort((a, b) => a - b);
}

export function extractSinglePidCommand(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const urlMatch = trimmed.match(/[?&]pid=(\d{1,6})\b/i);
  if (urlMatch) return Number(urlMatch[1]);
  const directMatch = trimmed.match(/^(?:pid\s*#?\s*|#)?(\d{1,6})$/i);
  if (directMatch) return Number(directMatch[1]);
  return null;
}

export async function copyTextSafe(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below
  }
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.style.position = 'fixed';
    area.style.left = '-9999px';
    document.body.appendChild(area);
    area.focus();
    area.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}
