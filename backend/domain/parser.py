"""Pure WHMCS DOM / RSS parsers and 4-state PID page classifier.

Implements SPK-03 & 03-数据与接口.md §1.4 item 4 with strictly zero network/DB/browser imports.
"""

from __future__ import annotations

import html as html_lib
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import unquote, urlparse
import warnings

from bs4 import BeautifulSoup, Tag, XMLParsedAsHTMLWarning

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

from backend.domain.types import (
    AccountSnapshot,
    BillingCycle,
    CartItem,
    CartSnapshot,
    CheckoutPageSnapshot,
    OrderConfirmationSnapshot,
    ProbedPidInfo,
    RawPageSnapshot,
)
from backend.domain.valuation import extract_cycle_quotes

PREFERRED_GATEWAY_ORDER: tuple[str, ...] = (
    "alipay",
    "alipay_global",
    "wechat",
    "wxpay",
    "stripe",
    "paypal",
    "cryptomus",
    "usdt",
    "banktransfer",
)

_CENT = Decimal("0.01")

_GENERIC_FORM_HEADINGS: frozenset[str] = frozenset(
    {
        "configure",
        "configure product",
        "configurable options",
        "billing cycle",
        "choose billing cycle",
        "order summary",
        "additional required information",
        "additional information",
        "server configuration",
        "shopping cart",
        "dmit",
        "dmit, inc.",
        "dmit inc.",
    }
)

_GATE_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "security check",
    "checking your browser",
    "verify you are human",
    "access denied",
    "ddos-guard",
    "请稍候",
    "安全检查",
    "确认您是真人",
    "人机验证",
)

# Strictly genuine Cloudflare / WAF full-page interstitial markers.
# NOTE: Do NOT include passive `"challenge-platform"` (`/cdn-cgi/challenge-platform/scripts/jsd/main.js`
# or `precursor/main.js` is embedded on EVERY normal HTTP 200 DMIT page) or `"turnstile"` / `"cf-turnstile"`
# (embedded on normal WHMCS login/register/ticket forms).
_GATE_INTERSTITIAL_MARKERS: tuple[tuple[str, str], ...] = (
    ("window._cf_chl_opt", "cloudflare_challenge_opt"),
    ("_cf_chl_opt", "cloudflare_challenge_opt"),
    ("/cdn-cgi/challenge-platform/h/", "cloudflare_challenge_orchestrate"),
    ("cf-chl-bypass", "cloudflare_challenge"),
    ("cf-chl-widget", "cloudflare_challenge"),
    ('id="cf-wrapper"', "cloudflare_error_wrapper"),
    ('class="cf-wrapper"', "cloudflare_error_wrapper"),
    ("cf-error-details", "cloudflare_error_details"),
    ('id="challenge-running"', "cloudflare_challenge_running"),
    ('id="challenge-error-title"', "cloudflare_challenge_error"),
)

_CF_RAY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'data-ray=["\']([0-9a-fA-F]{10,32}(?:-[A-Za-z]{3})?)["\']', re.IGNORECASE),
    re.compile(
        r"Ray\s*ID\s*:\s*(?:<[^>]+>\s*)*([0-9a-fA-F]{10,32}(?:-[A-Za-z]{3})?)",
        re.IGNORECASE,
    ),
    re.compile(r"cRay\s*:\s*['\"]([0-9a-fA-F]{10,32})['\"]", re.IGNORECASE),
    re.compile(r"cf-ray['\"\s:=]+([0-9a-fA-F]{10,32}(?:-[A-Za-z]{3})?)", re.IGNORECASE),
)

_OUT_OF_STOCK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bout\s+of\s+stock\b", re.IGNORECASE),
    re.compile(r"\bcurrently\s+out\s+of\s+stock\b", re.IGNORECASE),
    re.compile(r"\bcurrently\s+unavailable\b", re.IGNORECASE),
    re.compile(r"\bsold\s+out\b", re.IGNORECASE),
    re.compile(r"缺货|已售罄"),
)

_NOT_FOUND_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bproduct\s+not\s+found\b", re.IGNORECASE),
    re.compile(r"\bbundle\s+not\s+found\b", re.IGNORECASE),
    re.compile(r"\binvalid\s+product\b", re.IGNORECASE),
    re.compile(r"\bproduct\s+does\s+not\s+exist\b", re.IGNORECASE),
    re.compile(r"\bno\s+products\b", re.IGNORECASE),
    re.compile(r"\bnothing\s+to\s+choo?se\b", re.IGNORECASE),
    re.compile(r"商品不存在|未找到该商品|无效的商品"),
)

_RECURRING_CYCLE_IDS: tuple[tuple[str, BillingCycle], ...] = (
    ("recurringMonthly", "monthly"),
    ("recurringQuarterly", "quarterly"),
    ("recurringSemiAnnually", "semiannually"),
    ("recurringAnnually", "annually"),
    ("recurringBiennially", "biennially"),
    ("recurringTriennially", "triennially"),
)

_NON_USD_CURRENCY_RE = re.compile(
    r"(?:€|£|¥|HK\$|CA\$|A\$|NT\$|S\$|R\$|\b(?:EUR|GBP|HKD|CNY|RMB|JPY|CAD|AUD|SGD|TWD)\b)",
    re.IGNORECASE,
)
_USD_SYMBOL_OR_CODE_RE = re.compile(r"(?:\$|\bUSD\b)", re.IGNORECASE)
_MONEY_NUMBER_RE = re.compile(
    r"(?<![\d,])((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(?![\d,])"
)

_PID_LINK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"cart\.php\?[^\s\"'<>#]*?(?:^|[?&])pid=(\d+)\b", re.IGNORECASE),
    re.compile(r"(?:[?&])pid=(\d+)\b", re.IGNORECASE),
    re.compile(r'\bdata-(?:pid|product-id)=["\'](\d+)["\']', re.IGNORECASE),
)

_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+|\*{2,})@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_MASKED_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]{1,4}\*{2,}@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")


def _clean_text(text: str) -> str:
    return " ".join((text or "").split())


def _is_element_hidden(el: Tag | None) -> bool:
    """Check whether an element or any of its ancestors is hidden via attribute, class, or inline style."""
    curr: Tag | None = el
    while curr is not None and isinstance(curr, Tag):
        if curr.has_attr("hidden"):
            return True
        aria_hidden = (curr.get("aria-hidden") or "").strip().lower()
        if aria_hidden == "true" and curr.get("id") in ("creditCardInputFields", "spanFullCredit", "spanUseCredit"):
            return True
        classes = {c.lower() for c in (curr.get("class") or [])}
        if classes & {"hidden", "d-none", "w-hidden", "hide"}:
            return True
        style = (curr.get("style") or "").lower().replace(" ", "")
        if "display:none" in style or "visibility:hidden" in style:
            return True
        curr = curr.parent if isinstance(curr.parent, Tag) else None
    return False


