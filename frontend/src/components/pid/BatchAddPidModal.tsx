import React, { useEffect, useMemo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Plus, Radar } from 'lucide-react';
import { api } from '@/api/client';
import { Modal } from '@/components/ui/Overlay';
import { Badge, Button, Switch } from '@/components/ui/Primitives';
import { useToast } from '@/components/ui/Toast';
import { extractPidsFromText } from '@/lib/utils';

export function BatchAddPidModal({
  open,
  initialText = '',
  onClose,
}: {
  open: boolean;
  initialText?: string;
  onClose: () => void;
}) {
  const [rawInput, setRawInput] = useState('');
  const [probeTier, setProbeTier] = useState<'watchlist' | 'snipe'>('watchlist');
  const [probeNow, setProbeNow] = useState(true);
  const [submitting, setSubmitting] = useState(false);

  const queryClient = useQueryClient();
  const { pushToast } = useToast();

  useEffect(() => {
    if (open) {
      setRawInput(initialText || '');
      setProbeTier('watchlist');
      setProbeNow(true);
    }
  }, [open, initialText]);

  const parsedPids = useMemo(() => extractPidsFromText(rawInput), [rawInput]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (parsedPids.length === 0) {
      pushToast({
        tone: 'warning',
        title: '未识别到有效 PID',
        description: '请输入正整数 PID、区间（如 245-250）或包含 pid= 的官方购买链接',
      });
      return;
    }

    setSubmitting(true);
    try {
      await api.batchAddProducts({
        pids: parsedPids,
        is_special: true,
        probe_tier: probeTier,
        probe_now: probeNow,
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['products'] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
        queryClient.invalidateQueries({ queryKey: ['frontier'] }),
      ]);
      pushToast({
        tone: 'success',
        title: `已成功导入 ${parsedPids.length} 个特殊 PID`,
        description: probeNow
          ? '已排入 nodriver 直连探测队列，状态将通过 SSE 实时回传'
          : '已加入特殊监控池',
      });
      onClose();
    } catch (err) {
      pushToast({
        tone: 'error',
        title: '批量添加 PID 失败',
        description: err instanceof Error ? err.message : '请检查输入参数',
      });
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="批量添加特殊 / 隐藏 PID"
      description="即使套餐当前缺货或未在公开价格页展示，也可提前录入并由 cart.php 直连探针持续盯盘。"
      footer={
        <>
          <Button type="button" variant="outline" onClick={onClose}>
            取消
          </Button>
          <Button
            type="submit"
            form="batch-add-pid-form"
            variant="primary"
            loading={submitting}
            disabled={parsedPids.length === 0}
          >
            <Plus className="w-3.5 h-3.5" />
            确认加入监控池 ({parsedPids.length})
          </Button>
        </>
      }
    >
      <form id="batch-add-pid-form" onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label
            htmlFor="batch-pid-textarea"
            className="block text-xs font-medium text-fg-secondary mb-1.5"
          >
            输入 PID 列表、连号区间或官方购买链接
          </label>
          <textarea
            id="batch-pid-textarea"
            rows={4}
            autoFocus
            value={rawInput}
            onChange={(e) => setRawInput(e.target.value)}
            placeholder={
              '支持多种格式混输：\n186, 188, 256\n240-245\nhttps://www.dmit.io/cart.php?a=add&pid=199'
            }
            className="w-full p-3 rounded-lg bg-surface-subtle border border-border text-xs text-fg focus:bg-surface font-mono num-tabular leading-relaxed"
          />
        </div>

        <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
          <div className="flex items-center justify-between text-xs mb-2">
            <span className="font-medium text-fg-secondary">解析预览</span>
            <span className="text-fg-muted num-tabular">共 {parsedPids.length} 个去重 PID</span>
          </div>
          {parsedPids.length === 0 ? (
            <p className="text-xs text-fg-muted">等待输入...</p>
          ) : (
            <div className="flex flex-wrap gap-1.5 max-h-28 overflow-y-auto">
              {parsedPids.map((pid) => (
                <Badge key={pid} tone="neutral" className="num-tabular font-mono">
                  #{pid}
                </Badge>
              ))}
            </div>
          )}
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle">
            <div className="text-xs font-medium text-fg mb-2">默认直连轮询档位</div>
            <div className="grid grid-cols-2 gap-1.5">
              <button
                type="button"
                onClick={() => setProbeTier('watchlist')}
                className={`px-2.5 py-1.5 rounded-md text-xs font-medium border transition-colors cursor-pointer ${
                  probeTier === 'watchlist'
                    ? 'bg-surface text-fg border-fg-secondary'
                    : 'bg-transparent text-fg-muted border-border hover:text-fg'
                }`}
              >
                低频巡航 (watchlist)
              </button>
              <button
                type="button"
                onClick={() => setProbeTier('snipe')}
                className={`px-2.5 py-1.5 rounded-md text-xs font-medium border transition-colors cursor-pointer ${
                  probeTier === 'snipe'
                    ? 'bg-surface text-fg border-fg-secondary'
                    : 'bg-transparent text-fg-muted border-border hover:text-fg'
                }`}
              >
                重点快车道 (snipe)
              </button>
            </div>
          </div>

          <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle flex items-center justify-between gap-3">
            <div>
              <div className="text-xs font-medium text-fg flex items-center gap-1.5">
                <Radar className="w-3.5 h-3.5 text-[var(--emerald-fg)]" />
                入库后立即探测
              </div>
              <div className="text-[11px] text-fg-muted mt-0.5">
                立即读取官方配置页真实状态
              </div>
            </div>
            <Switch
              checked={probeNow}
              onChange={setProbeNow}
              label="入库后立即触发直连探测"
            />
          </div>
        </div>
      </form>
    </Modal>
  );
}
