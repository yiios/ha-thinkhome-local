"""Direct percentage sliders for the four P4DC dimmer channels."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThinkHomeRuntime, get_runtime
from .const import DOMAIN, HW_TYPE_P4DC
from .entity import ThinkHomeEntity, guarded_add_entities, resolve_device, terminal_row, terminal_unique_id

_MIGRATED = "p4dc_slider_migrated"


def _migrate_channel_entity(
    hass: HomeAssistant, entry_id: str, tid: str, domain: str, suffix: str,
) -> None:
    """Enable the old slider before registration, retire its light after registration."""
    uid = terminal_unique_id(hass, entry_id, domain, tid, suffix)
    row = terminal_row(hass, domain, uid)
    if row is None:
        return
    if domain == "number":
        if row.disabled_by not in (er.RegistryEntryDisabler.USER, er.RegistryEntryDisabler.INTEGRATION):
            return
        if row.options.get(DOMAIN, {}).get(_MIGRATED):
            return
        disabled_by = None
    elif domain == "light" and row.disabled_by is None:
        disabled_by = er.RegistryEntryDisabler.INTEGRATION
    else:
        return
    key, _ = resolve_device(hass, entry_id, tid, row=row)
    if key is not None:
        er.async_get(hass).async_update_entity(row.entity_id, disabled_by=disabled_by)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    runtime = get_runtime(hass, entry)
    async_add_entities = guarded_add_entities(hass, entry.entry_id, "number", async_add_entities)
    created: set[str] = set()

    def add_sliders() -> None:
        for tid, term in list(runtime.terminals.items()):
            if tid in created or term.hw_type != HW_TYPE_P4DC:
                continue
            created.add(tid)
            sliders = [P4DCBrightness(runtime, tid, ch) for ch in range(1, 5)]
            for slider in sliders:
                # Disabled numbers never reach async_added_to_hass.
                _migrate_channel_entity(hass, entry.entry_id, tid, "number", slider._unique_suffix)
            async_add_entities(sliders)

    entry.async_on_unload(runtime.client.add_listener(add_sliders))
    add_sliders()


class P4DCBrightness(ThinkHomeEntity, NumberEntity):
    """Expose the same reported brightness as the corresponding light."""

    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:brightness-6"

    def __init__(self, runtime: ThinkHomeRuntime, tid: str, channel: int) -> None:
        super().__init__(runtime, tid, f"brightness_pct_{channel}")
        self._channel = channel
        self._attr_name = f"亮度 CH{channel}"

    async def async_added_to_hass(self) -> None:
        """Retire the duplicate light only once its replacement is active."""
        await super().async_added_to_hass()
        slider = self.registry_entry
        if slider is None or not slider.config_entry_id:
            return
        options = slider.options.get(DOMAIN, {})
        if options.get(_MIGRATED):
            return
        _migrate_channel_entity(self.hass, slider.config_entry_id, self._tid, "light", f"dim_{self._channel}")
        # Mark new sliders too, so re-enabling a light survives future reloads.
        er.async_get(self.hass).async_update_entity_options(slider.entity_id, DOMAIN, {**options, _MIGRATED: True})

    @property
    def native_value(self) -> int | None:
        state = self._client.state.dimmers.get((self._tid, self._channel))
        return state.brightness if state else None

    async def async_set_native_value(self, value: float) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前为全局只读模式，未调整亮度")
        if not 0 <= value <= 100:
            raise HomeAssistantError("亮度应在 0% 到 100% 之间")
        try:
            await self._client.async_set_dimmer_brightness(
                self._tid, self._channel, round(value), wait_ack=False
            )
        except (ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"调节 {self._attr_name} 失败：{err}") from err
