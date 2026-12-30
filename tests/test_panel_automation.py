"""Offline event tests. Run with --core in a separate HA environment for real rules."""

import asyncio
from inspect import signature
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
EVENT = "thinkhome_p9s_button_press"
PANEL = "0" * 14 + "12"
GATEWAY = "0" * 14 + "11"
GESTURES = {1: ("single", "single"), 2: ("double", "double"), 3: ("long", "triple"),
            4: ("quad", "quad"), 240: ("release", "long")}


def slot(**changes):
    result = dict(entry_id="entry", coord_id=GATEWAY, panel_tid=PANEL, hw_type=0x13,
                  retain=0, panel_id="", panel_num=0, subpanel=0, key_num=3, gesture=2)
    result.update(changes)
    return result


def press(key=3, gesture=2):
    return f"81610000{key:02X}000000{gesture:02X}"


class TestPanelAutomation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Install the suite's stubs only in unittest mode, never in the Core process.
        import test_thinkhome_p9s as base
        from custom_components.thinkhome_p9s.panel_automation import trigger_template

        self.render = trigger_template
        self.app = base.ApplicationHarness()
        self.app.setUp()
        self.addAsyncCleanup(self.app.client.stop)

    async def event_bus(self):
        """Attach the actual bridge with a registered, current config entry."""
        app = self.app
        events = []
        entry = SimpleNamespace(
            entry_id="entry", title="Test", data={"host": "example.invalid", "coord_id": app.coord},
            options={}, async_on_unload=self.addCleanup, add_update_listener=lambda fn: lambda: None,
        )
        app.hass.config_entries = SimpleNamespace(
            async_get_entry=lambda key: entry if key == entry.entry_id else None,
            async_forward_entry_setups=AsyncMock(),
        )
        app.hass.bus = SimpleNamespace(async_listen_once=lambda *args: lambda: None,
                                       async_fire=lambda name, data: events.append((name, data)))
        with patch.object(app.pkg, "P9SClient", return_value=app.client), patch.object(app.client, "start", AsyncMock()):
            self.assertTrue(await app.pkg.async_setup_entry(app.hass, entry))
        app.rt = app.hass.data[app.pkg.DOMAIN][entry.entry_id]
        return events

    def test_only_the_five_typed_fields_and_no_slot_mutation(self):
        source = slot(entry_id="00123", label="{{ ignored }}", page="ignored")
        before = source.copy()
        result = self.render(source)
        self.assertEqual(source, before)
        self.assertEqual(set(result), {"event_type", "event_data", "trigger_yaml"})
        self.assertEqual(result["event_type"], EVENT)
        data = result["event_data"]
        self.assertEqual(len(data.splitlines()), 1)
        self.assertEqual(json.loads(data), dict(entry_id="00123", coord_id=GATEWAY,
                         terminal_id=PANEL, key_num=3, gesture_semantic="double"))
        self.assertEqual(result["trigger_yaml"].splitlines(),
                         ["platform: event", f"event_type: {EVENT}", f"event_data: {data}"])

    def test_ambiguous_or_unidentified_slots_have_no_shortcut(self):
        for field in slot():
            item = slot()
            del item[field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                self.render(item)
        for field, values in {
            "entry_id": (None, "", "bad\nkey", "{{ states }}", " bad ", 1),
            "coord_id": (PANEL, "0" * 16, "F" * 16, "192.0.2.1", None),
            "panel_tid": (GATEWAY, "a" * 16, "bad", 1),
            "hw_type": (None, 0x99, 19.0, True),
            "key_num": (0, 11, True, 3.0, "3"),
            "gesture": (True, 0, 5, 0xFD, "2", 2.0),
            "retain": (False, 1, 2), "panel_id": ("A" * 8, None),
            "panel_num": (False, 1), "subpanel": (False, 1),
        }.items():
            for value in values:
                with self.subTest(field=field), self.assertRaises(ValueError):
                    self.render(slot(**{field: value}))
        for hw, key, group in ((7, 9, 0), (0x16, 9, 1), (0x16, 193, 25), (0x16, 1, True)):
            with self.assertRaises(ValueError):
                self.render(slot(hw_type=hw, key_num=key, subpanel=group))

    async def test_existing_read_only_press_without_records_or_lights(self):
        app = self.app
        events = await self.event_bus()
        app.rt.read_only = True
        app.client._control_allowed = lambda: False
        term = app.client.state._ensure_discovered(app.panel)
        term.hw_type = 0x13
        for code, (old, new) in GESTURES.items():
            for tail in ("", "00"):
                events.clear()
                await app.rx(press(gesture=code) + tail, app.panel)
                expected = dict(entry_id="entry", coord_id=app.coord, terminal_id=app.panel,
                                key_num=3, gesture=code, gesture_name=old, gesture_semantic=new)
                self.assertEqual(events, [(EVENT, expected)])
                report = app.client.state.last_panel_button_event
                source = slot(coord_id=app.coord, panel_tid=report["tid"], gesture=report["gesture"])
                data = json.loads(self.render(source)["event_data"])
                self.assertEqual(data, {k: v for k, v in expected.items() if k not in ("gesture", "gesture_name")})
        self.assertFalse(app.client.state.panel_key_bindings)
        self.assertFalse(app.tx)

    async def test_logical_keys_across_subpanel_boundaries(self):
        app = self.app
        events = await self.event_bus()
        term = app.client.state._ensure_discovered(app.panel)
        for hw, key, group in ((7, 8, 0), (0x16, 8, 1), (0x16, 9, 2),
                               (0x16, 16, 2), (0x16, 17, 3), (0x16, 192, 24)):
            term.hw_type = hw
            events.clear()
            await app.rx(press(key), app.panel)
            self.assertEqual(len(events), 1)
            self.assertEqual(app.client.state.last_panel_button_event["subpanel"], group)
            source = slot(coord_id=app.coord, panel_tid=app.panel, hw_type=hw, key_num=key, subpanel=group)
            data = json.loads(self.render(source)["event_data"])
            self.assertEqual(data["key_num"], key)
            self.assertEqual(data, {k: events[0][1][k] for k in data})

    async def test_only_independent_presses_are_published(self):
        app = self.app
        events = await self.event_bus()
        app.client.state._ensure_discovered(app.panel).hw_type = 0x13
        for body in (
            "1F610000013000000302", "1F610000013000000302", "1F610000023000000302",
            "1F610000043000000000", "1F610003020100000000000001", "816200000200000001",
            "116100000300000002", "216100000300000002", "816100010300000002",
            "816100000300010002", press(0), press(11), press(gesture=0xFD),
            press()[:-2], press() + "01", press() + "0000",
        ):
            await app.rx(body, app.panel)
            self.assertFalse(events)
            self.assertIsNone(app.client.state.last_panel_button_event)
        app.client.state.panel_learning_active = True
        await app.rx("1F610000013000000302", app.panel)
        self.assertFalse(events)
        for n in (1, 2):
            await app.rx(press(), app.panel)
            self.assertEqual([name for name, _ in events], [EVENT] * n)
        self.assertFalse(app.tx)


async def exercise_core(path):
    """Load real HA automation, script and scene components, with no external I/O."""
    from homeassistant import bootstrap, config_entries, const, core, loader
    from homeassistant.components.http import HomeAssistantHTTP
    from homeassistant.components.network import network, util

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
    from custom_components import thinkhome_p9s as pkg

    with (
        patch.object(HomeAssistantHTTP, "start", AsyncMock()),
        patch.object(HomeAssistantHTTP, "stop", AsyncMock()),
        patch.object(network, "async_load_adapters", AsyncMock(return_value=[])),
        patch.object(util, "async_get_source_ip", return_value="127.0.0.1"),
        patch.object(pkg.P9SClient, "start", AsyncMock()),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)),
    ):
        try:
            await check_rules(hass, pkg)
        finally:
            await hass.async_stop(force=True)
    print("PASS", const.__version__, "templates, rules, two gateways, light, script, scene, reload")


