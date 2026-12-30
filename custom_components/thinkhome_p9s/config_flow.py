"""Config flow and Options flow for ThinkHome Local (instant setup, live discovery)."""

from __future__ import annotations

import asyncio
from inspect import signature
from ipaddress import IPv4Address
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback

from . import commit_endpoint, gateway_discovery, gateway_entry_title, new_search, panel_flow
from .const import (
    CONF_AC_SCAN_ONCE,
    CONF_COORD_ID,
    CONF_EARLY_ACK,
    CONF_READ_ONLY,
    CONF_RESCAN_NOW,
    DEFAULT_PORT,
    DOMAIN,
)
from .socket_repair import Module, RepairError, backup, target


def _address_schema(host="", port=DEFAULT_PORT, *, assist=False):
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=host): str,
            vol.Required(CONF_PORT, default=port): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            **({vol.Optional("module_repair", default=False): bool} if assist else {}),
        }
    )


async def _can_guide(hass, host, port):
    """Only link to a literal address on an enabled home LAN. No HTTP requests."""
    if port != DEFAULT_PORT:
        return False
    service = gateway_discovery(hass)
    try:
        if str(IPv4Address(host)) != host:
            return False
        # Inspect adapter scope only, without starting a scan or a subscription.
        scope = await new_search(hass)
        return scope.allows(host) and not service.stopped and not service.busy(host, port)
    except (OSError, ValueError, RuntimeError):
        return False


async def _verify_address(hass, host, port):
    """Keep a refusal distinct from a timeout or a non-P9S listener."""
    if not host:
        return None, False
    try:
        gw = await gateway_discovery(hass).verify(host, port, manual=True, report_refusal=True)
    except ConnectionRefusedError:
        return None, True
    return gw, False


def _guide_form(flow, host, port, *, offer=False):
    return flow.async_show_form(
        step_id="assist" if offer else "connection",
        data_schema=_address_schema(host, port, assist=offer),
        description_placeholders={"host": host},
    )


