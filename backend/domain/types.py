"""Pure domain data structures for DMIT inventory probing, valuation, matching, and WHMCS snapshots.

Strictly zero I/O, zero database, and zero browser runtime dependencies.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

PageStockState = Literal["in_stock", "out_of_stock", "not_found", "gated"]
BillingCycle = Literal[
    "monthly",
    "quarterly",
    "semiannually",
    "annually",
    "biennially",
    "triennially",
]
RegionCode = Literal["LAX", "HKG", "TYO", "SJC", "OTHER"]
LineTier = Literal["pro", "eb", "t1", "other"]
ValueGrade = Literal["S", "A", "B", "C", "-"]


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
    cycle: BillingCycle
    raw_label: str
    order_usd: Decimal
    annual_usd: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle": self.cycle,
            "raw_label": self.raw_label,
            "order_usd": str(self.order_usd),
            "annual_usd": str(self.annual_usd),
        }


@dataclass(slots=True, frozen=True)
class ProbedPidInfo:
    pid: int
    state: PageStockState
    name: str | None
    raw_specs: str
    cycles: dict[str, CycleQuote]
    config_options: dict[str, list[tuple[str, str]]]
    gate_reason: str = ""
    cf_ray: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "state": self.state,
            "name": self.name,
            "raw_specs": self.raw_specs,
            "cycles": {k: v.to_dict() for k, v in self.cycles.items()},
            "config_options": {
                k: [[opt_val, opt_label] for opt_val, opt_label in opts]
                for k, opts in self.config_options.items()
            },
            "gate_reason": self.gate_reason,
            "cf_ray": self.cf_ray,
        }


@dataclass(slots=True, frozen=True)
class HardwareSpecs:
    cpu_cores: float = 0.0
    ram_gb: float = 0.0
    disk_gb: float = 0.0
    traffic_gb: float = 0.0
    port_gbps: float = 0.0

    def to_dict(self) -> dict[str, float]:
        return {
            "cpu_cores": self.cpu_cores,
            "ram_gb": self.ram_gb,
            "disk_gb": self.disk_gb,
            "traffic_gb": self.traffic_gb,
            "port_gbps": self.port_gbps,
        }


@dataclass(slots=True, frozen=True)
class ValuationResult:
    value_score: int
    value_grade: ValueGrade
    region_code: RegionCode = "OTHER"
    line_tier: LineTier = "other"
    hardware: HardwareSpecs = field(default_factory=HardwareSpecs)
    min_annual_usd: Decimal | None = None
    best_cycle: str | None = None
    reference_annual_usd: Decimal = Decimal("0.00")
    ratio: float = 0.0

    @property
    def score(self) -> int:
        return self.value_score

    @property
    def grade(self) -> ValueGrade:
        return self.value_grade

    def __iter__(self) -> Iterator[int | ValueGrade]:
        yield self.value_score
        yield self.value_grade

    def to_dict(self) -> dict[str, Any]:
        return {
            "value_score": self.value_score,
            "value_grade": self.value_grade,
            "region_code": self.region_code,
            "line_tier": self.line_tier,
            "hardware": self.hardware.to_dict(),
            "min_annual_usd": float(self.min_annual_usd) if self.min_annual_usd is not None else None,
            "best_cycle": self.best_cycle,
            "reference_annual_usd": float(self.reference_annual_usd),
            "ratio": round(self.ratio, 4),
        }


@dataclass(slots=True, frozen=True)
class PidRuleMatch:
    matched: bool
    pid: int
    mode: str = "auto_buy"
    product_name: str = ""
    selected_cycle: str | None = None
    order_usd: Decimal | None = None
    annual_usd: Decimal | None = None
    quote: CycleQuote | None = None
    payment_policy: str = "credit_or_manual"
    reasons: list[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        return "；".join(self.reasons)

    def __bool__(self) -> bool:
        return self.matched

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "pid": self.pid,
            "mode": self.mode,
            "product_name": self.product_name,
            "selected_cycle": self.selected_cycle,
            "order_usd": str(self.order_usd) if self.order_usd is not None else None,
            "annual_usd": str(self.annual_usd) if self.annual_usd is not None else None,
            "payment_policy": self.payment_policy,
            "reasons": list(self.reasons),
        }


@dataclass(slots=True, frozen=True)
class ValueRuleMatch:
    matched: bool
    pid: int
    name: str
    region_code: str = "OTHER"
    line_tier: str = "other"
    stock_status: str = "unknown"
    is_special: bool = False
    selected_cycle: str | None = None
    order_usd: Decimal | None = None
    annual_usd: Decimal | None = None
    value_score: int = 0
    value_grade: str = "-"
    quote: CycleQuote | None = None
    reasons: list[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        return "；".join(self.reasons)

    def __bool__(self) -> bool:
        return self.matched

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "pid": self.pid,
            "name": self.name,
            "region_code": self.region_code,
            "line_tier": self.line_tier,
            "stock_status": self.stock_status,
            "is_special": self.is_special,
            "selected_cycle": self.selected_cycle,
            "order_usd": str(self.order_usd) if self.order_usd is not None else None,
            "annual_usd": str(self.annual_usd) if self.annual_usd is not None else None,
            "value_score": self.value_score,
            "value_grade": self.value_grade,
            "reasons": list(self.reasons),
        }


@dataclass(slots=True, frozen=True)
class RejectedSample:
    pid: int
    name: str
    reasons: list[str]
    region_code: str = "OTHER"
    line_tier: str = "other"
    stock_status: str = "unknown"
    min_annual_usd: Decimal | None = None
    best_cycle: str | None = None
    value_score: int = 0
    value_grade: str = "-"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "name": self.name,
            "region_code": self.region_code,
            "line_tier": self.line_tier,
            "stock_status": self.stock_status,
            "min_annual_usd": str(self.min_annual_usd) if self.min_annual_usd is not None else None,
            "best_cycle": self.best_cycle,
            "value_score": self.value_score,
            "value_grade": self.value_grade,
            "reasons": list(self.reasons),
        }


@dataclass(slots=True, frozen=True)
class SimulationReport:
    elapsed_ms: float
    matched: list[ValueRuleMatch]
    rejected_samples: list[RejectedSample]

    def to_dict(self) -> dict[str, Any]:
        return {
            "elapsed_ms": self.elapsed_ms,
            "matched": [m.to_dict() for m in self.matched],
            "rejected_samples": [r.to_dict() for r in self.rejected_samples],
        }


@dataclass(slots=True, frozen=True)
class CartItem:
    title: str
    quantity: int
    raw_price: str = ""
    remove_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "quantity": self.quantity,
            "raw_price": self.raw_price,
            "remove_url": self.remove_url,
        }


@dataclass(slots=True, frozen=True)
class CartSnapshot:
    is_empty: bool
    items: list[CartItem]
    total_due_today_usd: Decimal | None
    total_due_raw: str = ""
    recurring_by_cycle: dict[str, Decimal] = field(default_factory=dict)
    recurring_usd: Decimal | None = None
    is_usd: bool = True
    currency_code: str = "USD"
    has_checkout_button: bool = False
    has_empty_cart_button: bool = False
    remove_urls: list[str] = field(default_factory=list)

    @property
    def item_count(self) -> int:
        return len(self.items)

    @property
    def total_quantity(self) -> int:
        return sum(item.quantity for item in self.items)


@dataclass(slots=True, frozen=True)
class CheckoutPageSnapshot:
    is_logged_in: bool
    has_checkout_form: bool
    all_gateways: list[str]
    non_cc_gateways: list[str]
    credit_card_gateways: list[str]
    recommended_gateway: str | None
    has_full_credit: bool
    has_partial_credit: bool
    has_skip_credit_option: bool
    has_use_credit_option: bool
    total_due_usd: Decimal | None
    total_raw: str = ""
    credit_available_usd: Decimal | None = None
    has_accept_tos: bool = False
    has_submit_button: bool = False
    is_usd: bool = True
    currency_code: str = "USD"


@dataclass(slots=True, frozen=True)
class OrderConfirmationSnapshot:
    dmit_order_id: str | None
    dmit_invoice_id: str | None
    invoice_url: str | None
    is_paid: bool
    invoice_status_raw: str = ""

    @property
    def order_id(self) -> str | None:
        return self.dmit_order_id

    @property
    def invoice_id(self) -> str | None:
        return self.dmit_invoice_id

    @property
    def is_success(self) -> bool:
        return self.dmit_order_id is not None or self.dmit_invoice_id is not None


@dataclass(slots=True, frozen=True)
class AccountSnapshot:
    is_logged_in: bool
    masked_email: str | None
    credit_balance_usd: Decimal | None
    cart_item_count: int = 0
    is_gated: bool = False