def _detect_currency(text: str) -> tuple[bool, str]:
    """Check whether a WHMCS price summary string is denominated in USD."""
    cleaned = _clean_text(text)
    if not cleaned:
        return True, "USD"
    non_usd_match = _NON_USD_CURRENCY_RE.search(cleaned)
    if non_usd_match and "usd" not in cleaned.lower():
        token = non_usd_match.group(0).upper()
        symbol_map = {"€": "EUR", "£": "GBP", "¥": "CNY", "HK$": "HKD", "CA$": "CAD", "A$": "AUD", "NT$": "TWD", "S$": "SGD"}
        return False, symbol_map.get(token, token)
    if _USD_SYMBOL_OR_CODE_RE.search(cleaned):
        return True, "USD"
    return False, "UNKNOWN"


def _parse_money_decimal(text: str) -> Decimal | None:
    cleaned = _clean_text(text)
    if not cleaned:
        return None
    m = _MONEY_NUMBER_RE.search(cleaned)
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(",", "")).quantize(_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def _extract_cf_ray(html: str, initial_ray: str = "") -> str:
    if initial_ray and initial_ray.strip():
        return initial_ray.strip()
    if not html:
        return ""
    for pattern in _CF_RAY_PATTERNS:
        m = pattern.search(html)
        if m:
            return m.group(1).strip()
    return ""


def _has_normal_whmcs_dom(html_lower: str) -> bool:
    """Return True if HTML clearly contains normal rendered WHMCS page markers rather than a WAF interstitial."""
    return any(
        marker in html_lower
        for marker in (
            "frmconfigureproduct",
            "frmgeneratepassword",
            "dologin.php",
            "view-cart-items",
            "view-cart-empty",
            "frmcheckout",
            "order-standard_cart",
        )
    )


def _detect_gate(
    http_status: int | None,
    title: str,
    html: str,
    has_config_form: bool,
) -> str | None:
    """Return non-empty gate_reason if snapshot represents a WAF / Cloudflare interstitial or rate-limit gate."""
    title_lower = (title or "").lower()
    html_lower = (html or "").lower()

    if http_status in (403, 429, 503) or (http_status is not None and 520 <= http_status <= 529):
        if (
            "_cf_chl_opt" in html_lower
            or "cf-wrapper" in html_lower
            or "cf-error-details" in html_lower
            or "turnstile" in html_lower
            or "challenge-platform" in html_lower
        ):
            return f"http_{http_status}_cloudflare_challenge"
        if http_status == 429:
            return "http_429_rate_limited"
        return f"http_{http_status}_gated"

    for marker in _GATE_TITLE_MARKERS:
        if marker in title_lower:
            return f"title_{marker.replace(' ', '_')}"

    # Check HTML <title> tag as well in case snapshot.title was empty
    m_title = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.IGNORECASE | re.DOTALL)
    if m_title:
        doc_title = _clean_text(m_title.group(1)).lower()
        for marker in _GATE_TITLE_MARKERS:
            if marker in doc_title:
                return f"title_{marker.replace(' ', '_')}"

    if has_config_form or _has_normal_whmcs_dom(html_lower):
        return None

    for marker, reason in _GATE_INTERSTITIAL_MARKERS:
        if marker in html_lower:
            return reason

    return None


def _extract_product_title_from_soup(soup: BeautifulSoup) -> str | None:
    form = soup.select_one("#frmConfigureProduct")
    if form is None:
        return None

    # 1. Inside #frmConfigureProduct (.product-title / DMIT .cart-products-title first, then h1/h2/h3)
    for inner_sel in (
        ".product-title",
        ".cart-products-title",
        ".product-name",
        ".package-title",
    ):
        for cand in form.select(inner_sel):
            if _is_element_hidden(cand):
                continue
            title_txt = _clean_text(cand.get_text(" ", strip=True))
            if title_txt and title_txt.lower() not in _GENERIC_FORM_HEADINGS:
                return title_txt

    for tag_name in ("h1", "h2", "h3"):
        for heading in form.select(tag_name):
            if _is_element_hidden(heading):
                continue
            txt = _clean_text(heading.get_text(" ", strip=True))
            if txt and txt.lower() not in _GENERIC_FORM_HEADINGS:
                return txt

    # 2. Fallback outside <form> (DMIT WHMCS templates often render .product-info / .cart-products-title sibling to <form>)
    has_catalog_boxes = soup.select_one(".cart-products-box[pid]") is not None
    outer_selectors: tuple[str, ...] = (
        ".product-info .product-title",
        "#order-standard_cart .product-title",
        *((".cart-products-title",) if not has_catalog_boxes else ()),
        ".product-title",
        ".product-name",
        ".product-info h1",
        ".product-info h2",
        ".product-info h3",
        ".product-info h4",
        ".product-info strong",
    )
    for outer_sel in outer_selectors:
        outer = soup.select_one(outer_sel)
        if outer is not None and not _is_element_hidden(outer):
            txt = _clean_text(outer.get_text(" ", strip=True))
            if txt and txt.lower() not in _GENERIC_FORM_HEADINGS:
                return txt

    return None


def extract_product_title(html: str) -> str | None:
    """Unified product title extractor shared by both PID probing and WHMCS checkout verification.

    Checks `#frmConfigureProduct .product-title` first, then falls back to
    `#frmConfigureProduct h1, #frmConfigureProduct h2, #frmConfigureProduct h3`.
    """
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    return _extract_product_title_from_soup(soup)