class _ModuleRepair:
    """First-time setup only. A USR form cannot identify an existing coordinator."""

    _module_host = ""
    _pending = None
    _expiry = None
    _result_step = ""
    _restore_cloud = ""
    _retry_delays = (0, 1, 2)

    def _clear_module(self):
        if self._expiry:
            self._expiry.cancel()
            self._expiry = None
        self._pending = None

    def _module_allowed(self, host):
        # Check the same binding at display, login, confirmation and after backup.
        if not host or host != self._module_host or self._reason == "conflict":
            return False
        if self._expected_id and host != self._last_host:
            return False
        # Never treat an address seen earlier in this flow as a new, unidentified
        # module. Only the original, explicitly selected binding may continue.
        if self._history_incomplete or any(
            (address == host) != (cid == self._expected_id)
            for cid, address in self._observations
        ):
            return False
        service = gateway_discovery(self.hass)
        return not (
            self._removed or service.stopped or service.busy(host, DEFAULT_PORT)
            or self._expected_id in self._known()
            or any(e.data.get(CONF_HOST) == host for e in self.hass.config_entries.async_entries(DOMAIN))
        )

    async def _check_refusal(self, host):
        if not self._module_allowed(host) or not await _can_guide(self.hass, host, DEFAULT_PORT):
            raise RepairError("module_changed")
        gw, refused = await _verify_address(self.hass, host, DEFAULT_PORT)
        if not self._module_allowed(host):
            raise RepairError("module_changed")
        if not refused and not gw:
            raise RepairError("not_refused")
        return gw

    async def _complete_direct(self, gw):
        return await self.async_step_manual(
            {CONF_HOST: gw.host, CONF_PORT: gw.port}, verified=gw
        )

    async def async_step_connection(self, user_input=None):
        return await self.async_step_manual(user_input)

    async def async_step_assist(self, user_input=None):
        if user_input and user_input.get("module_repair"):
            if (user_input[CONF_HOST].strip(), user_input[CONF_PORT]) == (self._module_host, DEFAULT_PORT):
                return await self.async_step_module()
        return await self.async_step_manual(user_input)

    async def async_step_module(self, user_input=None):
        self._clear_module()
        host = self._module_host
        if not host or not self._module_allowed(host):
            return self.async_abort(reason="module_changed")
        errors = {}
        if user_input is not None:
            if user_input.get("confirm_host", "").strip() != host:
                errors["base"] = "confirm_host"
            else:
                try:
                    if gw := await self._check_refusal(host):
                        return await self._complete_direct(gw)
                    module = Module(host, user_input["username"], user_input["password"])
                    before = await module.read()
                    if not self._module_allowed(host):
                        raise RepairError("module_changed")
                    target(before)
                except RepairError as exc:
                    if str(exc) == "already_server":
                        self._result_step = "module_ready"
                        return await self._recheck_module()
                    if str(exc) == "credentials":
                        return self._login_form(host, {"base": "credentials"})
                    return self.async_abort(reason=str(exc))
                loop = asyncio.get_running_loop()
                self._pending = (module, before, loop.time() + 120)
                self._expiry = loop.call_later(120, self._clear_module)
                return await self.async_step_module_confirm()
        return self._login_form(host, errors)

    def _login_form(self, host, errors):
        from homeassistant.helpers.selector import TextSelector, TextSelectorType

        # Only prefill addresses submitted manually. Announced IPs need independent confirmation.
        confirm = (vol.Required("confirm_host") if host == self._last_host
                   else vol.Required("confirm_host", default=host))
        return self.async_show_form(
            step_id="module", errors=errors, description_placeholders={"host": host},
            data_schema=vol.Schema({
                confirm: str,
                vol.Required("username"): str,
                vol.Required("password"): TextSelector({"type": TextSelectorType.PASSWORD}),
            }),
        )

    async def async_step_module_confirm(self, user_input=None):
        if not self._pending:
            return self.async_abort(reason="expired")
        module, before, deadline = self._pending
        host = module.host
        if user_input is None or user_input.get("apply") is not True:
            return self.async_show_form(
                step_id="module_confirm",
                data_schema=vol.Schema({vol.Required("apply", default=False): bool}),
                errors={} if user_input is None else {"base": "confirm_apply"},
                description_placeholders={
                    "host": host, "cloud": before["net_ip"], "b_host": before["netb_ip"],
                    "b_port": before["netb_port"], "b_protocol": before["netb_protocol"],
                },
            )
        self._clear_module()
        active = self.hass.data.setdefault(f"{DOMAIN}_module_writes", set())
        if host in active:
            return self.async_abort(reason="module_changed")
        active.add(host)
        try:
            if gw := await self._check_refusal(host):
                return await self._complete_direct(gw)
            if asyncio.get_running_loop().time() >= deadline:
                raise RepairError("module_changed")
            if await module.read() != before or not self._module_allowed(host):
                raise RepairError("module_changed")
            await backup(self.hass, host, before)
            if not self._module_allowed(host) or asyncio.get_running_loop().time() >= deadline:
                raise RepairError("module_changed")
            self._restore_cloud = before["net_ip"]
            await module.apply(before)
        except RepairError as exc:
            if str(exc) != "uncertain":
                return self.async_abort(reason=str(exc))
            self._result_step = "module_uncertain"
            return self._module_result()
        finally:
            active.discard(host)
        self._result_step = "module_result"
        return await self._recheck_module()

    def _module_result(self):
        placeholders = {"host": self._module_host}
        if self._result_step != "module_ready":
            placeholders["cloud"] = self._restore_cloud
        return self.async_show_form(
            step_id=self._result_step, data_schema=vol.Schema({}),
            description_placeholders=placeholders,
        )

    async def _recheck_module(self):
        """Allow a short listener startup delay. Never resubmit or log in here."""
        host = self._module_host
        for delay in self._retry_delays:
            if delay:
                await asyncio.sleep(delay)
            if self._removed or gateway_discovery(self.hass).stopped:
                return self.async_abort(reason="expired")
            if not self._module_allowed(host):
                return self.async_abort(reason="already_configured")
            gw, refused = await _verify_address(self.hass, host, DEFAULT_PORT)
            if self._removed or gateway_discovery(self.hass).stopped:
                return self.async_abort(reason="expired")
            if not self._module_allowed(host):
                return self.async_abort(reason="already_configured")
            if gw:
                return await self._complete_direct(gw)
            if not refused:
                break
        return self._module_result()

    async def async_step_module_result(self, user_input=None):
        return await self._recheck_module()

    async_step_module_uncertain = async_step_module_result
    async_step_module_ready = async_step_module_result


