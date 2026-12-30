"""Run directly with HA Core, once empty and once with --legacy. No gateway I/O."""

import asyncio
from inspect import signature
import logging
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest.mock import AsyncMock, patch


PANEL, LAMP, AC = ("AB" * 8, "CD" * 8, "EF" * 8)
P4DC = "AC" * 8
DOMAIN = "thinkhome_p9s"


async def exercise(path, legacy):
    from homeassistant import auth, bootstrap, config_entries, const, core, loader
    from homeassistant.components.http import HomeAssistantHTTP
    from homeassistant.components.network import network, util
    from homeassistant.setup import async_setup_component

    hass = core.HomeAssistant(path)
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    if hasattr(bootstrap, "async_load_base_functionality"):
        await bootstrap.async_load_base_functionality(hass)
    else:
        await hass.config_entries.async_initialize()
        await bootstrap.load_registries(hass)
    await loader.async_get_custom_components(hass)
    hass.auth = await auth.auth_manager_from_config(hass, [], [])
    from custom_components import thinkhome_p9s as pkg

    errors = []
    handler = logging.Handler(logging.ERROR)
    handler.emit = lambda record: errors.append((record.module, record.lineno))
    logging.getLogger().addHandler(handler)
    with (
        patch.object(HomeAssistantHTTP, "async_bind", AsyncMock(), create=True),
        patch.object(HomeAssistantHTTP, "start", AsyncMock()),
        patch.object(HomeAssistantHTTP, "stop", AsyncMock()),
        patch.object(network, "async_load_adapters", AsyncMock(return_value=[])),
        patch.object(util, "async_get_source_ip", return_value="127.0.0.1"),
        patch.object(pkg.P9SClient, "start", AsyncMock()),
    ):
        try:
            assert await async_setup_component(hass, DOMAIN, {})
            await check(hass, legacy)
        finally:
            await hass.async_stop(force=True)
            logging.getLogger().removeHandler(handler)
    assert not errors, errors
    print("PASS", const.__version__, "legacy" if legacy else "empty", "reverse, reload, names, AC, P4DC, automation, heartbeat persistence")


