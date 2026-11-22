"""Live dynamic Light platform for ThinkHome P8C & multi-channel lighting controllers.

Never locks a static device list: entities are created dynamically on the fly
whenever P9S reports a P8C (0x000B) via CMD 0x07 sub5, or when an unknown hardware
type emits multi-channel CMD 0x90 family 0x11 states. All channels are writable by default.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThinkHomeRuntime, get_runtime
from .const import HW_TYPE_P8C, HW_TYPE_P9C
from .entity import ThinkHomeEntity


class DynamicLightManager:
    """Hot-adds light entities in real time as P9S discovers lighting controllers."""

    def __init__(
        self,
        runtime: ThinkHomeRuntime,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        self._runtime = runtime
        self._async_add_entities = async_add_entities
        self._created: set[tuple[str, int]] = set()

    def sync_live_entities(self) -> list[ThinkHomeLight]:
        new_entities: list[ThinkHomeLight] = []
        for tid, term in list(self._runtime.terminals.items()):
            if term.hw_type == HW_TYPE_P8C:
                for ch in range(1, 9):
                    key = (tid, ch)
                    if key not in self._created:
                        self._created.add(key)
                        new_entities.append(ThinkHomeLight(self._runtime, tid, ch))
            elif term.hw_type not in (HW_TYPE_P9C,) and len(term.switch_channels) > 1:
                # Protocol-capability fallback for unfamiliar multi-channel relay modules
                for ch in sorted(term.switch_channels):
                    key = (tid, ch)
                    if key not in self._created:
                        self._created.add(key)
                        new_entities.append(ThinkHomeLight(self._runtime, tid, ch))
        if new_entities:
            self._async_add_entities(new_entities)
        return new_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = get_runtime(hass, entry)
    manager = DynamicLightManager(runtime, async_add_entities)
    unsub = runtime.client.add_listener(manager.sync_live_entities)
    entry.async_on_unload(unsub)
    manager.sync_live_entities()


class ThinkHomeLight(ThinkHomeEntity, LightEntity):
    """Single-channel ON/OFF light controlled via P9S CMD 0x10 / verified by CMD 0x90."""

    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}

    def __init__(self, runtime: ThinkHomeRuntime, tid: str, channel: int) -> None:
        super().__init__(runtime, tid, f"ch{channel}")
        self._channel = channel
        self._attr_name = f"灯控 CH{channel}"

    @property
    def is_on(self) -> bool | None:
        return self._client.state.switches.get((self._tid, self._channel))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        term = self._client.state.discovered_terminals.get(self._tid)
        return {
            "terminal_id": self._tid,
            "channel": self._channel,
            "physical_num": term.physical_num if term else None,
            "write_allowed": self._runtime.write_allowed,
        }

    async def _async_set_state(self, on: bool) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        try:
            await self._client.async_set_switch(
                self._tid,
                self._channel,
                on,
                wait_ack=True,
                timeout=3.5,
            )
        except (ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"控制 {self._attr_name} 失败：{err}") from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_state(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_state(False)
