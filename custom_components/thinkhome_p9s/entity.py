"""Shared base entity for live dynamically discovered ThinkHome Local devices."""
from __future__ import annotations

import logging
from typing import Callable

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThinkHomeRuntime
from .const import DOMAIN, HW_TYPE_CATALOG, HW_TYPE_P9S

_LOGGER = logging.getLogger(__name__)


def terminal_row(hass: HomeAssistant, domain: str, uid: str) -> er.RegistryEntry | None:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(domain, DOMAIN, uid)
    return registry.async_get(entity_id) if entity_id else None


def terminal_prefix(entry_id: str) -> str:
    """A new terminal is scoped even when its gateway is the only one online."""
    return f"{DOMAIN}_entry_{entry_id}_"


def terminal_unique_id(
    hass: HomeAssistant, entry_id: str, domain: str, tid: str, suffix: str
) -> str:
    """Keep a legacy registry row only for its recorded platform and owner."""
    registry = er.async_get(hass)
    key = f"{tid.lower()}_{suffix}"
    scoped = terminal_prefix(entry_id) + key
    if registry.async_get_entity_id(domain, DOMAIN, scoped):
        return scoped
    legacy = f"{DOMAIN}_{key}"
    row = terminal_row(hass, domain, legacy)
    return legacy if row and row.config_entry_id == entry_id else scoped


def _confirmed_split(hass: HomeAssistant, device: dr.DeviceEntry, tid: str) -> bool:
    """A split keeps its old device target even after its first registration."""
    lookup = getattr(dr.async_get(hass), "async_get_devices_for_composite_device_id", None)
    if not lookup:
        return False
    parts = lookup(device.composite_device_id)
    owners = set()
    for part in parts:
        entry = hass.config_entries.async_get_entry(part.config_entry_id)
        if (not entry or entry.domain != DOMAIN or part.config_subentry_id is not None
                or part.composite_device_id != device.composite_device_id
                or (DOMAIN, tid) not in part.identifiers):
            return False
        owners.add(part.config_entry_id)
    return len(owners) > 1 and any(part.id == device.id for part in parts)


def resolve_device(
    hass: HomeAssistant, entry_id: str, tid: str, *, gateway: bool = False,
    row: er.RegistryEntry | None = None,
) -> tuple[str | None, dr.DeviceEntry | None]:
    """Return the registration key and device. A missing key defers just this row."""
    registry = dr.async_get(hass)
    scoped = f"entry:{entry_id}:{tid}"
    lookup = getattr(registry, "async_get_device_by_identifier", None)

    def find(key):
        if lookup:
            return lookup((DOMAIN, key), entry_id)
        return registry.async_get_device(identifiers={(DOMAIN, key)})

    if gateway:
        for key in (scoped, tid):
            if device := find(key):
                if not lookup and device.config_entries != {entry_id}:
                    return scoped, None
                return key, device
        return tid, None

    # Core 2024.1 has no config subentries on entity registry rows.
    if row and (row.config_entry_id != entry_id or getattr(row, "config_subentry_id", None) is not None):
        return None, None
    target = find(scoped)
    if target:
        if lookup:
            if (target.config_entry_id != entry_id or target.config_subentry_id is not None
                    or target.composite_device_id):
                return None, None
        elif target.config_entries != {entry_id}:
            return None, None
        # Already independent. A disabled historical shell must not block this row.
        if row and row.device_id == target.id:
            return scoped, target

    child = getattr(registry, "async_get_child_device_by_identifier", None)
    if child and (child((DOMAIN, scoped), entry_id) or child((DOMAIN, tid), entry_id)):
        return None, None
    source = find(tid)
    if source and not lookup and entry_id not in source.config_entries:
        source = None  # An unrelated gateway owns the bare identifier.
    if row and (not source or row.device_id != source.id):
        return None, None
    if source:
        if lookup:
            if source.config_entry_id != entry_id or source.config_subentry_id is not None:
                return None, None
            shared = bool(source.composite_device_id)
            if shared and not _confirmed_split(hass, source, tid):
                return None, None
        else:
            shared = len(source.config_entries) > 1
        if not shared and (not target or (row and row.device_id == source.id)):
            return tid, source
        # Moving to an enabled device can clear device-derived disablement.
        # The same disabled source also protects newly discovered channels.
        if source.disabled:
            return None, None
    if row and row.disabled_by in (er.RegistryEntryDisabler.DEVICE, er.RegistryEntryDisabler.CONFIG_ENTRY):
        return None, None
    return scoped, target


