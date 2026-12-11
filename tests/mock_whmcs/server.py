"""Offline loopback (127.0.0.1) async WHMCS simulator matching 03-数据与接口.md §1.4 item 4 DOM contracts."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
import html
from typing import Any
from urllib.parse import parse_qs, urlsplit

_CENT = Decimal("0.01")

_CYCLE_DISPLAY_NAMES: dict[str, str] = {
    "monthly": "Monthly",
    "quarterly": "Quarterly",
    "semiannually": "Semi-Annually",
    "annually": "Annually",
    "biennially": "Biennially",
    "triennially": "Triennially",
}

_CYCLE_RECURRING_DOM_ID: dict[str, str] = {
    "monthly": "recurringMonthly",
    "quarterly": "recurringQuarterly",
    "semiannually": "recurringSemiAnnually",
    "annually": "recurringAnnually",
    "biennially": "recurringBiennially",
    "triennially": "recurringTriennially",
}


@dataclass(slots=True)
class MockPidPlan:
    pid: int
    state: str = "in_stock"  # in_stock | out_of_stock | not_found | gated
    name: str = "LAX.AN4.Pro.MALIBU"
    raw_specs: str = "1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps"
    cycles: dict[str, str] = field(
        default_factory=lambda: {"annually": "$49.90 USD Annually"}
    )
    cycle_prices: dict[str, Decimal] = field(
        default_factory=lambda: {"annually": Decimal("49.90")}
    )
    config_options: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    custom_fields: list[str] = field(default_factory=list)
    use_h1_title: bool = False
    out_of_stock_message: str = "Out of Stock"
    gate_status_code: int = 403
    gate_ray_id: str = "8f9876543210abcd-LAX"


@dataclass(slots=True)
class MockCartItem:
    pid: int
    title: str
    cycle: str
    price: Decimal
    quantity: int = 1
    options: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class MockInvoiceRecord:
    order_id: str
    invoice_id: str
    total_due: Decimal
    currency: str
    is_paid: bool
    payment_method: str
    used_full_credit: bool
    skipped_credit: bool
    items: list[MockCartItem]


class MockWhmcsServer:
    """Programmable 127.0.0.1 HTTP server emulating DMIT WHMCS pages, stateful cart, and checkout."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 0) -> None:
        if host not in {"127.0.0.1", "localhost"}:
            raise ValueError("MockWhmcsServer must bind strictly to 127.0.0.1 loopback")
        self._host = host
        self._requested_port = port
        self._server: asyncio.Server | None = None
        self.port: int = 0

        # Dynamic state
        self.global_gated: bool = False
        self.global_gate_ray_id: str = "8f0011223344aabb-LAX"
        self.global_gate_status: int = 403

        self.logged_in: bool = True
        self.account_email: str = "alice.sniper@example.com"
        self.credit_balance_usd: Decimal = Decimal("0.00")

        self.plans: dict[int, MockPidPlan] = {}
        self.cart: list[MockCartItem] = []
        self.invoices: dict[str, MockInvoiceRecord] = {}

        # Checkout configuration
        self.gateways: list[str] = ["stripe_cc", "paypal", "alipay"]
        self.credit_card_gateways: set[str] = {"stripe_cc"}
        self.currency: str = "USD"  # USD | EUR
        self.override_checkout_total: Decimal | None = None
        self.submit_hang_seconds: float = 0.0
        self.use_btn_empty_cart_only: bool = False
        self.dmit_cart_2020_mode: bool = False

        # Announcements & public catalog
        self.rss_announcement_pids: list[int] = []
        self.html_announcement_pids: list[int] = []
        self.pricing_catalog_items: list[tuple[int, str, str]] = []

        # Telemetry & assertions
        self.requests: list[tuple[str, str]] = []
        self.pid_probe_counts: Counter[int] = Counter()
        self.checkout_submissions: list[dict[str, Any]] = []
        self._order_seq: int = 900000
        self._invoice_seq: int = 500000

        # Pre-seed PID 186 MALIBU out_of_stock by default
        self.set_pid_out_of_stock(186)

    @property
    def base_url(self) -> str:
        if self.port <= 0:
            raise RuntimeError("MockWhmcsServer has not been started yet")
        return f"http://{self._host}:{self.port}"

    @property
    def submit_count(self) -> int:
        return len(self.checkout_submissions)

    async def __aenter__(self) -> MockWhmcsServer:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    async def start(self) -> str:
        if self._server is not None:
            return self.base_url
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self._host,
            port=self._requested_port,
        )
        sockets = self._server.sockets or []
        self.port = int(sockets[0].getsockname()[1])
        return self.base_url

    async def stop(self) -> None:
        srv = self._server
        self._server = None
        self.port = 0
        if srv is not None:
            srv.close()
            abort_fn = getattr(srv, "abort_clients", None)
            if callable(abort_fn):
                abort_fn()
            try:
                await asyncio.wait_for(srv.wait_closed(), timeout=1.0)
            except TimeoutError:
                pass

    # --- Programmable Test Helpers ---

    def set_global_gated(
        self,
        enabled: bool,
        *,
        ray_id: str = "8f0011223344aabb-LAX",
        status_code: int = 403,
    ) -> None:
        self.global_gated = enabled
        self.global_gate_ray_id = ray_id
        self.global_gate_status = status_code

    def set_account(
        self,
        *,
        logged_in: bool = True,
        email: str = "alice.sniper@example.com",
        credit_balance_usd: str | Decimal = "0.00",
    ) -> None:
        self.logged_in = logged_in
        self.account_email = email
        self.credit_balance_usd = Decimal(str(credit_balance_usd)).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )

    def set_pid_in_stock(
        self,
        pid: int,
        *,
        name: str = "LAX.AN4.Pro.MALIBU",
        raw_specs: str = "1 vCPU · 1 GB RAM · 20 GB SSD · 1000 GB · 1 Gbps",
        cycle_prices: dict[str, str | Decimal] | None = None,
        raw_cycle_labels: dict[str, str] | None = None,
        config_options: dict[str, list[tuple[str, str]]] | None = None,
        custom_fields: list[str] | None = None,
        use_h1_title: bool = False,
    ) -> MockPidPlan:
        prices_map: dict[str, Decimal] = {}
        labels_map: dict[str, str] = {}
        raw_prices = cycle_prices or {"annually": "49.90"}
        for cyc, val in raw_prices.items():
            dec = Decimal(str(val)).quantize(_CENT, rounding=ROUND_HALF_UP)
            prices_map[cyc] = dec
            disp = _CYCLE_DISPLAY_NAMES.get(cyc, cyc.title())
            labels_map[cyc] = f"${dec} USD {disp}"
        if raw_cycle_labels:
            labels_map.update(raw_cycle_labels)

        plan = MockPidPlan(
            pid=pid,
            state="in_stock",
            name=name,
            raw_specs=raw_specs,
            cycles=labels_map,
            cycle_prices=prices_map,
            config_options=dict(config_options or {}),
            custom_fields=list(custom_fields or []),
            use_h1_title=use_h1_title,
        )
        self.plans[pid] = plan
        return plan

    def set_pid_out_of_stock(
        self,
        pid: int,
        *,
        message: str = "Out of Stock",
    ) -> MockPidPlan:
        existing = self.plans.get(pid)
        plan = MockPidPlan(
            pid=pid,
            state="out_of_stock",
            name=existing.name if existing else f"DMIT.Special.{pid}",
            out_of_stock_message=message,
        )
        self.plans[pid] = plan
        return plan

    def set_pid_not_found(self, pid: int) -> None:
        self.plans[pid] = MockPidPlan(pid=pid, state="not_found")

    def set_pid_gated(
        self,
        pid: int,
        *,
        ray_id: str = "8f9876543210abcd-LAX",
        status_code: int = 403,
    ) -> MockPidPlan:
        plan = MockPidPlan(
            pid=pid,
            state="gated",
            gate_ray_id=ray_id,
            gate_status_code=status_code,
        )
        self.plans[pid] = plan
        return plan

    def seed_residual_cart_item(
        self,
        *,
        pid: int = 999,
        title: str = "PVM.LAX.Pro.Residual",
        cycle: str = "annually",
        price: str | Decimal = "155.00",
        quantity: int = 1,
    ) -> None:
        self.cart.append(
            MockCartItem(
                pid=pid,
                title=title,
                cycle=cycle,
                price=Decimal(str(price)).quantize(_CENT, rounding=ROUND_HALF_UP),
                quantity=quantity,
            )
        )

    def set_checkout_options(
        self,
        *,
        gateways: list[str] | None = None,
        cc_gateways: set[str] | None = None,
        currency: str = "USD",
        override_total_price: str | Decimal | None = None,
        submit_hang_seconds: float = 0.0,
    ) -> None:
        if gateways is not None:
            self.gateways = list(gateways)
        if cc_gateways is not None:
            self.credit_card_gateways = set(cc_gateways)
        self.currency = currency.upper()
        self.override_checkout_total = (
            Decimal(str(override_total_price)).quantize(_CENT, rounding=ROUND_HALF_UP)
            if override_total_price is not None
            else None
        )
        self.submit_hang_seconds = submit_hang_seconds

    def set_announcements(
        self,
        *,
        rss_pids: list[int] | None = None,
        html_pids: list[int] | None = None,
    ) -> None:
        if rss_pids is not None:
            self.rss_announcement_pids = list(rss_pids)
        if html_pids is not None:
            self.html_announcement_pids = list(html_pids)

    def set_pricing_catalog(self, items: list[tuple[int, str, str]]) -> None:
        """Each tuple is `(pid, name, stock_status_text)`."""
        self.pricing_catalog_items = list(items)

    # --- Internal HTTP Server Implementation ---

    def _format_money(self, amount: Decimal) -> str:
        if self.currency == "EUR":
            return f"€{amount:.2f} EUR"
        if self.currency == "HKD":
            return f"HK${amount:.2f} HKD"
        return f"${amount:.2f} USD"

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            lines = raw_hdr[:-4].decode("latin-1").split("\r\n")
            req_parts = lines[0].split(" ")
            if len(req_parts) < 2:
                return
            method = req_parts[0].upper()
            target = req_parts[1]

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_len = int(headers.get("content-length", "0") or "0")
            body_bytes = (
                await asyncio.wait_for(reader.readexactly(content_len), timeout=10.0)
                if content_len > 0
                else b""
            )

            self.requests.append((method, target))
            status_line, extra_headers, resp_body, content_type = await self._route(
                method,
                target,
                body_bytes,
            )

            encoded = (
                resp_body.encode("utf-8") if isinstance(resp_body, str) else resp_body
            )
            hdr_out = [
                f"HTTP/1.1 {status_line}",
                f"Content-Type: {content_type}",
                f"Content-Length: {len(encoded)}",
                "Connection: close",
                *extra_headers,
            ]
            writer.write(("\r\n".join(hdr_out) + "\r\n\r\n").encode("latin-1") + encoded)
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    def _render_gate_response(
        self,
        status_code: int,
        ray_id: str,
    ) -> tuple[str, list[str], str, str]:
        reason = {403: "403 Forbidden", 429: "429 Too Many Requests", 503: "503 Service Unavailable"}.get(
            status_code, f"{status_code} Gated"
        )
        page = f"""<!doctype html>
<html>
<head><title>Just a moment...</title></head>
<body>
  <div id="cf-wrapper">
    <div class="cf-error-details">Checking if the site connection is secure</div>
    <div class="challenge-platform" data-ray="{html.escape(ray_id)}">Ray ID: <code>{html.escape(ray_id)}</code></div>
  </div>
</body>
</html>"""
        return (
            reason,
            [f"CF-Ray: {ray_id}"],
            page,
            "text/html; charset=utf-8",
        )

    async def _route(
        self,
        method: str,
        target: str,
        body_bytes: bytes,
    ) -> tuple[str, list[str], str, str]:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        qs = parse_qs(parsed.query)
        form = (
            parse_qs(body_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
            if method == "POST" and body_bytes
            else {}
        )

        if path == "/cart.php" and (qs.get("a") or [""])[0].lower() == "add":
            probed_pid = int((qs.get("pid") or ["0"])[0] or "0")
            if probed_pid > 0:
                self.pid_probe_counts[probed_pid] += 1

        if self.global_gated:
            return self._render_gate_response(
                self.global_gate_status,
                self.global_gate_ray_id,
            )

        if path == "/clientarea.php":
            return self._handle_clientarea()

        if path == "/announcementsrss.php":
            return self._handle_announcements_rss()

        if path == "/announcements" or path.startswith("/pages/"):
            if path == "/pages/pricing":
                return self._handle_pricing_page()
            return self._handle_announcements_html()

        if path == "/viewinvoice.php":
            inv_id = (qs.get("id") or [""])[0]
            return self._handle_view_invoice(inv_id)

        if path == "/cart.php":
            action = (qs.get("a") or [""])[0].lower()
            if action == "add":
                pid = int((qs.get("pid") or ["0"])[0] or "0")
                return self._handle_cart_add(pid)
            if action == "confproduct" and method == "POST":
                return self._handle_cart_confproduct(form)
            if action == "empty":
                if not self.use_btn_empty_cart_only or method == "POST":
                    self.cart.clear()
                return (
                    "302 Found",
                    [f"Location: {self.base_url}/cart.php?a=view&language=english"],
                    "",
                    "text/html; charset=utf-8",
                )
            if action == "remove":
                idx_str = (qs.get("i") or ["0"])[0]
                if idx_str.isdigit():
                    idx = int(idx_str)
                    if 0 <= idx < len(self.cart):
                        self.cart.pop(idx)
                return (
                    "302 Found",
                    [f"Location: {self.base_url}/cart.php?a=view&language=english"],
                    "",
                    "text/html; charset=utf-8",
                )
            if action == "view":
                return self._handle_cart_view()
            if action == "checkout":
                if method == "POST":
                    return await self._handle_checkout_post(form)
                return self._handle_checkout_get()

            # Default /cart.php storefront page (also target of not_found PID 302 redirects)
            store_html = """<!doctype html>
<html>
<head><title>Shopping Cart - DMIT</title></head>
<body>
  <div id="products" class="products">
    <div class="product-card"><span>PVM.LAX.Pro.Regular</span><span>Out of Stock</span></div>
  </div>
</body>
</html>"""
            return "200 OK", [], store_html, "text/html; charset=utf-8"

        return "404 Not Found", [], "<html><body>404 Not Found</body></html>", "text/html; charset=utf-8"

    def _handle_clientarea(self) -> tuple[str, list[str], str, str]:
        if not self.logged_in:
            login_html = """<!doctype html>
<html><head><title>Login - DMIT</title></head>
<body><form action="/dologin.php"><input name="username" /></form></body></html>"""
            return "200 OK", [], login_html, "text/html; charset=utf-8"

        page = f"""<!doctype html>
<html>
<head><title>Client Area - DMIT</title></head>
<body>
  <nav><a href="/logout.php">Logout</a></nav>
  <input type="email" name="email" value="{html.escape(self.account_email)}" />
  <div class="stat-credit">Available Credit Balance: ${self.credit_balance_usd:.2f} USD</div>
</body>
</html>"""
        return "200 OK", [], page, "text/html; charset=utf-8"

    def _handle_announcements_rss(self) -> tuple[str, list[str], str, str]:
        items_xml = []
        for pid in self.rss_announcement_pids:
            items_xml.append(
                f"""<item>
  <title>Special Restock PID {pid}</title>
  <link>{self.base_url}/announcements?id={pid}</link>
  <description>&lt;a href=&quot;https://www.dmit.io/cart.php?a=add&amp;amp;pid={pid}&quot;&gt;Order PID {pid}&lt;/a&gt;</description>
</item>"""
            )
        rss = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>DMIT Announcements</title>{"".join(items_xml)}</channel></rss>"""
        return "200 OK", [], rss, "application/rss+xml; charset=utf-8"

    def _handle_announcements_html(self) -> tuple[str, list[str], str, str]:
        links = "".join(
            f'<li><a href="https://www.dmit.io/cart.php?a=add&pid={pid}">Promo PID {pid}</a></li>'
            for pid in self.html_announcement_pids
        )
        page = f"<!doctype html><html><head><title>Announcements</title></head><body><ul>{links}</ul></body></html>"
        return "200 OK", [], page, "text/html; charset=utf-8"

    def _handle_pricing_page(self) -> tuple[str, list[str], str, str]:
        cards = "".join(
            f'<div class="plan" data-pid="{pid}"><h3>{html.escape(name)}</h3>'
            f'<span class="stock">{html.escape(st)}</span>'
            f'<a href="/cart.php?a=add&pid={pid}">Order</a></div>'
            for pid, name, st in self.pricing_catalog_items
        )
        page = f"<!doctype html><html><head><title>Pricing</title></head><body>{cards}</body></html>"
        return "200 OK", [], page, "text/html; charset=utf-8"

    def _handle_cart_add(self, pid: int) -> tuple[str, list[str], str, str]:
        plan = self.plans.get(pid)
        if plan is None or plan.state == "not_found":
            return (
                "302 Found",
                [f"Location: {self.base_url}/cart.php"],
                "",
                "text/html; charset=utf-8",
            )
        if plan.state == "gated":
            return self._render_gate_response(plan.gate_status_code, plan.gate_ray_id)
        if plan.state == "out_of_stock":
            oos_html = f"""<!doctype html>
<html>
<head><title>Shopping Cart - DMIT</title></head>
<body>
  <div class="error-heading">{html.escape(plan.out_of_stock_message)}</div>
  <div class="alert alert-danger">We are currently out of stock on this item.</div>
</body>
</html>"""
            return "200 OK", [], oos_html, "text/html; charset=utf-8"

        # in_stock configuration page
        title_node = (
            f"<h1>{html.escape(plan.name)}</h1>"
            if plan.use_h1_title
            else f'<div class="product-title">{html.escape(plan.name)}</div>'
        )
        cycle_opts = "".join(
            f'<option value="{html.escape(cyc)}">{html.escape(lbl)}</option>'
            for cyc, lbl in plan.cycles.items()
        )
        cfg_selects = []
        for opt_name, choices in plan.config_options.items():
            opts_html = "".join(
                f'<option value="{html.escape(val)}">{html.escape(label)}</option>'
                for val, label in choices
            )
            cfg_selects.append(f'<select name="{html.escape(opt_name)}">{opts_html}</select>')

        custom_inputs = "".join(
            f'<input type="text" name="{html.escape(cf)}" value="" />'
            for cf in plan.custom_fields
        )

        if self.dmit_cart_2020_mode:
            cycle_boxes = "".join(
                f'<div class="billing-cycle-box" value="{html.escape(cyc)}">{html.escape(cyc.title())}</div>'
                for cyc in plan.cycles
            )
            page = f"""<!doctype html>
<html>
<head><title>Shopping Cart - DMIT, Inc.</title></head>
<body>
  <form id="frmConfigureProduct">
    <input type="hidden" name="pid" value="{plan.pid}" />
    <div class="cart-products-title">{html.escape(plan.name)}</div>
    <div class="product-info">{html.escape(plan.raw_specs)}</div>
    <div class="alert alert-danger hidden" id="containerProductValidationErrors">
      <p>Please correct the following errors before continuing:</p>
      <ul id="containerProductValidationErrorsList"></ul>
    </div>
    <div class="billing-cycle-group">{cycle_boxes}</div>
    <div class="hidden">
      <select name="billingcycle" id="inputBillingcycle" onchange="if (!window.__cfRLUnblockHandlers) return false;">{cycle_opts}</select>
    </div>
    <input type="text" id="inputHostname" name="hostname" value="" />
    <input type="password" id="inputRootpw" name="rootpw" value="" />
    <div id="dmitSshKeySection">
      <span class="hidden" id="dmitSshKeyOptional">(optional)</span>
      <div class="alert hidden" id="dmitSshKeyKeystoreMsg"></div>
      <div id="dmitSshKeyPicker"></div>
      <textarea id="dmitSshKey" name="customfield[1025]" readonly></textarea>
    </div>
    {"".join(cfg_selects)}
    {custom_inputs}
    <button type="submit" id="btnCompleteProductConfig">Continue</button>
  </form>
  <script src="/modules/addons/ssh_keys/templates/assets/js/cart.js"></script>
  <script>
    // Simulate Cloudflare Rocket Loader deferring all scripts & submit handlers until 250ms AFTER window.load
    window.__cfRLUnblockHandlers = false;
    window.addEventListener('load', () => {{
      setTimeout(() => {{
        window.__cfRLUnblockHandlers = true;
        window.DmitSshKeysPicker = true;
        document.getElementById('dmitSshKeyPicker').innerHTML = '<svg class="ssh_keys_loading"></svg>';
        document.querySelectorAll('.billing-cycle-box').forEach(box => {{
          box.addEventListener('click', () => {{
            document.getElementById('inputBillingcycle').value = box.getAttribute('value');
          }});
        }});
        document.getElementById('frmConfigureProduct').addEventListener('submit', async (ev) => {{
          ev.preventDefault();
          const fd = new URLSearchParams(new FormData(ev.target));
          const resp = await fetch('/cart.php?a=confproduct&ajax=1', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/x-www-form-urlencoded'}},
            body: fd.toString(),
          }});
          const text = await resp.text();
          if (resp.status === 422) {{
            const errBox = document.getElementById('containerProductValidationErrors');
            const errList = document.getElementById('containerProductValidationErrorsList');
            errList.innerHTML = '<li>' + text + '</li>';
            errBox.classList.remove('hidden');
            return;
          }}
          await new Promise(r => setTimeout(r, 350));
          window.location.href = '/cart.php?a=view';
        }});
        setTimeout(() => {{
          const spinner = document.querySelector('.ssh_keys_loading');
          if (spinner) spinner.remove();
          document.getElementById('dmitSshKey').value = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey user@test';
        }}, 450);
      }}, 250);
    }});
  </script>