async def check(hass, legacy):
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from homeassistant.setup import async_setup_component
    from custom_components.thinkhome_p9s import panel_flow, protocol

    entries = hass.config_entries
    entities, devices = er.async_get(hass), dr.async_get(hass)
    kwargs = {}
    if "discovery_keys" in signature(ConfigEntry).parameters:
        kwargs.update(discovery_keys=MappingProxyType({}), subentries_data=())
    a, b = (ConfigEntry(
        version=3, minor_version=1, domain=DOMAIN, title="Test", unique_id=coord,
        data={"host": f"192.0.2.{index}", "coord_id": coord}, source="user",
        options={"early_ack_trial": index == 2} if legacy else {}, **kwargs,
    ) for index, coord in enumerate(("A0" * 8, "B0" * 8), 1))
    with patch.object(entries, "async_setup", AsyncMock(return_value=True)):
        await entries.async_add(a)
        await entries.async_add(b)

    def identity(row):
        return (row.id, row.unique_id, row.entity_id, row.config_entry_id, row.device_id, row.name, row.disabled_by)

    saved = []
    disabled_overrides = {}
    if legacy:
        for tid, domain, suffix, name in (
            (PANEL, "sensor", "temperature", "ambient"),
            (PANEL, "switch", "panel_show_time", "clock"),
            (PANEL, "switch", "panel_show_power", "power"),
            (LAMP, "light", "ch1", "desk"),
            (P4DC, "light", "dim_1", "dimmable"),
            (P4DC, "number", "brightness_pct_1", "brightness"),
            (P4DC, "light", "dim_2", "scoped"),
            (P4DC, "number", "brightness_pct_2", "slider"),
            (P4DC, "light", "dim_3", "unused"),
            (P4DC, "light", "dim_4", "old"),
            (AC, "climate", "ac_route_1", "office"),
        ):
            device = devices.async_get_or_create(config_entry_id=a.entry_id, identifiers={(DOMAIN, tid)}, name="Test")
            devices.async_update_device(device.id, name_by_user="Original")
            prefix = f"{DOMAIN}_entry_{a.entry_id}" if name in ("scoped", "slider") else DOMAIN
            row = entities.async_get_or_create(
                domain, DOMAIN, f"{prefix}_{tid.lower()}_{suffix}", config_entry=a, device_id=device.id,
                disabled_by=er.RegistryEntryDisabler.USER if name in ("power", "slider", "unused") else None,
            )
            saved.append(identity(entities.async_update_entity(
                row.entity_id, new_entity_id=f"{domain}.{name}", name=name.title(),
            )))

    def verify_saved():
        for before in saved:
            expected = disabled_overrides.get(before[2], before[-1])
            assert identity(entities.async_get(before[2])) == (*before[:-1], expected)
            assert devices.async_get(before[4]).name_by_user == "Original"

    def client(entry):
        return hass.data[DOMAIN][entry.entry_id].client

    async def discover(entry, *, restored):
        c = client(entry)
        c.state.connected = c.state.ready = True
        c.async_set_switch = AsyncMock()
        c.async_set_dimmer_brightness = AsyncMock()
        gateway = protocol.build_5a(0, 7, bytes.fromhex(entry.unique_id + "0002050000010203"))
        await c._handle_frame(protocol.StreamParser5A().feed(gateway)[0])
        assert c.state.known_ac_routes == ({(AC, 1)} if restored else set())
        c.state.known_ac_routes.add((AC, 1))
        for tid, body in ((PANEL, "000506001301030401"), (LAMP, "000506000B01030401")):
            c._session_bound.add(tid)
            raw = protocol.build_5a(0, 7, bytes.fromhex(tid + body))
            await c._handle_frame(protocol.StreamParser5A().feed(raw)[0])
        c._session_bound.add(P4DC)
        for cmd, body in ((0x90, "FFFE01811200000100000025"), (7, "000506001801071801")):
            raw = protocol.build_5a(0, cmd, bytes.fromhex(P4DC + body))
            await c._handle_frame(protocol.StreamParser5A().feed(raw)[0])
            await hass.async_block_till_done()
        c.async_set_dimmer_brightness.assert_not_awaited()
        verify_saved()

    def snapshot(entry):
        rows = er.async_entries_for_config_entry(entities, entry.entry_id)
        by_tid = {}
        for tid, counts in (
            (PANEL, {"sensor": 4, "switch": 3, "button": 1}),
            (LAMP, {"light": 8}), (AC, {"climate": 1}),
            (P4DC, {"number": 4, "light": 4}),
        ):
            group = [row for row in rows if f"_{tid.lower()}_" in row.unique_id]
            assert len(group) == sum(counts.values())
            for domain, count in counts.items():
                assert sum(row.domain == domain for row in group) == count
            device_id, = {row.device_id for row in group}
            assert device_id
            device = devices.async_get(device_id)
            if hasattr(device, "config_entry_id"):
                assert device.config_entry_id == entry.entry_id
            else:
                assert device.config_entries == {entry.entry_id}
            by_tid[tid] = device_id
            for row in group:
                assert (hass.states.get(row.entity_id) is None) == bool(row.disabled_by)
                if tid == P4DC:
                    default = er.RegistryEntryDisabler.INTEGRATION if row.domain == "light" else None
                    assert row.disabled_by == disabled_overrides.get(row.entity_id, default)
                    if row.domain == "number" and not row.disabled_by:
                        state = hass.states.get(row.entity_id)
                        assert state.attributes["mode"] == "slider"
                        if row.unique_id.endswith("_brightness_pct_1"):
                            assert float(state.state) == 37
                if row.domain == "button":
                    assert row.entity_category == "config" and not row.disabled_by
                    assert row.unique_id.endswith(f"_{PANEL.lower()}_panel_key_settings")
                    assert row.translation_key == "panel_key_settings"
                    state = hass.states.get(row.entity_id)
                    if state.state != "unavailable":
                        assert state.attributes["thinkhome_panel_entry"] == entry.entry_id
        assert len(set(by_tid.values())) == 4
        return {row.entity_id: identity(row) for row in rows}

    # The previous owner is offline. Its registry rows must never be claimed.
    assert await entries.async_setup(b.entry_id)
    await discover(b, restored=False)
    assert panel_flow._name(hass, b, LAMP, 1) == ""
    other_light, = [
        row for row in er.async_entries_for_config_entry(entities, b.entry_id)
        if row.unique_id.endswith(f"_{LAMP.lower()}_ch1")
    ]
    devices.async_update_device(other_light.device_id, name_by_user="Other")
    entities.async_update_entity(other_light.entity_id, name="Other Lamp")
    before_b = snapshot(b)
    shortcut, = [k for k, v in before_b.items() if v[1].endswith("_panel_key_settings")]
    assert hass.states.get(shortcut).state != "unavailable"
    assert await entries.async_setup(a.entry_id)
    if legacy:
        disabled_overrides.update({
            "light.dimmable": er.RegistryEntryDisabler.INTEGRATION,
            "light.scoped": er.RegistryEntryDisabler.INTEGRATION,
            "light.old": er.RegistryEntryDisabler.INTEGRATION,
            "light.unused": er.RegistryEntryDisabler.USER,
            "number.slider": None,
        })
    await discover(a, restored=legacy)
    before_a = snapshot(a)
    assert before_b == snapshot(b)
    assert not before_a.keys() & before_b.keys()
    assert not {v[4] for v in before_a.values()} & {v[4] for v in before_b.values()}

    # Capture both references before unload, without resolving them again.
    target, = [key for key, value in before_a.items() if value[1].endswith(f"_{LAMP.lower()}_ch1")]
    if legacy:
        assert target == "light.desk"
    rules = [
        {"alias": field, "trigger": [{"platform": "event", "event_type": f"test_{field}"}],
         "action": [{"service": "light.turn_on", "target": {field: value}}]}
        for field, value in (("entity_id", target), ("device_id", before_a[target][4]))
    ]
    assert await async_setup_component(hass, "automation", {"automation": rules})
    await hass.async_start()
    await hass.async_block_till_done()
    assert await entries.async_unload(b.entry_id)
    assert await entries.async_reload(a.entry_id)
    await discover(a, restored=True)
    assert before_a == snapshot(a)
    assert await entries.async_setup(b.entry_id)
    await discover(b, restored=True)
    assert before_b == snapshot(b)
    assert before_a == snapshot(a)
    slider, = [key for key, value in before_a.items() if value[1].endswith(f"_{P4DC.lower()}_brightness_pct_1")]
    for pct in (0, 1, 100):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": slider, "value": pct}, blocking=True,
        )
        client(a).async_set_dimmer_brightness.assert_awaited_once_with(P4DC, 1, pct, wait_ack=False)
        client(a).async_set_dimmer_brightness.reset_mock()
    client(b).async_set_dimmer_brightness.assert_not_awaited()
    assert panel_flow._name(hass, b, LAMP) == "Other"
    assert panel_flow._name(hass, b, LAMP, 1) == "Other Lamp"
    if legacy:
        assert panel_flow._name(hass, a, PANEL) == "Original"
        assert panel_flow._name(hass, a, LAMP, 1) == "Desk"
    hass.bus.async_fire("test_entity_id")
    await hass.async_block_till_done()
    client(a).async_set_switch.assert_awaited_once()
    assert client(a).async_set_switch.await_args.args == (LAMP, 1, True)
    client(a).async_set_switch.reset_mock()
    hass.bus.async_fire("test_device_id")
    await hass.async_block_till_done()
    assert sorted(call.args for call in client(a).async_set_switch.await_args_list) == [
        (LAMP, channel, True) for channel in range(1, 9)
    ]
    client(b).async_set_switch.assert_not_awaited()
    if legacy:
        # Both user choices after migration must survive another discovery.
        entities.async_update_entity("light.dimmable", disabled_by=None)
        entities.async_update_entity("number.slider", disabled_by=er.RegistryEntryDisabler.USER)
        disabled_overrides.update({"light.dimmable": None, "number.slider": er.RegistryEntryDisabler.USER})
        assert await entries.async_reload(a.entry_id)
        await discover(a, restored=True)
        snapshot(a)
        assert before_b == snapshot(b)
        await hass.services.async_call("light", "turn_on", {"entity_id": "light.dimmable"}, blocking=True)
        client(a).async_set_dimmer_brightness.assert_awaited_once_with(P4DC, 1, 37, wait_ack=False)
    # The real ConfigEntry update listener must not reload either connection.
    from custom_components.thinkhome_p9s import client as transport

    assert "early_ack_trial" not in a.options and "early_ack_trial" not in b.options
    active, peer = client(a), client(b)
    with patch.object(transport, "monotonic", return_value=51) as clock:
        for _ in range(2):
            active._finish_heartbeat_session(transport._HeartbeatSession(
                started=0, ready=1, received=1, normal_writes=1, first_beat=21,
                last_beat=21, last_rx=21, outcome="ConnectionResetError"))
        assert active.heartbeat_diagnostics()["mode"] == "cmd06_trial"
        active._hb_session = transport._HeartbeatSession(started=0, ready=1, mode="cmd06_trial")
        active._send_raw = AsyncMock()
        frame, = protocol.StreamParser5A().feed(protocol.build_5a(0, 4, bytes.fromhex(a.unique_id)))
        for offset in (20, 40, 65, 85, 105, 125):
            assert "cmd06_preference" not in a.data
            clock.return_value = offset
            await active._handle_frame(frame)
        assert active._send_raw.await_count == 6
    await hass.async_block_till_done()
    assert active is client(a) and peer is client(b)
    assert a.data["cmd06_preference"]["coord_id"] == a.unique_id
    assert "cmd06_preference" not in b.data
    assert await entries.async_reload(a.entry_id)
    assert client(a).heartbeat_diagnostics()["cmd06_restored"]
    assert client(a).heartbeat_diagnostics()["mode"] == "cmd06"
    assert peer is client(b) and before_b == snapshot(b)
    entries.async_update_entry(a, options={**a.options, "early_ack_trial": False})
    await hass.async_block_till_done()
    assert a.data["cmd06_preference"]["early"]
    assert await entries.async_reload(a.entry_id)
    assert "early_ack_trial" not in a.options
    assert client(a).heartbeat_diagnostics()["mode"] == "cmd06"
    assert peer is client(b) and before_b == snapshot(b)
    for entry in (a, b):
        assert await entries.async_unload(entry.entry_id)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    with TemporaryDirectory() as config:
        shutil.copytree(Path(__file__).resolve().parents[1] / "custom_components", Path(config) / "custom_components")
        asyncio.run(exercise(config, "--legacy" in sys.argv))
