"""Live dynamic Switch platform for ThinkHome P9C & single-channel relay switches.

Entities are created dynamically on the fly whenever P9S reports a P9C (0x001A)
via CMD 0x07 sub5 (or an unfamiliar single-channel family 0x11 terminal).
All switches are controllable by default (no implicit read-only lock).
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ThinkHomeRuntime, get_runtime
from .const import BREAKER_HW_TYPES, HW_TYPE_P8C, HW_TYPE_RELAY_8CH_A
from .entity import ThinkHomeEntity


class DynamicSwitchManager:
    """Hot-adds switch entities in real time as P9S discovers P9C breakers."""

    def __init__(
        self,
        runtime: ThinkHomeRuntime,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        self._runtime = runtime
        self._async_add_entities = async_add_entities
        self._created: set[str] = set()

    def sync_live_entities(self) -> list[ThinkHomeRelaySwitch]:
        new_entities: list[ThinkHomeRelaySwitch] = []
        for tid, term in list(self._runtime.terminals.items()):
            if tid in self._created:
                continue
            is_p9c = term.hw_type in BREAKER_HW_TYPES
            is_unknown_single_relay = (
                term.hw_type not in BREAKER_HW_TYPES
                and term.hw_type not in (HW_TYPE_P8C, HW_TYPE_RELAY_8CH_A)
                and term.switch_channels == [1]
                and term.hw_type is not None
            )
            if is_p9c or is_unknown_single_relay:
                self._created.add(tid)
                new_entities.append(ThinkHomeRelaySwitch(self._runtime, tid))
        if new_entities:
            self._async_add_entities(new_entities)
        return new_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = get_runtime(hass, entry)
    manager = DynamicSwitchManager(runtime, async_add_entities)
    unsub = runtime.client.add_listener(manager.sync_live_entities)
    entry.async_on_unload(unsub)
    manager.sync_live_entities()


class ThinkHomeRelaySwitch(ThinkHomeEntity, SwitchEntity):
    """Single-channel smart breaker / relay switch (P9C CH1) — writable by default."""

    def __init__(self, runtime: ThinkHomeRuntime, tid: str) -> None:
        super().__init__(runtime, tid, "ch1")
        self._channel = 1
        self._attr_name = "开关"

    @property
    def is_on(self) -> bool | None:
        return self._client.state.switches.get((self._tid, self._channel))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self._client.state
        term = st.discovered_terminals.get(self._tid)
        meter = st.power_meters.get(self._tid)
        attrs: dict[str, Any] = {
            "terminal_id": self._tid,
            "channel": self._channel,
            "physical_num": term.physical_num if term else None,
            "write_allowed": self._runtime.write_allowed,
        }
        if meter is not None:
            attrs["voltage_v"] = meter.voltage_v
            attrs["current_a"] = meter.current_a
            attrs["power_w"] = meter.power_w
        return attrs

    async def _async_set_state(self, on: bool) -> None:
        if not self._runtime.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，请在集成「配置」中关闭只读模式后再操作。")
        try:
            # P9C smart breakers run on the slower 9600 bps RS-485 bus and may report state
            # via the next periodic CMD 0x90 (0x81) poll rather than a fast 0x11 ack.
            await self._client.async_set_switch(
                self._tid,
                self._channel,
                on,
                wait_ack=True,
                timeout=6.0,
                raise_on_timeout=False,
            )
        except ConnectionError as err:
            reason = str(err) or type(err).__name__
            raise HomeAssistantError(f"控制 {self._tid} 开关失败：{reason}") from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_state(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_state(False)