</body>
</html>"""
            return "200 OK", [], page, "text/html; charset=utf-8"

        page = f"""<!doctype html>
<html>
<head><title>Configure - {html.escape(plan.name)}</title></head>
<body>
  <form id="frmConfigureProduct" method="post" action="/cart.php?a=confproduct&language=english">
    <input type="hidden" name="pid" value="{plan.pid}" />
    {title_node}
    <div class="product-info">{html.escape(plan.raw_specs)}</div>
    <select name="billingcycle">{cycle_opts}</select>
    {"".join(cfg_selects)}
    {custom_inputs}
    <button type="submit" id="btnCompleteProductConfig">Continue</button>
  </form>
</body>
</html>"""
        return "200 OK", [], page, "text/html; charset=utf-8"

    def _handle_cart_confproduct(
        self,
        form: dict[str, list[str]],
    ) -> tuple[str, list[str], str, str]:
        if self.dmit_cart_2020_mode:
            hostname_val = (form.get("hostname") or [""])[0].strip()
            ssh_key_val = (form.get("customfield[1025]") or [""])[0].strip()
            if not hostname_val or not ssh_key_val:
                return (
                    "422 Unprocessable Entity",
                    [],
                    "Missing hostname or SSH public key",
                    "text/plain; charset=utf-8",
                )
        pid = int((form.get("pid") or ["0"])[0] or "0")
        plan = self.plans.get(pid)
        if plan is not None and plan.state == "in_stock":
            chosen_cycle = (form.get("billingcycle") or [""])[0]
            if chosen_cycle not in plan.cycle_prices:
                chosen_cycle = next(iter(plan.cycle_prices.keys()), "annually")
            price = plan.cycle_prices.get(chosen_cycle, Decimal("49.90"))
            opts = {
                k: v[0]
                for k, v in form.items()
                if (k.startswith("configoption[") or k.startswith("customfield[")) and v
            }
            self.cart.append(
                MockCartItem(
                    pid=pid,
                    title=plan.name,
                    cycle=chosen_cycle,
                    price=price,
                    quantity=1,
                    options=opts,
                )
            )
        return (
            "302 Found",
            [f"Location: {self.base_url}/cart.php?a=view&language=english"],
            "",
            "text/html; charset=utf-8",
        )

    def _handle_cart_view(self) -> tuple[str, list[str], str, str]:
        if not self.cart:
            empty_html = """<!doctype html>
