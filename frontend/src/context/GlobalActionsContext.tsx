import { createContext, useContext } from 'react';
import type { PidWatchRule, Product } from '@/api/types';

export interface PidRuleDrawerTarget {
  pid: number;
  product?: Product | null;
  existingRule?: PidWatchRule | null;
  initialMode?: 'watch_only' | 'dry_run' | 'auto_buy';
}

export interface GlobalActionsContextValue {
  openCommandPalette: () => void;
  openBatchAddModal: (initialText?: string) => void;
  openFrontierDrawer: () => void;
  openPidRuleDrawer: (target: PidRuleDrawerTarget) => void;
  openNoVncModal: (novncUrl?: string | null) => void;
  triggerInstantProbe: (pid: number) => Promise<void>;
  toggleWatchProduct: (
    pid: number,
    product?: Product | null,
    opts?: { probeNow?: boolean },
  ) => Promise<void>;
  watchProductDirect: (
    pid: number,
    opts?: { probeNow?: boolean },
  ) => Promise<boolean>;
  unwatchProductDirect: (
    pid: number,
    product?: Product | null,
    opts?: { skipAutoBuyConfirm?: boolean },
  ) => Promise<boolean>;
  probingPids: Record<number, boolean>;
  watchingPendingPids: Record<number, boolean>;
  schedulerPaused: boolean;
  togglingSchedulerPause: boolean;
  toggleSchedulerPause: () => Promise<void>;
}

export const GlobalActionsContext = createContext<GlobalActionsContextValue>({
  openCommandPalette: () => {},
  openBatchAddModal: () => {},
  openFrontierDrawer: () => {},
  openPidRuleDrawer: () => {},
  openNoVncModal: () => {},
  triggerInstantProbe: async () => {},
  toggleWatchProduct: async () => {},
  watchProductDirect: async () => false,
  unwatchProductDirect: async () => false,
  probingPids: {},
  watchingPendingPids: {},
  schedulerPaused: false,
  togglingSchedulerPause: false,
  toggleSchedulerPause: async () => {},
});

export function useGlobalActions() {
  return useContext(GlobalActionsContext);
}