def _extract_dmit_structured_specs(scope: Tag) -> list[str]:
    """Extract DMIT custom orderform `.products-desc-item` key-value pairs and `.cart-products-transfer-area`."""
    extracted: list[str] = []
    ignored_keys = {"customize"}

    desc_items = scope.select(".products-desc-item, .desc-item, .desc-item-text")
    paired_any = False
    for item in desc_items:
        k_el = item.select_one(".desc-item-title")
        v_el = item.select_one(".desc-item-value")
        if k_el is None or v_el is None:
            continue
        paired_any = True
        k = _clean_text(k_el.get_text(" ", strip=True))
        v = _clean_text(v_el.get_text(" ", strip=True))
        if not k or not v or k.lower() in ignored_keys:
            continue
        extracted.append(f"{k}: {v}")

    if not paired_any:
        titles = [_clean_text(e.get_text(" ", strip=True)) for e in scope.select(".desc-item-title")]
        values = [_clean_text(e.get_text(" ", strip=True)) for e in scope.select(".desc-item-value")]
        for k, v in zip(titles, values):
            if k and v and k.lower() not in ignored_keys:
                extracted.append(f"{k}: {v}")

    hq = scope.select_one(".highspeed-quota")
    ht = scope.select_one(".highspeed-text")
    quota = _clean_text(hq.get_text(" ", strip=True)) if hq is not None else ""
    speed = _clean_text(ht.get_text(" ", strip=True)) if ht is not None else ""
    if quota or speed:
        transfer_val = f"{quota} {speed}".strip()
        extracted.append(f"Transfer: {transfer_val}")

    # Support icon-labeled `.plan-spec` items (used on DMIT /pages/pricing cards)
    for ps in scope.select(".plan-spec"):
        txt = _clean_text(ps.get_text(" ", strip=True))
        if not txt or txt in ("(IN, OUT)", "IN, OUT"):
            continue
        icon = ps.select_one("i")
        icon_cls = " ".join(icon.get("class") or []).lower() if icon is not None else ""
        if "fa-memory" in icon_cls and "ram" not in txt.lower():
            extracted.append(f"RAM: {txt}")
        elif "fa-exchange-alt" in icon_cls and "transfer" not in txt.lower():
            extracted.append(f"Transfer: {txt}")
        else:
            extracted.append(txt)

    return extracted


def _extract_selected_hardware_config_options(form: Tag) -> list[str]:
    """Extract non-addon selected hardware configurable options (vCPU/RAM/SSD/Bandwidth) when present."""
    hw_key_re = re.compile(
        r"\b(?:vcpu|cpu|cores?|ram|memory|ssd|nvme|storage|disk|transfer|traffic|bandwidth|port)\b",
        re.IGNORECASE,
    )
    addon_skip_re = re.compile(r"\b(?:extra|additional|addon|template|os|operating\s+system)\b", re.IGNORECASE)
    parts: list[str] = []

    for group in form.select("#productConfigurableOptions .form-group, .product-configurable-options .form-group"):
        if _is_element_hidden(group):
            continue
        lbl_el = group.select_one("label")
        group_lbl = _clean_text(lbl_el.get_text(" ", strip=True)) if lbl_el is not None else ""
        if not group_lbl or not hw_key_re.search(group_lbl) or addon_skip_re.search(group_lbl):
            continue

        sel = group.select_one('select[name^="configoption["]')
        if sel is not None:
            chosen = sel.select_one("option[selected]") or sel.select_one("option")
            if chosen is not None:
                opt_txt = _clean_text(chosen.get_text(" ", strip=True))
                if opt_txt:
                    parts.append(f"{group_lbl}: {opt_txt}")
            continue

        checked_inp = group.select_one('input[type="radio"][name^="configoption["][checked]')
        if checked_inp is not None:
            opt_txt = _find_field_label(group, checked_inp)
            if opt_txt:
                parts.append(f"{group_lbl}: {opt_txt}")

    return parts


def _extract_raw_specs_from_form(soup: BeautifulSoup, form: Tag, product_name: str | None) -> str:
    segments: list[str] = []
    seen_lower: set[str] = set()
    name_norm = (product_name or "").strip().lower()

    def _add_part(part: str) -> None:
        cleaned = _clean_text(part)
        if not cleaned:
            return
        p_low = cleaned.lower()
        if name_norm and p_low == name_norm:
            return
        if p_low not in seen_lower:
            seen_lower.add(p_low)
            segments.append(cleaned)

    # 1. DMIT structured Order Summary specs (.products-desc-item + .cart-products-transfer-area)
    dmit_parts = _extract_dmit_structured_specs(form)
    if not dmit_parts and soup.select_one(".cart-products-box[pid]") is None:
        dmit_parts = _extract_dmit_structured_specs(soup)
    for dp in dmit_parts:
        _add_part(dp)

    # 2. Classic WHMCS product description blocks (.product-info, #productDescription, #producttotal, etc.)
    spec_selectors = (
        ".product-info, .product-description, .product-desc, .package-desc, "
        "#productDescription, #producttotal, .summary-container"
    )
    spec_nodes = form.select(spec_selectors)
    if not spec_nodes:
        spec_nodes = soup.select(spec_selectors)

    for node in spec_nodes:
        li_items = node.select("li")
        if li_items:
            raw_parts = [_clean_text(li.get_text(" ", strip=True)) for li in li_items]
        else:
            node_copy = BeautifulSoup(str(node), "lxml")
            for title_el in node_copy.select(".product-title, .cart-products-title"):
                title_el.decompose()
            for br in node_copy.find_all(["br", "p", "div", "tr"]):
                br.append("\n")
            raw_parts = [_clean_text(line) for line in node_copy.get_text().splitlines()]

        for part in raw_parts:
            _add_part(part)

    # 3. Hardware configurable options fallback
    for cfg_part in _extract_selected_hardware_config_options(form):
        _add_part(cfg_part)

    return " · ".join(segments)


def _find_field_label(scope: Tag, field_el: Tag) -> str:
    el_id = field_el.get("id")
    if el_id:
        lbl = scope.select_one(f'label[for="{el_id}"]')
        if lbl is not None:
            txt = _clean_text(lbl.get_text(" ", strip=True))
            if txt:
                return txt
    parent_lbl = field_el.find_parent("label")
    if parent_lbl is not None:
        txt = _clean_text(parent_lbl.get_text(" ", strip=True))
        if txt:
            return txt
    placeholder = _clean_text(str(field_el.get("placeholder") or ""))
    if placeholder:
        return placeholder
    return _clean_text(str(field_el.get("name") or ""))