class ThinkHomeP9SConfigFlow(_ModuleRepair, config_entries.ConfigFlow, domain=DOMAIN):
    """One discovery operation per flow. Only a foreground step can add an entry."""

    VERSION = 3

    def __init__(self) -> None:
        self._search = None
        self._progress = None
        self._scan = None
        self._timer = None
        self._removed = False
        self._reason = "not_found"
        self._choices = {}
        self._expected_id = None
        self._last_host = ""
        self._observations: set[tuple[str, str]] = set()
        self._history_incomplete = False
        self._waiting = False
        self._tracks_progress = "progress_task" in signature(self.async_show_progress).parameters

    @callback
    def async_remove(self):
        self._removed = True
        self._clear_module()
        self._finish()

    def _finish(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._search:
            self._search.close()
            # The shared UDP cache can disappear on close. Keep the veto across
            # manual address edits and retries, independently of discovery TTL.
            self._history_incomplete |= self._search.incomplete_history or bool(self._search.changed)
            if not self._history_incomplete:
                self._observations.update(self._search.observed)
                self._observations.update((g.coord_id, g.host) for g in self._search.verified.values())
                if len(self._observations) > 128:
                    self._observations.clear()
                    self._history_incomplete = True
        for task in (self._scan, self._progress):
            if task and not task.done():
                task.cancel()

    def _known(self):
        return {
            str(e.data.get(CONF_COORD_ID) or e.unique_id or "").upper()
            for e in self.hass.config_entries.async_entries(DOMAIN)
        }

    def _new(self):
        known = self._known()
        return {(c, h) for c, h in self._search.evidence() if c not in known}

    def _valid(self):
        s = self._search
        return (
            not self._removed and not s.closed and not s.service.stopped and s.service.clock() < s.start + 300
        )

    async def _watch(self):
        s = self._search
        while self._valid():
            s.change.clear()
            if self._new() or s.service.overflow:
                return
            await s.change.wait()

    def _show(self, action):
        # HA 2024.1 requires explicit notification. Later releases track the task.
        args = {"step_id": "user", "progress_action": action}
        if self._tracks_progress:
            return self.async_show_progress(**args, progress_task=self._progress)
        return self.async_show_progress(**args)

    def _task(self, coro):
        task = self.hass.async_create_task(coro)
        if not self._tracks_progress:

            def ready(done):
                if not self._removed and not done.cancelled() and done is self._progress:
                    self.hass.async_create_task(self.hass.config_entries.flow.async_configure(self.flow_id))

            task.add_done_callback(ready)
        return task

    async def _first_stage(self):
        await asyncio.wait([self._scan], timeout=10)

    async def async_step_user(self, user_input=None):
        if not self._search:
            try:
                self._search = await new_search(self.hass)
            except (OSError, ValueError, RuntimeError):
                self._reason = "unavailable"
                return self._fallback()
            if self._removed:
                return self.async_abort(reason="expired")
            self._timer = asyncio.get_running_loop().call_later(300, self._search.close)
            self._scan = self._task(self._search.scan())
            self._progress = self._task(self._first_stage())
            return self._show("searching")

        s = self._search
        if self._progress.done():
            if self._progress.cancelled() or self._progress.exception():
                self._reason = "unavailable"
                return self.async_show_progress_done(next_step_id="result")
            if not self._scan.done():
                self._progress = self._scan
            elif self._scan.cancelled() or self._scan.exception():
                self._reason = "unavailable"
                return self.async_show_progress_done(next_step_id="result")
            elif self._valid() and s.listening and not self._new() and not s.service.overflow:
                self._reason = "configured" if self._known() else "not_found"
                if not self._waiting:
                    return self.async_show_progress_done(next_step_id="address")
                self._progress = self._task(self._watch())
            else:
                if not s.listening and not s.closed:
                    self._reason = "unavailable"
                return self.async_show_progress_done(next_step_id="result")
        if not self._scan.done():
            return self._show("checking" if s.listening else "direct")
        return self._show("waiting_known" if self._known() else "waiting")

    async def async_step_address(self, user_input=None):
        """Offer direct entry after the scan, retaining announcements and the original deadline."""
        if user_input and (host := user_input.get(CONF_HOST, "").strip()):
            # An announcement may have arrived while the user was entering the IP.
            if self._valid():
                for cid, address in self._search.candidates:
                    if address == host:
                        if self._search.conflict(cid, host):
                            self._reason = "conflict"
                            return self._fallback()
                        self._expected_id, self._last_host = cid, host
                        break
            return await self.async_step_manual({CONF_HOST: host, CONF_PORT: user_input.get(CONF_PORT, DEFAULT_PORT)})
        if not self._valid() or self._new() or self._search.service.overflow:
            return await self.async_step_result()
        if user_input is not None:
            self._waiting = True
            return await self.async_step_user()
        return self.async_show_form(
            step_id="address",
            data_schema=vol.Schema({
                vol.Optional(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            }),
        )

    def _fallback(self):
        self._finish()
        return self.async_show_menu(step_id=self._reason, menu_options=["retry", "manual"])

    async def async_step_not_found(self, user_input=None):
        return self._fallback()

    async_step_configured = async_step_not_found
    async_step_unavailable = async_step_not_found
    async_step_conflict = async_step_not_found

    async def async_step_announced(self, user_input=None, *, refused=False):
        self._finish()
        self._search = None
        self._module_host = self._last_host if refused else ""
        menu = ["recheck"]
        if self._module_allowed(self._last_host):
            menu.append("module")
        return self.async_show_menu(
            step_id="announced",
            menu_options=[*menu, "retry", "manual"],
            description_placeholders={"host": self._last_host, "suffix": self._expected_id[-6:]},
        )

    async def async_step_recheck(self, user_input=None):
        return await self.async_step_manual({CONF_HOST: self._last_host, CONF_PORT: DEFAULT_PORT})

    async def async_step_retry(self, user_input=None):
        self._clear_module()
        self._module_host = ""
        self._finish()
        self._search = None
        self._waiting = False
        self._reason = "not_found"
        self._expected_id = None
        self._last_host = ""
        return await self.async_step_user()

    async def async_step_result(self, user_input=None):
        s = self._search
        if not self._valid() or not (targets := self._new()):
            return self._fallback()
        if any(s.conflict(c, h) for c, h in targets):
            try:
                async with asyncio.timeout(max(0, s.start + 300 - s.service.clock())):
                    await s.recheck_conflicts()
            except TimeoutError:
                pass
            self._reason = "conflict"
            return self._fallback()
        if len(targets) > 1 or not s.complete or s.service.overflow:
            return await self.async_step_select_gateway()
        return await self._choose(*next(iter(targets)), auto=True)

    async def async_step_select_gateway(self, user_input=None):
        if not self._valid():
            return self._fallback()
        if user_input and (selected := self._choices.get(user_input[CONF_HOST])):
            return await self._choose(*selected, auto=False)
        self._choices = {h: (c, h) for c, h in sorted(self._new())}
        if not self._choices:
            return self._fallback()
        choices = {h: f"{h} · {c[-6:]}" for c, h in self._choices.values()}
        return self.async_show_form(
            step_id="select_gateway", data_schema=vol.Schema({vol.Required(CONF_HOST): vol.In(choices)})
        )

    async def _choose(self, cid, host, *, auto):
        s = self._search
        if s.conflict(cid, host):
            self._reason = "conflict"
            return self._fallback()
        refused = False
        gw = s.verified.get(host)
        if not gw or gw.checked_at is None or s.service.clock() - gw.checked_at > 45:
            try:
                async with asyncio.timeout(max(0, s.start + 300 - s.service.clock())):
                    gw = await s.check(host, report_refusal=True)
            except ConnectionRefusedError:
                gw, refused = None, True
            except TimeoutError:
                gw = None
        if not self._valid():
            return self._fallback()
        if s.conflict(cid, host) or (gw and not gw.matches(cid, s.port)):
            self._reason = "conflict"
            return self._fallback()
        if not gw:
            if s.service.busy(host, s.port) or cid in self._known():
                self._finish()
                return self.async_abort(reason="already_configured")
            if (cid, host) not in s.candidates or s.port != DEFAULT_PORT or s.service.overflow:
                return self._fallback()
            self._expected_id, self._last_host = cid, host
            return await self.async_step_announced(refused=refused)
        return await self._save(gw, auto=auto)

    async def async_step_manual(self, user_input=None, *, verified=None):
        self._clear_module()
        self._module_host = ""
        self._finish()
        self._search = None
        errors = {}
        host, port = self._last_host, DEFAULT_PORT
        if user_input:
            host, port = user_input[CONF_HOST].strip(), int(user_input[CONF_PORT])
            service = gateway_discovery(self.hass)
            if self._removed or service.stopped:
                return self.async_abort(reason="expired")
            if service.busy(host, port) or self._expected_id in self._known():
                return self.async_abort(reason="already_configured")
            gw, refused = (verified, False) if verified else await _verify_address(self.hass, host, port)
            if self._removed or service.stopped:
                return self.async_abort(reason="expired")
            if gw:
                if self._expected_id and not gw.matches(self._expected_id, port):
                    self._reason = "conflict"
                    return self._fallback()
                return await self._save(gw, auto=False)
            if await _can_guide(self.hass, host, port):
                if self._removed:
                    return self.async_abort(reason="expired")
                if self._expected_id and host == self._last_host:
                    return await self.async_step_announced(refused=refused)
                if refused and not self._expected_id:
                    self._module_host = host
                return _guide_form(self, host, port, offer=self._module_allowed(host))
            errors["base"] = "cannot_connect"
        return self.async_show_form(step_id="manual", data_schema=_address_schema(host, port), errors=errors)

    async def _save(self, gw, *, auto):
        cid, host, port = gw.coord_id, gw.host, gw.port
        await self.async_set_unique_id(cid)
        self._abort_if_unique_id_configured()
        if self._removed or gateway_discovery(self.hass).stopped:
            return self.async_abort(reason="expired")
        if cid in self._known() or gateway_discovery(self.hass).busy(host, port):
            return self.async_abort(reason="already_configured")
        s = self._search
        if s:
            if not self._valid() or s.verified.get(host) != gw:
                return self._fallback()
            if s.conflict(cid, host):
                self._reason = "conflict"
                return self._fallback()
            if auto and (not s.complete or s.service.overflow or self._new() != {(cid, host)}):
                await self.async_set_unique_id(None)
                return await self.async_step_select_gateway()
        self._finish()
        return self.async_create_entry(
            title=gateway_entry_title(host, cid),
            data={CONF_HOST: host, CONF_PORT: port, CONF_COORD_ID: cid},
            options={CONF_READ_ONLY: False, CONF_RESCAN_NOW: False},
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> ThinkHomeP9SOptionsFlow:
        return ThinkHomeP9SOptionsFlow(config_entry)


class ThinkHomeP9SOptionsFlow(panel_flow.PanelFlow, config_entries.OptionsFlow):
    """Runtime options: optional global read-only switch and on-demand live RS-485 re-scan."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry
        self._removed = False
        self._init_seen = False

    @callback
    def async_remove(self):
        self._removed = True
        self._editor = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        # Only the initial request may select a device. A GET reopens the
        # current form and must never redirect an existing options flow.
        if not self._init_seen:
            self._init_seen = True
            if user_input is None and getattr(self, "hass", None) is not None:
                query = getattr(panel_flow._current_request(), "query", {})
                ids = [value for key, value in query.items() if key == "thinkhome_panel"]
                if ids:
                    if len(ids) != 1 or not isinstance(ids[0], str) or not ids[0] or ids[0] != ids[0].strip():
                        return self.async_abort(reason="panel_changed")
                    return await self.async_step_panel(device_id=ids[0])
        if user_input is not None:
            if user_input.get("panel"):
                return await self.async_step_panel()
            if user_input.get("repair"):
                return await self.async_step_repair()
            return self.async_create_entry(
                title="", data={
                    **self._entry.options,
                    **{key: user_input[key] for key in (
                        CONF_READ_ONLY, CONF_RESCAN_NOW, CONF_AC_SCAN_ONCE, CONF_EARLY_ACK
                    ) if key in user_input},
                }
            )

        opts = self._entry.options
        schema = vol.Schema(
            {
                vol.Optional("panel", default=False): bool,
                vol.Optional(
                    CONF_READ_ONLY,
                    default=bool(opts.get(CONF_READ_ONLY, False)),
                ): bool,
                vol.Optional(
                    CONF_RESCAN_NOW,
                    default=False,
                ): bool,
                vol.Optional(
                    CONF_EARLY_ACK,
                    default=opts.get(CONF_EARLY_ACK, True) is True,
                ): bool,
                vol.Optional(CONF_AC_SCAN_ONCE, default=False): bool,
                vol.Optional("repair", default=False): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_repair(self, user_input=None):
        """Only rebind after a matching handshake. Even the old IP can be reassigned."""
        entry = self._entry
        old = (entry.data[CONF_HOST], entry.data.get(CONF_PORT, DEFAULT_PORT))
        runtime = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if runtime and runtime.client.state.connected:
            return self.async_abort(reason="online")
        errors = {}
        host, port = old
        if user_input:
            host, port = user_input[CONF_HOST].strip(), int(user_input[CONF_PORT])
            gw, _ = await _verify_address(self.hass, host, port)
            if self._removed:
                return self.async_abort(reason="expired")
            if not gw:
                if await _can_guide(self.hass, host, port):
                    if self._removed:
                        return self.async_abort(reason="expired")
                    return _guide_form(self, host, port)
                errors["base"] = "cannot_connect"
            elif gw.coord_id != str(entry.data.get(CONF_COORD_ID, "")).upper():
                errors["base"] = "wrong_gateway"
            elif not commit_endpoint(self.hass, entry, runtime, old, gw, repair=True):
                errors["base"] = "changed"
            else:
                return self.async_create_entry(title="", data=dict(entry.options))
        return self.async_show_form(step_id="repair", data_schema=_address_schema(host, port), errors=errors)

    async_step_connection = async_step_repair