<html><head><title>Shopping Cart</title></head>
<body><div class="view-cart-empty">Your Shopping Cart is Empty</div></body></html>"""
            return "200 OK", [], empty_html, "text/html; charset=utf-8"

        items_nodes: list[str] = []
        recurring_totals: dict[str, Decimal] = {}
        total_due = Decimal("0.00")

        for idx, item in enumerate(self.cart):
            line_total = (item.price * item.quantity).quantize(_CENT)
            total_due += line_total
            recurring_totals[item.cycle] = (
                recurring_totals.get(item.cycle, Decimal("0.00")) + line_total
            )
            items_nodes.append(
                f"""<div class="item">
  <span class="item-title">{html.escape(item.title)}</span>
  <input type="number" name="qty[{idx}]" value="{item.quantity}" />
  <span class="item-price">{self._format_money(line_total)}</span>
  <a href="/cart.php?a=remove&i={idx}">Remove</a>
</div>"""
            )

        rec_blocks = "".join(
            f'<div id="{_CYCLE_RECURRING_DOM_ID.get(cyc, "recurringAnnually")}">'
            f'<span class="cost">{self._format_money(amt)}</span></div>'
            for cyc, amt in recurring_totals.items()
        )

        if self.dmit_cart_2020_mode:
            boxes_html: list[str] = []
            for idx, item in enumerate(self.cart):
                line_total = (item.price * item.quantity).quantize(_CENT)
                boxes_html.append(
                    f"""<div class="view-cart-box">
  <div class="product-name">{html.escape(item.title)}
    <div class="btns">
      <a class="btn" href="/cart.php?a=confproduct&i={idx}">Edit</a>
      <button type="button" onclick="removeItem('p','{idx}')">Remove</button>
    </div>
  </div>
  <div class="cart-box-bottom">
    <div class="item-qty"></div>
    <div class="cart-box-price"><div class="price-text">{self._format_money(line_total)} {html.escape(item.cycle.title())}</div></div>
  </div>