def _extract_config_options(form: Tag) -> dict[str, list[tuple[str, str]]]:
    options: dict[str, list[tuple[str, str]]] = {}

    # 1. Configurable option <select name="configoption[...]">
    for sel in form.select('select[name^="configoption["]'):
        name = str(sel.get("name") or "").strip()
        if not name:
            continue
        items: list[tuple[str, str]] = []
        for opt in sel.select("option"):
            if opt.has_attr("disabled"):
                continue
            val = str(opt.get("value") or "").strip()
            lbl = _clean_text(opt.get_text(" ", strip=True))
            items.append((val, lbl))
        options[name] = items

    # 2. Configurable option radio/checkbox/input fallback
    for inp in form.select('input[name^="configoption["]'):
        if inp.has_attr("disabled"):
            continue
        name = str(inp.get("name") or "").strip()
        if not name or name in options:
            # Append additional radio choices for same configoption[...] if not from <select>
            if not name or form.select_one(f'select[name="{name}"]') is not None:
                continue
        inp_type = str(inp.get("type") or "text").lower()
        val = str(inp.get("value") or "").strip()
        lbl = _find_field_label(form, inp)
        if inp_type == "radio":
            options.setdefault(name, []).append((val, lbl))
        elif name not in options:
            options[name] = [(val, lbl)]

    # 3. Custom fields [name^="customfield["]
    for cf in form.select('[name^="customfield["]'):
        if cf.has_attr("disabled"):
            continue
        name = str(cf.get("name") or "").strip()
        if not name:
            continue
        if cf.name == "select":
            items = []
            for opt in cf.select("option"):
                if opt.has_attr("disabled"):
                    continue
                items.append((str(opt.get("value") or "").strip(), _clean_text(opt.get_text(" ", strip=True))))
            options[name] = items
        elif cf.name in ("input", "textarea"):
            inp_type = str(cf.get("type") or "text").lower()
            val = str(cf.get("value") or ("on" if inp_type == "checkbox" else "")).strip()
            lbl = _find_field_label(form, cf)
            if inp_type == "radio":
                options.setdefault(name, []).append((val, lbl))
            elif name not in options:
                options[name] = [(val, lbl)]

    return options


def classify_pid_page(pid: int, snapshot: RawPageSnapshot) -> ProbedPidInfo:
    """Classify a DMIT `cart.php?a=add&pid=<pid>` response into exact 4 states:
    `gated` | `in_stock` | `out_of_stock` | `not_found`.
    """
    html = snapshot.html or ""
    soup = BeautifulSoup(html, "lxml") if html else BeautifulSoup("", "lxml")
    form = soup.select_one("form#frmConfigureProduct") or soup.select_one("#frmConfigureProduct")

    gate_reason = _detect_gate(
        http_status=snapshot.http_status,
        title=snapshot.title,
        html=html,
        has_config_form=(form is not None),
    )
    if gate_reason is not None:
        cf_ray = _extract_cf_ray(html, getattr(snapshot, "cf_ray", ""))
        return ProbedPidInfo(
            pid=pid,
            state="gated",
            name=None,
            raw_specs="",
            cycles={},
            config_options={},
            gate_reason=gate_reason,
            cf_ray=cf_ray,
        )

    # State 2: in_stock (configuration form exists)
    if form is not None:
        name = _extract_product_title_from_soup(soup)
        raw_specs = _extract_raw_specs_from_form(soup, form, name)
        cycles = extract_cycle_quotes(str(form))
        if not cycles:
            # Fallback to full HTML in case pricing summary box lies outside <form> tag
            cycles = extract_cycle_quotes(html)
        config_options = _extract_config_options(form)
        return ProbedPidInfo(
            pid=pid,
            state="in_stock",
            name=name,
            raw_specs=raw_specs,
            cycles=cycles,
            config_options=config_options,
        )

    # State 3 & 4: Distinguish genuine single-PID `out_of_stock` vs unallocated/non-existent `not_found`
    if snapshot.http_status == 404:
        return ProbedPidInfo(
            pid=pid,
            state="not_found",
            name=None,
            raw_specs="",
            cycles={},
            config_options={},
        )

    # DMIT unallocated PIDs (e.g. #281+) redirect `cart.php?a=add&pid=281` -> `/cart.php` interactive
    # multi-product catalog selector containing dozens of `.cart-products-box[pid]` cards (some with
    # `.cart-products-qty` = "Out of Stock"). That multi-product catalog page is `not_found`, NEVER `out_of_stock`!
    if soup.select_one(".cart-products-box[pid], .cart-products-item") is not None:
        return ProbedPidInfo(
            pid=pid,
            state="not_found",
            name=None,
            raw_specs="",
            cycles={},
            config_options={},
        )

    for error_heading in soup.select(".error-heading"):
        if _is_element_hidden(error_heading):
            continue
        if error_heading.find_parent(id="frmGeneratePassword") is not None:
            continue
        err_txt = _clean_text(error_heading.get_text(" ", strip=True))
        if err_txt:
            if any(p.search(err_txt) for p in _NOT_FOUND_PATTERNS):
                return ProbedPidInfo(
                    pid=pid,
                    state="not_found",
                    name=None,
                    raw_specs="",
                    cycles={},
                    config_options={},
                )
            return ProbedPidInfo(
                pid=pid,
                state="out_of_stock",
                name=None,
                raw_specs="",
                cycles={},
                config_options={},
            )

    for alert_danger in soup.select(".alert-danger"):
        if _is_element_hidden(alert_danger):
            continue
        if alert_danger.find_parent(id="frmGeneratePassword") is not None:
            continue
        alert_txt = _clean_text(alert_danger.get_text(" ", strip=True))
        if alert_txt:
            if any(p.search(alert_txt) for p in _NOT_FOUND_PATTERNS):
                return ProbedPidInfo(
                    pid=pid,
                    state="not_found",
                    name=None,
                    raw_specs="",
                    cycles={},
                    config_options={},
                )
            return ProbedPidInfo(
                pid=pid,
                state="out_of_stock",
                name=None,
                raw_specs="",
                cycles={},
                config_options={},
            )

    # If requested_url carried `pid=<N>` and WHMCS stripped `pid=` redirecting to bare `/cart.php` or `/`
    # without `#frmConfigureProduct` or explicit single-item error banner, the PID is unallocated (`not_found`).
    req_query = urlparse(snapshot.requested_url or "").query.lower()
    fin_parsed = urlparse(snapshot.final_url or "")
    fin_query = fin_parsed.query.lower()
    fin_path = (fin_parsed.path or "").rstrip("/").lower()
    if (
        "pid=" in req_query
        and snapshot.final_url
        and "pid=" not in fin_query
        and "a=confproduct" not in fin_query
        and fin_path in ("", "/cart.php", "/index.php")
    ):
        return ProbedPidInfo(
            pid=pid,
            state="not_found",
            name=None,
            raw_specs="",
            cycles={},
            config_options={},
        )

    # Strip multi-product public storefront cards (.products / #products / .cart-products-box / .plan-card)
    # and hidden password modals so unrelated storefront cards never misclassify an unallocated PID.
    body_copy = BeautifulSoup(html, "lxml")
    for ignored_node in body_copy.select(
        "#products, .products, .cart-products-item, .cart-products-box, .plan-card, "
        "#frmGeneratePassword, #modalGeneratePassword"
    ):
        ignored_node.decompose()
    page_text = _clean_text(body_copy.get_text(" ", strip=True))
    combined_text = f"{snapshot.title or ''} {page_text}"

    if any(p.search(combined_text) for p in _NOT_FOUND_PATTERNS) and not any(
        p.search(combined_text) for p in _OUT_OF_STOCK_PATTERNS
    ):
        return ProbedPidInfo(
            pid=pid,
            state="not_found",
            name=None,
            raw_specs="",
            cycles={},
            config_options={},
        )

    if any(p.search(combined_text) for p in _OUT_OF_STOCK_PATTERNS):
        return ProbedPidInfo(
            pid=pid,
            state="out_of_stock",
            name=None,
            raw_specs="",
            cycles={},
            config_options={},
        )

    # State 4: not_found (redirected back to /cart.php storefront or empty group page)
    return ProbedPidInfo(
        pid=pid,
        state="not_found",
        name=None,
        raw_specs="",
        cycles={},
        config_options={},
    )