def guarded_add_entities(
    hass: HomeAssistant, entry_id: str, domain: str, add: AddEntitiesCallback,
) -> AddEntitiesCallback:
    """Filter before Core assigns a device, including on older Core versions."""
    warned: set[str] = set()

    def submit(new_entities, update_before_add=False):
        accepted = []
        for entity in new_entities:
            if entity._is_gateway:
                accepted.append(entity)
                continue
            tid = entity._tid
            uid = terminal_unique_id(hass, entry_id, domain, tid, entity._unique_suffix)
            key, _ = resolve_device(hass, entry_id, tid, row=terminal_row(hass, domain, uid))
            if key is not None:
                accepted.append(entity)
            elif tid not in warned:
                warned.add(tid)
                _LOGGER.warning(
                    "Deferred %s registration for terminal ending %s. "
                    "Check device ownership and disabled state before reloading the entry",
                    domain, tid[-4:],
                )
        if not accepted:
            return
        if update_before_add:
            add(accepted, True)
        else:
            add(accepted)

    return submit


class ThinkHomeEntity(Entity):
    """Base push-updated entity bound to a ThinkHome P9S gateway or live sub-device."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        runtime: ThinkHomeRuntime,
        tid: str,
        unique_suffix: str,
        *,
        is_gateway: bool = False,
    ) -> None:
        self._runtime = runtime
        self._client = runtime.client
        self._tid = tid.upper()
        self._is_gateway = is_gateway
        self._unique_suffix = unique_suffix
        self._attr_unique_id = f"{DOMAIN}_{self._tid.lower()}_{unique_suffix}"
        self._resolved_id: str | None = None
        self._unsub: Callable[[], None] | None = None

    @property
    def unique_id(self) -> str:
        # Core supplies the platform before registration. Light and switch
        # can both use "ch1", so suffix alone cannot determine ownership.
        if self._resolved_id is not None:
            return self._resolved_id
        platform = getattr(self, "platform", None)
        if self._is_gateway or not platform or not platform.config_entry:
            return self._attr_unique_id
        self._resolved_id = terminal_unique_id(
            self.hass, platform.config_entry.entry_id, platform.domain, self._tid, self._unique_suffix
        )
        return self._resolved_id

    @property
    def available(self) -> bool:
        return self._client.state.connected

    @property
    def device_info(self) -> DeviceInfo:
        st = self._client.state
        identifier = self._runtime.coord_id if self._is_gateway else self._tid
        if getattr(self, "platform", None) and (entry := self.platform.config_entry):
            # Core schedules additions. Recheck the actual row at registration time.
            row = None if self._is_gateway else terminal_row(self.hass, self.platform.domain, self.unique_id)
            identifier, _ = resolve_device(
                self.hass, entry.entry_id, identifier, gateway=self._is_gateway, row=row
            )
            if identifier is None:
                raise HomeAssistantError("Terminal ownership or disabled state changed during registration")
        if self._is_gateway:
            suffix = self._runtime.coord_id[-4:]
            profile = HW_TYPE_CATALOG[HW_TYPE_P9S]
            return DeviceInfo(
                identifiers={(DOMAIN, identifier)},
                manufacturer="ThinkHome",
                name=f"{profile.display_name} ({suffix})",
                model=profile.model,
                sw_version=st.fw_version,
            )

        term = st.discovered_terminals.get(self._tid)
        bound = st.bound_terminals.get(self._tid, {})
        sw_version = bound.get("version") or (term.fw_version if term else None)
        info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            manufacturer="ThinkHome",
            name=term.default_device_name if term else f"ThinkHome {self._tid[-4:]}",
            model=term.model if term else "ThinkHome Device",
            sw_version=sw_version,
        )
        return info

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._unsub = self._client.add_listener(self._handle_state_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    def _handle_state_update(self) -> None:
        self.async_write_ha_state()
