"""Core domain & infrastructure contract types (03-数据与接口.md §2)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol, runtime_checkable

PageStockState = Literal["in_stock", "out_of_stock", "not_found", "gated"]
CycleName = Literal[
    "monthly",
    "quarterly",
    "semiannually",
    "annually",
    "biennially",
    "triennially",
]


@dataclass(slots=True, frozen=True)
class RawPageSnapshot:
    requested_url: str
    final_url: str
    http_status: int | None
    title: str
    html: str
    elapsed_ms: int
    cf_ray: str = ""


@dataclass(slots=True, frozen=True)
class CycleQuote:
    cycle: CycleName
    raw_label: str
    order_usd: Decimal
    annual_usd: Decimal


@dataclass(slots=True, frozen=True)
class ProbedPidInfo:
    pid: int
    state: PageStockState
    name: str | None
    raw_specs: str
    cycles: dict[str, CycleQuote]
    config_options: dict[str, list[tuple[str, str]]]
    gate_reason: str = ""


@runtime_checkable
class BrowserDriverAdapter(Protocol):
    """隔离 nodriver（及备选 zendriver）的统一异步浏览器接口"""

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def fetch_page(
        self,
        url: str,
        *,
        priority: int = 10,
        timeout_s: float = 20.0,
    ) -> RawPageSnapshot: ...

    async def run_exclusive_checkout(
        self,
        task_fn: Callable[[Any], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]: ...

    async def inspect_account(self) -> dict[str, Any]: ...

    async def open_visible_takeover(
        self,
        target_url: str = "https://www.dmit.io/clientarea.php",
    ) -> str: ...
