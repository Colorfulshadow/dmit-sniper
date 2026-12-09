import React, { useState } from 'react';
import { Eye, EyeOff, Lock, Moon, Crosshair, Sun } from 'lucide-react';
import { api } from '@/api/client';
import { Button } from '@/components/ui/Primitives';
import { useTheme } from '@/lib/theme';

export function LoginPage({ onSuccess }: { onSuccess: () => void }) {
  const { theme, toggleTheme } = useTheme();
  const [username, setUsername] = useState('admin');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!password.trim()) {
      setError('请输入管理员密码');
      return;
    }
    setLoading(true);
    setError(null);
    try {
      await api.login(username.trim() || 'admin', password);
      onSuccess();
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录验证失败，请核对管理员凭据');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen flex flex-col bg-bg text-fg">
      <div className="flex items-center justify-end p-4">
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={toggleTheme}
          aria-label="切换深浅主题"
        >
          {theme === 'dark' ? (
            <>
              <Sun className="w-3.5 h-3.5" />
              浅色模式
            </>
          ) : (
            <>
              <Moon className="w-3.5 h-3.5" />
              深色盯盘
            </>
          )}
        </Button>
      </div>

      <div className="flex-1 flex items-center justify-center px-4 pb-12">
        <div className="w-full max-w-sm rounded-xl bg-surface border border-border p-6">
          <div className="flex items-center gap-3 mb-5">
            <div className="w-9 h-9 rounded-lg bg-surface-subtle border border-border flex items-center justify-center text-[var(--emerald-fg)]">
              <Crosshair className="w-5 h-5" />
            </div>
            <div>
              <h1 className="text-base font-semibold text-fg leading-tight">
                DMIT Sniper 控制台
              </h1>
              <p className="text-xs text-fg-muted mt-0.5">
                特殊 PID 直连监控与自动锁单系统
              </p>
            </div>
          </div>

          <form onSubmit={handleSubmit} className="space-y-4">
            <div>
              <label
                htmlFor="login-username"
                className="block text-xs font-medium text-fg-secondary mb-1.5"
              >
                管理员账号
              </label>
              <input
                id="login-username"
                type="text"
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="w-full h-9 px-3 rounded-lg bg-surface-subtle border border-border text-sm text-fg focus:bg-surface transition-colors"
                placeholder="admin"
              />
            </div>

            <div>
              <label
                htmlFor="login-password"
                className="block text-xs font-medium text-fg-secondary mb-1.5"
              >
                管理员密码
              </label>
              <div className="relative">
                <input
                  id="login-password"
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="current-password"
                  autoFocus
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  className="w-full h-9 pl-3 pr-9 rounded-lg bg-surface-subtle border border-border text-sm text-fg focus:bg-surface transition-colors"
                  placeholder="输入 ADMIN_PASSWORD"
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((v) => !v)}
                  aria-label={showPassword ? '隐藏密码' : '显示密码'}
                  className="absolute right-2.5 top-1/2 -translate-y-1/2 text-fg-muted hover:text-fg cursor-pointer"
                >
                  {showPassword ? (
                    <EyeOff className="w-4 h-4" />
                  ) : (
                    <Eye className="w-4 h-4" />
                  )}
                </button>
              </div>
            </div>

            {error && (
              <div
                role="alert"
                className="px-3 py-2 rounded-lg badge-crimson text-xs leading-relaxed"
              >
                {error}
              </div>
            )}

            <Button
              type="submit"
              variant="primary"
              size="md"
              loading={loading}
              className="w-full"
            >
              <Lock className="w-3.5 h-3.5" />
              登录控制台
            </Button>
          </form>

          <p className="mt-4 pt-3.5 border-t border-border-subtle text-[11px] text-fg-muted leading-relaxed">
            单管理员自托管保护 · 敏感令牌均采用 Fernet 静态加密落盘，会话通过签名 HttpOnly Cookie 校验。
          </p>
        </div>
      </div>
    </div>
  );
}
