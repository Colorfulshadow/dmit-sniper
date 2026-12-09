"""Dual-track rule matching engine (Single-PID rules + Multi-dimensional Value rules + <50ms Simulator).

Implements REQ-08, AC-04.1, AC-07.2, AC-08.1, AC-08.2 with zero I/O dependencies.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.domain.types import (
    BillingCycle,
    CycleQuote,
    HardwareSpecs,
    PidRuleMatch,
    ProbedPidInfo,
    RejectedSample,
    SimulationReport,
    ValueRuleMatch,
)
from backend.domain.valuation import (
    CYCLE_ORDER,
    annualize_decimal,
    detect_line_tier,
    detect_region,
    extract_cycle_quotes,
    grade_from_score,
    normalize_cycle,
    parse_hardware,
    score_product,
    select_best_cycle,
)


@dataclass(slots=True)
class _NormalizedProduct:
    pid: int
    name: str
    is_special: bool
    is_new: bool
    discovery_source: str
    first_seen_at: int
    stock_status: str
    region_code: str
    line_tier: str
    hardware: HardwareSpecs
    raw_specs: str
    cycles: dict[str, CycleQuote]
    min_annual_usd: Decimal | None
    best_cycle: str | None
    value_score: int
    value_grade: str


def _read_attr(obj: Any, *keys: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        for k in keys:
            if k in obj and obj[k] is not None:
                return obj[k]
        return default
    for k in keys:
        if hasattr(obj, k):
            val = getattr(obj, k)
            if val is not None:
                return val
    return default


def _has_any_key(obj: Any, *keys: str) -> bool:
    if isinstance(obj, Mapping):
        return any(k in obj and obj[k] is not None for k in keys)
    return any(hasattr(obj, k) and getattr(obj, k) is not None for k in keys)


def _parse_json_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                loaded = json.loads(stripped)
                if isinstance(loaded, list):
                    return [str(x).strip() for x in loaded if str(x).strip()]
            except json.JSONDecodeError:
                pass
        return [part.strip() for part in stripped.split(",") if part.strip()]
    if isinstance(raw, Sequence):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _to_decimal_opt(val: Any) -> Decimal | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return val
    s = str(val).strip().replace(",", "")
    if not s:
        return None
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def _normalize_preferred_cycles(raw: Any) -> list[BillingCycle]:
    items = _parse_json_list(raw)
    result: list[BillingCycle] = []
    for item in items:
        norm = normalize_cycle(item)
        if norm is not None and norm not in result:
            result.append(norm)
    if not result:
        return list(CYCLE_ORDER)
    return result


def _normalize_cycles_map(product: Any) -> dict[str, CycleQuote]:
    raw_cycles = _read_attr(product, "cycles", "cycles_json")
    if raw_cycles is None:
        return {}
    if isinstance(raw_cycles, str):
        stripped = raw_cycles.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
            return extract_cycle_quotes(parsed)
        except json.JSONDecodeError:
            return extract_cycle_quotes(stripped)
    if isinstance(raw_cycles, Mapping):
        if all(isinstance(v, CycleQuote) for v in raw_cycles.values()):
            return dict(raw_cycles)
        return extract_cycle_quotes(raw_cycles)
    return extract_cycle_quotes(raw_cycles)


def _normalize_product(product: Any, *, armed_since_seq: int = 0) -> _NormalizedProduct:
    if isinstance(product, ProbedPidInfo):
        pid = product.pid
        name = product.name or f"DMIT PID {pid}"
        raw_specs = product.raw_specs or ""
        cycles = dict(product.cycles)
        val = score_product(name=name, raw_specs=raw_specs, cycles=cycles)
        return _NormalizedProduct(
            pid=pid,
            name=name,
            is_special=True,
            is_new=False,
            discovery_source="probe",
            first_seen_at=0,
            stock_status=product.state,
            region_code=val.region_code,
            line_tier=val.line_tier,
            hardware=val.hardware,
            raw_specs=raw_specs,
            cycles=cycles,
            min_annual_usd=val.min_annual_usd,
            best_cycle=val.best_cycle,
            value_score=val.value_score,
            value_grade=val.value_grade,
        )

    pid = int(_read_attr(product, "pid", default=0))
    name = str(_read_attr(product, "name", default="") or f"DMIT PID {pid}")
    raw_specs = str(_read_attr(product, "raw_specs", default="") or "")
    stock_status = str(_read_attr(product, "stock_status", "state", default="unknown") or "unknown")

    has_special_info = _has_any_key(product, "is_special", "discovery_source")
    discovery_source = str(_read_attr(product, "discovery_source", default="") or "")
    raw_is_special = _read_attr(product, "is_special", default=None)

    if raw_is_special is not None:
        is_special = bool(raw_is_special)
    elif has_special_info:
        is_special = discovery_source in ("seed", "manual", "frontier", "announcement")
    else:
        is_special = True

    first_seen_at = int(_read_attr(product, "first_seen_at", default=0) or 0)
    explicit_is_new = bool(_read_attr(product, "is_new", default=False))
    is_new = (
        explicit_is_new
        or discovery_source in ("frontier", "announcement")
        or (armed_since_seq > 0 and first_seen_at > armed_since_seq)
    )

    reg = str(_read_attr(product, "region_code", default="") or "").upper()
    if reg not in ("LAX", "HKG", "TYO", "SJC", "OTHER"):
        reg = detect_region(name, raw_specs)

    tier = str(_read_attr(product, "line_tier", default="") or "").lower()
    if tier not in ("pro", "eb", "t1", "other"):
        tier = detect_line_tier(name, raw_specs)

    hw_obj = _read_attr(product, "hardware")
    if isinstance(hw_obj, HardwareSpecs):
        hw = hw_obj
    elif _has_any_key(product, "cpu_cores", "ram_gb", "disk_gb", "traffic_gb", "port_gbps"):
        hw = HardwareSpecs(
            cpu_cores=float(_read_attr(product, "cpu_cores", default=0.0) or 0.0),
            ram_gb=float(_read_attr(product, "ram_gb", default=0.0) or 0.0),
            disk_gb=float(_read_attr(product, "disk_gb", default=0.0) or 0.0),
            traffic_gb=float(_read_attr(product, "traffic_gb", default=0.0) or 0.0),
            port_gbps=float(_read_attr(product, "port_gbps", default=0.0) or 0.0),
        )
        if hw == HardwareSpecs() and raw_specs:
            hw = parse_hardware(f"{name} {raw_specs}")
    else:
        hw = parse_hardware(f"{name} {raw_specs}")

    cycles = _normalize_cycles_map(product)
    min_annual_dec = _to_decimal_opt(_read_attr(product, "min_annual_usd"))
    best_cycle = _read_attr(product, "best_cycle")
    best_cycle_str = normalize_cycle(str(best_cycle)) if best_cycle else None

    # Synthesize fallback quote when only summary min_annual_usd + best_cycle exist on row
    if not cycles and min_annual_dec is not None and min_annual_dec > Decimal("0"):
        fb_cycle: BillingCycle = best_cycle_str or "annually"
        if fb_cycle == "monthly":
            ord_est = (min_annual_dec / Decimal("12")).quantize(Decimal("0.01"))
        elif fb_cycle == "quarterly":
            ord_est = (min_annual_dec / Decimal("4")).quantize(Decimal("0.01"))
        elif fb_cycle == "semiannually":
            ord_est = (min_annual_dec / Decimal("2")).quantize(Decimal("0.01"))
        elif fb_cycle == "biennially":
            ord_est = (min_annual_dec * Decimal("2")).quantize(Decimal("0.01"))
        elif fb_cycle == "triennially":
            ord_est = (min_annual_dec * Decimal("3")).quantize(Decimal("0.01"))
        else:
            ord_est = min_annual_dec.quantize(Decimal("0.01"))
        ann_est = annualize_decimal(ord_est, fb_cycle) or min_annual_dec.quantize(Decimal("0.01"))
        cycles[fb_cycle] = CycleQuote(
            cycle=fb_cycle,
            raw_label=f"${ord_est} USD {fb_cycle.capitalize()}",
            order_usd=ord_est,
            annual_usd=ann_est,
        )

    best_q = select_best_cycle(cycles)
    if best_q is not None:
        min_annual_dec = best_q.annual_usd
        best_cycle_str = best_q.cycle

    raw_score = _read_attr(product, "value_score")
    raw_grade = _read_attr(product, "value_grade")
    if raw_score is not None and int(raw_score) > 0:
        v_score = int(raw_score)
        v_grade = str(raw_grade) if raw_grade and str(raw_grade) != "-" else grade_from_score(v_score)
    elif min_annual_dec is not None and min_annual_dec > Decimal("0"):
        val = score_product(
            name=name,
            raw_specs=raw_specs,
            annual_usd=min_annual_dec,
            region_code=reg,
            line_tier=tier,
            hardware=hw,
        )
        v_score = val.value_score
        v_grade = val.value_grade
    else:
        v_score = 0
        v_grade = "-"

    return _NormalizedProduct(
        pid=pid,
        name=name,
        is_special=is_special,
        is_new=is_new,
        discovery_source=discovery_source,
        first_seen_at=first_seen_at,
        stock_status=stock_status,
        region_code=reg,
        line_tier=tier,
        hardware=hw,
        raw_specs=raw_specs,
        cycles=cycles,
        min_annual_usd=min_annual_dec,
        best_cycle=best_cycle_str,
        value_score=v_score,
        value_grade=v_grade,
    )


def match_pid_rule(rule: Any, product: Any) -> PidRuleMatch:
    """Evaluate a Single-PID watch/snipe rule against a probed or stored product.

    Selects the first billing cycle in `preferred_cycles` where `order_usd <= max_order_usd`,
    or selects the best cycle by lowest annualized price when `mode == 'watch_only'` and no budget cap is set.
    """
    norm_prod = _normalize_product(product)
    rule_pid_raw = _read_attr(rule, "pid")
    rule_pid = int(rule_pid_raw) if rule_pid_raw is not None else norm_prod.pid
    mode = str(_read_attr(rule, "mode", default="auto_buy") or "auto_buy").strip().lower()
    status = str(_read_attr(rule, "status", default="armed") or "armed").strip().lower()
    payment_policy = str(
        _read_attr(rule, "payment_policy", default="credit_or_manual") or "credit_or_manual"
    ).strip()
    expected_name = str(_read_attr(rule, "expected_name", default="") or "").strip()
    max_order_usd = _to_decimal_opt(_read_attr(rule, "max_order_usd"))

    raw_pref = _read_attr(rule, "preferred_cycles", "preferred_cycles_json")
    has_explicit_pref = bool(_parse_json_list(raw_pref))
    preferred_cycles = _normalize_preferred_cycles(raw_pref)

    reasons: list[str] = []

    if rule_pid != norm_prod.pid:
        reasons.append(f"PID 不匹配：规则目标 PID {rule_pid}，当前商品 PID {norm_prod.pid}")

    if status != "armed":
        reasons.append(f"规则未处于待命状态（当前：{status}）")

    if norm_prod.stock_status != "in_stock":
        reasons.append(f"当前非现货状态（{norm_prod.stock_status}）")

    if expected_name and expected_name.lower() not in norm_prod.name.lower():
        reasons.append(f"商品名称不匹配：期望包含 '{expected_name}'，实际为 '{norm_prod.name}'")

    if reasons:
        return PidRuleMatch(
            matched=False,
            pid=norm_prod.pid,
            mode=mode,
            product_name=norm_prod.name,
            payment_policy=payment_policy,
            reasons=reasons,
        )

    cycles = norm_prod.cycles

    if mode == "watch_only":
        if max_order_usd is not None and max_order_usd > Decimal("0"):
            avail = [cycles[c] for c in preferred_cycles if c in cycles]
            if not avail:
                return PidRuleMatch(
                    matched=False,
                    pid=norm_prod.pid,
                    mode=mode,
                    product_name=norm_prod.name,
                    payment_policy=payment_policy,
                    reasons=["暂无匹配的可用账期报价"],
                )
            for q in avail:
                if Decimal("0") < q.order_usd <= max_order_usd:
                    return PidRuleMatch(
                        matched=True,
                        pid=norm_prod.pid,
                        mode=mode,
                        product_name=norm_prod.name,
                        selected_cycle=q.cycle,
                        order_usd=q.order_usd,
                        annual_usd=q.annual_usd,
                        quote=q,
                        payment_policy=payment_policy,
                        reasons=[],
                    )
            min_ord = min(q.order_usd for q in avail)
            return PidRuleMatch(
                matched=False,
                pid=norm_prod.pid,
                mode=mode,
                product_name=norm_prod.name,
                payment_policy=payment_policy,
                reasons=[f"单笔价格超限：最低 USD {min_ord} > 提醒上限 USD {max_order_usd}"],
            )

        # Standard watch_only without budget cap: select best cycle (lowest annual_usd)
        candidate_map = (
            {c: cycles[c] for c in preferred_cycles if c in cycles}
            if has_explicit_pref
            else cycles
        ) or cycles
        best_q = select_best_cycle(candidate_map)
        return PidRuleMatch(
            matched=True,
            pid=norm_prod.pid,
            mode=mode,
            product_name=norm_prod.name,
            selected_cycle=best_q.cycle if best_q else None,
            order_usd=best_q.order_usd if best_q else None,
            annual_usd=best_q.annual_usd if best_q else None,
            quote=best_q,
            payment_policy=payment_policy,
            reasons=[],
        )

    # dry_run / auto_buy require positive max_order_usd
    if max_order_usd is None or max_order_usd <= Decimal("0"):
        return PidRuleMatch(
            matched=False,
            pid=norm_prod.pid,
            mode=mode,
            product_name=norm_prod.name,
            payment_policy=payment_policy,
            reasons=["未配置有效的单笔金额上限 max_order_usd"],
        )

    if not cycles:
        return PidRuleMatch(
            matched=False,
            pid=norm_prod.pid,
            mode=mode,
            product_name=norm_prod.name,
            payment_policy=payment_policy,
            reasons=["暂无可用账期报价"],
        )

    avail_quotes = [cycles[c] for c in preferred_cycles if c in cycles]
    if not avail_quotes:
        return PidRuleMatch(
            matched=False,
            pid=norm_prod.pid,
            mode=mode,
            product_name=norm_prod.name,
            payment_policy=payment_policy,
            reasons=[
                f"无允许的优先账期：要求 {'/'.join(preferred_cycles)}，当前仅支持 {'/'.join(cycles.keys())}"
            ],
        )

    for q in avail_quotes:
        if Decimal("0") < q.order_usd <= max_order_usd:
            return PidRuleMatch(
                matched=True,
                pid=norm_prod.pid,
                mode=mode,
                product_name=norm_prod.name,
                selected_cycle=q.cycle,
                order_usd=q.order_usd,
                annual_usd=q.annual_usd,
                quote=q,
                payment_policy=payment_policy,
                reasons=[],
            )

    min_order = min(q.order_usd for q in avail_quotes)
    return PidRuleMatch(
        matched=False,
        pid=norm_prod.pid,
        mode=mode,
        product_name=norm_prod.name,
        payment_policy=payment_policy,
        reasons=[f"单笔实付超限：优先账期最低 USD {min_order} > 上限 USD {max_order_usd}"],
    )


def evaluate_value_rule(
    criteria: Any,
    product: Any,
    *,
    require_in_stock: bool = False,
) -> ValueRuleMatch:
    """Evaluate a multi-dimensional ValueSnipeRule against a product.

    Checks all criteria (`scope`, `regions`, `tiers`, `include_keyword`, `exclude_keyword`,
    `min_cpu`, `min_ram_gb`, `min_disk_gb`, `min_traffic_gb`, `min_value_score`,
    `preferred_cycles`, `max_annual_usd`, `max_order_usd`) and produces explicit Chinese
    rejection reasons for every failed dimension.
    """
    armed_since_seq = int(_read_attr(criteria, "armed_since_seq", default=0) or 0)
    prod = _normalize_product(product, armed_since_seq=armed_since_seq)

    scope = str(_read_attr(criteria, "scope", default="special_and_new") or "special_and_new").strip().lower()
    regions = [r.upper() for r in _parse_json_list(_read_attr(criteria, "regions", "regions_json"))]
    tiers = [t.lower() for t in _parse_json_list(_read_attr(criteria, "tiers", "tiers_json"))]
    include_keyword = str(_read_attr(criteria, "include_keyword", default="") or "").strip()
    exclude_keyword = str(_read_attr(criteria, "exclude_keyword", default="") or "").strip()

    min_cpu = float(_read_attr(criteria, "min_cpu", default=0.0) or 0.0)
    min_ram_gb = float(_read_attr(criteria, "min_ram_gb", default=0.0) or 0.0)
    min_disk_gb = float(_read_attr(criteria, "min_disk_gb", default=0.0) or 0.0)
    min_traffic_gb = float(_read_attr(criteria, "min_traffic_gb", default=0.0) or 0.0)
    min_value_score = int(_read_attr(criteria, "min_value_score", default=0) or 0)

    max_annual_usd = _to_decimal_opt(_read_attr(criteria, "max_annual_usd"))
    if max_annual_usd is not None and max_annual_usd <= Decimal("0"):
        max_annual_usd = None
    max_order_usd = _to_decimal_opt(_read_attr(criteria, "max_order_usd"))
    if max_order_usd is not None and max_order_usd <= Decimal("0"):
        max_order_usd = None

    preferred_cycles = _normalize_preferred_cycles(
        _read_attr(criteria, "preferred_cycles", "preferred_cycles_json")
    )

    reasons: list[str] = []

    # 1. Optional live-stock gate
    if require_in_stock and prod.stock_status != "in_stock":
        reasons.append(f"当前非现货状态（{prod.stock_status}）")

    # 2. Scope check
    if scope == "new_only":
        if not prod.is_new:
            reasons.append("不在规则监控范围内：仅限全新上架款（new_only）")
    elif scope == "special_and_new":
        if not (prod.is_special or prod.is_new):
            reasons.append("不在规则监控范围内：仅限特殊款或新发现款（当前为常规目录款）")
    elif scope != "all_catalog":
        reasons.append(f"未知的监控范围配置：{scope}")

    # 3. Region & Line tier filters
    if regions and prod.region_code not in regions:
        reasons.append(f"地区不匹配：当前 {prod.region_code}，要求 {'/'.join(regions)}")

    if tiers and prod.line_tier not in tiers:
        reasons.append(f"线路不匹配：当前 {prod.line_tier}，要求 {'/'.join(tiers)}")

    # 4. Include / Exclude keyword checks
    searchable_text = f"{prod.name} {prod.raw_specs}".lower()
    if include_keyword:
        inc_tokens = [tok.strip().lower() for tok in include_keyword.split(",") if tok.strip()]
        if inc_tokens and not any(tok in searchable_text for tok in inc_tokens):
            reasons.append(f"未包含指定关键词：'{include_keyword}'")

    if exclude_keyword:
        exc_tokens = [tok.strip() for tok in exclude_keyword.split(",") if tok.strip()]
        for tok in exc_tokens:
            if tok.lower() in searchable_text:
                reasons.append(f"命中排除关键词：'{tok}'")
                break

    # 5. Minimum hardware requirements
    hw = prod.hardware
    if min_cpu > 0 and hw.cpu_cores < min_cpu:
        reasons.append(f"CPU 核数不足：当前 {hw.cpu_cores:g}C < 最低要求 {min_cpu:g}C")
    if min_ram_gb > 0 and hw.ram_gb < min_ram_gb:
        reasons.append(f"内存不足：当前 {hw.ram_gb:g}GB < 最低要求 {min_ram_gb:g}GB")
    if min_disk_gb > 0 and hw.disk_gb < min_disk_gb:
        reasons.append(f"硬盘不足：当前 {hw.disk_gb:g}GB < 最低要求 {min_disk_gb:g}GB")
    if min_traffic_gb > 0 and hw.traffic_gb < min_traffic_gb:
        reasons.append(f"月流量不足：当前 {hw.traffic_gb:g}GB < 最低要求 {min_traffic_gb:g}GB")

    # 6. Cycle selection, price caps, and cycle-specific valuation score
    selected_quote: CycleQuote | None = None
    selected_score = prod.value_score
    selected_grade = prod.value_grade

    if not prod.cycles:
        reasons.append("暂无可用账期报价（尚未采集到现货价格）")
    else:
        avail_quotes = [prod.cycles[c] for c in preferred_cycles if c in prod.cycles]
        if not avail_quotes:
            reasons.append(
                f"无允许的优先账期：要求 {'/'.join(preferred_cycles)}，当前仅支持 {'/'.join(prod.cycles.keys())}"
            )
        else:
            evaluated_cycles: list[tuple[CycleQuote, int, str]] = []
            for q in avail_quotes:
                q_val = score_product(
                    name=prod.name,
                    raw_specs=prod.raw_specs,
                    annual_usd=q.annual_usd,
                    region_code=prod.region_code,
                    line_tier=prod.line_tier,
                    hardware=hw,
                )
                evaluated_cycles.append((q, q_val.value_score, q_val.value_grade))
                annual_ok = max_annual_usd is None or q.annual_usd <= max_annual_usd
                order_ok = max_order_usd is None or q.order_usd <= max_order_usd
                score_ok = min_value_score <= 0 or q_val.value_score >= min_value_score
                if annual_ok and order_ok and score_ok and selected_quote is None:
                    selected_quote = q
                    selected_score = q_val.value_score
                    selected_grade = q_val.value_grade

            if selected_quote is None:
                min_ann = min(q.annual_usd for q, _, _ in evaluated_cycles)
                min_ord = min(q.order_usd for q, _, _ in evaluated_cycles)
                max_sc = max(sc for _, sc, _ in evaluated_cycles)

                if max_annual_usd is not None and min_ann > max_annual_usd:
                    reasons.append(f"折算年付超限：最低 USD {min_ann} > 上限 USD {max_annual_usd}")
                if max_order_usd is not None and min_ord > max_order_usd:
                    reasons.append(f"单笔实付超限：最低 USD {min_ord} > 上限 USD {max_order_usd}")
                if min_value_score > 0 and max_sc < min_value_score:
                    reasons.append(f"性价比评分不足：最高 {max_sc} 分 < 门槛 {min_value_score} 分")

                # Edge case: each constraint passed on DIFFERENT cycles, so no single cycle satisfied all 3
                if not any(
                    r.startswith(("折算年付超限", "单笔实付超限", "性价比评分不足")) for r in reasons
                ):
                    reasons.append(
                        f"无单一账期同时满足年付上限（USD {max_annual_usd}）、单笔上限（USD {max_order_usd}）与评分门槛（{min_value_score} 分）"
                    )

    if not reasons and selected_quote is not None:
        return ValueRuleMatch(
            matched=True,
            pid=prod.pid,
            name=prod.name,
            region_code=prod.region_code,
            line_tier=prod.line_tier,
            stock_status=prod.stock_status,
            is_special=prod.is_special,
            selected_cycle=selected_quote.cycle,
            order_usd=selected_quote.order_usd,
            annual_usd=selected_quote.annual_usd,
            value_score=selected_score,
            value_grade=selected_grade,
            quote=selected_quote,
            reasons=[],
        )

    return ValueRuleMatch(
        matched=False,
        pid=prod.pid,
        name=prod.name,
        region_code=prod.region_code,
        line_tier=prod.line_tier,
        stock_status=prod.stock_status,
        is_special=prod.is_special,
        selected_cycle=prod.best_cycle,
        order_usd=None,
        annual_usd=prod.min_annual_usd,
        value_score=prod.value_score,
        value_grade=prod.value_grade,
        quote=None,
        reasons=reasons,
    )


def product_is_candidate_for_value_rule(criteria: Any, product: Any) -> bool:
    """Determine if a special/unknown PID should be actively polled for an armed ValueSnipeRule (AC-04.1).

    Returns True if either:
    - The product has known historical/seed pricing and matches `evaluate_value_rule(..., require_in_stock=False)`, OR
    - The product has no known pricing yet (newly added/discovered PID), fits `scope`, and does not violate
      known static region/tier/exclude_keyword constraints.
    """
    res = evaluate_value_rule(criteria, product, require_in_stock=False)
    if res.matched:
        return True

    armed_since_seq = int(_read_attr(criteria, "armed_since_seq", default=0) or 0)
    prod = _normalize_product(product, armed_since_seq=armed_since_seq)
    if prod.cycles:
        return False

    scope = str(_read_attr(criteria, "scope", default="special_and_new") or "special_and_new").strip().lower()
    if scope == "new_only" and not prod.is_new:
        return False
    if scope == "special_and_new" and not (prod.is_special or prod.is_new):
        return False

    regions = [r.upper() for r in _parse_json_list(_read_attr(criteria, "regions", "regions_json"))]
    if regions and prod.region_code != "OTHER" and prod.region_code not in regions:
        return False

    tiers = [t.lower() for t in _parse_json_list(_read_attr(criteria, "tiers", "tiers_json"))]
    if tiers and prod.line_tier != "other" and prod.line_tier not in tiers:
        return False

    exclude_keyword = str(_read_attr(criteria, "exclude_keyword", default="") or "").strip()
    if exclude_keyword:
        searchable = f"{prod.name} {prod.raw_specs}".lower()
        if any(tok.strip().lower() in searchable for tok in exclude_keyword.split(",") if tok.strip()):
            return False

    return True


def simulate_value_rule(
    criteria: Any,
    products: Iterable[Any],
    *,
    max_rejected_samples: int = 50,
) -> SimulationReport:
    """Offline evaluate `criteria` against catalog/seed `products` in < 50ms (AC-08.1)."""
    t0 = time.perf_counter()
    matched: list[ValueRuleMatch] = []
    rejected: list[RejectedSample] = []

    armed_since_seq = int(_read_attr(criteria, "armed_since_seq", default=0) or 0)

    for item in products:
        norm = _normalize_product(item, armed_since_seq=armed_since_seq)
        res = evaluate_value_rule(criteria, item, require_in_stock=False)
        if res.matched:
            matched.append(res)
        else:
            rejected.append(
                RejectedSample(
                    pid=norm.pid,
                    name=norm.name,
                    reasons=list(res.reasons),
                    region_code=norm.region_code,
                    line_tier=norm.line_tier,
                    stock_status=norm.stock_status,
                    min_annual_usd=norm.min_annual_usd,
                    best_cycle=norm.best_cycle,
                    value_score=norm.value_score,
                    value_grade=norm.value_grade,
                )
            )

    matched.sort(
        key=lambda m: (
            -m.value_score,
            m.annual_usd if m.annual_usd is not None else Decimal("999999"),
            m.pid,
        )
    )
    rejected.sort(
        key=lambda r: (
            -r.value_score,
            r.min_annual_usd if r.min_annual_usd is not None else Decimal("999999"),
            r.pid,
        )
    )

    if max_rejected_samples > 0:
        rejected = rejected[:max_rejected_samples]

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return SimulationReport(
        elapsed_ms=elapsed_ms,
        matched=matched,
        rejected_samples=rejected,
    )
