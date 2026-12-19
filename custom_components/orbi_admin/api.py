"""Talks to the Orbi router's admin web pages (the same forms the browser uses)."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

import logging

import aiohttp

from .const import (
    ATTACHED_PAGES,
    PAGE_ACCESS_CONTROL,
    PAGE_BACKUP,
    MAX_NAME_LEN,
    PAGE_LAN,
    PAGE_RESERV_ADD,
    PAGE_RESERV_EDIT,
    PAGE_WIRELESS,
    PAGE_WIRELESS_ADV,
)

_LOGGER = logging.getLogger(__name__)

MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")
IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


class OrbiError(Exception):
    """Generic Orbi failure."""


class OrbiAuthError(OrbiError):
    """Wrong username or password."""


class OrbiBusyError(OrbiError):
    """Another admin is signed in, or the router returned a page we did not expect."""


@dataclass
class Reservation:
    """One row of the Address Reservation table."""

    ip: str
    name: str
    mac: str

    def as_dict(self) -> dict:
        return {"ip": self.ip, "name": self.name, "mac": self.mac}


@dataclass
class _Form:
    action: str = ""
    inputs: list[tuple[str, str, str, bool]] = field(default_factory=list)  # name, type, value, checked


class _PageParser(HTMLParser):
    """Collects forms, their inputs, and table rows (as lists of cell text).

    Each input is (name, type, value, checked). For a <select>, type is "select"
    and value is the option marked selected (or "" if none); disabled controls
    are skipped, because a browser does not send them.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.forms: list[_Form] = []
        self.rows: list[list[str]] = []
        self._in_title = False
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._select: int | None = None
        self._select_seen_option = False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "form":
            self.forms.append(_Form(action=a.get("action", "")))
        elif tag in ("input", "textarea") and self.forms:
            name = a.get("name")
            if name and "disabled" not in a:
                self.forms[-1].inputs.append(
                    (name, a.get("type", "text").lower(), a.get("value", ""), "checked" in a)
                )
        elif tag == "select" and self.forms:
            name = a.get("name")
            self._select = None
            if name and "disabled" not in a:
                self.forms[-1].inputs.append((name, "select", "", False))
                self._select = len(self.forms[-1].inputs) - 1
                self._select_seen_option = False
        elif tag == "option" and self.forms and self._select is not None:
            # A browser sends the selected option, or the first one if none is marked.
            n, t, v, c = self.forms[-1].inputs[self._select]
            if "selected" in a or not self._select_seen_option:
                self.forms[-1].inputs[self._select] = (n, t, a.get("value", ""), c or "selected" in a)
            self._select_seen_option = True
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag == "select":
            self._select = None
        if tag == "title":
            self._in_title = False
        elif tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._cell is not None:
            self._cell.append(data)


def _parse(html: str) -> _PageParser:
    p = _PageParser()
    p.feed(html)
    p.raw = html
    return p


def normalize_mac(mac: str) -> str:
    """Return MAC as AA:BB:CC:DD:EE:FF or raise ValueError."""
    clean = re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()
    if len(clean) != 12:
        raise ValueError(f"Bad MAC address: {mac}")
    return ":".join(clean[i : i + 2] for i in range(0, 12, 2))


def clean_name(name: str) -> str:
    """Router accepts printable ASCII only."""
    ascii_only = "".join(ch for ch in (name or "") if 0x20 <= ord(ch) <= 0x7E).strip()
    return ascii_only[:MAX_NAME_LEN] or "device"


def _rows_to_reservations(rows: list[list[str]]) -> list[Reservation]:
    """Rows look like ['', '1', '192.168.1.18', 'Name', 'AA:BB:...']."""
    out: list[Reservation] = []
    for row in rows:
        cells = [c for c in row if c != ""]
        if len(cells) < 3 or len(cells) > 5:
            continue
        ip = next((c for c in cells if IP_RE.match(c)), None)
        mac = next((c.upper() for c in cells if MAC_RE.match(c.upper())), None)
        if not ip or not mac:
            continue
        name_cells = [c for c in cells if c not in (ip,) and c.upper() != mac and not c.isdigit()]
        out.append(Reservation(ip=ip, name=name_cells[0] if name_cells else "", mac=mac))
    return out


def _browser_fields(form: _Form) -> dict[str, str]:
    """What a browser would post for this form as loaded: checked boxes only, no buttons."""
    data: dict[str, str] = {}
    for name, type_, value, checked in form.inputs:
        if type_ in ("radio", "checkbox") and not checked:
            continue
        if type_ in ("button", "submit", "reset", "file"):
            continue
        data[name] = value
    return data


def _js_assignments(html: str) -> dict[str, str]:
    """`<x>.NAME.value = "..."` and `var NAME = "..."` assignments in the page's scripts (first wins)."""
    out: dict[str, str] = {}
    for m in re.finditer(r"\.(\w+)\.value\s*=\s*[\"']([^\"'\n]*)[\"']", html):
        out.setdefault(m.group(1), m.group(2))
    for m in re.finditer(r"\bvar\s+(\w+)\s*=\s*[\"']([^\"'\n]*)[\"']", html):
        out.setdefault(m.group(1), m.group(2))
    return out


def _js_vars(html: str, name: str) -> list[str]:
    """Values of `[var] <name> = "...";` in page order (the page sets 2.4 GHz first, then 5 GHz)."""
    return re.findall(r"(?:var\s+)?\b" + re.escape(name) + r'\s*=\s*"([^"]*)"', html)


