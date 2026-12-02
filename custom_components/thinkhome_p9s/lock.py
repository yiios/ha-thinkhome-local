"""Live dynamic Lock platform for ThinkHome F1/E1 smart door locks (sel=0x0F, family 0x91, d18=0xD1)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThinkHomeRuntime, get_runtime
from .entity import ThinkHomeEntity


class DynamicLockManager:
    """Hot-adds F1 smart lock entities when registered in state.f1_locks."""

    def __init__(
        self,
        runtime: ThinkHomeRuntime,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        self._runtime = runtime
        self._async_add_entities = async_add_entities
        self._created: set[tuple[str, int]] = set()

    def sync_live_entities(self) -> list[ThinkHomeF1Lock]:
        new_entities: list[ThinkHomeF1Lock] = []
        for tid, route in list(self._runtime.client.state.f1_locks.keys()):
            if (tid, route) not in self._created:
                self._created.add((tid, route))
                new_entities.append(ThinkHomeF1Lock(self._runtime, tid, route))
        if new_entities:
            self._async_add_entities(new_entities)
        return new_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = get_runtime(hass, entry)
    manager = DynamicLockManager(runtime, async_add_entities)
    unsub = runtime.client.add_listener(manager.sync_live_entities)
    entry.async_on_unload(unsub)
    manager.sync_live_entities()


class ThinkHomeF1Lock(ThinkHomeEntity, LockEntity):
    """Smart door lock controlled via P9S sel=0x0F, family 0x91, d18=0xD1."""

    def __init__(self, runtime: ThinkHomeRuntime, tid: str, route: int = 1) -> None:
        super().__init__(runtime, tid, f"lock_route_{route}")
        self._route = route
        self._attr_name = f"智能门锁 #{route}"

    @property
    def is_locked(self) -> bool | None:
        st = self._client.state.f1_locks.get((self._tid, self._route))
        return st.locked if st else None

    async def async_lock(self, **kwargs: Any) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        await self._client.async_set_f1_lock(self._tid, unlock=False)

    async def async_unlock(self, **kwargs: Any) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        await self._client.async_set_f1_lock(self._tid, unlock=True)