async def existing_filters(hass, entry, client, receive):
    """Collect the actual three copyable blocks from the read-only admin flow."""
    from aiohttp.test_utils import make_mocked_request
    from homeassistant import auth
    from homeassistant.auth.const import GROUP_ID_ADMIN
    from homeassistant.components.http.const import KEY_AUTHENTICATED, KEY_HASS_USER
    try:
        from homeassistant.helpers.http import current_request
    except ImportError:
        from homeassistant.components.http.request_context import current_request

    hass.auth = await auth.auth_manager_from_config(hass, [], [])
    request = make_mocked_request("POST", "/")
    request[KEY_HASS_USER] = await hass.auth.async_create_user("Test", group_ids=[GROUP_ID_ADMIN])
    request[KEY_AUTHENTICATED] = True
    manager = hass.config_entries.options
    token = current_request.set(request)
    try:
        page = await manager.async_init(entry.entry_id)
        flow_id = page["flow_id"]
        page = await manager.async_configure(flow_id, {"panel": True})

        async def choose(label):
            nonlocal page
            choices = next(v.container for k, v in page["data_schema"].schema.items() if str(k) == "choice")
            choice, = (k for k, v in choices.items() if v.startswith(label))
            page = await manager.async_configure(flow_id, {"choice": choice})
            return (page.get("description_placeholders") or {}).get("detail", "")

        assert EVENT not in await choose("Existing HA")
        await receive(client, "1F610000013000000302")
        assert EVENT not in await choose("Read latest")
        filters = {}
        for code in (2, 3, 240):
            await receive(client, press(gesture=code))
            detail = await choose("Read latest")
            blocks = detail.split(chr(96) * 3)[1::2]
            kind, mapping, snippet = (block.strip() for block in blocks)
            assert kind == EVENT
            filters[code] = mapping, snippet
        await choose("Done")
        assert page["type"] == "abort" and page["reason"] == "panel_done"
        snap = client.panel_snapshot()
        assert not snap["records"] and not any(snap["evidence"].values())
        return filters
    finally:
        current_request.reset(token)