def extract_pids_from_announcement(text_or_html: str) -> list[int]:
    """Extract and deduplicate positive PID integers from RSS XML, announcements HTML, or promo pages."""
    if not text_or_html:
        return []

    # Unescape nested RSS XML / HTML entities (&amp;amp; -> &amp; -> &) and URL encoding (%3F/%26/%3D)
    normalized = html_lib.unescape(html_lib.unescape(text_or_html))
    decoded = html_lib.unescape(unquote(normalized))
    combined = f"{normalized}\n{decoded}"

    seen: set[int] = set()
    pids: list[int] = []

    for pattern in _PID_LINK_PATTERNS:
        for match in pattern.finditer(combined):
            try:
                pid_val = int(match.group(1))
            except ValueError:
                continue
            if pid_val > 0 and pid_val not in seen:
                seen.add(pid_val)
                pids.append(pid_val)

    return pids


def _extract_cart_item_title(item_el: Tag) -> str:
    title_el = (
        item_el.select_one(".item-title")
        or item_el.select_one(".product-name")
        or item_el.select_one(".product-title")
    )
    if title_el is None:
        return ""
    title_copy = BeautifulSoup(str(title_el), "lxml")
    # Strip WHMCS / DMIT inline "Edit" / "Remove" action links and button toolbars nested inside title
    for edit_node in title_copy.select(
        '.btns, a[href*="confproduct"], a[href*="a=remove"], button, .btn'
    ):
        edit_node.decompose()
    txt = _clean_text(title_copy.get_text(" ", strip=True))
    if txt:
        return txt
    return _clean_text(title_el.get_text(" ", strip=True))


_REMOVE_ITEM_ONCLICK_RE = re.compile(
    r"removeItem\(\s*['\"]([A-Za-z]+)['\"]\s*,\s*['\"](\d+)['\"]\s*\)"
)


def _extract_cart_item_remove_url(item_el: Tag) -> str | None:
    rem_link = item_el.select_one('a[href*="a=remove"]')
    if rem_link and rem_link.get("href"):
        return str(rem_link.get("href")).strip()
    for btn in item_el.select("[onclick*='removeItem']"):
        onclick_raw = str(btn.get("onclick") or "")
        m_rem = _REMOVE_ITEM_ONCLICK_RE.search(onclick_raw)
        if m_rem:
            return f"cart.php?a=remove&r={m_rem.group(1)}&i={m_rem.group(2)}"
    return None


def parse_cart_view(html: str) -> CartSnapshot:
    """Parse WHMCS `/cart.php?a=view` DOM (both classic `standard_cart` and DMIT `dmit_cart_2020`) into CartSnapshot."""
    soup = BeautifulSoup(html or "", "lxml")

    candidate_els: list[Tag] = list(soup.select(".view-cart-items .item"))
    for box_el in soup.select(".view-cart-box"):
        if any(
            box_el is existing or box_el in existing.parents or existing in box_el.parents
            for existing in candidate_els
        ):
            continue
        candidate_els.append(box_el)

    items: list[CartItem] = []
    for item_el in candidate_els:
        if _is_element_hidden(item_el):
            continue
        title = _extract_cart_item_title(item_el)
        qty = 1
        qty_inp = item_el.select_one('input[name^="qty"]')
        if qty_inp is not None:
            raw_qty = str(qty_inp.get("value") or "1").strip()
            try:
                qty = int(raw_qty)
            except ValueError:
                qty = 1
        if qty <= 0:
            continue

        price_el = (
            item_el.select_one(".item-price")
            or item_el.select_one(".cart-box-price .price-text")
            or item_el.select_one(".cart-box-price")
        )
        raw_price = _clean_text(price_el.get_text(" ", strip=True)) if price_el else ""
        rem_url = _extract_cart_item_remove_url(item_el)

        if title or qty_inp is not None:
            items.append(
                CartItem(
                    title=title,
                    quantity=qty,
                    raw_price=raw_price,
                    remove_url=rem_url,
                )
            )

    empty_marker = soup.select_one(".view-cart-empty") is not None or (
        "your shopping cart is empty" in (html or "").lower()
    )
    is_empty = empty_marker or len(items) == 0

    recurring_by_cycle: dict[str, Decimal] = {}
    currency_samples: list[str] = []

    for dom_id, cycle_name in _RECURRING_CYCLE_IDS:
        rec_container = soup.select_one(f"#{dom_id}")
        if rec_container is None or _is_element_hidden(rec_container):
            continue
        cost_el = rec_container.select_one(".cost") or rec_container
        if _is_element_hidden(cost_el):
            continue
        cost_txt = _clean_text(cost_el.get_text(" ", strip=True))
        if cost_txt:
            currency_samples.append(cost_txt)
            amt = _parse_money_decimal(cost_txt)
            if amt is not None:
                recurring_by_cycle[cycle_name] = amt

    if not recurring_by_cycle:
        rec_root = soup.select_one("#recurring")
        if rec_root is not None and not _is_element_hidden(rec_root):
            rec_txt = _clean_text(rec_root.get_text(" ", strip=True))
            if rec_txt:
                currency_samples.append(rec_txt)
                extracted = extract_cycle_quotes(rec_txt)
                for c_key, q in extracted.items():
                    recurring_by_cycle[c_key] = q.order_usd

    recurring_usd = next(iter(recurring_by_cycle.values()), None)

    total_el = (
        soup.select_one("#totalDueToday")
        or soup.select_one(".total-price-num.checkout")
        or soup.select_one(".total-price-num")
    )
    total_due_raw = _clean_text(total_el.get_text(" ", strip=True)) if total_el is not None else ""
    if total_due_raw:
        currency_samples.append(total_due_raw)
    total_due_today_usd = _parse_money_decimal(total_due_raw) if total_due_raw else None

    for item in items:
        if item.raw_price:
            currency_samples.append(item.raw_price)

    if currency_samples:
        is_usd, currency_code = _detect_currency(" ".join(currency_samples))
    else:
        is_usd, currency_code = True, "USD"

    has_checkout_button = soup.select_one('#checkout, a[href*="a=checkout"]') is not None
    has_empty_cart_button = soup.select_one('#btnEmptyCart, a[href*="a=empty"]') is not None
    remove_urls: list[str] = []
    for link in soup.select('a[href*="a=remove"]'):
        href = str(link.get("href") or "").strip()
        if href and href not in remove_urls:
            remove_urls.append(href)
    for item in items:
        if item.remove_url and item.remove_url not in remove_urls:
            remove_urls.append(item.remove_url)

    return CartSnapshot(
        is_empty=is_empty,
        items=items,
        total_due_today_usd=total_due_today_usd,
        total_due_raw=total_due_raw,
        recurring_by_cycle=recurring_by_cycle,
        recurring_usd=recurring_usd,
        is_usd=is_usd,
        currency_code=currency_code,
        has_checkout_button=has_checkout_button,
        has_empty_cart_button=has_empty_cart_button,
        remove_urls=remove_urls,
    )


