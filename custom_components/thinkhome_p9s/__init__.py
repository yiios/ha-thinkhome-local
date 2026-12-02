"""ThinkHome P9S Local Home Assistant integration (v0.5.0 universal full-family edition)."""
from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .client import P9SClient
from .const import (
    CONF_COORD_ID,
    CONF_READ_ONLY,
    CONF_RESCAN_NOW,
    DEFAULT_PORT,
    DOMAIN,
    DiscoveredTerminal,
    FAM_CURTAIN,
    FAM_KEYPAD_10,
    PLATFORMS,
)
from .protocol import SEC_CFG_OP_B2

_LOGGER = logging.getLogger(__name__)

_SERVICES_REGISTERED_KEY = "_services_registered"


@dataclass
class ThinkHomeRuntime:
    client: P9SClient
    coord_id: str
    read_only: bool = False

    @property
    def terminals(self) -> dict[str, DiscoveredTerminal]:
        """Live terminals discovered dynamically from P9S (never statically locked)."""
        return self.client.state.discovered_terminals

    @property
    def write_allowed(self) -> bool:
        return not self.read_only


def _resolve_runtime_for_tid(hass: HomeAssistant, tid: str) -> ThinkHomeRuntime:
    entries: dict[str, Any] = hass.data.get(DOMAIN, {})
    runtimes = [v for k, v in entries.items() if isinstance(v, ThinkHomeRuntime)]
    if not runtimes:
        raise HomeAssistantError("未找到运行中的 ThinkHome P9S 网关实例。")
    tid_up = tid.replace(" ", "").replace(":", "").replace("-", "").upper()
    for rt in runtimes:
        if tid_up in rt.terminals:
            return rt
    return runtimes[0]


def _ensure_services_registered(hass: HomeAssistant) -> None:
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(_SERVICES_REGISTERED_KEY) or not hasattr(hass, "services"):
        return
    domain_data[_SERVICES_REGISTERED_KEY] = True

    async def _handle_send_raw(call: Any) -> None:
        d = call.data
        tid = str(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止下发原始写指令。")
        await rt.client.async_send_raw(
            tid,
            int(d["family"]),
            int(d.get("route", 1)),
            sel=int(d.get("sel", 0x10)),
            d18=int(d.get("d18", 0)),
            d19=int(d.get("d19", 0)),
            d20=int(d.get("d20", 0)),
            d21=int(d.get("d21", 0)),
        )

    async def _handle_trigger_scene(call: Any) -> None:
        d = call.data
        tid = str(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止触发面板场景。")
        await rt.client.async_trigger_keypad_scene(
            tid,
            int(d.get("family", FAM_KEYPAD_10)),
            int(d.get("channel", 1)),
            int(d.get("op", 1)),
            int(d.get("param", 0)),
        )

    async def _handle_security_arm(call: Any) -> None:
        d = call.data
        tid = str(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止修改安防布撤防。")
        await rt.client.async_set_security_cfg(
            tid,
            int(d.get("zone", 1)),
            1 if bool(d["armed"]) else 0,
            op=SEC_CFG_OP_B2,
        )

    async def _handle_query_device(call: Any) -> None:
        d = call.data
        tid = str(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        await rt.client.async_query_device(
            tid,
            int(d.get("family", FAM_CURTAIN)),
            int(d.get("route", 1)),
            int(d.get("op", 0)),
        )

    hass.services.async_register(DOMAIN, "send_raw_command", _handle_send_raw)
    hass.services.async_register(DOMAIN, "trigger_keypad_scene", _handle_trigger_scene)
    hass.services.async_register(DOMAIN, "set_security_arm", _handle_security_arm)
    hass.services.async_register(DOMAIN, "query_device", _handle_query_device)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ThinkHome P9S Local with live dynamic device discovery from P9S."""
    host: str = entry.data[CONF_HOST]
    port: int = int(entry.data.get(CONF_PORT, DEFAULT_PORT))
    coord_id: str = str(entry.data.get(CONF_COORD_ID) or "").upper()
    read_only: bool = bool(entry.options.get(CONF_READ_ONLY, False))

    def _on_host_changed(new_host: str) -> None:
        if entry.data.get(CONF_HOST) != new_host:
            _LOGGER.info(
                "Persisting updated DHCP IP for ThinkHome P9S (%s): %s -> %s",
                coord_id,
                entry.data.get(CONF_HOST),
                new_host,
            )
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_HOST: new_host},
                title=(
                    f"ThinkHome P9S ({new_host} · {coord_id[-4:]})"
                    if coord_id
                    else f"ThinkHome P9S ({new_host})"
                ),
            )

    client = P9SClient(
        host=host,
        port=port,
        expected_coord_id=coord_id or None,
        on_host_changed=_on_host_changed,
    )
    if coord_id:
        client.state.coord_id = coord_id
    await client.start()

    runtime = ThinkHomeRuntime(
        client=client,
        coord_id=coord_id or host,
        read_only=read_only,
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime
    _ensure_services_registered(hass)

    async def _on_hass_stop(_event: Event) -> None:
        await client.stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_hass_stop)
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply runtime options live, or trigger an immediate fresh P9S RS-485 sweep."""
    runtime: ThinkHomeRuntime | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        return

    runtime.read_only = bool(entry.options.get(CONF_READ_ONLY, False))
    if entry.options.get(CONF_RESCAN_NOW, False):
        _LOGGER.info("Triggering immediate live P9S RS-485 re-scan for %s", runtime.client.host)
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_RESCAN_NOW: False},
        )
        await runtime.client.async_trigger_rescan()
    runtime.client._notify()  # noqa: SLF001


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a ThinkHome P9S config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    runtime: ThinkHomeRuntime | None = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if runtime is not None:
        await runtime.client.stop()
    return unload_ok


def get_runtime(hass: HomeAssistant, entry: ConfigEntry) -> ThinkHomeRuntime:
    """Helper to fetch runtime container for a config entry."""
    return hass.data[DOMAIN][entry.entry_id]
