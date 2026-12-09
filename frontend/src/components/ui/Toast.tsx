import React, { createContext, useCallback, useContext, useState } from 'react';
import { createPortal } from 'react-dom';
import { AlertCircle, CheckCircle2, Info, X } from 'lucide-react';
import { cn } from '@/lib/utils';

export interface ToastItem {
  id: number;
  title: string;
  description?: string;
  tone?: 'success' | 'warning' | 'error' | 'info';
}

interface ToastContextValue {
  pushToast: (toast: Omit<ToastItem, 'id'>) => void;
}

const ToastContext = createContext<ToastContextValue>({
  pushToast: () => {},
});

let nextToastId = 1;

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  const dismiss = useCallback((id: number) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const pushToast = useCallback(
    (toast: Omit<ToastItem, 'id'>) => {
      const id = nextToastId++;
      setToasts((prev) => [...prev.slice(-4), { ...toast, id }]);
      window.setTimeout(() => {
        dismiss(id);
      }, 4200);
    },
    [dismiss],
  );

  return (
    <ToastContext.Provider value={{ pushToast }}>
      {children}
      {toasts.length > 0 &&
        createPortal(
          <div
            aria-live="polite"
            className="fixed bottom-4 right-4 z-[80] flex flex-col gap-2 w-[calc(100vw-2rem)] max-w-sm pointer-events-none"
          >
            {toasts.map((t) => {
              const tone = t.tone || 'info';
              return (
                <div
                  key={t.id}
                  className={cn(
                    'pointer-events-auto flex items-start gap-2.5 p-3.5 rounded-xl border bg-surface overlay-elevation text-xs',
                    tone === 'success' && 'border-[var(--emerald-border)]',
                    tone === 'warning' && 'border-[var(--amber-border)]',
                    tone === 'error' && 'border-[var(--crimson-border)]',
                    tone === 'info' && 'border-border',
                  )}
                >
                  <div className="mt-0.5 shrink-0">
                    {tone === 'success' && (
                      <CheckCircle2 className="w-4 h-4 text-[var(--emerald-fg)]" />
                    )}
                    {tone === 'warning' && (
                      <AlertCircle className="w-4 h-4 text-[var(--amber-fg)]" />
                    )}
                    {tone === 'error' && (
                      <AlertCircle className="w-4 h-4 text-[var(--crimson-fg)]" />
                    )}
                    {tone === 'info' && <Info className="w-4 h-4 text-fg-secondary" />}
                  </div>
                  <div className="min-w-0 flex-1">
                    <p className="font-semibold text-fg leading-snug">{t.title}</p>
                    {t.description && (
                      <p className="mt-0.5 text-fg-secondary leading-relaxed num-tabular break-words">
                        {t.description}
                      </p>
                    )}
                  </div>
                  <button
                    type="button"
                    onClick={() => dismiss(t.id)}
                    aria-label="关闭通知"
                    className="p-0.5 rounded text-fg-muted hover:text-fg cursor-pointer"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
              );
            })}
          </div>,
          document.body,
        )}
    </ToastContext.Provider>
  );
}

export function useToast() {
  return useContext(ToastContext);
}