def match_gateway_preference(non_cc_gateways: list[str], preference: str) -> str | None:
    """Resolve a gateway preference (e.g. 'alipay' -> 'antom_alipay_cn', 'stripe' -> 'stripe_next')."""
    pref = (preference or "").strip().lower()
    if not pref or not non_cc_gateways:
        return None
    for g in non_cc_gateways:
        if g.lower() == pref:
            return g
    for g in non_cc_gateways:
        g_low = g.lower()
        tokens = [t for t in re.split(r"[^a-z0-9]+", g_low) if t]
        if g_low.startswith(pref) or pref in tokens:
            return g
    return None


def _select_preferred_gateway(non_cc_gateways: list[str]) -> str | None:
    if not non_cc_gateways:
        return None
    # Single priority loop so higher-priority token matches (e.g. 'antom_alipay_cn' for 'alipay',
    # 'stripe_next' for 'stripe') beat lower-priority exact matches (e.g. 'banktransfer').
    for pref in PREFERRED_GATEWAY_ORDER:
        matched = match_gateway_preference(non_cc_gateways, pref)
        if matched is not None:
            return matched
    return non_cc_gateways[0]


def _is_credit_card_gateway_input(
    inp: Tag,
    total_gateway_count: int,
    cc_fields_visible: bool,
) -> bool:
    val = str(inp.get("value") or "").strip().lower()
    classes = {c.lower() for c in (inp.get("class") or [])}
    if "is-credit-card" in classes or "credit-card" in classes:
        return True

    parent_label = inp.find_parent("label")
    if parent_label is not None:
        lbl_classes = {c.lower() for c in (parent_label.get("class") or [])}
        if "is-credit-card" in lbl_classes or "credit-card" in lbl_classes:
            return True

    data_type = str(inp.get("data-payment-type") or inp.get("data-type") or "").strip().lower()
    if data_type in ("cc", "creditcard", "credit-card", "card"):
        return True

    if val in ("cc", "creditcard", "credit_card", "stripe_cc", "card"):
        return True

    # If creditCardInputFields / ccnumber is actively visible when this radio is checked (or sole option)
    if cc_fields_visible and (inp.has_attr("checked") or total_gateway_count == 1):
        return True

    return False


def parse_checkout_page(html: str) -> CheckoutPageSnapshot:
    """Parse WHMCS `/cart.php?a=checkout` DOM into CheckoutPageSnapshot."""
    soup = BeautifulSoup(html or "", "lxml")

    has_logout_link = (
        soup.select_one(
            'a[href*="logout.php"], a[href$="/logout"], a[href*="rp=/logout"], '
            'a[href*="action=logout"], a[href*="dologout"]'
        )
        is not None
    )
    cust_type_inp = soup.select_one('input#inputCustType, input[name="custtype"]')
    email_inp = soup.select_one('input#inputEmail, input[name="email"]')
    has_existing_customer_session = (
        cust_type_inp is not None
        and str(cust_type_inp.get("value") or "").strip().lower() == "existing"
        and email_inp is not None
        and "@" in str(email_inp.get("value") or "")
    )
    is_logged_in = has_logout_link or has_existing_customer_session
    checkout_form = soup.select_one("#frmCheckout")
    has_checkout_form = checkout_form is not None
    scope = checkout_form or soup

    cc_box = scope.select_one("#creditCardInputFields")
    cc_num = scope.select_one('input[name="ccnumber"]')
    cc_fields_visible = (cc_box is not None and not _is_element_hidden(cc_box)) or (
        cc_num is not None and not _is_element_hidden(cc_num)
    )

    gw_inputs = scope.select('input[name="paymentmethod"]')
    all_gateways: list[str] = []
    credit_card_gateways: list[str] = []
    non_cc_gateways: list[str] = []

    valid_gw_inputs = [
        inp
        for inp in gw_inputs
        if not inp.has_attr("disabled") and str(inp.get("value") or "").strip()
    ]

    for inp in valid_gw_inputs:
        val = str(inp.get("value") or "").strip()
        if val not in all_gateways:
            all_gateways.append(val)
        if _is_credit_card_gateway_input(inp, len(valid_gw_inputs), cc_fields_visible):
            if val not in credit_card_gateways:
                credit_card_gateways.append(val)
        else:
            if val not in non_cc_gateways:
                non_cc_gateways.append(val)

    #Ensure gateway excluded if flagged CC in any duplicate input
    non_cc_gateways = [g for g in non_cc_gateways if g not in credit_card_gateways]
    recommended_gateway = _select_preferred_gateway(non_cc_gateways)

    full_credit_el = soup.select_one("#spanFullCredit")
    partial_credit_el = soup.select_one("#spanUseCredit")
    use_full_credit_inp = soup.select_one("#useFullCreditOnCheckout")
    use_partial_credit_inp = soup.select_one("#useCreditOnCheckout")
    has_full_credit = (full_credit_el is not None and not _is_element_hidden(full_credit_el)) or (
        use_full_credit_inp is not None and not _is_element_hidden(use_full_credit_inp)
    )
    has_partial_credit = (
        not has_full_credit
        and (
            (partial_credit_el is not None and not _is_element_hidden(partial_credit_el))
            or (use_partial_credit_inp is not None and not _is_element_hidden(use_partial_credit_inp))
        )
    )
    has_skip_credit_option = soup.select_one("#skipCreditOnCheckout") is not None
    has_use_credit_option = (use_full_credit_inp is not None) or (use_partial_credit_inp is not None)

    credit_available_usd: Decimal | None = None
    credit_candidates: list[Tag | None] = [
        full_credit_el if has_full_credit else None,
        partial_credit_el if has_partial_credit else None,
        soup.select_one("#applyCreditContainer"),
    ]
    for credit_el in credit_candidates:
        if credit_el is not None and not _is_element_hidden(credit_el):
            credit_txt = _clean_text(credit_el.get_text(" ", strip=True))
            m_cred = re.search(
                r"(?:balance\s+of|credit(?:\s+balance)?\s*[:of]*)\s*(?:\$\s*|USD\s*)((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)",
                credit_txt,
                re.IGNORECASE,
            )
            if m_cred:
                credit_available_usd = _parse_money_decimal(m_cred.group(1))
            elif credit_available_usd is None and credit_el in (full_credit_el, partial_credit_el):
                credit_available_usd = _parse_money_decimal(credit_txt)
            if credit_available_usd is not None:
                break

    total_el = (
        soup.select_one("#totalCartPrice")
        or soup.select_one("#totalDueToday")
        or soup.select_one(".total-price-num.checkout")
        or soup.select_one(".total-price-num")
    )
    total_raw = _clean_text(total_el.get_text(" ", strip=True)) if total_el is not None else ""
    total_due_usd = _parse_money_decimal(total_raw) if total_raw else None

    if total_raw:
        is_usd, currency_code = _detect_currency(total_raw)
    else:
        is_usd, currency_code = True, "USD"

    has_accept_tos = soup.select_one('#accepttos, input[name="accepttos"]') is not None
    has_submit_button = soup.select_one("#btnCompleteOrder") is not None

    return CheckoutPageSnapshot(
        is_logged_in=is_logged_in,
        has_checkout_form=has_checkout_form,
        all_gateways=all_gateways,
        non_cc_gateways=non_cc_gateways,
        credit_card_gateways=credit_card_gateways,
        recommended_gateway=recommended_gateway,
        has_full_credit=has_full_credit,
        has_partial_credit=has_partial_credit,
        has_skip_credit_option=has_skip_credit_option,
        has_use_credit_option=has_use_credit_option,
        total_due_usd=total_due_usd,
        total_raw=total_raw,
        credit_available_usd=credit_available_usd,
        has_accept_tos=has_accept_tos,
        has_submit_button=has_submit_button,
        is_usd=is_usd,
        currency_code=currency_code,
    )


