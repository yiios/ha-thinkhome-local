"""Binary sensor platform for ThinkHome P9S gateway & read-only terminals (e.g. P9X-CL)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThinkHomeRuntime, get_runtime
from .const import HW_TYPE_P9X_CL
from .entity import ThinkHomeEntity


class DynamicReadOnlyTerminalManager:
    """Hot-adds read-only connectivity entities for P9X-CL (curtain host, 0x0084)."""

    def __init__(
        self,
        runtime: ThinkHomeRuntime,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        self._runtime = runtime
        self._async_add_entities = async_add_entities
        self._created: set[str] = set()

    def sync_live_entities(self) -> list[ThinkHomeReadOnlyTerminalStatus]:
        new_entities: list[ThinkHomeReadOnlyTerminalStatus] = []
        for tid, term in list(self._runtime.terminals.items()):
            if tid in self._created:
                continue
            if term.hw_type == HW_TYPE_P9X_CL:
                self._created.add(tid)
                new_entities.append(ThinkHomeReadOnlyTerminalStatus(self._runtime, tid))
        if new_entities:
            self._async_add_entities(new_entities)
        return new_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = get_runtime(hass, entry)
    async_add_entities([ThinkHomeGatewayConnectivity(runtime)])
    manager = DynamicReadOnlyTerminalManager(runtime, async_add_entities)
    unsub = runtime.client.add_listener(manager.sync_live_entities)
    entry.async_on_unload(unsub)
    manager.sync_live_entities()


class ThinkHomeReadOnlyTerminalStatus(ThinkHomeEntity, BinarySensorEntity):
    """Diagnostic connectivity sensor for P9X-CL curtain controller."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime: ThinkHomeRuntime, tid: str) -> None:
        super().__init__(runtime, tid, "online")
        self._attr_name = "在线状态"

    @property
    def is_on(self) -> bool:
        return self._client.state.connected and self._tid in self._client.state.bound_terminals

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self._client.state
        term = st.discovered_terminals.get(self._tid)
        bound = st.bound_terminals.get(self._tid, {})
        return {
            "terminal_id": self._tid,
            "hw_type": bound.get("hw_type"),
            "fw_version": bound.get("version") or (term.fw_version if term else None),
            "physical_num": bound.get("physical_num"),
            "write_allowed": self._runtime.write_allowed,
        }


class ThinkHomeGatewayConnectivity(ThinkHomeEntity, BinarySensorEntity):
    """Indicates whether P9S TCP 3030 session is connected and active."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime: ThinkHomeRuntime) -> None:
        super().__init__(runtime, runtime.coord_id, "gateway_ready", is_gateway=True)
        self._attr_name = "网关在线状态"

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return self._client.state.connected and self._client.state.ready

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self._client.state
        return {
            "host": self._client.host,
            "port": self._client.port,
            "ip_migrations": self._client.ip_migration_count,
            "coord_id": st.coord_id or self._runtime.coord_id,
            "host_tid": st.host_tid,
            "mac": st.mac,
            "fw_version": st.fw_version,
            "discovered_terminals": len(st.discovered_terminals),
            "bound_terminals": len(st.bound_terminals),
            "rx_frames": st.rx_frame_count,
            "rx_cmd90": st.rx_cmd90_count,
            "heartbeats": st.heartbeat_count,
        }
