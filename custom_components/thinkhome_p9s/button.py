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
    added = False

    def add_ac_button() -> None:
        nonlocal added
        if not added and runtime.client.ac_refresh_targets:
            added = True
            async_add_entities([ThinkHomeRediscoverACButton(runtime)])

    entry.async_on_unload(runtime.client.add_listener(add_ac_button))
    add_ac_button()


class ThinkHomeRediscoverACButton(ThinkHomeEntity, ButtonEntity):
    """Request new status from this gateway's live AC terminals."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:air-conditioner"

    def __init__(self, runtime: ThinkHomeRuntime) -> None:
        super().__init__(runtime, runtime.coord_id, "rediscover_ac", is_gateway=True)
        self._attr_name = "重新发现空调分区"

    @property
    def available(self) -> bool:
        scan = self._client.ac_scan
        return bool(self._client.state.ready and self._client.ac_refresh_targets
                    and not (scan and scan.status == "running"))

    async def async_press(self) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前为全局只读模式，未发送重新发现请求")
        try:
            await self._client.async_rediscover_ac()
        except (OSError, ValueError) as err:
            raise HomeAssistantError(str(err) or "网关未响应，重新发现中断") from err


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
            **st.clock_diagnostics(),
        }

    async def async_press(self) -> None:
        try:
            await self._client.async_sync_time(source="button")
        except (OSError, ValueError) as err:
            raise HomeAssistantError(f"发送 P9S 校时指令失败：{err}") from err