</div>"""
                )
            dmit_cart_page = f"""<!doctype html>
<html>
<head><title>Shopping Cart - DMIT, Inc.</title></head>
<body>
  <button type="button" id="btnEmptyCart" onclick="document.getElementById('modalEmptyCart').style.display='block'">Empty Cart</button>
  <form method="post" action="/cart.php?a=empty">
    <div id="modalEmptyCart" style="display:none"><button type="submit" class="btn btn-primary">Yes</button></div>
  </form>
  {"".join(boxes_html)}
  <div class="view-cart-items"></div>
  <div id="recurring">{rec_blocks}</div>
  <span class="hidden" id="totalDueToday">{self._format_money(total_due)}</span>
  <div class="total-price-num checkout">{self._format_money(total_due)}</div>
  <a id="checkout" href="/cart.php?a=checkout&language=english">Checkout</a>
</body>
</html>"""
            return "200 OK", [], dmit_cart_page, "text/html; charset=utf-8"

        page = f"""<!doctype html>
<html>
<head><title>Review & Checkout - DMIT</title></head>
<body>
  <div class="view-cart-items">{"".join(items_nodes)}</div>
  <form method="post" action="/cart.php?a=empty">
    <button type="submit" id="btnEmptyCart">Empty Cart</button>
  </form>
  <div id="recurring">{rec_blocks}</div>
  <div id="totalDueToday">{self._format_money(total_due)}</div>
  <a id="checkout" href="/cart.php?a=checkout&language=english">Checkout</a>