class _WirelessMixin:
    """5 GHz pairing helpers. The page HTML holds the Wi-Fi password, so never log it."""

    # Basic -> Wireless (WLG_wireless2.htm -> wireless.cgi)
    # The "Enable 5 GHz" box under "Enable AX" sets 5 GHz to Wi-Fi 6 (11axa) or Wi-Fi 5 (11ac).
    # It does NOT turn the 5 GHz radio off (read from the page's checkData(), 2026-12-09).

    async def _wireless_page(self) -> tuple[_PageParser, _Form]:
        page = await self._get_page(PAGE_WIRELESS, "enable_5g_axmode")
        form = next((f for f in page.forms if "wireless.cgi" in f.action), None)
        if form is None:
            raise OrbiBusyError("Wireless settings form not found")
        return page, form

    async def async_get_5g_axmode(self) -> bool:
        async with self._lock:
            _page, form = await self._wireless_page()
        values = {n: v for n, _t, v, _c in form.inputs}
        return values.get("enable_5g_axmode_value") == "11axa"

    async def async_set_5g_axmode(self, on: bool) -> None:
        async with self._lock:
            _page, form = await self._wireless_page()
            hidden = {n: v for n, t, v, _c in form.inputs if t == "hidden"}
            sec = hidden.get("security_type_2G", "")
            if not sec or not hidden.get("enable_2g_axmode_value"):
                raise OrbiError("Wireless page did not include its current settings; nothing was changed")
            data = _browser_fields(form)
            # Re-create what the page's own script fills in before it submits.
            data["security_type"] = sec
            data["w_channel"] = hidden.get("initChannel", "0") or "0"
            data["h_channel"] = hidden.get("initHChannel", "")
            data.pop("enable_2g_axmode", None)
            data.pop("enable_5g_axmode", None)
            if hidden.get("enable_2g_axmode_value") == "11axg":
                data["enable_2g_axmode"] = "1"
            if on:
                data["enable_5g_axmode"] = "1"
            data["enable_5g_axmode_value"] = "11axa" if on else "11ac"
            data["password_changed"] = "0"
            data.setdefault("authAlgm", "automatic")
            data.setdefault("wepenc", "1")
            if sec.startswith("WPA") and not any(
                data.get(k) for k in ("wpa2_passphrase", "wpa_auto_passphrase", "wpa3_personal_passphrase", "wpa3_auto_passphrase")
            ):
                raise OrbiError("Could not read the current Wi-Fi password from the page; nothing was changed")
            _LOGGER.info("Orbi: setting 5 GHz Wi-Fi 6 mode %s", "on" if on else "off")
            await self._request("POST", form.action, data=data)

    # Advanced -> Advanced Setup -> Wireless (WLG_adv_qca.htm -> wlg_adv.cgi)

    async def _adv_page(self) -> tuple[str, _Form]:
        html = await self._request("GET", PAGE_WIRELESS_ADV)
        if "enable_bc_5g" not in html:
            raise OrbiBusyError(f"Router did not return {PAGE_WIRELESS_ADV} (another admin may be signed in)")
        page = _parse(html)
        form = next((f for f in page.forms if "wlg_adv.cgi" in f.action), None)
        if form is None:
            raise OrbiBusyError("Advanced wireless form not found")
        return html, form

    async def async_get_5g_broadcast(self) -> bool:
        async with self._lock:
            _html, form = await self._adv_page()
        return any(n == "enable_bc_5g" and c for n, _t, _v, c in form.inputs)

    async def async_set_5g_broadcast(self, on: bool) -> None:
        async with self._lock:
            html, form = await self._adv_page()
            preamble = _js_vars(html, "preamble")
            tpc = _js_vars(html, "tpc")
            daisy = _js_vars(html, "daisy")
            if len(preamble) < 2 or len(tpc) < 2 or not daisy:
                raise OrbiError("Advanced wireless page did not include its current settings; nothing was changed")
            data = _browser_fields(form)
            # The page's loadSettings() picks these from script values, not from the HTML.
            pre_map = {"auto": "automatic", "long": "Long Preamble", "short": "Short Preamble"}
            data["set_preamble_2g"] = pre_map.get(preamble[0], "automatic")
            data["set_preamble_5g"] = pre_map.get(preamble[1], "automatic")
            data["set_tpc_2g"] = tpc[0]
            data["set_tpc_5g"] = tpc[1]
            data.pop("daisy_chain", None)
            if daisy[0] == "1":
                data["daisy_chain"] = "1"
            data.pop("enable_bc_5g", None)
            if on:
                data["enable_bc_5g"] = "ssid_5G_bc"
            _LOGGER.info("Orbi: setting 5 GHz name broadcast %s", "on" if on else "off")
            await self._request("POST", form.action, data=data)


