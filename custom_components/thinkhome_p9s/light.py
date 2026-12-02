"""Live dynamic Light platform for ThinkHome P8C, Dimmer/CCT (0x12), and RGBW (0x19) lights.

100% backward compatible with v0.4.3 unique_ids (`ch{n}` for 0x11 lights),
while hot-adding Dimmer/CCT (`dim_{n}`) and RGBW (`rgbw_{route}`) entities dynamically.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThinkHomeRuntime, get_runtime
from .const import (
    BREAKER_HW_TYPES,
    DIMMER_HW_TYPES,
    HW_TYPE_DIMMER_4CH,
    HW_TYPE_DIMMER_8CH,
    HW_TYPE_DIMMER_CCT,
    HW_TYPE_P8C,
    HW_TYPE_RELAY_8CH_A,
    HW_TYPE_RGBW_2CH,
)
from .entity import ThinkHomeEntity
from .protocol import DimmerState, RGBWState


class DynamicLightManager:
    """Hot-adds relay lights, dimmers/CCT, and RGBW lights as P9S discovers them."""

    def __init__(
        self,
        runtime: ThinkHomeRuntime,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        self._runtime = runtime
        self._async_add_entities = async_add_entities
        self._created: set[tuple[str, int]] = set()
        self._dimmer_created: set[tuple[str, int]] = set()
        self._rgbw_created: set[tuple[str, int]] = set()

    def sync_live_entities(self) -> list[LightEntity]:
        new_entities: list[LightEntity] = []
        st = self._runtime.client.state

        for tid, term in list(self._runtime.terminals.items()):
            # 1. Relay / ON-OFF lights (0x11)
            if term.hw_type in (HW_TYPE_P8C, HW_TYPE_RELAY_8CH_A):
                for ch in range(1, 9):
                    key = (tid, ch)
                    if key not in self._created:
                        self._created.add(key)
                        new_entities.append(ThinkHomeLight(self._runtime, tid, ch))
            elif term.hw_type not in BREAKER_HW_TYPES and len(term.switch_channels) > 1:
                for ch in sorted(term.switch_channels):
                    key = (tid, ch)
                    if key not in self._created:
                        self._created.add(key)
                        new_entities.append(ThinkHomeLight(self._runtime, tid, ch))

            # 2. Seed known dimmer hardware channels (0x12)
            if term.hw_type == HW_TYPE_DIMMER_4CH:
                for ch in range(1, 5):
                    if (tid, ch) not in self._dimmer_created:
                        self._dimmer_created.add((tid, ch))
                        new_entities.append(ThinkHomeDimmerLight(self._runtime, tid, ch, supports_cct=False))
            elif term.hw_type == HW_TYPE_DIMMER_8CH:
                for ch in range(1, 9):
                    if (tid, ch) not in self._dimmer_created:
                        self._dimmer_created.add((tid, ch))
                        new_entities.append(ThinkHomeDimmerLight(self._runtime, tid, ch, supports_cct=False))
            elif term.hw_type == HW_TYPE_DIMMER_CCT:
                for ch in (1, 2):
                    if (tid, ch) not in self._dimmer_created:
                        self._dimmer_created.add((tid, ch))
                        new_entities.append(ThinkHomeDimmerLight(self._runtime, tid, ch, supports_cct=True))

            # 3. Seed known RGBW hardware routes (0x19 / 0x000D)
            if term.hw_type == HW_TYPE_RGBW_2CH:
                for rt in (1, 2):
                    if (tid, rt) not in self._rgbw_created:
                        self._rgbw_created.add((tid, rt))
                        new_entities.append(ThinkHomeRGBWLight(self._runtime, tid, rt))

        # Live-reported 0x12 dimmers (DALI / unknown hw_type)
        for (tid, ch), dm in list(st.dimmers.items()):
            if (tid, ch) not in self._dimmer_created:
                self._dimmer_created.add((tid, ch))
                term = self._runtime.terminals.get(tid)
                supports_cct = dm.cct_kelvin is not None or (
                    term is not None and term.hw_type in DIMMER_HW_TYPES
                )
                new_entities.append(ThinkHomeDimmerLight(self._runtime, tid, ch, supports_cct=supports_cct))

        # Live-reported 0x19 RGBW lights
        for tid, rt in list(st.rgbws.keys()):
            if (tid, rt) not in self._rgbw_created:
                self._rgbw_created.add((tid, rt))
                new_entities.append(ThinkHomeRGBWLight(self._runtime, tid, rt))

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


class ThinkHomeDimmerLight(ThinkHomeEntity, LightEntity):
    """Dimmable / CCT / DALI light (family 0x12)."""

    _attr_min_color_temp_kelvin = 2700
    _attr_max_color_temp_kelvin = 6500

    def __init__(
        self, runtime: ThinkHomeRuntime, tid: str, channel: int, *, supports_cct: bool = True
    ) -> None:
        super().__init__(runtime, tid, f"dim_{channel}")
        self._channel = channel
        self._supports_cct = supports_cct
        self._attr_name = f"调光灯 CH{channel}"
        if supports_cct:
            self._attr_supported_color_modes = {ColorMode.COLOR_TEMP}
            self._attr_color_mode = ColorMode.COLOR_TEMP
        else:
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
            self._attr_color_mode = ColorMode.BRIGHTNESS

    def _dimmer(self) -> DimmerState | None:
        return self._client.state.dimmers.get((self._tid, self._channel))

    @property
    def is_on(self) -> bool | None:
        dm = self._dimmer()
        return dm.on if dm else None

    @property
    def brightness(self) -> int | None:
        dm = self._dimmer()
        if dm is None or dm.brightness is None:
            return None
        return max(0, min(255, int(round(dm.brightness * 255 / 100))))

    @property
    def color_temp_kelvin(self) -> int | None:
        dm = self._dimmer()
        return dm.cct_kelvin if dm else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        dm = self._dimmer()
        return {
            "terminal_id": self._tid,
            "channel": self._channel,
            "brightness_pct": dm.brightness if dm else None,
            "cct_kelvin": dm.cct_kelvin if dm else None,
            "write_allowed": self._runtime.write_allowed,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        try:
            bri_255 = kwargs.get(ATTR_BRIGHTNESS)
            cct = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
            if bri_255 is not None:
                pct = max(1, min(100, int(round(float(bri_255) * 100 / 255))))
                await self._client.async_set_dimmer_brightness(self._tid, self._channel, pct, wait_ack=False)
            elif cct is None:
                await self._client.async_set_dimmer_brightness(self._tid, self._channel, 0xFF, wait_ack=False)
            if cct is not None:
                await self._client.async_set_dimmer_cct(self._tid, self._channel, int(cct), wait_ack=False)
        except ConnectionError as err:
            raise HomeAssistantError(f"控制 {self._attr_name} 失败：{err}") from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        try:
            await self._client.async_set_dimmer_brightness(self._tid, self._channel, 0, wait_ack=False)
        except ConnectionError as err:
            raise HomeAssistantError(f"关闭 {self._attr_name} 失败：{err}") from err


class ThinkHomeRGBWLight(ThinkHomeEntity, LightEntity):
    """RGBW / Color Light controller (family 0x19, FUN_080258d4)."""

    _attr_min_color_temp_kelvin = 2700
    _attr_max_color_temp_kelvin = 6500
    _attr_supported_color_modes = {ColorMode.RGB, ColorMode.COLOR_TEMP}
    _attr_color_mode = ColorMode.RGB

    def __init__(self, runtime: ThinkHomeRuntime, tid: str, route: int) -> None:
        super().__init__(runtime, tid, f"rgbw_{route}")
        self._route = route
        self._attr_name = f"彩光灯带 #{route}"

    def _rgbw(self) -> RGBWState | None:
        return self._client.state.rgbws.get((self._tid, self._route))

    @property
    def is_on(self) -> bool | None:
        rg = self._rgbw()
        return rg.on if rg else None

    @property
    def brightness(self) -> int | None:
        rg = self._rgbw()
        if rg is None or rg.brightness is None:
            return None
        return max(0, min(255, int(round(rg.brightness * 255 / 100))))

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        rg = self._rgbw()
        return (rg.r, rg.g, rg.b) if rg else None

    @property
    def color_temp_kelvin(self) -> int | None:
        rg = self._rgbw()
        return rg.cct_kelvin if rg else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rg = self._rgbw()
        return {
            "terminal_id": self._tid,
            "route": self._route,
            "write_allowed": self._runtime.write_allowed,
            "mode": rg.mode if rg else None,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        try:
            rgb = kwargs.get(ATTR_RGB_COLOR)
            bri_255 = kwargs.get(ATTR_BRIGHTNESS)
            cct = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
            if rgb is not None and len(rgb) == 3:
                await self._client.async_set_rgbw_rgb(self._tid, self._route, int(rgb[0]), int(rgb[1]), int(rgb[2]))
            if cct is not None:
                await self._client.async_set_rgbw_cct(self._tid, self._route, int(cct))
            if bri_255 is not None:
                pct = max(1, min(100, int(round(float(bri_255) * 100 / 255))))
                await self._client.async_set_rgbw_brightness(self._tid, self._route, pct)
            elif rgb is None and cct is None:
                await self._client.async_set_rgbw_brightness(self._tid, self._route, 0xFF)
        except ConnectionError as err:
            raise HomeAssistantError(f"控制 {self._attr_name} 失败：{err}") from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        try:
            await self._client.async_set_rgbw_brightness(self._tid, self._route, 0)
        except ConnectionError as err:
            raise HomeAssistantError(f"关闭 {self._attr_name} 失败：{err}") from err