</body>
</html>"""
        return "200 OK", [], page, "text/html; charset=utf-8"

    def _compute_checkout_total(self) -> Decimal:
        if self.override_checkout_total is not None:
            return self.override_checkout_total
        return sum(
            ((item.price * item.quantity) for item in self.cart),
            Decimal("0.00"),
        ).quantize(_CENT)

    def _handle_checkout_get(self) -> tuple[str, list[str], str, str]:
        logout_link = '<a href="/logout.php">Logout</a>' if self.logged_in else ""
        total_due = self._compute_checkout_total()

        gw_radios: list[str] = []
        only_cc = all(g in self.credit_card_gateways for g in self.gateways)
        for idx, gw in enumerate(self.gateways):
            is_cc = gw in self.credit_card_gateways
            cls_attr = ' class="is-credit-card"' if is_cc else ""
            chk_attr = " checked" if idx == 0 else ""
            gw_radios.append(
                f'<label><input type="radio" name="paymentmethod" value="{html.escape(gw)}"{cls_attr}{chk_attr} /> {html.escape(gw)}</label>'
            )

        cc_fields_style = "" if only_cc else ' style="display:none"'
        cc_box = f'<div id="creditCardInputFields"{cc_fields_style}><input type="text" name="ccnumber" /></div>'

        credit_section = ""
        if self.credit_balance_usd >= total_due and total_due > Decimal("0.00"):
            full_id = "useFullCreditOnCheckout" if self.dmit_cart_2020_mode else "useCreditOnCheckout"
            credit_section = f"""