class _AccessControlMixin:
    """Advanced -> Security -> Access Control (DEV_control.htm -> access_control.cgi).

    The page's script fills hidden fields (enable_access_control, access_all_setting,
    buttonHit, ...) before it submits, so the exact values to post are read from the
    page first (access_control_state) and then passed in to set_access_control.
    """

    _HIDE = ("pass", "pwd", "user")

    async def _acl_page(self) -> tuple[str, "_PageParser", _Form]:
        html = await self._request("GET", PAGE_ACCESS_CONTROL)
        if "logged in from another device" in html:
            raise OrbiBusyError(
                "Another device is signed in to the router admin page; sign out there and try again"
            )
        if "enable_acl" not in html:
            raise OrbiBusyError(f"Router did not return {PAGE_ACCESS_CONTROL} (another admin may be signed in)")
        page = _parse(html)
        form = next((f for f in page.forms if "access_control.cgi" in f.action), None)
        if form is None:
            raise OrbiBusyError("Access Control form not found")
        return html, page, form

    def _acl_summary(self, html: str, form: _Form) -> dict:
        def shown(n: str, v: str) -> str:
            return "***" if any(h in n.lower() for h in self._HIDE) else v

        rows = [(n, v, c) for n, t, v, c in form.inputs if n == "checkbox"]
        return {
            "action": form.action,
            "enable_acl_checked": any(n == "enable_acl" and c for n, _t, _v, c in form.inputs),
            "enable_acl_value": next((v for n, _t, v, _c in form.inputs if n == "enable_acl"), None),
            "access_all": [(v, c) for n, t, v, c in form.inputs if n == "access_all"],
            "hidden": {n: shown(n, v) for n, t, v, _c in form.inputs if t == "hidden"},
            "fields": sorted({n for n, _t, _v, _c in form.inputs}),
            "device_rows": len(rows),
            "device_rows_checked": sum(1 for r in rows if r[2]),
            "would_post": {n: shown(n, v) for n, v in _browser_fields(form).items()},
        }

    async def async_access_control_state(self) -> dict:
        """READ ONLY: current Access Control settings plus the page script that builds the post."""
        async with self._lock:
            html, _page, form = await self._acl_page()
        out = self._acl_summary(html, form)
        keys = ("enable_access_control", "access_all_setting", "rule_status_org", "buttonHit", "buttonValue", "enable_acl", "access_all", "rule_settings", "submit(")
        snippets: list[str] = []
        for m in re.finditer(r"<script[^>]*>(.*?)</script>", html, re.S | re.I):
            body = m.group(1)
            for fm in re.finditer(r"function\s+\w+\s*\([^)]*\)\s*\{", body):
                end = body.find("\nfunction", fm.end())
                fn = body[fm.start(): end if end != -1 else fm.start() + 2500]
                if any(k in fn for k in keys) and len(snippets) < 10:
                    snippets.append(fn[:2500])
        out["script_functions"] = snippets
        # Where the save logic lives: button handlers on the page and the script files it loads.
        handlers = re.findall(r'on[Cc]lick\s*=\s*"([^"]{1,300})"', html) + re.findall(r"on[Cc]lick\s*=\s*'([^']{1,300})'", html)
        out["handlers"] = sorted(set(handlers))[:30]
        # The tags around each button handler (Apply / Cancel), so the exact post can be rebuilt.
        out["button_tags"] = [
            html[html.rfind("<", 0, m.start()): html.find(">", m.end()) + 1][:600]
            for m in re.finditer(r"buttonClick\(", html)
        ][:8]
        out["form_tag"] = (re.search(r"<form[^>]*access_control\.cgi[^>]*>", html) or [""])[0][:400]
        srcs = re.findall(r"<script[^>]+src\s*=\s*[\"']([^\"']+)[\"']", html, re.I)
        out["script_files"] = srcs
        names = set(re.findall(r"(\w+)\s*\(", " ".join(out["handlers"]) + out["form_tag"]))
        found: list[str] = []
        for src in srcs[:12]:
            if src.startswith("http") or ".." in src:
                continue
            try:
                async with self._lock:
                    js = await self._request("GET", src.split("?")[0])
            except OrbiError:
                continue
            for fm in re.finditer(r"function\s+(\w+)\s*\([^)]*\)\s*\{", js):
                end = js.find("\nfunction", fm.end())
                body = js[fm.start(): end if end != -1 else fm.start() + 3000][:3000]
                if fm.group(1) in names or any(k in body for k in ("access_control", "rule_settings", "access_all_setting")):
                    found.append(src + ": " + body)
                if len(found) >= 8:
                    break
        out["file_functions"] = found
        # Inline functions named by the handlers that the key search missed.
        for n in names:
            m = re.search(r"function\s+" + re.escape(n) + r"\s*\([^)]*\)\s*\{", html)
            if m and not any(s.startswith(m.group(0)) for s in snippets):
                end = html.find("\nfunction", m.end())
                snippets.append(html[m.start(): end if end != -1 else m.start() + 3000][:3000])
        return out

    @staticmethod
    def _acl_rule_settings(html: str, rows: int) -> tuple[str, dict]:
        """Rebuild what the page's checkData() puts in rule_settings when Apply is pressed:
        "<rows>:" then "<MAC>:1:" (allowed) or "<MAC>:0:" (blocked) for each listed device,
        keeping every device's current status (from its rule_status_org field)."""
        macs = re.findall(r"<span[^>]*\bname=[\"']rule_mac[\"'][^>]*>\s*([^<]*?)\s*</span>", html, re.I)
        org: list[str] = []
        for tag in re.findall(r"<input[^>]*\bname=[\"']rule_status_org[\"'][^>]*>", html, re.I):
            m = re.search(r"\bvalue=[\"']([^\"']*)[\"']", tag, re.I)
            org.append(m.group(1) if m else "")
        if rows == 0 or len(macs) < rows or len(org) < rows:
            raise OrbiError(
                f"Device list did not line up (rows {rows}, MACs {len(macs)}, statuses {len(org)}); nothing was changed"
            )
        macs, org = macs[:rows], org[:rows]
        bad = [m for m in macs if not MAC_RE.match(m.upper())]
        if bad or any(s not in ("allow", "block") for s in org):
            raise OrbiError(f"Unexpected device list values {bad[:3]} / {sorted(set(org))}; nothing was changed")
        rule = f"{rows}:" + "".join(f"{m}:{'1' if s == 'allow' else '0'}:" for m, s in zip(macs, org))
        return rule, {"devices": rows, "allowed": org.count("allow"), "blocked": org.count("block")}

    async def async_set_access_control(self, fields: dict, dry_run: bool = True, apply_rules: bool = False) -> dict:
        """Post the Access Control form as loaded, with `fields` changed (value None = leave out).

        Refuses names the form does not have, and refuses if any device row is
        pre-checked (a browser would send several values under one name).
        """
        async with self._lock:
            html, _page, form = await self._acl_page()
            before = self._acl_summary(html, form)
            if before["device_rows_checked"]:
                raise OrbiError("Device rows are pre-checked on the page; nothing was changed")
            names = {n for n, _t, _v, _c in form.inputs}
            unknown = [k for k in fields if k not in names]
            if unknown:
                raise OrbiError(f"Access Control form has no field(s) {unknown}; nothing was changed")
            data = _browser_fields(form)
            data.pop("checkbox", None)
            for k, v in fields.items():
                if v is None:
                    data.pop(k, None)
                else:
                    data[k] = str(v)
            rules = None
            if apply_rules:
                # Same as the page's Apply button: buttonClick(this,'Apply') then checkData().
                data["rule_settings"], rules = self._acl_rule_settings(html, before["device_rows"])
                data["buttonHit"] = "Apply"
                data["buttonValue"] = "Apply"
                data["Apply"] = "Apply"
            if dry_run:
                masked = {k: ("***" if any(h in k.lower() for h in self._HIDE) else v) for k, v in data.items()}
                return {"dry_run": True, "before": before, "rules": rules, "post": masked}
            _LOGGER.info("Orbi: posting Access Control form with %s", sorted(fields))
            await self._request("POST", form.action, data=data)
            await asyncio.sleep(20)
            html2, _p2, form2 = await self._acl_page()
            after_rules = None
            if apply_rules:
                _r, after_rules = self._acl_rule_settings(html2, self._acl_summary(html2, form2)["device_rows"])
            return {
                "dry_run": False,
                "before": before,
                "rules": rules,
                "after": self._acl_summary(html2, form2),
                "after_rules": after_rules,
            }