def parse_order_confirmation(html: str, final_url: str = "") -> OrderConfirmationSnapshot:
    """Parse WHMCS order confirmation or redirected `viewinvoice.php` page."""
    unescaped_html = html_lib.unescape(html or "")
    soup = BeautifulSoup(html or "", "lxml")

    dmit_order_id: str | None = None
    for span in soup.select(".order-confirmation span"):
        cand = _clean_text(span.get_text(" ", strip=True)).lstrip("#")
        if cand and re.fullmatch(r"[A-Za-z0-9-]{3,32}", cand):
            dmit_order_id = cand
            if cand.isdigit():
                break

    if dmit_order_id is None:
        m_ord = re.search(
            r"(?:Order\s+Number(?:\s+is)?\s*[:#]?\s*|Order\s*#\s*)([0-9]{3,24})\b",
            _clean_text(soup.get_text(" ", strip=True)),
            re.IGNORECASE,
        )
        if m_ord:
            dmit_order_id = m_ord.group(1)

    dmit_invoice_id: str | None = None
    invoice_regex = re.compile(r"viewinvoice\.php\?(?:[^\"'\s<>#]*&)?id=(\d+)\b", re.IGNORECASE)

    if final_url:
        m_url = invoice_regex.search(html_lib.unescape(final_url))
        if m_url:
            dmit_invoice_id = m_url.group(1)

    if dmit_invoice_id is None:
        for link in soup.select('a[href*="viewinvoice.php"]'):
            href = html_lib.unescape(str(link.get("href") or ""))
            m_href = invoice_regex.search(href)
            if m_href:
                dmit_invoice_id = m_href.group(1)
                break

    if dmit_invoice_id is None:
        m_html = invoice_regex.search(unescaped_html)
        if m_html:
            dmit_invoice_id = m_html.group(1)

    if dmit_invoice_id is None and (
        "viewinvoice.php" in (final_url or "").lower() or soup.select_one(".invoice-status") is not None
    ):
        m_inv_heading = re.search(
            r"\bInvoice\s*#\s*(\d+)\b",
            _clean_text(soup.get_text(" ", strip=True)),
            re.IGNORECASE,
        )
        if m_inv_heading:
            dmit_invoice_id = m_inv_heading.group(1)

    invoice_url: str | None = None
    if dmit_invoice_id is not None:
        parsed = urlparse(final_url or "")
        if parsed.scheme in ("http", "https") and parsed.netloc:
            base_origin = f"{parsed.scheme}://{parsed.netloc}"
        else:
            base_origin = "https://www.dmit.io"
        invoice_url = f"{base_origin}/viewinvoice.php?id={dmit_invoice_id}"

    status_el = soup.select_one(".invoice-status")
    invoice_status_raw = _clean_text(status_el.get_text(" ", strip=True)) if status_el is not None else ""
    status_lower = invoice_status_raw.lower()

    is_paid = False
    if status_lower:
        if re.search(r"\bpaid\b", status_lower) and not re.search(
            r"\bunpaid\b|\bpartially\s+paid\b|\bcancelled\b|\brefunded\b",
            status_lower,
        ):
            is_paid = True
    else:
        page_txt_lower = _clean_text(soup.get_text(" ", strip=True)).lower()
        if "paid in full" in page_txt_lower or "invoice paid" in page_txt_lower:
            is_paid = True

    return OrderConfirmationSnapshot(
        dmit_order_id=dmit_order_id,
        dmit_invoice_id=dmit_invoice_id,
        invoice_url=invoice_url,
        is_paid=is_paid,
        invoice_status_raw=invoice_status_raw,
    )


