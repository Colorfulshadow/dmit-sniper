import React, { createContext, useCallback, useContext, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { AlertTriangle, ShieldAlert } from 'lucide-react';
import { Button } from './Primitives';

export interface ConfirmOptions {
  title: string;
  description: string;
  detail?: string;
  confirmText?: string;
  cancelText?: string;
  tone?: 'default' | 'warning' | 'danger';
}

interface ConfirmContextValue {
  confirm: (options: ConfirmOptions) => Promise<boolean>;
}

const ConfirmContext = createContext<ConfirmContextValue>({
  confirm: async () => false,
});

export function ConfirmDialogProvider({ children }: { children: React.ReactNode }) {
  const [active, setActive] = useState<ConfirmOptions | null>(null);
  const resolverRef = useRef<((result: boolean) => void) | null>(null);

  const confirm = useCallback((options: ConfirmOptions) => {
    return new Promise<boolean>((resolve) => {
      resolverRef.current = resolve;
      setActive(options);
    });
  }, []);

  const handleResolve = useCallback((result: boolean) => {
    const fn = resolverRef.current;
    resolverRef.current = null;
    setActive(null);
    if (fn) fn(result);
  }, []);

  return (
    <ConfirmContext.Provider value={{ confirm }}>
      {children}
      {active &&
        createPortal(
          <div
            className="fixed inset-0 z-[70] flex items-center justify-center p-4 bg-black/65 backdrop-blur-[1px]"
            onMouseDown={(e) => {
              if (e.target === e.currentTarget) handleResolve(false);
            }}
            onKeyDown={(e) => {
              if (e.key === 'Escape') handleResolve(false);
            }}
          >
            <div
              role="alertdialog"
              aria-modal="true"
              aria-labelledby="confirm-dialog-title"
              aria-describedby="confirm-dialog-desc"
              className="w-full max-w-md rounded-xl bg-surface border border-border overlay-elevation overflow-hidden"
            >
              <div className="p-5">
                <div className="flex items-start gap-3.5">
                  <div
                    className={
                      active.tone === 'danger'
                        ? 'p-2 rounded-lg badge-crimson shrink-0'
                        : active.tone === 'warning'
                          ? 'p-2 rounded-lg badge-amber shrink-0'
                          : 'p-2 rounded-lg bg-surface-subtle border border-border text-fg shrink-0'
                    }
                  >
                    {active.tone === 'danger' ? (
                      <ShieldAlert className="w-5 h-5" />
                    ) : (
                      <AlertTriangle className="w-5 h-5" />
                    )}
                  </div>
                  <div className="min-w-0 flex-1">
                    <h3
                      id="confirm-dialog-title"
                      className="text-base font-semibold text-fg leading-snug"
                    >
                      {active.title}
                    </h3>
                    <p
                      id="confirm-dialog-desc"
                      className="mt-1.5 text-sm text-fg-secondary leading-relaxed"
                    >
                      {active.description}
                    </p>
                    {active.detail && (
                      <div className="mt-3 px-3 py-2 rounded-lg bg-surface-subtle border border-border-subtle text-xs text-fg-muted leading-relaxed num-tabular">
                        {active.detail}
                      </div>
                    )}
                  </div>
                </div>
              </div>

              <div className="flex items-center justify-end gap-2.5 px-5 py-3.5 bg-surface-subtle/60 border-t border-border-subtle">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => handleResolve(false)}
                >
                  {active.cancelText || '取消'}
                </Button>
                <Button
                  type="button"
                  variant={active.tone === 'danger' ? 'danger' : 'primary'}
                  size="sm"
                  autoFocus
                  onClick={() => handleResolve(true)}
                >
                  {active.confirmText || '确认执行'}
                </Button>
              </div>
            </div>
          </div>,
          document.body,
        )}
    </ConfirmContext.Provider>
  );
}

export function useConfirm() {
  return useContext(ConfirmContext).confirm;
}
