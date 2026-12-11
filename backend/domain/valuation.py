"""Deterministic DMIT region/line detection, hardware parser, multi-cycle annualization, and 0-100 valuation engine.

Implements 03-数据与接口.md §1.4 items 1-3 & REQ-07 with zero I/O dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from bs4 import BeautifulSoup

from backend.domain.types import (
    BillingCycle,
    CycleQuote,
    HardwareSpecs,
    LineTier,
    RegionCode,
    ValueGrade,
    ValuationResult,
)

CYCLE_ORDER: tuple[BillingCycle, ...] = (
    "annually",
    "biennially",
    "semiannually",
    "quarterly",
    "triennially",
    "monthly",
)

_CENT = Decimal("0.01")
_NON_USD_RE = re.compile(r"(?:€|£|¥|\b(?:EUR|GBP|HKD|CNY|RMB|JPY|CAD|AUD)\b)", re.IGNORECASE)
_USD_NUM_PATTERN = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,4})?"
_USD_AMOUNT_RE = re.compile(
    rf"(?:\$\s*|USD\s*)({_USD_NUM_PATTERN})(?![\d,])"
    rf"|(?<![\d,])({_USD_NUM_PATTERN})\s*USD\b",
    re.IGNORECASE,
)
_PURE_NUMERIC_RE = re.compile(r"^\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*$")

_STARTING_FROM_MARKERS: tuple[str, ...] = (
    "starting from",
    "starting at",
    "starts at",
    "starts from",
    "from $",
    "起价",
)
_PER_MONTH_TRAP_MARKERS: tuple[str, ...] = (
    "per month",
    "/mo",
    "/ month",
    "p/m",
    "each month",
    "monthly avg",
    "每月",
    "/月",
)


class _MarketBaselineMap(dict[tuple[str, str], float]):
    """Supports both BASE_MARKET_ANNUAL_USD[('LAX', 'pro')] and BASE_MARKET_ANNUAL_USD['LAX']['pro']."""

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            region = key.upper()
            tiers = ("pro", "eb", "t1", "other")
            if any((region, t) in self for t in tiers):
                return {t: super(_MarketBaselineMap, self).__getitem__((region, t)) for t in tiers}
        return super().__getitem__(key)


BASE_MARKET_ANNUAL_USD: dict[tuple[str, str], float] = _MarketBaselineMap(
    {
        ("LAX", "pro"): 155.0,
        ("LAX", "eb"): 115.0,
        ("LAX", "t1"): 60.0,
        ("LAX", "other"): 80.0,
        ("HKG", "pro"): 340.0,
        ("HKG", "eb"): 185.0,
        ("HKG", "t1"): 80.0,
        ("HKG", "other"): 110.0,
        ("TYO", "pro"): 310.0,
        ("TYO", "eb"): 170.0,
        ("TYO", "t1"): 75.0,
        ("TYO", "other"): 100.0,
        ("SJC", "pro"): 145.0,
        ("SJC", "eb"): 105.0,
        ("SJC", "t1"): 55.0,
        ("SJC", "other"): 75.0,
        ("OTHER", "pro"): 145.0,
        ("OTHER", "eb"): 105.0,
        ("OTHER", "t1"): 55.0,
        ("OTHER", "other"): 75.0,
    }
)


def normalize_cycle(raw_cycle: str | None) -> BillingCycle | None:
    """Normalize a WHMCS billing cycle token or text into canonical BillingCycle."""
    if not raw_cycle:
        return None
    cleaned = re.sub(r"[\s_-]+", "", raw_cycle.strip().lower())
    direct_map: dict[str, BillingCycle] = {
        "monthly": "monthly",
        "month": "monthly",
        "1month": "monthly",
        "mo": "monthly",
        "quarterly": "quarterly",
        "quarter": "quarterly",
        "3months": "quarterly",
        "qtr": "quarterly",
        "semiannually": "semiannually",
        "semiannual": "semiannually",
        "halfyearly": "semiannually",
        "6months": "semiannually",
        "annually": "annually",
        "annual": "annually",
        "yearly": "annually",
        "year": "annually",
        "1year": "annually",
        "yr": "annually",
        "biennially": "biennially",
        "biennial": "biennially",
        "2years": "biennially",
        "2yr": "biennially",
        "triennially": "triennially",
        "triennial": "triennially",
        "3years": "triennially",
        "3yr": "triennially",
    }
    if cleaned in direct_map:
        return direct_map[cleaned]
    return _infer_cycle_from_label(raw_cycle)


def _infer_cycle_from_label(label: str) -> BillingCycle | None:
    if not label:
        return None
    lower = label.lower()
    # Order matters: check triennially, biennially, semiannually BEFORE annually!
    if re.search(r"\btriennial(?:ly)?\b|\b(?:every\s*)?3\s*years?\b|/\s*3\s*yr\b|三年", lower):
        return "triennially"
    if re.search(r"\bbiennial(?:ly)?\b|\b(?:every\s*)?2\s*years?\b|/\s*2\s*yr\b|(?:两|二)年", lower):
        return "biennially"
    if re.search(r"\bsemi[\s_-]*annual(?:ly)?\b|\b(?:every\s*)?6\s*months?\b|半年", lower):
        return "semiannually"
    if re.search(
        r"(?<![a-z_-])(?:annual(?:ly)?|yearly)(?![a-z])|(?<!\d)/\s*(?:yr|year)\b|(?<![两二三半])年(?:付)?",
        lower,
    ):
        return "annually"
    if re.search(r"\bquarter(?:ly)?\b|\b(?:every\s*)?3\s*months?\b|/\s*qtr\b|季(?:付)?", lower):
        return "quarterly"
    if re.search(r"\bmonthly\b|\b1\s*month\b|月付|/\s*月", lower):
        return "monthly"
    return None


_REGION_PATTERNS: tuple[tuple[RegionCode, re.Pattern[str]], ...] = (
    (
        "LAX",
        re.compile(
            r"(?<![a-z0-9])lax(?![a-z0-9])|los\s*angeles|malibu|palmspring|corona|洛杉矶",
            re.IGNORECASE,
        ),
    ),
    (
        "HKG",
        re.compile(r"(?<![a-z0-9])hkg(?![a-z0-9])|hong\s*kong|香港", re.IGNORECASE),
    ),
    (
        "TYO",
        re.compile(r"(?<![a-z0-9])(?:tyo|nrt)(?![a-z0-9])|tokyo|东京", re.IGNORECASE),
    ),
    (
        "SJC",
        re.compile(
            r"(?<![a-z0-9])sjc(?![a-z0-9])|san\s*jose|silicon\s*valley|圣何塞",
            re.IGNORECASE,
        ),
    ),
)


def detect_region(name: str, specs: str = "") -> RegionCode:
    """Detect DMIT datacenter region (LAX | HKG | TYO | SJC | OTHER) prioritizing product name."""
    for source in (name or "", specs or ""):
        if not source:
            continue
        for region, pattern in _REGION_PATTERNS:
            if pattern.search(source):
                return region
    return "OTHER"


_NAME_PRO_RE = re.compile(
    r"(?<![a-z0-9])s?pro(?![a-z0-9])|cn2\s*gia|ctgnet",
    re.IGNORECASE,
)
_NAME_EB_RE = re.compile(
    r"(?<![a-z0-9])eb(?![a-z0-9])|cmin2|eyeball",
    re.IGNORECASE,
)
_NAME_T1_RE = re.compile(
    r"(?<![a-z0-9])(?:t1|tier\s*1|lite)(?![a-z0-9])",
    re.IGNORECASE,
)

_SPECS_PRO_RE = re.compile(
    r"cn2\s*gia|ctgnet|as4809|china\s*telecom\s*gia|premium\s*network"
    r"|routing\s*profile\s*[:：]\s*premium\b|(?<![a-z0-9])s?pro(?![a-z0-9])",
    re.IGNORECASE,
)
_SPECS_EB_RE = re.compile(
    r"cmin2|eyeball|as58807|9929\s*\+\s*cmin2|(?<![a-z0-9])eb(?![a-z0-9])",
    re.IGNORECASE,
)
_SPECS_T1_RE = re.compile(
    r"(?<![a-z0-9])t1(?![a-z0-9])|tier[\s-]*1|国际线路|standard\s*network",
    re.IGNORECASE,
)


def detect_line_tier(name: str, specs: str = "") -> LineTier:
    """Detect DMIT network route tier: pro (CN2 GIA) | eb (CMIN2) | t1 (Tier 1) | other."""
    name_str = name or ""
    if name_str:
        if _NAME_PRO_RE.search(name_str):
            return "pro"
        if _NAME_EB_RE.search(name_str):
            return "eb"
        if _NAME_T1_RE.search(name_str):
            return "t1"

    specs_str = specs or ""
    if specs_str:
        if _SPECS_PRO_RE.search(specs_str):
            return "pro"
        if _SPECS_EB_RE.search(specs_str):
            return "eb"
        if _SPECS_T1_RE.search(specs_str):
            return "t1"

    return "other"


_SLASH_SHORTHAND_RE = re.compile(
    r"(?<![a-z0-9])"
    r"(\d+(?:\.\d+)?)\s*[cC](?:ores?|pu)?"
    r"\s*/\s*(\d+(?:\.\d+)?)\s*([mMgGtT])[bB]?"
    r"\s*/\s*(\d+(?:\.\d+)?)\s*([gGtT])[bB]?(?:\s*(?:SSD|NVMe|HDD|Disk))?"
    r"(?:\s*/\s*(\d+(?:\.\d+)?)\s*([gGtT])[bB]?)?"
    r"(?:\s*/\s*(\d+(?:\.\d+)?)\s*(Gbps|Mbps|G|M))?"
    r"(?![a-z0-9])",
    re.IGNORECASE,
)

_COMPACT_CPU_RAM_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(?:[cC]|核)\s*(\d+(?:\.\d+)?)\s*([gGmM])[bB]?(?![a-z0-9])"
)


def _to_gb_memory(val: float, unit: str) -> float:
    u = unit.upper()
    if u.startswith("M"):
        return round(val / 1024.0, 4)
    if u.startswith("T"):
        return val * 1024.0
    return val


def _to_gb_decimal(val: float, unit: str) -> float:
    u = unit.upper()
    if u.startswith("T"):
        return val * 1000.0
    if u.startswith("M"):
        return round(val / 1000.0, 4)
    return val


def _to_gbps(val: float, unit: str) -> float:
    u = unit.upper()
    if u.startswith("M"):
        return round(val / 1000.0, 4)
    return val


def parse_hardware(text: str) -> HardwareSpecs:
    """Extract deterministic HardwareSpecs from shorthand or natural EN/ZH WHMCS spec text.

    Supports:
    - Slash shorthand: '1C/1G/20G/1000G', '2C/2G/40G/2T/2Gbps'
    - Compact shorthand: '1C2G', '2核4G'
    - Bullet / multi-line WHMCS specs: '1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps'
    - Unit conversions: '500 Mbps' -> 0.5 Gbps, '4 TB' -> 4000.0 GB, '512 MB RAM' -> 0.5 GB
    """
    if not text or not text.strip():
        return HardwareSpecs()

    cpu_cores = 0.0
    ram_gb = 0.0
    disk_gb = 0.0
    traffic_gb = 0.0
    port_gbps = 0.0

    slash_match = _SLASH_SHORTHAND_RE.search(text)
    if slash_match:
        cpu_cores = float(slash_match.group(1))
        ram_gb = _to_gb_memory(float(slash_match.group(2)), slash_match.group(3))
        disk_gb = _to_gb_decimal(float(slash_match.group(4)), slash_match.group(5))
        if slash_match.group(6) and slash_match.group(7):
            traffic_gb = _to_gb_decimal(float(slash_match.group(6)), slash_match.group(7))
        if slash_match.group(8) and slash_match.group(9):
            port_gbps = _to_gbps(float(slash_match.group(8)), slash_match.group(9))

    if cpu_cores == 0.0 and ram_gb == 0.0:
        compact_match = _COMPACT_CPU_RAM_RE.search(text)
        if compact_match:
            cpu_cores = float(compact_match.group(1))
            ram_gb = _to_gb_memory(float(compact_match.group(2)), compact_match.group(3))

    # CPU extraction
    if cpu_cores == 0.0:
        m_cpu = re.search(
            r"(\d+(?:\.\d+)?)\s*(?:x\s*)?(?:vCPU|CPU\s*Cores?|Cores?|vCores?|核)(?:s)?\b"
            r"|(?:vCPU|CPU|处理器)\s*[:：]\s*(\d+(?:\.\d+)?)",
            text,
            re.IGNORECASE,
        )
        if m_cpu:
            cpu_cores = float(m_cpu.group(1) or m_cpu.group(2))

    # RAM extraction
    if ram_gb == 0.0:
        m_ram = re.search(
            r"(\d+(?:\.\d+)?)\s*(GiB|MiB|GB|MB|G|M)\s*(?:DDR\d\s*|ECC\s*)?(?:RAM|Memory|内存)\b"
            r"|(?:RAM|Memory|内存)\s*[:：]\s*(\d+(?:\.\d+)?)\s*(GiB|MiB|GB|MB|G|M)\b",
            text,
            re.IGNORECASE,
        )
        if m_ram:
            if m_ram.group(1):
                ram_gb = _to_gb_memory(float(m_ram.group(1)), m_ram.group(2))
            else:
                ram_gb = _to_gb_memory(float(m_ram.group(3)), m_ram.group(4))

    # Disk extraction
    if disk_gb == 0.0:
        m_disk = re.search(
            r"(\d+(?:\.\d+)?)\s*(TB|GB|T|G)\s*(?:NVMe|SSD|HDD|RAID[\d+-]*|Storage|Disk|硬盘)\b"
            r"|(?:Storage|Disk|SSD|NVMe|硬盘)\s*[:：]\s*(\d+(?:\.\d+)?)\s*(TB|GB|T|G)\b",
            text,
            re.IGNORECASE,
        )
        if m_disk:
            if m_disk.group(1):
                disk_gb = _to_gb_decimal(float(m_disk.group(1)), m_disk.group(2))
            else:
                disk_gb = _to_gb_decimal(float(m_disk.group(3)), m_disk.group(4))

    # Port speed extraction (check before standalone GB/TB traffic so '1 Gbps' is never mistaken)
    if port_gbps == 0.0:
        m_port = re.search(
            r"(\d+(?:\.\d+)?)\s*(Gbps|Mbps|Gbit/s|Mbit/s)\b"
            r"|(?:Port(?:\s*Speed)?|带宽|端口)\s*[:：]\s*(\d+(?:\.\d+)?)\s*(Gbps|Mbps|G|M)\b",
            text,
            re.IGNORECASE,
        )
        if m_port:
            if m_port.group(1):
                port_gbps = _to_gbps(float(m_port.group(1)), m_port.group(2))
            else:
                port_gbps = _to_gbps(float(m_port.group(3)), m_port.group(4))

    # Traffic extraction (explicit label first, then standalone '<num> GB/TB' segment fallback)
    if traffic_gb == 0.0:
        m_traffic = re.search(
            r"(\d+(?:\.\d+)?)\s*(TB|GB|T|G)(?:\s*Max)?\s*(?:Data\s*Transfer|Monthly\s*Transfer|Transfer|Traffic|Bandwidth|流量)\b"
            r"|(?:Data\s*Transfer|Transfer|Traffic|流量)\s*[:：]\s*(\d+(?:\.\d+)?)\s*(TB|GB|T|G)(?:\s*Max)?\b",
            text,
            re.IGNORECASE,
        )
        if m_traffic:
            if m_traffic.group(1):
                traffic_gb = _to_gb_decimal(float(m_traffic.group(1)), m_traffic.group(2))
            else:
                traffic_gb = _to_gb_decimal(float(m_traffic.group(3)), m_traffic.group(4))

    if traffic_gb == 0.0 and not slash_match:
        # Match standalone '<number> GB|TB' not followed by RAM/Memory/SSD/NVMe/HDD/Disk/Storage/ps
        for m_seg in re.finditer(
            r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(TB|GB)\b"
            r"(?!\s*(?:DDR\d\s*)?(?:RAM|Memory|内存|NVMe|SSD|HDD|RAID|Storage|Disk|硬盘|/s))",
            text,
            re.IGNORECASE,
        ):
            # Also ensure it was not preceded by 'RAM:', 'SSD:', 'Storage:', 'Disk:'
            prefix = text[max(0, m_seg.start() - 16) : m_seg.start()]
            if re.search(r"(?:RAM|Memory|内存|SSD|NVMe|Disk|Storage|硬盘)\s*[:：]\s*$", prefix, re.IGNORECASE):
                continue
            candidate_gb = _to_gb_decimal(float(m_seg.group(1)), m_seg.group(2))
            if candidate_gb > traffic_gb:
                traffic_gb = candidate_gb

    return HardwareSpecs(
        cpu_cores=cpu_cores,
        ram_gb=ram_gb,
        disk_gb=disk_gb,
        traffic_gb=traffic_gb,
        port_gbps=port_gbps,
    )


def _to_decimal(value: Decimal | str | float | int | None) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        cleaned = str(value).strip().replace(",", "")
        if not cleaned:
            return None
        return Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None


def annualize_decimal(
    amount: Decimal | str | float | int,
    cycle: str,
    raw_label: str = "",
) -> Decimal | None:
    """Convert a cycle order price in USD to annualized USD Decimal (rounded to 0.01).

    Multipliers: monthly*12, quarterly*4, semiannually*2, annually*1, biennially*0.5, triennially/3.
    Rejects vague 'Starting from' prices and non-monthly labels containing 'per month' or '/mo' (AC-07.2).
    """
    norm_cycle = normalize_cycle(cycle)
    if norm_cycle is None:
        return None

    label_lower = (raw_label or "").lower()
    if label_lower:
        if any(marker in label_lower for marker in _STARTING_FROM_MARKERS):
            return None
        if norm_cycle != "monthly" and any(marker in label_lower for marker in _PER_MONTH_TRAP_MARKERS):
            return None
        if _NON_USD_RE.search(raw_label) and "usd" not in label_lower:
            return None

    dec_amount = _to_decimal(amount)
    if dec_amount is None or dec_amount <= Decimal("0"):
        return None

    if norm_cycle == "monthly":
        annual = dec_amount * Decimal("12")
    elif norm_cycle == "quarterly":
        annual = dec_amount * Decimal("4")
    elif norm_cycle == "semiannually":
        annual = dec_amount * Decimal("2")
    elif norm_cycle == "annually":
        annual = dec_amount
    elif norm_cycle == "biennially":
        annual = dec_amount * Decimal("0.5")
    elif norm_cycle == "triennially":
        annual = dec_amount / Decimal("3")
    else:
        return None

    return annual.quantize(_CENT, rounding=ROUND_HALF_UP)


def _extract_usd_amount(raw_label: str) -> Decimal | None:
    if not raw_label:
        return None
    lower = raw_label.lower()
    if _NON_USD_RE.search(raw_label) and "usd" not in lower:
        return None

    m = _USD_AMOUNT_RE.search(raw_label)
    if m:
        num_str = (m.group(1) or m.group(2)).replace(",", "")
        return _to_decimal(num_str)

    m_pure = _PURE_NUMERIC_RE.match(raw_label)
    if m_pure:
        return _to_decimal(m_pure.group(1))

    # Fallback for strings like "Annually 49.90" or "Annually 1798.80" where decimal part is explicit
    m_dec = re.search(r"(?<![\d,])((?:\d{1,3}(?:,\d{3})+|\d+)\.\d{1,2})(?![\d,])", raw_label)
    if m_dec:
        return _to_decimal(m_dec.group(1))
    return None


def _build_quote(cycle_hint: str | None, raw_label: str) -> CycleQuote | None:
    label_clean = " ".join((raw_label or "").split())
    cycle = normalize_cycle(cycle_hint) if cycle_hint else None
    if cycle is None:
        cycle = _infer_cycle_from_label(label_clean)
    if cycle is None:
        return None

    order_usd = _extract_usd_amount(label_clean)
    if order_usd is None or order_usd <= Decimal("0"):
        return None

    order_quantized = order_usd.quantize(_CENT, rounding=ROUND_HALF_UP)
    annual_usd = annualize_decimal(order_quantized, cycle, label_clean)
    if annual_usd is None:
        return None

    return CycleQuote(
        cycle=cycle,
        raw_label=label_clean,
        order_usd=order_quantized,
        annual_usd=annual_usd,
    )


def _extract_entries_from_html(html: str) -> list[tuple[str | None, str]]:
    soup = BeautifulSoup(html, "lxml")
    entries: list[tuple[str | None, str]] = []

    scope = soup.select_one("#frmConfigureProduct") or soup

    # 1. Standard WHMCS billingcycle <select>
    for select_el in scope.select('select[name="billingcycle"]'):
        for opt in select_el.select("option"):
            if opt.has_attr("disabled"):
                continue
            val = opt.get("value", "")
            label = opt.get_text(" ", strip=True)
            if val or label:
                entries.append((val or None, label))

    # 2. Radio or hidden input[name="billingcycle"]
    if not entries:
        for inp in scope.select('input[name="billingcycle"]'):
            if inp.has_attr("disabled"):
                continue
            inp_type = (inp.get("type") or "text").lower()
            val = inp.get("value", "")
            label = ""
            inp_id = inp.get("id")
            if inp_id:
                lbl_el = scope.select_one(f'label[for="{inp_id}"]')
                if lbl_el:
                    label = lbl_el.get_text(" ", strip=True)
            if not label:
                parent_lbl = inp.find_parent("label")
                if parent_lbl:
                    label = parent_lbl.get_text(" ", strip=True)
            if not label and inp_type == "hidden":
                # Fixed single-cycle product: pull price from summary / pricing blocks
                for price_sel in (
                    ".product-pricing",
                    "#producttotal",
                    ".order-summary",
                    ".total-due-today",
                    ".price",
                    ".amt",
                ):
                    p_el = scope.select_one(price_sel)
                    if p_el:
                        p_txt = p_el.get_text(" ", strip=True)
                        if _extract_usd_amount(p_txt) is not None:
                            label = p_txt
                            break
            if not label and inp.parent:
                label = inp.parent.get_text(" ", strip=True)
            if val or label:
                entries.append((val or None, label))

    # 3. Standalone <option value="..."> snippets or single-price fallback inside form/snippet
    if not entries:
        for opt in scope.select("option[value]"):
            if opt.has_attr("disabled"):
                continue
            entries.append((opt.get("value") or None, opt.get_text(" ", strip=True)))

    if not entries:
        for price_sel in (
            ".product-pricing",
            "#producttotal",
            ".order-summary",
            ".total-due-today",
            ".price",
            ".amt",
        ):
            for p_el in scope.select(price_sel):
                txt = p_el.get_text("\n", strip=True)
                for line in txt.splitlines():
                    if line.strip():
                        entries.append((None, line.strip()))
            if entries:
                break

    if not entries:
        for line in scope.get_text("\n", strip=True).splitlines():
            if line.strip():
                entries.append((None, line.strip()))

    return entries


def extract_cycle_quotes(source: Any) -> dict[str, CycleQuote]:
    """Extract validated, non-ambiguous CycleQuotes keyed by canonical billing cycle.

    Accepts:
    - HTML string (WHMCS configuration form, <select>, radio/hidden billingcycle, or price block)
    - Multi-line plain text of cycle prices
    - Sequence of (cycle_hint, raw_label) tuples, strings, dicts, or CycleQuotes
    - Mapping of {cycle: raw_label | Decimal | dict | CycleQuote}
    """
    if not source:
        return {}

    quotes: dict[str, CycleQuote] = {}

    if isinstance(source, Mapping):
        for k, v in source.items():
            if isinstance(v, CycleQuote):
                quotes[v.cycle] = v
            elif isinstance(v, Mapping):
                c = normalize_cycle(str(v.get("cycle") or k))
                raw_lbl = str(v.get("raw_label") or f"${v.get('order_usd', '')} USD {k}")
                ord_val = _to_decimal(v.get("order_usd"))
                if c and ord_val is not None:
                    ann_val = annualize_decimal(ord_val, c, raw_lbl)
                    if ann_val is not None:
                        quotes[c] = CycleQuote(
                            cycle=c,
                            raw_label=raw_lbl,
                            order_usd=ord_val.quantize(_CENT, rounding=ROUND_HALF_UP),
                            annual_usd=ann_val,
                        )
            elif isinstance(v, (Decimal, int, float)):
                q = _build_quote(str(k), f"${v} USD")
                if q:
                    quotes[q.cycle] = q
            else:
                q = _build_quote(str(k), str(v))
                if q:
                    quotes[q.cycle] = q
        return quotes

    entries: list[tuple[str | None, str]] = []
    if isinstance(source, str):
        if "<" in source and ">" in source:
            entries = _extract_entries_from_html(source)
        else:
            for chunk in re.split(r"[\r\n;|]+", source):
                if chunk.strip():
                    entries.append((None, chunk.strip()))
    elif isinstance(source, Sequence):
        for item in source:
            if isinstance(item, CycleQuote):
                quotes[item.cycle] = item
            elif isinstance(item, tuple) and len(item) >= 2:
                entries.append((str(item[0]) if item[0] is not None else None, str(item[1])))
            elif isinstance(item, Mapping):
                sub = extract_cycle_quotes({str(item.get("cycle", "")): item})
                quotes.update(sub)
            elif isinstance(item, str):
                entries.append((None, item))

    for cycle_hint, raw_label in entries:
        q = _build_quote(cycle_hint, raw_label)
        if q is not None:
            # Keep lowest valid price if duplicate option entries exist for the same cycle
            existing = quotes.get(q.cycle)
            if existing is None or q.order_usd < existing.order_usd:
                quotes[q.cycle] = q

    return quotes


def grade_from_score(score: int) -> ValueGrade:
    """Map 0..100 integer valuation score to S (>=88) / A (75..87) / B (60..74) / C (<60) / - (<=0)."""
    if score <= 0:
        return "-"
    if score >= 88:
        return "S"
    if score >= 75:
        return "A"
    if score >= 60:
        return "B"
    return "C"


_RATIO_BREAKPOINTS: tuple[tuple[float, float], ...] = (
    (0.0, 1.0),
    (0.5, 38.0),
    (0.85, 58.0),
    (1.0, 66.0),
    (1.3, 75.0),
    (2.0, 85.0),
    (2.5, 88.0),
    (3.0, 91.0),
    (4.0, 96.0),
    (5.0, 98.0),
    (7.0, 100.0),
)


def _interpolate_ratio_score(ratio: float) -> float:
    if ratio <= _RATIO_BREAKPOINTS[0][0]:
        return _RATIO_BREAKPOINTS[0][1]
    for idx in range(1, len(_RATIO_BREAKPOINTS)):
        r0, s0 = _RATIO_BREAKPOINTS[idx - 1]
        r1, s1 = _RATIO_BREAKPOINTS[idx]
        if ratio <= r1:
            t = (ratio - r0) / (r1 - r0)
            return s0 + t * (s1 - s0)
    return 100.0


def compute_reference_annual_usd(
    region_code: str,
    line_tier: str,
    hardware: HardwareSpecs,
    base_market_prices: Mapping[tuple[str, str], float] | None = None,
) -> float:
    """Calculate adjusted market baseline annual USD per 03-数据与接口.md §1.4 item 3."""
    reg = (region_code or "OTHER").upper()
    if reg not in ("LAX", "HKG", "TYO", "SJC", "OTHER"):
        reg = "OTHER"
    tier = (line_tier or "other").lower()
    if tier not in ("pro", "eb", "t1", "other"):
        tier = "other"

    prices = base_market_prices if base_market_prices is not None else BASE_MARKET_ANNUAL_USD
    base_ref = float(prices.get((reg, tier), BASE_MARKET_ANNUAL_USD[("OTHER", "other")]))

    cpu = hardware.cpu_cores
    ram = hardware.ram_gb
    disk = hardware.disk_gb
    traffic = hardware.traffic_gb
    port = hardware.port_gbps

    cpu_adj = min(140.0, max(0.0, cpu - 1.0) * 28.0)
    if 0.0 < ram < 1.0:
        ram_adj = -6.0
    elif ram >= 1.0:
        ram_adj = min(120.0, (ram - 1.0) * 18.0)
    else:
        ram_adj = 0.0

    disk_adj = min(60.0, max(0.0, disk - 20.0) * 0.45)

    if reg in ("HKG", "TYO") and tier == "pro":
        traffic_adj = min(80.0, max(0.0, traffic - 500.0) * 0.06)
    else:
        traffic_adj = min(60.0, max(0.0, traffic - 800.0) * 0.025)

    port_adj = min(20.0, max(0.0, port - 1.0) * 4.0)

    return max(30.0, base_ref + cpu_adj + ram_adj + disk_adj + traffic_adj + port_adj)


def select_best_cycle(cycles: Mapping[str, CycleQuote]) -> CycleQuote | None:
    """Pick the cycle with the lowest annual_usd, breaking ties by CYCLE_ORDER preference."""
    if not cycles:
        return None
    priority_index = {c: idx for idx, c in enumerate(CYCLE_ORDER)}
    return min(
        cycles.values(),
        key=lambda q: (q.annual_usd, priority_index.get(q.cycle, 99), q.order_usd),
    )


def score_product(
    name: str = "",
    raw_specs: str = "",
    annual_usd: Decimal | float | int | str | None = None,
    *,
    cycles: Mapping[str, CycleQuote] | None = None,
    region_code: str | None = None,
    line_tier: str | None = None,
    hardware: HardwareSpecs | None = None,
    base_market_prices: Mapping[tuple[str, str], float] | None = None,
) -> ValuationResult:
    """Compute deterministic 0..100 value score, S/A/B/C grade, and hardware/region metadata.

    Implements exact 03-数据与接口.md §1.4 item 3 formula:
    - Hardware adjustments on BASE_MARKET_ANNUAL_USD
    - ratio = max(30, base_ref + sum(adj)) / annual_usd
    - Piecewise linear mapping to 1..100
    - Line bonus when ratio >= 2.0: pro +2, eb +1
    - Tier-1 cap: t1 with ratio < 3.0 capped at 86
    """
    reg_raw = (region_code or detect_region(name, raw_specs)).upper()
    reg: RegionCode = reg_raw if reg_raw in ("LAX", "HKG", "TYO", "SJC", "OTHER") else "OTHER"  # type: ignore[assignment]

    tier_raw = (line_tier or detect_line_tier(name, raw_specs)).lower()
    tier: LineTier = tier_raw if tier_raw in ("pro", "eb", "t1", "other") else "other"  # type: ignore[assignment]

    hw = hardware if hardware is not None else parse_hardware(f"{name} {raw_specs}".strip())
    ref_float = compute_reference_annual_usd(reg, tier, hw, base_market_prices=base_market_prices)
    ref_dec = Decimal(str(round(ref_float, 2))).quantize(_CENT, rounding=ROUND_HALF_UP)

    best_cycle_name: str | None = None
    effective_annual = _to_decimal(annual_usd)

    if cycles:
        best_q = select_best_cycle(cycles)
        if best_q is not None:
            best_cycle_name = best_q.cycle
            if effective_annual is None:
                effective_annual = best_q.annual_usd

    if effective_annual is None or effective_annual <= Decimal("0"):
        return ValuationResult(
            value_score=0,
            value_grade="-",
            region_code=reg,
            line_tier=tier,
            hardware=hw,
            min_annual_usd=None,
            best_cycle=best_cycle_name,
            reference_annual_usd=ref_dec,
            ratio=0.0,
        )

    effective_annual = effective_annual.quantize(_CENT, rounding=ROUND_HALF_UP)
    ratio = ref_float / float(effective_annual)

    raw_score = _interpolate_ratio_score(ratio)
    if ratio >= 2.0:
        if tier == "pro":
            raw_score += 2.0
        elif tier == "eb":
            raw_score += 1.0

    final_score = int(round(raw_score))
    if tier == "t1" and ratio < 3.0:
        final_score = min(final_score, 86)

    final_score = max(1, min(100, final_score))
    grade = grade_from_score(final_score)

    return ValuationResult(
        value_score=final_score,
        value_grade=grade,
        region_code=reg,
        line_tier=tier,
        hardware=hw,
        min_annual_usd=effective_annual,
        best_cycle=best_cycle_name,
        reference_annual_usd=ref_dec,
        ratio=round(ratio, 4),
    )


valuate_product = score_product


def _make_seed_plan(
    pid: int,
    name: str,
    region_code: RegionCode,
    line_tier: LineTier,
    raw_specs: str,
    ref_cycle: BillingCycle,
    ref_order_usd: str,
    ref_label: str,
) -> dict[str, Any]:
    hw = parse_hardware(raw_specs)
    order_dec = Decimal(ref_order_usd).quantize(_CENT, rounding=ROUND_HALF_UP)
    annual_dec = annualize_decimal(order_dec, ref_cycle)
    assert annual_dec is not None
    quote = CycleQuote(
        cycle=ref_cycle,
        raw_label=f"${order_dec} USD {ref_cycle.capitalize()}",
        order_usd=order_dec,
        annual_usd=annual_dec,
    )
    cycles = {ref_cycle: quote}
    val = score_product(
        name=name,
        raw_specs=raw_specs,
        cycles=cycles,
        region_code=region_code,
        line_tier=line_tier,
        hardware=hw,
    )
    return {
        "pid": pid,
        "name": name,
        "is_special": True,
        "probe_tier": "watchlist",
        "stock_status": "unknown",
        "discovery_source": "seed",
        "region_code": region_code,
        "line_tier": line_tier,
        "cpu_cores": hw.cpu_cores,
        "ram_gb": hw.ram_gb,
        "disk_gb": hw.disk_gb,
        "traffic_gb": hw.traffic_gb,
        "port_gbps": hw.port_gbps,
        "raw_specs": raw_specs,
        "cycles": cycles,
        "reference_price_label": ref_label,
        "reference_cycle": ref_cycle,
        "reference_order_usd": order_dec,
        "min_annual_usd": float(annual_dec),
        "best_cycle": ref_cycle,
        "value_score": val.value_score,
        "value_grade": val.value_grade,
    }


SEED_SPECIAL_PLANS: tuple[dict[str, Any], ...] = (
    _make_seed_plan(
        186,
        "LAX.AN4.Pro.MALIBU",
        "LAX",
        "pro",
        "1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        "annually",
        "49.90",
        "USD 49.90 / 年",
    ),
    _make_seed_plan(
        183,
        "LAX.AN4.Pro.WEE",
        "LAX",
        "pro",
        "1 vCPU · 1 GB RAM · 10 GB SSD · 500 GB · 500 Mbps",
        "annually",
        "36.90",
        "USD 36.90 / 年",
    ),
    _make_seed_plan(
        188,
        "LAX.AN4.EB.WEE",
        "LAX",
        "eb",
        "1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        "annually",
        "39.90",
        "USD 39.90 / 年",
    ),
    _make_seed_plan(
        189,
        "LAX.AN4.EB.CORONA",
        "LAX",
        "eb",
        "1 vCPU · 2 GB RAM · 20 GB SSD · 2000 GB · 2 Gbps",
        "annually",
        "49.90",
        "USD 49.90 / 年",
    ),
    _make_seed_plan(
        152,
        "LAX.AN4.Pro.TINY",
        "LAX",
        "pro",
        "1 vCPU · 1 GB RAM · 20 GB SSD · 800 GB · 1 Gbps",
        "quarterly",
        "28.88",
        "USD 28.88 / 季",
    ),
    _make_seed_plan(
        182,
        "LAX.AN4.Pro.Pocket",
        "LAX",
        "pro",
        "2 vCPU · 2 GB RAM · 20 GB SSD · 1200 GB · 2 Gbps",
        "quarterly",
        "39.90",
        "USD 39.90 / 季",
    ),
    _make_seed_plan(
        199,
        "HKG.AN4.Pro.TINY",
        "HKG",
        "pro",
        "1 vCPU · 1 GB RAM · 20 GB SSD · 400 GB · 500 Mbps",
        "quarterly",
        "79.90",
        "USD 79.90 / 季",
    ),
    _make_seed_plan(
        204,
        "HKG.AN4.EB.WEE",
        "HKG",
        "eb",
        "1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        "annually",
        "89.90",
        "USD 89.90 / 年",
    ),
    _make_seed_plan(
        212,
        "TYO.AN4.Pro.TINY",
        "TYO",
        "pro",
        "1 vCPU · 1 GB RAM · 20 GB SSD · 500 GB · 500 Mbps",
        "quarterly",
        "69.90",
        "USD 69.90 / 季",
    ),
    _make_seed_plan(
        215,
        "TYO.AN4.EB.WEE",
        "TYO",
        "eb",
        "1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        "annually",
        "79.90",
        "USD 79.90 / 年",
    ),
    _make_seed_plan(
        218,
        "SJC.T1.WEE",
        "SJC",
        "t1",
        "1 vCPU · 1 GB RAM · 20 GB SSD · 4000 GB · 4 Gbps",
        "annually",
        "36.90",
        "USD 36.90 / 年",
    ),
)

_DEFAULT_PRESET_CYCLES: list[BillingCycle] = [
    "annually",
    "biennially",
    "semiannually",
    "quarterly",
]

VALUE_RULE_PRESETS: dict[str, dict[str, Any]] = {
    "lax_pro_god": {
        "preset_code": "lax_pro_god",
        "code": "lax_pro_god",
        "name": "洛杉矶 CN2 GIA 特价神机",
        "description": "紧盯洛杉矶 CN2 GIA (Pro) 传家宝补货与新特价款（如 MALIBU / WEE），折算年付 ≤ $55 且评分 ≥ 85",
        "scope": "special_and_new",
        "action": "notify_only",
        "regions": ["LAX"],
        "tiers": ["pro"],
        "include_keyword": "",
        "exclude_keyword": "",
        "min_cpu": 0.0,
        "min_ram_gb": 0.0,
        "min_disk_gb": 0.0,
        "min_traffic_gb": 0.0,
        "min_value_score": 85,
        "max_annual_usd": "55.00",
        "max_order_usd": "55.00",
        "preferred_cycles": list(_DEFAULT_PRESET_CYCLES),
        "payment_policy": "credit_or_manual",
        "max_orders": 1,
    },
    "lax_eb_value": {
        "preset_code": "lax_eb_value",
        "code": "lax_eb_value",
        "name": "洛杉矶 CMIN2 高性价比款",
        "description": "紧盯洛杉矶 Eyeball CMIN2 (EB) 高性价比款（如 EB.WEE），折算年付 ≤ $45 且评分 ≥ 82",
        "scope": "special_and_new",
        "action": "notify_only",
        "regions": ["LAX"],
        "tiers": ["eb"],
        "include_keyword": "",
        "exclude_keyword": "",
        "min_cpu": 0.0,
        "min_ram_gb": 0.0,
        "min_disk_gb": 0.0,
        "min_traffic_gb": 0.0,
        "min_value_score": 82,
        "max_annual_usd": "45.00",
        "max_order_usd": "45.00",
        "preferred_cycles": list(_DEFAULT_PRESET_CYCLES),
        "payment_policy": "credit_or_manual",
        "max_orders": 1,
    },
    "apac_pro_flash": {
        "preset_code": "apac_pro_flash",
        "code": "apac_pro_flash",
        "name": "香港/东京 CN2 GIA 限量特价",
        "description": "捕捉香港/东京亚太 CN2 GIA (Pro) 限量特价闪购款，折算年付 ≤ $130 且评分 ≥ 82",
        "scope": "special_and_new",
        "action": "notify_only",
        "regions": ["HKG", "TYO"],
        "tiers": ["pro"],
        "include_keyword": "",
        "exclude_keyword": "",
        "min_cpu": 0.0,
        "min_ram_gb": 0.0,
        "min_disk_gb": 0.0,
        "min_traffic_gb": 0.0,
        "min_value_score": 82,
        "max_annual_usd": "130.00",
        "max_order_usd": "130.00",
        "preferred_cycles": list(_DEFAULT_PRESET_CYCLES),
        "payment_policy": "credit_or_manual",
        "max_orders": 1,
    },
    "any_s_god": {
        "preset_code": "any_s_god",
        "code": "any_s_god",
        "name": "全区 S 级传家宝神机捡漏",
        "description": "不限地区，覆盖 CN2 GIA (Pro) 与 CMIN2 (EB) 优质线路，评分 ≥ 90 的 S 级神机且年付 ≤ $60",
        "scope": "special_and_new",
        "action": "notify_only",
        "regions": [],
        "tiers": ["pro", "eb"],
        "include_keyword": "",
        "exclude_keyword": "",
        "min_cpu": 0.0,
        "min_ram_gb": 0.0,
        "min_disk_gb": 0.0,
        "min_traffic_gb": 0.0,
        "min_value_score": 90,
        "max_annual_usd": "60.00",
        "max_order_usd": "60.00",
        "preferred_cycles": list(_DEFAULT_PRESET_CYCLES),
        "payment_policy": "credit_or_manual",
        "max_orders": 1,
    },
}
