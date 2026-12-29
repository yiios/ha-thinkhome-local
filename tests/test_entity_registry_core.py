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
    print("PASS", const.__version__, "legacy" if legacy else "empty", "P4DC migration, reload, names, controls")


async def check(hass, legacy):
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from custom_components.thinkhome_p9s import protocol

    entries = hass.config_entries
    entities, devices = er.async_get(hass), dr.async_get(hass)
    kwargs = {}
    if "discovery_keys" in signature(ConfigEntry).parameters:
        kwargs.update(discovery_keys=MappingProxyType({}), subentries_data=())
    entry = ConfigEntry(
        version=3, minor_version=1, domain=DOMAIN, title="Test", unique_id="A0" * 8,
        data={"host": "192.0.2.1", "coord_id": "A0" * 8}, source="user", options={}, **kwargs,
    )
    with patch.object(entries, "async_setup", AsyncMock(return_value=True)):
        await entries.async_add(entry)

    saved = {}
    if legacy:
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, P4DC)}, name="Test",
        )
        for domain, suffix, name in (
            ("light", "dim_1", "dimmable"),
            ("number", "brightness_pct_1", "brightness"),
            ("number", "brightness_pct_2", "slider"),
            ("light", "dim_3", "unused"),
            ("light", "dim_4", "old"),
        ):
            row = entities.async_get_or_create(
                domain, DOMAIN, f"{DOMAIN}_{P4DC.lower()}_{suffix}", config_entry=entry, device_id=device.id,
                disabled_by=er.RegistryEntryDisabler.USER if name in ("slider", "unused") else None,
            )
            row = entities.async_update_entity(row.entity_id, new_entity_id=f"{domain}.{name}", name=name.title())
            saved[row.entity_id] = row

    async def discover():
        c = hass.data[DOMAIN][entry.entry_id].client
        c.state.connected = c.state.ready = True
        c.async_set_dimmer_brightness = AsyncMock()
        c._session_bound.add(P4DC)
        for cmd, body in ((0x90, "FFFE01811200000100000025"), (7, "000506001801071801")):
            raw = protocol.build_5a(0, cmd, bytes.fromhex(P4DC + body))
            await c._handle_frame(protocol.StreamParser5A().feed(raw)[0])
            await hass.async_block_till_done()
        c.async_set_dimmer_brightness.assert_not_awaited()
        for entity_id, before in saved.items():
            row = entities.async_get(entity_id)
            assert (row.id, row.device_id, row.name) == (before.id, before.device_id, before.name)
        return c

    assert await entries.async_setup(entry.entry_id)
    await discover()
    await hass.async_start()
    await hass.async_block_till_done()
    assert await entries.async_reload(entry.entry_id)
    client = await discover()
    rows = [row for row in er.async_entries_for_config_entry(entities, entry.entry_id)
            if f"_{P4DC.lower()}_" in row.unique_id]
    assert len(rows) == 8 and sum(row.domain == "number" for row in rows) == 4
    for row in rows:
        state = hass.states.get(row.entity_id)
        if row.domain == "number":
            assert row.disabled_by is None and state.attributes["mode"] == "slider"
        else:
            assert state is None
            assert row.disabled_by == (er.RegistryEntryDisabler.USER if row.entity_id == "light.unused"
                                       else er.RegistryEntryDisabler.INTEGRATION)
    slider, = [row.entity_id for row in rows if row.unique_id.endswith("_brightness_pct_1")]
    assert float(hass.states.get(slider).state) == 37
    for pct in (0, 1, 100):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": slider, "value": pct}, blocking=True,
        )
        client.async_set_dimmer_brightness.assert_awaited_once_with(P4DC, 1, pct, wait_ack=False)
        client.async_set_dimmer_brightness.reset_mock()
    if legacy:
        # Both user choices after migration must survive another discovery.
        entities.async_update_entity("light.dimmable", disabled_by=None)
        entities.async_update_entity("number.slider", disabled_by=er.RegistryEntryDisabler.USER)
        assert await entries.async_reload(entry.entry_id)
        client = await discover()
        assert entities.async_get("number.slider").disabled_by == er.RegistryEntryDisabler.USER
        await hass.services.async_call("light", "turn_on", {"entity_id": "light.dimmable"}, blocking=True)
        client.async_set_dimmer_brightness.assert_awaited_once_with(P4DC, 1, 37, wait_ack=False)
    assert await entries.async_unload(entry.entry_id)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    with TemporaryDirectory() as config:
        shutil.copytree(Path(__file__).resolve().parents[1] / "custom_components", Path(config) / "custom_components")
        asyncio.run(exercise(config, "--legacy" in sys.argv))