<span id="spanFullCredit">Available credit balance of ${self.credit_balance_usd:.2f} USD covers full order</span>
<input type="checkbox" id="{full_id}" name="use_credit" value="1" checked />
<input type="checkbox" id="skipCreditOnCheckout" name="skip_credit" value="1" />"""
        elif self.credit_balance_usd > Decimal("0.00"):
            credit_section = f"""
<span id="spanUseCredit">Partial credit balance of ${self.credit_balance_usd:.2f} USD available</span>
<input type="checkbox" id="useCreditOnCheckout" name="use_credit" value="1" checked />
<input type="checkbox" id="skipCreditOnCheckout" name="skip_credit" value="1" />"""

        page = f"""<!doctype html>
<html>
<head><title>Checkout - DMIT</title></head>
<body>
  {logout_link}
  <form id="frmCheckout" method="post" action="/cart.php?a=checkout&language=english">
    <div class="gateways">{"".join(gw_radios)}</div>
    {cc_box}
    <div class="credit-controls">{credit_section}</div>
    <div id="totalCartPrice">{self._format_money(total_due)}</div>
    <input type="checkbox" id="accepttos" name="accepttos" value="1" />
    <button type="submit" id="btnCompleteOrder">Complete Order</button>
  </form>
</body>
</html>"""
        return "200 OK", [], page, "text/html; charset=utf-8"

    async def _handle_checkout_post(
        self,
        form: dict[str, list[str]],
    ) -> tuple[str, list[str], str, str]:
        total_due = self._compute_checkout_total()
        gateway = (form.get("paymentmethod") or [""])[0]
        skip_credit = "skip_credit" in form
        use_credit = "use_credit" in form and not skip_credit
        accept_tos = "accepttos" in form

        full_credit_applied = (
            use_credit
            and self.credit_balance_usd >= total_due
            and total_due > Decimal("0.00")
        )
        if full_credit_applied:
            self.credit_balance_usd -= total_due

        self._order_seq += 1
        self._invoice_seq += 1
        order_id = str(self._order_seq)
        invoice_id = str(self._invoice_seq)

        record = MockInvoiceRecord(
            order_id=order_id,
            invoice_id=invoice_id,
            total_due=total_due,
            currency=self.currency,
            is_paid=full_credit_applied,
            payment_method=gateway,
            used_full_credit=full_credit_applied,
            skipped_credit=skip_credit,
            items=list(self.cart),
        )
        self.invoices[invoice_id] = record
        self.checkout_submissions.append(
            {
                "order_id": order_id,
                "invoice_id": invoice_id,
                "total_due": str(total_due),
                "currency": self.currency,
                "paymentmethod": gateway,
                "skip_credit": skip_credit,
                "use_credit": use_credit,
                "is_paid": full_credit_applied,
                "accepttos": accept_tos,
            }
        )
        self.cart.clear()

        if self.submit_hang_seconds > 0:
            await asyncio.sleep(self.submit_hang_seconds)

        return (
            "302 Found",
            [f"Location: {self.base_url}/viewinvoice.php?id={invoice_id}"],
            "",
            "text/html; charset=utf-8",
        )

    def _handle_view_invoice(self, invoice_id: str) -> tuple[str, list[str], str, str]:
        rec = self.invoices.get(invoice_id)
        if rec is None:
            return "404 Not Found", [], "<html><body>Invoice Not Found</body></html>", "text/html; charset=utf-8"

        status_label = "Paid" if rec.is_paid else "Unpaid"
        page = f"""<!doctype html>
<html>
<head><title>Invoice #{html.escape(rec.invoice_id)} - DMIT</title></head>
<body>
  <div class="order-confirmation">Thank you for your order. Your Order Number is: <span>{html.escape(rec.order_id)}</span></div>
  <div class="invoice-status">{status_label}</div>
  <div class="invoice-total">{self._format_money(rec.total_due)}</div>
  <a href="/viewinvoice.php?id={html.escape(rec.invoice_id)}">View Invoice #{html.escape(rec.invoice_id)}</a>
</body>
</html>"""
        return "200 OK", [], page, "text/html; charset=utf-8"
