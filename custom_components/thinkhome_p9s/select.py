"""Select platform for K8pro global wall-panel night display rule (family 0x62 op=0xA3)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import ThinkHomeRuntime, get_runtime
from .const import (
    NAME_TO_PANEL_NIGHT_MODE,
    PANEL_HW_TYPES,
    PANEL_NIGHT_MODE_KEY_MAP,
    PANEL_NIGHT_MODE_MAP,
)
from .entity import ThinkHomeEntity


class DynamicSelectManager:
    """Hot-adds K8pro panel night display mode selector when a K8pro panel is present."""

    def __init__(
        self,
        runtime: ThinkHomeRuntime,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        self._runtime = runtime
        self._async_add_entities = async_add_entities
        self._night_created = False

    def sync_live_entities(self) -> list[SelectEntity]:
        if self._night_created:
            return []
        st = self._client_state
        has_panel = (
            st.panel_global.night_mode is not None
            or bool(st.panel_displays)
            or any(t.hw_type in PANEL_HW_TYPES for t in self._runtime.terminals.values())
        )
        if not has_panel:
            return []
        self._night_created = True
        ent = ThinkHomePanelNightModeSelect(self._runtime)
        self._async_add_entities([ent])
        return [ent]

    @property
    def _client_state(self):
        return self._runtime.client.state


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = get_runtime(hass, entry)
    manager = DynamicSelectManager(runtime, async_add_entities)
    unsub = runtime.client.add_listener(manager.sync_live_entities)
    entry.async_on_unload(unsub)
    manager.sync_live_entities()


class ThinkHomePanelNightModeSelect(ThinkHomeEntity, RestoreEntity, SelectEntity):
    """Global K8pro night / indicator display rule (CMD 0x10 sel=0x0F fam=0x62 op=0xA3)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:theme-light-dark"
    _attr_options = list(PANEL_NIGHT_MODE_MAP.values())

    def __init__(self, runtime: ThinkHomeRuntime) -> None:
        super().__init__(runtime, runtime.coord_id, "panel_night_mode", is_gateway=True)
        self._attr_name = "面板夜间显示规则"
        self._restored_option: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._client.state.panel_global.night_mode is None:
            last = await self.async_get_last_state()
            if last is not None and last.state in NAME_TO_PANEL_NIGHT_MODE:
                mode = NAME_TO_PANEL_NIGHT_MODE[last.state]
                self._restored_option = PANEL_NIGHT_MODE_MAP[mode]

    @property
    def current_option(self) -> str | None:
        mode = self._client.state.panel_global.night_mode
        if mode is not None and mode in PANEL_NIGHT_MODE_MAP:
            return PANEL_NIGHT_MODE_MAP[mode]
        return self._restored_option

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        mode = self._client.state.panel_global.night_mode
        return {
            "coord_id": self._client.state.coord_id,
            "mode_code": mode,
            "mode_key": PANEL_NIGHT_MODE_KEY_MAP.get(mode) if mode is not None else None,
            "write_allowed": self._runtime.write_allowed,
        }

    async def async_select_option(self, option: str) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        mode = NAME_TO_PANEL_NIGHT_MODE.get(option)
        if mode is None:
            raise HomeAssistantError(f"不支持的面板夜间显示模式：{option}")
        try:
            await self._client.async_set_panel_night_mode(mode, wait_ack=False)
            self._restored_option = PANEL_NIGHT_MODE_MAP[mode]
        except (ConnectionError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"设置面板夜间显示规则失败：{err}") from err
