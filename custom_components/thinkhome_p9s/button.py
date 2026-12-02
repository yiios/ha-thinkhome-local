"""Button platform for ThinkHome P9S gateway actions (e.g. manual wall-clock sync)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThinkHomeRuntime, get_runtime
from .entity import ThinkHomeEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = get_runtime(hass, entry)
    async_add_entities([ThinkHomeSyncTimeButton(runtime)])


class ThinkHomeSyncTimeButton(ThinkHomeEntity, ButtonEntity):
    """Push Home Assistant's local time to P9S & K8pro wall panels via CMD 0x08 sub 3."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, runtime: ThinkHomeRuntime) -> None:
        super().__init__(runtime, runtime.coord_id, "sync_time", is_gateway=True)
        self._attr_name = "同步面板时间"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self._client.state
        return {
            "coord_id": st.coord_id,
            "last_time_sync": st.last_time_sync_iso,
            "time_sync_count": st.time_sync_count,
            "gateway_time": st.gateway_time,
        }

    async def async_press(self) -> None:
        try:
            await self._client.async_sync_time()
        except (ConnectionError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"同步 P9S/K8pro 面板时间失败：{err}") from err