class _AttachedMixin:
    """Read-only: the Attached Devices page (shows guest-network clients too)."""

    async def async_guest_devices(self, page: str | None = None) -> dict:
        """GET the Attached Devices page and pull out every row with an IP and MAC.

        Never POSTs. Guest clients are the rows on 192.168.2.x. If no rows parse,
        returns text hints from the page so the parser can be fixed from real output.
        """
        pages = (page,) if page in ATTACHED_PAGES else ATTACHED_PAGES
        tried = []
        async with self._lock:
            for path in pages:
                html = await self._request("GET", path)
                if "logged in from another device" in html:
                    raise OrbiBusyError(
                        "Another device is signed in to the router admin page; sign out there and try again"
                    )
                parsed = _parse(html)
                found: list[dict] = []
                for row in parsed.rows:
                    cells = [c for c in row if c != ""]
                    ip = next((c for c in cells if IP_RE.match(c)), None)
                    mac = next((c.upper() for c in cells if MAC_RE.match(c.upper())), None)
                    if ip and mac:
                        others = [c for c in cells if c != ip and c.upper() != mac and not c.isdigit()]
                        found.append({"ip": ip, "mac": mac, "name": others[0] if others else "", "cells": cells})
                # Some firmware builds put the table in a JS string/array instead of <tr> rows.
                if not found:
                    for m in re.finditer(
                        r"((?:\d{1,3}\.){3}\d{1,3})[^A-Za-z0-9]{1,12}?([^<>\n]{0,40}?)[^0-9A-Fa-f]{1,12}?"
                        r"((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})",
                        html,
                    ):
                        found.append({"ip": m.group(1), "mac": m.group(3).upper(), "name": m.group(2).strip(), "cells": []})
                tried.append({"path": path, "bytes": len(html), "title": parsed.title.strip(), "rows": len(found)})
                if found:
                    guests = [d for d in found if d["ip"].startswith("192.168.2.")]
                    return {
                        "source": path,
                        "total": len(found),
                        "guest_count": len(guests),
                        "guests": guests,
                        "others": [{"ip": d["ip"], "mac": d["mac"], "name": d["name"]} for d in found if d not in guests],
                        "tried": tried,
                    }
        hints = [
            html[max(0, m.start() - 150): m.end() + 250]
            for m in re.finditer(r"(?i)guest|attach|device_list|dev_name|\bip\b", html)
        ][:10]
        return {"source": None, "tried": tried, "hints": hints}