async def check_rules(hass, pkg):
    import yaml
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import callback
    from homeassistant.setup import async_setup_component
    from custom_components.thinkhome_p9s import protocol

    entries = {}
    kwargs = {}
    if "discovery_keys" in signature(ConfigEntry).parameters:
        kwargs.update(discovery_keys=MappingProxyType({}), subentries_data=())
    with patch.object(hass.config_entries, "async_setup", AsyncMock(return_value=True)):
        for name, coord, host in (("entry", GATEWAY, "192.0.2.1"), ("other", "0" * 14 + "21", "192.0.2.2")):
            entries[name] = ConfigEntry(version=1, minor_version=1, domain=pkg.DOMAIN, title=name,
                                        unique_id=coord, data={"host": host, "coord_id": coord},
                                        source="user", options={"read_only": True}, **kwargs)
            await hass.config_entries.async_add(entries[name])

    async def receive(client, body, tid=PANEL):
        data = bytes.fromhex(tid + "FFFE01" + body)
        frame, = protocol.StreamParser5A().feed(protocol.build_5a(0, 0x90, data))
        await client._handle_frame(frame)

    async def discover(client, tid, number):
        client._session_bound.add(tid)
        data = bytes.fromhex(tid + "0005060013010304") + bytes([number])
        frame, = protocol.StreamParser5A().feed(protocol.build_5a(0, 7, data))
        await client._handle_frame(frame)

    writes = []

    async def attach(item):
        assert await pkg.async_setup_entry(hass, item)
        runtime = hass.data[pkg.DOMAIN][item.entry_id]
        client = runtime.client
        client._writer = SimpleNamespace(is_closing=lambda: False, write=writes.append,
                                         close=lambda: None, drain=AsyncMock())
        client.state.connected = client.state.ready = True
        assert runtime.read_only and not client.panel_snapshot()["records"]
        await discover(client, PANEL, 1)
        return client

    local = await attach(entries["entry"])
    filters = await existing_filters(hass, entries["entry"], local, receive)
    await discover(local, "0" * 14 + "13", 2)
    foreign = await attach(entries["other"])
    rules = []
    for domain, code in (("light", 2), ("script", 3), ("scene", 240)):
        example = ROOT / "docs" / f"panel_{domain}.yaml"
        rule = yaml.safe_load(await hass.async_add_executor_job(example.read_text, "utf-8"))
        trigger, = rule["trigger"]
        assert trigger["event_type"] == EVENT and trigger["platform"] == "event"
        assert trigger["event_data"] == dict(entry_id="REPLACE_ENTRY_ID", coord_id="REPLACE_COORD_ID",
                                             terminal_id="REPLACE_TERMINAL_ID", key_num=3, gesture_semantic="double")
        mapping, snippet = filters[code]
        trigger["event_data"] = yaml.safe_load(mapping)
        assert trigger == yaml.safe_load(snippet)
        if domain == "light":
            rule["trigger"] = [yaml.safe_load(snippet)]
        action, = rule["action"]
        assert action["target"]["entity_id"] == f"{domain}.replace_me"
        action["target"]["entity_id"] = f"{domain}.fixture"
        rule.update(id=domain, alias=f"panel_{domain}")
        rules.append(rule)
    rules.append(dict(id="legacy", alias="legacy", initial_state=False, trigger=[dict(
        platform="event", event_type=EVENT, event_data=dict(terminal_id=PANEL, key_num=3, gesture_name="long"))],
        action=[dict(service="light.turn_on", target={"entity_id": "light.fixture"})]))
    config = {
        "input_boolean": {name: {"initial": False} for name in ("script_output", "scene_output")},
        "script": {"fixture": {"sequence": [{"service": "input_boolean.turn_on",
                                            "target": {"entity_id": "input_boolean.script_output"}}]}},
        "scene": [{"name": "Fixture", "entities": {"input_boolean.scene_output": "on"}}],
        "automation": rules,
    }
    for component in ("homeassistant", "input_boolean", "script", "scene", "automation"):
        assert await async_setup_component(hass, component, config)
    await hass.async_start()
    await hass.async_block_till_done()

    @callback
    def lamp(call):
        if not hass.states.is_state("light.fixture", "unavailable"):
            hass.states.async_set("light.fixture", "on")

    hass.services.async_register("light", "turn_on", lamp)
    hass.states.async_set("light.fixture", "off")
    events, matches, calls = [], [], []

    @callback
    def observe(event):
        if event.event_type == EVENT:
            events.append(event.data)
        elif event.event_type == "automation_triggered":
            matches.append(event.data["entity_id"])
        elif event.data["domain"] in ("light", "script", "scene"):
            calls.append((event.data["domain"], event.data["service"]))

    for name in (EVENT, "automation_triggered", "call_service"):
        hass.bus.async_listen(name, observe)

    async def send(client, body, expected, tid=PANEL):
        events.clear()
        matches.clear()
        calls.clear()
        await receive(client, body, tid)
        await hass.async_block_till_done()
        actual = (len(events), len(matches), len(calls))
        assert actual == expected, (actual, expected)

    hit, miss, silent = (1, 1, 1), (1, 0, 0), (0, 0, 0)
    for body in ("1F610000013000000302", "1F610000023000000302", "116100000300000002", "216100000300000002"):
        await send(local, body, silent)
    await send(foreign, press(), miss)
    await send(local, press(), miss, tid="0" * 14 + "13")
    await send(local, press(4), miss)
    await send(local, press(gesture=1), miss)
    for domain, code, output in (("light", 2, "light.fixture"), ("script", 3, "input_boolean.script_output"),
                                 ("scene", 240, "input_boolean.scene_output")):
        assert hass.states.is_state(output, "off")
        await send(local, press(gesture=code), hit)
        assert matches == [f"automation.panel_{domain}"] and calls == [(domain, "turn_on")]
        assert hass.states.is_state(output, "on")

    async def switch(name, enabled):
        await hass.services.async_call("automation", "turn_on" if enabled else "turn_off",
                                       {"entity_id": "automation." + name}, blocking=True)
        await hass.async_block_till_done()

    await switch("panel_script", False)
    await send(local, press(gesture=3), miss)
    await switch("legacy", True)
    for client in (foreign, local):
        await send(client, press(gesture=3), hit)
        assert matches == ["automation.legacy"]
    await switch("legacy", False)
    await switch("panel_script", True)
    await send(foreign, press(gesture=3), miss)
    hass.states.async_set("light.fixture", "unavailable")
    await send(local, press(), hit)
    assert hass.states.is_state("light.fixture", "unavailable")
    hass.states.async_set("light.fixture", "off")
    assert await pkg.async_unload_entry(hass, entries["entry"])
    await entries["entry"]._async_process_on_unload(hass)
    fresh = await attach(entries["entry"])
    await hass.async_block_till_done()
    assert len(events) == len(matches) == len(calls) == 1 and hass.states.is_state("light.fixture", "off")
    await send(local, press(), silent)
    await send(fresh, press(), hit)
    assert hass.states.is_state("light.fixture", "on")
    for item in entries.values():
        assert await pkg.async_unload_entry(hass, item)
        await item._async_process_on_unload(hass)
    assert not writes


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    if sys.argv[1:] == ["--core"]:
        if not __debug__:
            raise SystemExit("Assertions required")
        with TemporaryDirectory() as temp:
            asyncio.run(exercise_core(temp))
    else:
        unittest.main()
