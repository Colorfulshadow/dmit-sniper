import React from 'react';
import { Loader2 } from 'lucide-react';
import { cn } from '@/lib/utils';

export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: 'primary' | 'secondary' | 'outline' | 'ghost' | 'emerald' | 'danger';
  size?: 'xs' | 'sm' | 'md';
  loading?: boolean;
}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant = 'secondary', size = 'sm', loading = false, disabled, children, ...props }, ref) => {
    const variants: Record<NonNullable<ButtonProps['variant']>, string> = {
      primary:
        'bg-accent text-accent-fg hover:opacity-90 border border-transparent font-medium',
      secondary:
        'bg-surface-subtle text-fg hover:bg-surface-muted border border-border font-medium',
      outline:
        'bg-surface text-fg hover:bg-surface-subtle border border-border font-medium',
      ghost:
        'bg-transparent text-fg-secondary hover:text-fg hover:bg-surface-subtle border border-transparent',
      emerald:
        'btn-emerald-solid border border-transparent font-medium',
      danger:
        'btn-crimson-solid border border-transparent font-medium',
    };

    const sizes: Record<NonNullable<ButtonProps['size']>, string> = {
      xs: 'h-7 px-2.5 text-xs rounded-md gap-1.5',
      sm: 'h-8 px-3 text-xs rounded-lg gap-1.5',
      md: 'h-9 px-4 text-sm rounded-lg gap-2',
    };

    return (
      <button
        ref={ref}
        disabled={disabled || loading}
        className={cn(
          'inline-flex items-center justify-center whitespace-nowrap transition-colors duration-150 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed select-none',
          variants[variant],
          sizes[size],
          className,
        )}
        {...props}
      >
        {loading && <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" />}
        {children}
      </button>
    );
  },
);
Button.displayName = 'Button';

export function Badge({
  tone = 'neutral',
  className,
  children,
}: {
  tone?: 'neutral' | 'emerald' | 'amber' | 'crimson' | 'indigo' | 'teal';
  className?: string;
  children: React.ReactNode;
}) {
  const tones = {
    neutral: 'bg-surface-subtle border-border text-fg-secondary',
    emerald: 'badge-emerald',
    amber: 'badge-amber',
    crimson: 'badge-crimson',
    indigo: 'badge-indigo',
    teal: 'badge-teal',
  };
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1 px-2 py-0.5 text-xs font-medium rounded-md border leading-tight select-none',
        tones[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

export function StockBadge({ status }: { status: string | null | undefined }) {
  const s = (status || 'unknown').toLowerCase();
  if (s === 'in_stock') {
    return (
      <Badge tone="emerald">
        <span className="w-1.5 h-1.5 rounded-full bg-current" />
        现货可买
      </Badge>
    );
  }
  if (s === 'gated') {
    return (
      <Badge tone="crimson">
        <span className="w-1.5 h-1.5 rounded-full bg-current" />
        门禁拦截
      </Badge>
    );
  }
  if (s === 'out_of_stock') {
    return <Badge tone="neutral">缺货盯盘</Badge>;
  }
  if (s === 'not_found') {
    return <Badge tone="neutral" className="text-fg-muted">未开放空号</Badge>;
  }
  return <Badge tone="neutral" className="text-fg-muted">待首次探测</Badge>;
}

export function LineTierBadge({ tier }: { tier: string | null | undefined }) {
  const t = (tier || 'other').toLowerCase();
  if (t === 'pro') {
    return <Badge tone="indigo">CN2 GIA · Pro</Badge>;
  }
  if (t === 'eb') {
    return <Badge tone="teal">CMIN2 · EB</Badge>;
  }
  if (t === 't1') {
    return <Badge tone="neutral">Tier 1 · Intl</Badge>;
  }
  return <Badge tone="neutral">常规线路</Badge>;
}

export function GradeBadge({
  score,
  grade,
  compact = false,
}: {
  score: number | null | undefined;
  grade: string | null | undefined;
  compact?: boolean;
}) {
  const numericScore = typeof score === 'number' && Number.isFinite(score) ? score : null;
  const resolvedGrade =
    grade && grade !== '-'
      ? grade.toUpperCase()
      : numericScore !== null && numericScore > 0
        ? numericScore >= 88
          ? 'S'
          : numericScore >= 75
            ? 'A'
            : numericScore >= 60
              ? 'B'
              : 'C'
        : '-';

  const isS = resolvedGrade === 'S' || (numericScore !== null && numericScore >= 88);

  if (numericScore === null || numericScore <= 0 || resolvedGrade === '-') {
    return (
      <Badge tone="neutral" className="num-tabular text-fg-muted">
        未估值
      </Badge>
    );
  }

  return (
    <Badge
      tone={isS ? 'amber' : 'neutral'}
      className={cn('num-tabular font-semibold', compact ? 'px-1.5' : 'px-2')}
    >
      <span>{resolvedGrade}级</span>
      <span className="opacity-60">·</span>
      <span>{numericScore}分</span>
    </Badge>
  );
}

export function HealthBadge({
  status,
  silentCooldown = false,
}: {
  status: string | null | undefined;
  silentCooldown?: boolean;
}) {
  const s = (status || 'unconfigured').toLowerCase();
  if (silentCooldown || s === 'cooldown_retrying') {
    return (
      <Badge tone="neutral" className="num-tabular">
        <span className="w-1.5 h-1.5 rounded-full bg-current opacity-75" />
        短时静默冷却重验 (10s)
      </Badge>
    );
  }
  if (s === 'healthy') {
    return (
      <Badge tone="emerald">
        <span className="w-1.5 h-1.5 rounded-full bg-current" />
        引擎健康在线
      </Badge>
    );
  }
  if (s === 'challenge_gated') {
    return (
      <Badge tone="crimson">
        <span className="w-1.5 h-1.5 rounded-full bg-current" />
        验证门禁熔断
      </Badge>
    );
  }
  if (s === 'login_expired') {
    return (
      <Badge tone="crimson">
        <span className="w-1.5 h-1.5 rounded-full bg-current" />
        登录会话过期
      </Badge>
    );
  }
  if (s === 'proxy_error') {
    return (
      <Badge tone="crimson">
        <span className="w-1.5 h-1.5 rounded-full bg-current" />
        代理连接异常
      </Badge>
    );
  }
  return <Badge tone="amber">会话待核验</Badge>;
}

export function Switch({
  checked,
  onChange,
  disabled = false,
  label,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  disabled?: boolean;
  label?: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => !disabled && onChange(!checked)}
      className={cn(
        'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors duration-150 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed',
        checked
          ? 'bg-[#047857] border-[#047857]'
          : 'bg-surface-muted border-border',
      )}
    >
      <span
        className={cn(
          'inline-block h-3.5 w-3.5 rounded-full bg-white transition-transform duration-150',
          checked ? 'translate-x-4' : 'translate-x-0.5',
        )}
      />
    </button>
  );
}

export function Skeleton({ className }: { className?: string }) {
  return (
    <div
      className={cn(
        'animate-pulse rounded-lg bg-surface-muted/70',
        className,
      )}
    />
  );
}