class OrbiAdmin(_WirelessMixin, _AccessControlMixin, _AttachedMixin):
    """Async client for the Orbi admin pages, using HTTP basic sign-in."""

    def __init__(self, session: aiohttp.ClientSession, host: str, username: str, password: str) -> None:
        self._session = session
        self._base = f"http://{host}/"
        self._auth = aiohttp.BasicAuth(username, password)
        self._lock = asyncio.Lock()

    async def _request(self, method: str, path: str, data: dict | None = None) -> str:
        url = self._base + path.lstrip("/")
        # The Orbi often answers the first signed-in request with 401 and a session
        # cookie (seen after a router restart); a second try with that cookie works,
        # the same as a browser re-prompting. So retry once before giving up.
        for attempt in (1, 2):
            try:
                async with self._session.request(
                    method,
                    url,
                    auth=self._auth,
                    data=data,
                    timeout=aiohttp.ClientTimeout(total=150),  # the add-reservation page can take over a minute
                    allow_redirects=True,
                ) as resp:
                    if resp.status == 401:
                        _LOGGER.debug(
                            "Orbi 401 on %s (try %s); cookies set: %s",
                            path, attempt, list(resp.cookies.keys()),
                        )
                        if attempt == 1:
                            await asyncio.sleep(1)
                            continue
                        raise OrbiAuthError("Router rejected the username or password")
                    text = await resp.text(errors="replace")
                    if resp.status >= 400:
                        raise OrbiError(f"Router answered {resp.status} for {path}")
                    return text
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                raise OrbiError(f"Could not reach the router: {err}") from err
        raise OrbiAuthError("Router rejected the username or password")

    async def _get_page(self, path: str, must_contain: str) -> _PageParser:
        html = await self._request("GET", path)
        if "logged in from another device" in html:
            raise OrbiBusyError(
                "Another device is signed in to the router admin page; sign out there and try again"
            )
        if must_contain not in html:
            # Orbi serves a generic index or a "someone else is signed in" page instead.
            raise OrbiBusyError(
                f"Router did not return {path} (another admin may be signed in, or the session is busy)"
            )
        return _parse(html)

    async def async_test(self) -> None:
        """Check sign-in works."""
        async with self._lock:
            await self._get_page(PAGE_LAN, "Address Reservation")

    async def async_get_reservations(self) -> list[Reservation]:
        async with self._lock:
            page = await self._get_page(PAGE_LAN, "Address Reservation")
        return _rows_to_reservations(page.rows)

    async def async_get_unreserved_devices(self) -> list[dict]:
        """Attached devices that have no reservation yet.

        The add page lists every attached device, reserved or not (seen 2026-12-09:
        the desk switch showed up after it was reserved), so subtract the
        reservation table by MAC.
        """
        async with self._lock:
            page = await self._get_page(PAGE_RESERV_ADD, "rsv_mac")
            lan = await self._get_page(PAGE_LAN, "Address Reservation")
        reserved = {r.mac for r in _rows_to_reservations(lan.rows)}
        return [r.as_dict() for r in _rows_to_reservations(page.rows) if r.mac not in reserved]

    async def _open_add_page(self) -> _PageParser:
        """Open the add page the way the browser does: press Add on LAN_lan.htm (posts lan.cgi).

        Seen 2026-12-11: after an Edit (rename) on row 16, three later adds that loaded
        LAN_reserv_add.htm directly each replaced the row at index 16 instead of adding.
        Pressing Add first should reset the router's edit state.
        """
        lan = await self._get_page(PAGE_LAN, "Address Reservation")
        form = next((f for f in lan.forms if "lan.cgi" in f.action), None)
        if form is None:
            raise OrbiBusyError("LAN setup form not found")
        data = _browser_fields(form)
        data["buttonHit"] = "Add"
        data["buttonValue"] = "Add"
        data["Add"] = "Add"
        reply = await self._request("POST", form.action, data=data)
        if "logged in from another device" in reply:
            raise OrbiBusyError(
                "Another device is signed in to the router admin page; sign out there and try again"
            )
        if "rsv_mac" in reply and "reserv.cgi" in reply:
            return _parse(reply)
        return await self._get_page(PAGE_RESERV_ADD, "rsv_mac")

    @staticmethod
    def _add_form_state(page: _PageParser) -> dict:
        """The add form's own fields (no device lists), for diagnostics."""
        form = next((f for f in page.forms if "reserv.cgi" in f.action), None)
        if form is None:
            return {"form": "missing"}
        vals = {n: v for n, _t, v, _c in form.inputs}
        for k, v in _js_assignments(getattr(page, "raw", "")).items():
            if k in vals and not vals[k]:
                vals[k] = v
        return {
            k: v for k, v in vals.items()
            if k not in ("reserved_ips", "reserved_macs", "reserved_devname") and v
        }

    async def async_add_page_state(self) -> dict:
        """Read-only: open the add page via the Add button and report its form fields."""
        async with self._lock:
            page = await self._open_add_page()
        return self._add_form_state(page)

    async def _async_add_one(self, mac: str, ip: str, name: str) -> None:
        page = await self._open_add_page()
        form = next((f for f in page.forms if "reserv.cgi" in f.action), None)
        if form is None:
            raise OrbiBusyError("Reservation form not found on the add page")
        state = self._add_form_state(page)
        if state.get("rsv_mode", "add") != "add" or state.get("orig_rsv_mac"):
            raise OrbiError(f"Add page opened in edit mode {state}; nothing was changed")

        data: dict[str, str] = {}
        for name_, type_, value, checked in form.inputs:
            if type_ in ("radio", "checkbox") and not checked:
                continue
            if type_ in ("button", "submit", "reset"):
                continue
            data[name_] = value

        octets = ip.split(".")
        data.update(
            {
                "rsv_ip1": octets[0],
                "rsv_ip2": octets[1],
                "rsv_ip3": octets[2],
                "rsv_ip4": octets[3],
                "rsv_ip": ip,
                # The router adds the colons itself: sending "48:E1:..." comes back as
                # "Invalid MAC address 48::E:1::E9::..." (seen 2026-12-09).
                "rsv_mac": mac.replace(":", "").lower(),
                "macaddr": mac.lower(),
                "dv_name": name,
                "rsv_mode": "add",
                "buttonHit": "apply",
                "buttonValue": "Add",
                "apply": "Add",
            }
        )
        _LOGGER.debug(
            "Orbi add POST to %s with fields %s",
            form.action.split("?")[0],
            {k: v for k, v in data.items() if k not in ("reserved_macs", "reserved_ips", "reserved_devname")},
        )
        reply = await self._request("POST", form.action, data=data)
        text = re.sub(r"<[^>]+>", " ", reply)
        text = re.sub(r"id=[0-9a-fA-F]+", "id=<token>", re.sub(r"\s+", " ", text))
        _LOGGER.debug("Orbi add reply (%s chars): %s", len(reply), text[:800])
        if "logged in from another device" in reply:
            raise OrbiBusyError(
                "Another device is signed in to the router admin page; sign out there and try again"
            )

    async def async_add_reservations(self, devices: list[dict]) -> list[dict]:
        """Add reservations one at a time, then re-read the table to confirm each one.

        devices: [{"mac": "...", "ip": "192.168.1.x", "name": "..."}]
        Returns one result dict per requested device.
        """
        results: list[dict] = []
        async with self._lock:
            page = await self._get_page(PAGE_LAN, "Address Reservation")
            existing = _rows_to_reservations(page.rows)
            add_page = await self._get_page(PAGE_RESERV_ADD, "rsv_mac")
            lan_ip = next(
                (v for n, _t, v, _c in (add_page.forms[0].inputs if add_page.forms else []) if n == "lanIP"),
                "192.168.1.1",
            )
            lan_net = ipaddress.ip_network(f"{lan_ip}/24", strict=False)
            by_mac = {r.mac: r for r in existing}
            by_ip = {r.ip: r for r in existing}

            to_add: list[tuple[str, str, str]] = []
            for dev in devices:
                entry = {"mac": dev.get("mac"), "ip": dev.get("ip"), "name": dev.get("name")}
                try:
                    mac = normalize_mac(dev.get("mac", ""))
                    ip = str(ipaddress.ip_address(dev.get("ip", "")))
                except ValueError as err:
                    results.append({**entry, "status": "error", "detail": str(err)})
                    continue
                name = clean_name(dev.get("name", ""))
                entry.update({"mac": mac, "ip": ip, "name": name})
                if ipaddress.ip_address(ip) not in lan_net or ip == lan_ip:
                    results.append({**entry, "status": "skipped", "detail": f"{ip} is not usable on the main network ({lan_net})"})
                elif mac in by_mac:
                    results.append({**entry, "status": "skipped", "detail": f"already reserved at {by_mac[mac].ip}"})
                elif ip in by_ip:
                    results.append({**entry, "status": "error", "detail": f"{ip} is already reserved for {by_ip[ip].name} ({by_ip[ip].mac})"})
                elif any(ip == a[1] for a in to_add):
                    results.append({**entry, "status": "error", "detail": f"{ip} requested twice in this batch"})
                else:
                    to_add.append((mac, ip, name))
                    results.append({**entry, "status": "pending"})

            # One at a time; after each, every row that was there before must still be there.
            # Stop at the first problem (seen 2026-12-11: adds replaced existing rows).
            keep = {r.mac: r for r in existing}
            stopped = ""
            for mac, ip, name in to_add:
                res = next(r for r in results if r["mac"] == mac and r["status"] == "pending")
                if stopped:
                    res.update(status="skipped", detail=f"not sent: {stopped}")
                    continue
                try:
                    await self._async_add_one(mac, ip, name)
                except OrbiError as err:
                    res.update(status="error", detail=str(err))
                    stopped = "an earlier device failed"
                    continue
                await asyncio.sleep(5)
                after = _rows_to_reservations((await self._get_page(PAGE_LAN, "Address Reservation")).rows)
                after_by_mac = {r.mac: r for r in after}
                lost = [f"{r.ip} {r.name} {r.mac}" for m, r in keep.items() if m not in after_by_mac]
                got = after_by_mac.get(mac)
                if got and got.ip == ip:
                    res.update(status="added", detail="confirmed in reservation table")
                    keep[mac] = got
                else:
                    res.update(status="error", detail="router accepted the request but the reservation is not in the table")
                    stopped = "an earlier device failed"
                if lost:
                    res["lost_rows"] = lost
                    res["detail"] += f"; EXISTING ROWS LOST: {lost}"
                    stopped = "existing rows were lost"
                    for m in [m for m in keep if m not in after_by_mac]:
                        keep.pop(m)
        return results

    # ---- Rename (edit) existing reservations -------------------------------------------
    # Flow, as the browser does it: on LAN_lan.htm pick the row's "ruleSelect" radio and
    # press Edit (posts lan.cgi), which opens LAN_reserv_edit.htm for that row; change
    # "Device name" and Apply (posts reserv.cgi with rsv_mode=edit).
    # The edit page carries orig_rsv_mac; nothing is posted to reserv.cgi unless it matches
    # the MAC we asked for.

    async def _open_edit_page(self, mac: str) -> tuple[_PageParser, _Form, dict]:
        lan = await self._get_page(PAGE_LAN, "Address Reservation")
        form = next((f for f in lan.forms if "lan.cgi" in f.action), None)
        if form is None:
            raise OrbiBusyError("LAN setup form not found")
        radios = [v for n, t, v, _c in form.inputs if n == "ruleSelect" and t == "radio"]
        rows = _rows_to_reservations(lan.rows)
        if len(radios) != len(rows):
            raise OrbiError(
                f"Reservation table has {len(rows)} rows but {len(radios)} row buttons; nothing was changed"
            )
        idx = next((i for i, r in enumerate(rows) if r.mac == mac), None)
        if idx is None:
            raise OrbiError(f"{mac} has no reservation; nothing was changed")
        # As the browser sends it (read from the page 2026-12-10): the Edit submit button runs
        # buttonClick(this,'Edit'), which sets buttonHit = button name and buttonValue = 'Edit',
        # and the browser adds the pressed button itself (Edit=Edit).
        data = _browser_fields(form)
        data["ruleSelect"] = radios[idx]
        # Hidden "select" holds the chosen row; the radio's onclick sets it in the browser.
        data["select"] = radios[idx]
        data["buttonHit"] = "Edit"
        data["buttonValue"] = "Edit"
        data["Edit"] = "Edit"
        lan_html = getattr(lan, "raw", "")
        radio_tag = ""
        m = re.search(r"<input[^>]*name=[\"']?ruleSelect[^>]*>", lan_html, re.I)
        if m:
            radio_tag = re.sub(r"id=[0-9a-fA-F]+", "id=<t>", m.group(0))[:300]
        reply = await self._request("POST", form.action, data=data)
        reply_note = f"POST reply {len(reply)} chars, title {_parse(reply).title.strip()!r}, " + (
            "has edit form" if ("rsv_mac" in reply and "reserv.cgi" in reply) else
            "snippet " + re.sub(r"id=[0-9a-fA-F]+", "id=<t>", re.sub(r"\s+", " ", reply))[:400]
        )
        if "logged in from another device" in reply:
            raise OrbiBusyError(
                "Another device is signed in to the router admin page; sign out there and try again"
            )
        if "rsv_mac" in reply and "reserv.cgi" in reply:
            html = reply
        else:
            html = await self._request("GET", PAGE_RESERV_EDIT)
            if "rsv_mac" not in html:
                raise OrbiBusyError(
                    f"Router did not return {PAGE_RESERV_EDIT} (another admin may be signed in, or the session is busy)"
                )
        page = _parse(html)
        edit = next((f for f in page.forms if "reserv.cgi" in f.action), None)
        if edit is None:
            raise OrbiBusyError("Reservation edit form not found")
        values = {n: v for n, _t, v, _c in edit.inputs}
        # The page may fill its fields from script on load instead of value="..." attributes.
        script_values = _js_assignments(html)
        for k, v in script_values.items():
            if k in values and not values[k]:
                values[k] = v
        try:
            orig = normalize_mac(values.get("orig_rsv_mac", "") or values.get("rsv_mac", ""))
        except ValueError:
            orig = ""
        info = {
            "row": idx,
            "radio_value": radios[idx],
            "orig_rsv_mac": orig,
            "orig_rsv_ip": values.get("orig_rsv_ip", ""),
            "orig_dv_name": values.get("orig_dv_name", ""),
            "rsv_mode": values.get("rsv_mode", ""),
            "edit_fields": sorted(values),
        }
        if orig != mac:
            seen = {k: v for k, v in script_values.items() if "pass" not in k.lower()}
            macs = sorted(set(m.upper() for m in re.findall(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", html)))[:5]
            raise OrbiError(
                f"Edit page opened for {orig or 'an unknown device'} instead of {mac}; nothing was changed. "
                f"Page: {len(html)} chars, title {page.title.strip()!r}, field values "
                f"{ {k: v for k, v in values.items() if v and k not in ('reserved_ips', 'reserved_macs', 'reserved_devname')} }, "
                f"script values {dict(list(seen.items())[:25])}, MACs on page {macs}. "
                f"Row radio: {radio_tag!r}. {reply_note}"
            )
        info["_filled"] = {k: v for k, v in values.items() if v}
        return page, edit, info

    async def _async_rename_one(self, row: Reservation, name: str, dry_run: bool) -> dict:
        _page, edit, info = await self._open_edit_page(row.mac)
        filled = info.pop("_filled", {})
        if dry_run:
            info["field_values"] = {
                k: v for k, v in filled.items() if k not in ("reserved_ips", "reserved_macs", "reserved_devname")
            }
            return info
        info["_filled"] = filled
        # The page's checkData() fills rsv_ip and strips ':' and '-' from rsv_mac; Apply runs
        # buttonClick(this,'Apply'). rsv_mode and the orig_* fields keep the values the page loaded.
        data = _browser_fields(edit)
        for k, v in info.pop("_filled", {}).items():
            if not data.get(k):
                data[k] = v
        octets = row.ip.split(".")
        filled_mac_display = data.get("rsv_mac", "")
        page_mac = re.sub(r"[:-]", "", filled_mac_display) or row.mac.replace(":", "")
        data.update(
            {
                "rsv_ip1": octets[0],
                "rsv_ip2": octets[1],
                "rsv_ip3": octets[2],
                "rsv_ip4": octets[3],
                "rsv_ip": row.ip,
                "rsv_mac": page_mac,
                "dv_name": name,
                "buttonHit": "Apply",
                "buttonValue": "Apply",
                "Apply": "Apply",
            }
        )
        if not data.get("rsv_mode"):
            data["rsv_mode"] = "edit"
        # The page's own load script copies the row into orig_* (the router finds the row by them);
        # seen blank in our read on 2026-12-10, so fill them from the row being edited.
        if not data.get("orig_rsv_ip"):
            data["orig_rsv_ip"] = row.ip
        if not data.get("orig_rsv_mac"):
            data["orig_rsv_mac"] = filled_mac_display or row.mac
        if not data.get("orig_dv_name"):
            data["orig_dv_name"] = row.name
        reply = await self._request("POST", edit.action, data=data)
        if "logged in from another device" in reply:
            raise OrbiBusyError(
                "Another device is signed in to the router admin page; sign out there and try again"
            )
        return info

    async def async_rename_reservations(self, devices: list[dict], dry_run: bool = False) -> list[dict]:
        """Change the device name of existing reservations; address and MAC stay the same.

        devices: [{"mac": "...", "name": "..."}]
        dry_run: open the edit page for the first device only and report what it shows;
        nothing is saved.
        """
        results: list[dict] = []
        async with self._lock:
            existing = {
                r.mac: r
                for r in _rows_to_reservations((await self._get_page(PAGE_LAN, "Address Reservation")).rows)
            }
            todo: list[tuple[Reservation, str]] = []
            for dev in devices:
                entry = {"mac": dev.get("mac"), "name": dev.get("name")}
                try:
                    mac = normalize_mac(dev.get("mac", ""))
                except ValueError as err:
                    results.append({**entry, "status": "error", "detail": str(err)})
                    continue
                name = clean_name(dev.get("name", ""))
                entry.update({"mac": mac, "name": name})
                row = existing.get(mac)
                if row is None:
                    results.append({**entry, "status": "error", "detail": "no reservation for this MAC"})
                elif row.name == name:
                    results.append({**entry, "ip": row.ip, "status": "skipped", "detail": "name already matches"})
                else:
                    todo.append((row, name))
                    results.append({**entry, "ip": row.ip, "old_name": row.name, "status": "pending"})

            if dry_run:
                todo = todo[:1]
            for row, name in todo:
                r = next(x for x in results if x["mac"] == row.mac and x["status"] == "pending")
                try:
                    info = await self._async_rename_one(row, name, dry_run)
                    r["edit_page"] = info
                    if dry_run:
                        r.update(status="dry_run", detail="edit page opened and matched; nothing saved")
                except OrbiError as err:
                    r.update(status="error", detail=str(err))
                    break  # stop at the first problem

            if not dry_run and any(r["status"] == "pending" for r in results):
                await asyncio.sleep(5)
                after = {
                    r.mac: r
                    for r in _rows_to_reservations((await self._get_page(PAGE_LAN, "Address Reservation")).rows)
                }
                for r in results:
                    if r["status"] != "pending":
                        continue
                    got = after.get(r["mac"])
                    if got and got.name == r["name"] and got.ip == r["ip"]:
                        r.update(status="renamed", detail="confirmed in reservation table")
                    elif got and got.name == r["name"]:
                        r.update(status="error", detail=f"name changed but address is now {got.ip}")
                    else:
                        r.update(status="error", detail="router accepted the request but the name did not change")
            for r in results:
                if r["status"] == "pending":
                    r.update(status="not_run", detail="stopped after an earlier error" if not dry_run else "dry run covers the first device only")
        return results



    # ------------------------------------------------------------------
    # Advanced -> Administration -> Backup Settings (BAK_backup.htm)
    # READ ONLY. backup.cgi on this page also RESTORES a config, so this code never
    # POSTs anything here: it reads the page, finds the .cfg download link the
    # "Back Up" button opens, and GETs that file.

    async def _request_bytes(self, path: str) -> tuple[int, str, bytes]:
        url = self._base + path.lstrip("/")
        for attempt in (1, 2):
            try:
                async with self._session.get(
                    url, auth=self._auth, timeout=aiohttp.ClientTimeout(total=150), allow_redirects=True
                ) as resp:
                    if resp.status == 401 and attempt == 1:
                        await asyncio.sleep(1)
                        continue
                    return resp.status, resp.headers.get("Content-Type", ""), await resp.read()
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                raise OrbiError(f"Could not reach the router: {err}") from err
        raise OrbiAuthError("Router rejected the username or password")

    async def async_backup_config(self) -> dict:
        """Download the router's config backup. Returns {"data": bytes, "source": path} or {"hints": [...]}."""
        async with self._lock:
            html = await self._request("GET", PAGE_BACKUP)
            if "logged in from another device" in html:
                raise OrbiBusyError(
                    "Another device is signed in to the router admin page; sign out there and try again"
                )
            if "backup.cgi" not in html:
                raise OrbiBusyError(f"Router did not return {PAGE_BACKUP} (another admin may be signed in)")
            candidates: list[str] = []
            for m in re.finditer(r"""["']([^"'\s<>]+\.cfg)["']""", html):
                if m.group(1) not in candidates:
                    candidates.append(m.group(1))
            for m in re.finditer(r"""["'](NETGEAR_)["']\s*\+\s*["']?([A-Za-z0-9_-]+)["']?\s*\+\s*["'](\.cfg)["']""", html):
                c = m.group(1) + m.group(2) + m.group(3)
                if c not in candidates:
                    candidates.append(c)
            for c in ("NETGEAR_RBR750.cfg", "NETGEAR_Orbi.cfg"):
                if c not in candidates:
                    candidates.append(c)
            tried = []
            for path in candidates:
                status, ctype, body = await self._request_bytes(path)
                looks_html = body[:200].lstrip().lower().startswith((b"<", b"<!doctype"))
                tried.append({"path": path, "status": status, "type": ctype, "bytes": len(body)})
                if status == 200 and len(body) >= 1000 and not looks_html:
                    return {"data": body, "source": path, "tried": tried}
        hints = [
            html[max(0, m.start() - 200): m.end() + 200]
            for m in re.finditer(r"(?i)cfg|back ?up\(|click_bak|location\.href", html)
        ][:8]
        return {"tried": tried, "hints": hints}