def extract_visible_validation_error(html: str) -> str:
    """Extract visible WHMCS validation or gateway error text from configure/checkout DOM."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    selectors = (
        "#containerProductValidationErrors",
        ".gateway-errors",
        "#dmitSshKeyClientError",
        ".alert-danger",
        ".error-heading",
    )
    messages: list[str] = []
    for sel in selectors:
        for node in soup.select(sel):
            if _is_element_hidden(node):
                continue
            if node.get("id") == "generatePwLengthError":
                continue
            if node.find_parent(id="frmGeneratePassword") is not None:
                continue
            if node.get("id") == "containerProductValidationErrors":
                err_list = node.select_one("#containerProductValidationErrorsList")
                if err_list is not None:
                    li_texts = [
                        _clean_text(li.get_text(" ", strip=True))
                        for li in err_list.select("li")
                        if _clean_text(li.get_text(" ", strip=True))
                    ]
                    if not li_texts:
                        continue
                    joined_li = "; ".join(li_texts)
                    if joined_li not in messages:
                        messages.append(joined_li)
                    continue
            txt = _clean_text(node.get_text(" ", strip=True))
            if txt and txt not in messages:
                messages.append(txt)
    return " | ".join(messages)


def extract_latest_unpaid_invoice_id(html: str) -> str | None:
    """Extract the highest (newest) Unpaid invoice ID from `/clientarea.php?action=invoices` DOM."""
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    inv_re = re.compile(r"viewinvoice\.php\?(?:[^\"'\s<>#]*&)?id=(\d+)\b", re.IGNORECASE)
    unpaid_ids: list[int] = []

    for row in soup.select("table tbody tr, .invoice-item, .table-invoices tr"):
        if _is_element_hidden(row):
            continue
        row_txt = _clean_text(row.get_text(" ", strip=True)).lower()
        has_unpaid = (
            row.select_one(".status-unpaid, .label-unpaid, .unpaid") is not None
            or bool(re.search(r"\bunpaid\b|未付|待付", row_txt))
        )
        if not has_unpaid:
            continue
        row_raw = html_lib.unescape(str(row))
        for m in inv_re.finditer(row_raw):
            unpaid_ids.append(int(m.group(1)))

    if not unpaid_ids:
        return None
    return str(max(unpaid_ids))


def mask_email(email: str) -> str:
    """Mask an email address deterministically (e.g. 'alice@example.com' -> 'al***@example.com')."""
    cleaned = (email or "").strip()
    if not cleaned or "@" not in cleaned:
        return cleaned
    local, domain = cleaned.split("@", 1)
    if "***" in local:
        return f"{local}@{domain}"
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{domain}"


def parse_clientarea_account(html: str) -> AccountSnapshot:
    """Parse WHMCS `/clientarea.php` or `/clientarea.php?action=details` account health snapshot."""
    raw = html or ""
    soup = BeautifulSoup(raw, "lxml")

    gate_reason = _detect_gate(None, "", raw, has_config_form=False)
    if gate_reason is not None:
        return AccountSnapshot(
            is_logged_in=False,
            masked_email=None,
            credit_balance_usd=None,
            cart_item_count=0,
            is_gated=True,
        )

    has_logout_link = (
        soup.select_one(
            'a[href*="logout.php"], a[href$="/logout"], a[href*="rp=/logout"], '
            'a[href*="action=logout"], a[href*="dologout"]'
        )
        is not None
    )
    has_login_form = soup.select_one('form[action*="dologin"]') is not None
    has_profile_details_form = (
        not has_login_form
        and soup.select_one('input[name="firstname"]') is not None
        and soup.select_one('input[name="email"], input#inputEmail') is not None
    )
    is_logged_in = has_logout_link or has_profile_details_form
    if not is_logged_in:
        return AccountSnapshot(
            is_logged_in=False,
            masked_email=None,
            credit_balance_usd=None,
            cart_item_count=0,
            is_gated=False,
        )

    # 1. Extract and mask client email
    found_email: str | None = None
    for email_inp in soup.select('input[name="email"], input#inputEmail, [data-client-email]'):
        cand = str(email_inp.get("value") or email_inp.get("data-client-email") or "").strip()
        if "@" in cand and not cand.lower().endswith("@dmit.io"):
            found_email = cand
            break

    if found_email is None:
        m_masked = _MASKED_EMAIL_RE.search(soup.get_text(" ", strip=True))
        if m_masked and not m_masked.group(1).lower().endswith("@dmit.io"):
            found_email = m_masked.group(1)

    if found_email is None:
        excluded_locals = {"support", "sales", "billing", "abuse", "admin", "noreply", "no-reply", "info"}
        for m_em in _EMAIL_RE.finditer(soup.get_text(" ", strip=True)):
            local_part, domain_part = m_em.group(1), m_em.group(2)
            if domain_part.lower() == "dmit.io" or local_part.lower() in excluded_locals:
                continue
            found_email = f"{local_part}@{domain_part}"
            break

    masked = mask_email(found_email) if found_email else None

    # 2. Extract USD credit balance
    credit_balance_usd: Decimal | None = None
    for sel in (
        ".stat-credit",
        ".credit-balance",
        "#Menu-Billing-Credit_Balance",
        "#Secondary_Sidebar-Client_Shortcuts-Account_Credit",
        '[data-metric="credit"]',
    ):
        el = soup.select_one(sel)
        if el is not None:
            amt = _parse_money_decimal(el.get_text(" ", strip=True))
            if amt is not None:
                credit_balance_usd = amt
                break

    if credit_balance_usd is None:
        full_text = _clean_text(soup.get_text(" ", strip=True))
        for pattern in (
            re.compile(
                r"(?:Available\s+Credit(?:\s+Balance)?|Credit\s+Balance|Account\s+Credit|You\s+have\s+a\s+credit\s+balance\s+of)"
                r"\s*[:\-]?\s*(?:\$\s*|USD\s*)((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)",
                re.IGNORECASE,
            ),
            re.compile(
                r"(?:\$\s*)((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)\s*(?:USD\s+)?(?:Available\s+)?Credit\s+Balance",
                re.IGNORECASE,
            ),
        ):
            m_cr = pattern.search(full_text)
            if m_cr:
                credit_balance_usd = _parse_money_decimal(m_cr.group(1))
                break

    # 3. Extract optional cart item badge count
    cart_item_count = 0
    for badge_sel in ("#cartItemCount", ".cart-items-count", 'a[href*="cart.php?a=view"] .badge'):
        badge = soup.select_one(badge_sel)
        if badge is not None:
            b_txt = _clean_text(badge.get_text(" ", strip=True))
            if b_txt.isdigit():
                cart_item_count = int(b_txt)
                break

    return AccountSnapshot(
        is_logged_in=True,
        masked_email=masked,
        credit_balance_usd=credit_balance_usd,
        cart_item_count=cart_item_count,
        is_gated=False,
    )
