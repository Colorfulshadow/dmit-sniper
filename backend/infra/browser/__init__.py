"""Cross-platform nodriver browser engine, local proxy bridge, and Xvfb supervisor."""

from backend.infra.browser.adapter import (
    BrowserDriverAdapter,
    PRIORITY_CATALOG,
    PRIORITY_CHECKOUT,
    PRIORITY_INTERACTIVE,
    PRIORITY_SNIPE,
    PRIORITY_WATCHLIST,
    PageStockState,
    RawPageSnapshot,
)
from backend.infra.browser.nodriver_engine import (
    CheckoutPageContext,
    NodriverBrowserEngine,
    cleanup_stale_profile_locks,
    discover_browser_executable,
    find_processes_using_profile,
)
from backend.infra.browser.proxy_bridge import (
    LocalProxyBridge,
    ProxyBridgeError,
    ProxyUpstreamAuthError,
)
from backend.infra.browser.xvfb import XvfbSupervisor

__all__ = [
    "BrowserDriverAdapter",
    "CheckoutPageContext",
    "LocalProxyBridge",
    "NodriverBrowserEngine",
    "PRIORITY_CATALOG",
    "PRIORITY_CHECKOUT",
    "PRIORITY_INTERACTIVE",
    "PRIORITY_SNIPE",
    "PRIORITY_WATCHLIST",
    "PageStockState",
    "ProxyBridgeError",
    "ProxyUpstreamAuthError",
    "RawPageSnapshot",
    "XvfbSupervisor",
    "cleanup_stale_profile_locks",
    "discover_browser_executable",
    "find_processes_using_profile",
]
