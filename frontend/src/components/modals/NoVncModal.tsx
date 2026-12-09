import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { CheckCircle2, ExternalLink, Monitor, ShieldCheck, X } from 'lucide-react';
import { createPortal } from 'react-dom';
import { api } from '@/api/client';
import { Button, Badge } from '@/components/ui/Primitives';
import { useToast } from '@/components/ui/Toast';

export const DEFAULT_NOVNC_PATH =
  '/api/v1/browser/novnc/vnc.html?autoconnect=true&resize=scale&path=api/v1/browser/novnc/websockify';

export function NoVncModal({
  open,
  novncUrl,
  onClose,
}: {
  open: boolean;
  novncUrl?: string | null;
  onClose: () => void;
}) {
  const [verifying, setVerifying] = useState(false);
  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  if (!open) return null;

  const resolvedUrl = novncUrl && novncUrl.trim() ? novncUrl : DEFAULT_NOVNC_PATH;

  const handleVerifyDone = async () => {
    setVerifying(true);
    try {
      await api.verifyBrowser();
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['browser', 'status'] }),
      ]);
      pushToast({
        tone: 'success',
        title: '会话核验已执行',
        description: '若登录态与门禁已恢复健康，自动盯盘调度队列将立即继续运行。',
      });
      onClose();
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '验证探活尚未通过',
        description: err instanceof Error ? err.message : '请确认已在画面内完成登录或验证',
      });
    } finally {
      setVerifying(false);
    }
  };

  return createPortal(
    <div className="fixed inset-0 z-[65] flex flex-col p-3 sm:p-6 bg-black/75 backdrop-blur-[1px]">
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Linux 远程浏览器可视化接管桌面 (noVNC)"
        className="w-full h-full max-w-6xl mx-auto rounded-xl bg-surface border border-border overlay-elevation flex flex-col overflow-hidden"
      >
        <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-border bg-surface-subtle">
          <div className="flex items-center gap-2.5 min-w-0">
            <Monitor className="w-4 h-4 text-fg shrink-0" />
            <span className="text-sm font-semibold text-fg truncate">
              远程持久化浏览器接管画布 (Xvfb + 鉴权 noVNC)
            </span>
            <Badge tone="emerald">
              <ShieldCheck className="w-3 h-3" />
              管理员会话保护
            </Badge>
          </div>

          <div className="flex items-center gap-2">
            <a
              href={resolvedUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1.5 h-8 px-3 text-xs font-medium rounded-lg bg-surface text-fg border border-border hover:bg-surface-muted transition-colors"
            >
              新标签页打开
              <ExternalLink className="w-3.5 h-3.5" />
            </a>
            <Button
              variant="emerald"
              size="sm"
              loading={verifying}
              onClick={handleVerifyDone}
            >
              <CheckCircle2 className="w-3.5 h-3.5" />
              已完成验证，探活恢复
            </Button>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭远程浏览器窗口"
              className="p-1.5 rounded-lg text-fg-muted hover:text-fg hover:bg-surface-muted cursor-pointer"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        <div className="px-4 py-2 text-xs text-fg-secondary bg-surface border-b border-border-subtle">
          合规说明：系统绝不自动点击验证框。请在下方服务端真实 Chromium 画面中亲自完成 DMIT 登录或安全验证，完成后点击右上角「已完成验证，探活恢复」。
        </div>

        <div className="flex-1 bg-[#0b0f19] relative">
          <iframe
            title="DMIT Browser Remote Takeover (noVNC)"
            src={resolvedUrl}
            className="w-full h-full border-0"
          />
        </div>
      </div>
    </div>,
    document.body,
  );
}
