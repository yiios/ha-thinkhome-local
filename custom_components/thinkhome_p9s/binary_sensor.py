"""Binary sensor platform for ThinkHome P9S gateway, P9X-CL connectivity & security zones (0x31)."""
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
from .const import HW_TYPE_ENV_SENSOR, HW_TYPE_P9X_CL, HW_TYPE_SECURITY
from .entity import ThinkHomeEntity
from .protocol import SecurityZoneState


class DynamicReadOnlyTerminalManager:
    """Hot-adds connectivity entities (P9X-CL) and security sensor zones (family 0x31)."""

    def __init__(
        self,
        runtime: ThinkHomeRuntime,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        self._runtime = runtime
        self._async_add_entities = async_add_entities
        self._created: set[str] = set()
        self._sec_created: set[tuple[str, int]] = set()

    def sync_live_entities(self) -> list[BinarySensorEntity]:
        new_entities: list[BinarySensorEntity] = []
        st = self._runtime.client.state

        for tid, term in list(self._runtime.terminals.items()):
            if tid not in self._created and term.hw_type == HW_TYPE_P9X_CL:
                self._created.add(tid)
                new_entities.append(ThinkHomeReadOnlyTerminalStatus(self._runtime, tid))
            if term.hw_type == HW_TYPE_SECURITY and (tid, 1) not in self._sec_created:
                self._sec_created.add((tid, 1))
                new_entities.append(ThinkHomeSecurityZone(self._runtime, tid, 1))

        for tid, zone in list(st.security_zones.keys()):
            if (tid, zone) not in self._sec_created:
                self._sec_created.add((tid, zone))
                new_entities.append(ThinkHomeSecurityZone(self._runtime, tid, zone))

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


class ThinkHomeSecurityZone(ThinkHomeEntity, BinarySensorEntity):
    """Security / alarm or PIR motion binary sensor zone (family 0x31)."""

    def __init__(self, runtime: ThinkHomeRuntime, tid: str, zone: int) -> None:
        super().__init__(runtime, tid, f"sec_zone_{zone}")
        self._zone = zone
        term = runtime.terminals.get(tid)
        if term is not None and term.hw_type == HW_TYPE_ENV_SENSOR:
            self._attr_device_class = getattr(
                BinarySensorDeviceClass, "MOTION", BinarySensorDeviceClass.CONNECTIVITY
            )
            self._attr_name = "人体移动感应" if zone == 25 else f"人体移动感应 #{zone}"
        else:
            self._attr_device_class = getattr(
                BinarySensorDeviceClass, "SAFETY", BinarySensorDeviceClass.CONNECTIVITY
            )
            self._attr_name = f"安防防区 #{zone}"

    def _sec(self) -> SecurityZoneState | None:
        return self._client.state.security_zones.get((self._tid, self._zone))

    @property
    def is_on(self) -> bool | None:
        sec = self._sec()
        return sec.triggered if sec else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        sec = self._sec()
        return {
            "terminal_id": self._tid,
            "zone": self._zone,
            "armed": sec.armed if sec else None,
            "battery_pct": sec.battery_pct if sec else None,
        }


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
