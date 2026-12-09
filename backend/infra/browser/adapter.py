"""BrowserDriverAdapter protocol & priority scheduling constants (03-数据与接口.md §2)."""

from __future__ import annotations

from backend.core.types import BrowserDriverAdapter, PageStockState, RawPageSnapshot

# Priority levels (lower integer = higher preemption priority)
PRIORITY_CHECKOUT = 0      # Exclusive multi-step WHMCS checkout
PRIORITY_INTERACTIVE = 1   # Manual UI instant probe / Telegram /probe command
PRIORITY_SNIPE = 5         # High-frequency special PID snipe polling
PRIORITY_WATCHLIST = 10    # Standard watchlist & forward PID frontier sniffer
PRIORITY_CATALOG = 20      # Low-frequency background public catalog scan

__all__ = [
    "BrowserDriverAdapter",
    "PRIORITY_CATALOG",
    "PRIORITY_CHECKOUT",
    "PRIORITY_INTERACTIVE",
    "PRIORITY_SNIPE",
    "PRIORITY_WATCHLIST",
    "PageStockState",
    "RawPageSnapshot",
]
