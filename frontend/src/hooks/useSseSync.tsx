import React, { createContext, useContext, useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { normalizeProbeLogEntry, normalizeProduct } from '@/api/client';
import type {
  BrowserStatus,
  DashboardResponse,
  EventItem,
  EventsListResponse,
  Order,
  OrdersListResponse,
  ProbeLogEntry,
  ProductsListResponse,
  RecentProbesResponse,
} from '@/api/types';

export type SseConnectionState = 'connecting' | 'connected' | 'reconnecting' | 'disconnected';

interface SseContextValue {
  connectionState: SseConnectionState;
  lastHeartbeatAt: number | null;
  pulsingPids: Record<number, number>;
  latestProbe: ProbeLogEntry | null;
  triggerPidPulse: (pid: number) => void;
}

const SseContext = createContext<SseContextValue>({
  connectionState: 'disconnected',
  lastHeartbeatAt: null,
  pulsingPids: {},
  latestProbe: null,
  triggerPidPulse: () => {},
});

const SSE_EVENT_TYPES = [
  'probe.completed',
  'product.stock_changed',
  'browser.health_changed',
  'order.updated',
  'event.created',
  'heartbeat',
] as const;

export function SseSyncProvider({
  enabled,
  children,
}: {
  enabled: boolean;
  children: React.ReactNode;
}) {
  const queryClient = useQueryClient();
  const [connectionState, setConnectionState] = useState<SseConnectionState>('disconnected');
  const [lastHeartbeatAt, setLastHeartbeatAt] = useState<number | null>(null);
  const [pulsingPids, setPulsingPids] = useState<Record<number, number>>({});
  const [latestProbe, setLatestProbe] = useState<ProbeLogEntry | null>(null);
  const pulseTimersRef = useRef<Record<number, number>>({});

  const triggerPidPulse = (pid: number) => {
    if (!pid || !Number.isFinite(pid)) return;
    setPulsingPids((prev) => ({ ...prev, [pid]: Date.now() }));
    if (pulseTimersRef.current[pid]) {
      window.clearTimeout(pulseTimersRef.current[pid]);
    }
    pulseTimersRef.current[pid] = window.setTimeout(() => {
      setPulsingPids((prev) => {
        const copy = { ...prev };
        delete copy[pid];
        return copy;
      });
      delete pulseTimersRef.current[pid];
    }, 1000);
  };

  useEffect(() => {
    if (!enabled) {
      setConnectionState('disconnected');
      return;
    }

    let es: EventSource | null = null;
    let reconnectTimer: number | null = null;
    let disposed = false;
    let retryAttempt = 0;

    const handleEventPayload = (eventType: string, rawData: unknown) => {
      if (disposed) return;
      const now = Date.now();
      setLastHeartbeatAt(now);
      setConnectionState('connected');

      const payload =
        rawData && typeof rawData === 'object' ? (rawData as Record<string, unknown>) : {};
      const data =
        payload.data && typeof payload.data === 'object'
          ? (payload.data as Record<string, unknown>)
          : payload;

      if (eventType === 'heartbeat') {
        if (
          data.next_snipe_poll_at !== undefined ||
          data.paused !== undefined ||
          data.user_paused !== undefined ||
          data.gate_paused !== undefined
        ) {
          queryClient.setQueryData<DashboardResponse>(['dashboard'], (old) => {
            if (!old) return old;
            return {
              ...old,
              scheduler: {
                ...old.scheduler,
                ...(data.next_snipe_poll_at !== undefined
                  ? { next_snipe_poll_at: data.next_snipe_poll_at as number | string | null }
                  : {}),
                ...(data.paused !== undefined ? { paused: Boolean(data.paused) } : {}),
                ...(data.user_paused !== undefined
                  ? { user_paused: Boolean(data.user_paused) }
                  : {}),
                ...(data.gate_paused !== undefined
                  ? { gate_paused: Boolean(data.gate_paused) }
                  : {}),
              },
            };
          });
        }
        return;
      }

      if (eventType === 'probe.completed' || eventType === 'product.stock_changed') {
        const productCandidate = (data.product as Record<string, unknown>) || data;
        const pid = Number(productCandidate.pid ?? data.pid ?? 0);
        if (pid > 0) {
          triggerPidPulse(pid);

          if (eventType === 'probe.completed') {
            const entry = normalizeProbeLogEntry({
              ...productCandidate,
              ...data,
              pid,
            });
            setLatestProbe(entry);
            queryClient.setQueriesData<RecentProbesResponse>(
              { queryKey: ['probes', 'recent'] },
              (old) => {
                if (!old || !Array.isArray(old.items)) {
                  return { items: [entry], total: 1 };
                }
                const filtered = old.items.filter((existing) => {
                  if (entry.seq > 0 && existing.seq > 0) {
                    return existing.seq !== entry.seq;
                  }
                  return !(
                    existing.pid === entry.pid &&
                    String(existing.probed_at) === String(entry.probed_at)
                  );
                });
                const nextItems = [entry, ...filtered].slice(0, 150);
                return {
                  items: nextItems,
                  total: Math.max(old.total, nextItems.length),
                };
              },
            );
          }

          // Update every cached ['products', ...] query in-place with zero flicker
          queryClient.setQueriesData<ProductsListResponse>(
            { queryKey: ['products'] },
            (old) => {
              if (!old || !Array.isArray(old.items)) return old;
              let found = false;
              const updatedItems = old.items.map((item) => {
                if (item.pid !== pid) return item;
                found = true;
                const mergedRaw: Record<string, unknown> = {
                  ...item,
                  ...productCandidate,
                  pid,
                };
                if (data.stock_status !== undefined) {
                  mergedRaw.stock_status = data.stock_status;
                }
                if (data.new_status !== undefined) {
                  mergedRaw.stock_status = data.new_status;
                }
                if (data.elapsed_ms !== undefined) {
                  mergedRaw.last_probe_ms = data.elapsed_ms;
                }
                if (data.last_probe_ms !== undefined) {
                  mergedRaw.last_probe_ms = data.last_probe_ms;
                }
                if (data.probed_at !== undefined) {
                  mergedRaw.last_probed_at = data.probed_at;
                } else if (mergedRaw.last_probed_at === item.last_probed_at) {
                  mergedRaw.last_probed_at = Math.floor(now / 1000);
                }
                return normalizeProduct(mergedRaw);
              });

              if (!found && data.product) {
                const newProd = normalizeProduct(data.product);
                return {
                  items: [newProd, ...updatedItems],
                  total: old.total + 1,
                };
              }
              return found ? { ...old, items: updatedItems } : old;
            },
          );

          if (eventType === 'product.stock_changed') {
            queryClient.invalidateQueries({ queryKey: ['dashboard'] });
          }
        }
        return;
      }

      if (eventType === 'browser.health_changed') {
        const browserPatch =
          (data.browser as Partial<BrowserStatus>) || (data as Partial<BrowserStatus>);
        queryClient.setQueryData<DashboardResponse>(['dashboard'], (old) => {
          if (!old) return old;
          return {
            ...old,
            browser: {
              ...old.browser,
              ...browserPatch,
            },
          };
        });
        queryClient.setQueryData<BrowserStatus>(['browser', 'status'], (old) => {
          if (!old) return old;
          return {
            ...old,
            ...browserPatch,
          };
        });
        return;
      }

      if (eventType === 'order.updated') {
        const orderObj = ((data.order as unknown) || data) as Order;
        if (orderObj && typeof orderObj.id === 'number') {
          if (orderObj.pid) triggerPidPulse(orderObj.pid);
          queryClient.setQueryData<OrdersListResponse>(['orders'], (old) => {
            if (!old) return old;
            const exists = old.items.some((o) => o.id === orderObj.id);
            const items = exists
              ? old.items.map((o) => (o.id === orderObj.id ? { ...o, ...orderObj } : o))
              : [orderObj, ...old.items];
            return {
              items,
              total: exists ? old.total : old.total + 1,
            };
          });
        } else {
          queryClient.invalidateQueries({ queryKey: ['orders'] });
        }
        queryClient.invalidateQueries({ queryKey: ['dashboard'] });
        queryClient.invalidateQueries({ queryKey: ['value-rules'] });
        queryClient.invalidateQueries({ queryKey: ['pid-rules'] });
        return;
      }

      if (eventType === 'event.created') {
        const evtObj = ((data.event as unknown) || data) as EventItem;
        if (evtObj && typeof evtObj.id === 'number') {
          if (evtObj.pid) triggerPidPulse(evtObj.pid);
          queryClient.setQueryData<EventsListResponse>(['events'], (old) => {
            if (!old) return old;
            if (old.items.some((e) => e.id === evtObj.id)) return old;
            return {
              ...old,
              items: [evtObj, ...old.items].slice(0, 200),
            };
          });
          queryClient.setQueryData<DashboardResponse>(['dashboard'], (old) => {
            if (!old) return old;
            if (old.recent_events.some((e) => e.id === evtObj.id)) return old;
            return {
              ...old,
              recent_events: [evtObj, ...old.recent_events].slice(0, 20),
            };
          });
        } else {
          queryClient.invalidateQueries({ queryKey: ['events'] });
        }
      }
    };

    const connect = () => {
      if (disposed) return;
      setConnectionState(retryAttempt === 0 ? 'connecting' : 'reconnecting');

      es = new EventSource('/api/v1/stream', { withCredentials: true });

      es.onopen = () => {
        if (disposed) return;
        retryAttempt = 0;
        setConnectionState('connected');
        setLastHeartbeatAt(Date.now());
      };

      for (const evtName of SSE_EVENT_TYPES) {
        es.addEventListener(evtName, (evt: MessageEvent) => {
          let parsed: unknown = {};
          if (evt.data) {
            try {
              parsed = JSON.parse(evt.data);
            } catch {
              parsed = {};
            }
          }
          handleEventPayload(evtName, parsed);
        });
      }

      // Also support unnamed default SSE messages carrying { type/event, data }
      es.onmessage = (evt: MessageEvent) => {
        if (!evt.data) return;
        try {
          const parsed = JSON.parse(evt.data) as Record<string, unknown>;
          const evtName = String(parsed.event || parsed.type || 'heartbeat');
          handleEventPayload(evtName, parsed);
        } catch {
          // ignore non-json comments
        }
      };

      es.onerror = () => {
        if (disposed) return;
        if (es) {
          es.close();
          es = null;
        }
        setConnectionState('reconnecting');
        const delayMs = Math.min(12000, 1200 * Math.pow(1.6, retryAttempt));
        retryAttempt += 1;
        reconnectTimer = window.setTimeout(connect, delayMs);
      };
    };

    connect();

    return () => {
      disposed = true;
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer);
      if (es) es.close();
      for (const timer of Object.values(pulseTimersRef.current)) {
        window.clearTimeout(timer);
      }
    };
  }, [enabled, queryClient]);

  return (
    <SseContext.Provider
      value={{
        connectionState,
        lastHeartbeatAt,
        pulsingPids,
        latestProbe,
        triggerPidPulse,
      }}
    >
      {children}
    </SseContext.Provider>
  );
}

export function useSseStatus() {
  return useContext(SseContext);
}
