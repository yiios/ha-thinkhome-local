"""Offline gateway ownership and config-entry rollback regressions."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_thinkhome_p9s as base


class TestGatewayBounds(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a = a = base.ApplicationHarness()
        self.b = b = base.ApplicationHarness()
        a.setUp()
        b.setUp()
        b.rt.coord_id = b.client.state.coord_id = "001AC10499998881"
        a.entries["second"] = b.rt
        a.client.state._ensure_discovered(a.panel)
        a.client.state._ensure_discovered(a.tid)
        b.client.state._ensure_discovered(a.other)

    async def asyncSetUp(self):
        self.a.rt.bindings_store = await base._attach_mapping_store(self, self.a.client)

    async def test_cross_gateway_binding_rejected_before_any_change(self):
        a = self.a
        foreign = bytes.fromhex(a.other).hex(":")
        for name, fields in (
            ("bind_kswitch_target", dict(panel_tid=a.panel, target_tid=foreign, write_panel=False)),
            ("bind_kswitch_target", dict(panel_tid=a.panel, target_tid=foreign)),
            ("bind_panel_climate", dict(panel_tid=a.panel, target_tid=foreign, wait_ack=False)),
            ("set_kswitch_setting", dict(tid=a.panel, setting="A0", set_cmd=1, mapping_type=1,
                                         mapping_sequence=foreign, mapping_route=1)),
            ("bind_panel_key", dict(panel_tid=a.panel, key_num=1, global_ch=1,
                                    target_tid=foreign, wait_ack=False)),
            ("start_panel_key_learning", dict(coord_id=a.coord, target_tid=foreign)),
        ):
            with self.subTest(service=name, fields=fields), self.assertRaises(a.pkg.HomeAssistantError):
                await a.service(name, **fields)
        await a.rx("816200000111000001", a.panel)
        self.assertFalse(a.client.state.kswitch_bindings or a.client._mapping_pending)
        self.assertFalse(a.client.state.panel_key_bindings or a.client.state.panel_learning_active)
        self.assertFalse(a.tx or self.b.tx)

    async def test_scene_checks_every_target_before_upload(self):
        a = self.a
        upload = a.client.async_upload_local_pattern = AsyncMock()
        for invalid in (a.other, "invalid", None):
            with self.subTest(target=invalid), self.assertRaises(a.pkg.HomeAssistantError):
                await a.service("upload_local_pattern", coord_id=a.coord, pattern_num=3,
                                items=[a.item, dict(a.item, target_tid=invalid)])
        self.b.client.state._ensure_discovered(a.tid)
        with self.assertRaises(a.pkg.HomeAssistantError):
            await a.service("upload_local_pattern", coord_id=a.coord, pattern_num=3, items=[a.item])
        upload.assert_not_awaited()
        self.assertFalse(a.tx or self.b.tx)

    async def test_same_gateway_normalized_binding_and_scene(self):
        a = self.a
        target = bytes.fromhex(a.tid).hex("-")
        await a.service("bind_kswitch_target", panel_tid=a.panel.lower(), target_tid=target,
                        write_panel=False)
        await a.rx("816200000111000001", a.panel)
        relay = await a.sent()
        self.assertEqual((relay[1:9], relay[13:].hex()), (bytes.fromhex(a.tid), "101500000100001001"))
        task = asyncio.create_task(a.service("upload_local_pattern", coord_id=a.coord, pattern_num=3,
                                             items=[dict(a.item, target_tid=target)]))
        scene = await a.sent()
        self.assertEqual((scene[1:9], scene[21:29]), (bytes.fromhex(a.coord), bytes.fromhex(a.tid)))
        await a.rx("1F920000031001010001", a.coord)
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.b.tx)

    async def test_stale_restored_mapping_does_not_relay(self):
        a = self.a
        b = a.entries.pop("second")
        await a.service("bind_kswitch_target", panel_tid=a.panel, target_tid=a.other, write_panel=False)
        saved = a.client.state.export_panel_bindings()
        a.client.state.kswitch_bindings.clear()
        a.client.state.load_panel_bindings(saved)
        self.assertTrue(a.client.state.kswitch_bindings)
        a.entries["second"] = b
        await a.rx("816200000111000001", a.panel)
        self.assertFalse(a.tx or self.b.tx)

    async def test_queued_relay_rechecks_local_binding(self):
        a = self.a
        await a.service("bind_kswitch_target", panel_tid=a.panel, target_tid=a.tid, write_panel=False)
        async with a.client._tx_lock:
            task = asyncio.create_task(a.rx("816200000111000001", a.panel))
            await asyncio.sleep(0)
            await a.service("unbind_kswitch_target", panel_tid=a.panel, write_panel=False)
        await task
        self.assertFalse(a.tx)

    async def test_mapping_and_pattern_recheck_ownership_inside_tx_lock(self):
        a = self.a
        async with a.client._tx_lock:
            bind = asyncio.create_task(a.service("bind_kswitch_target", panel_tid=a.panel, target_tid=a.tid))
            upload = asyncio.create_task(a.service("upload_local_pattern", coord_id=a.coord,
                                                   pattern_num=3, items=[a.item]))
            await asyncio.sleep(0)
            self.b.client.state._ensure_discovered(a.tid)
        for task in (bind, upload):
            with self.assertRaises(a.pkg.HomeAssistantError):
                await task
        self.assertFalse(a.tx or a.client._mapping_pending or a.client._pattern_ack)

    async def test_queued_unbind_rechecks_ownership(self):
        a = self.a
        await a.service("bind_kswitch_target", panel_tid=a.panel, target_tid=a.tid, write_panel=False)
        async with a.client._tx_lock:
            task = asyncio.create_task(a.service("unbind_kswitch_target", panel_tid=a.panel))
            await asyncio.sleep(0)
            self.b.client.state._ensure_discovered(a.panel)
        with self.assertRaises(a.pkg.HomeAssistantError):
            await task
        self.assertFalse(a.tx or a.client._mapping_pending)
        self.assertIn((a.panel, 1, 0), a.client.state.kswitch_bindings)

    async def test_stale_mapping_does_not_block_other_panels(self):
        a = self.a
        second_panel = "AA03000000000162"
        a.client.state._ensure_discovered(second_panel)
        a.client._session_bound.add(second_panel)
        for panel in (a.panel, second_panel):
            await a.service("bind_kswitch_target", panel_tid=panel, target_tid=a.tid, write_panel=False)
        self.b.client.state._ensure_discovered(a.panel)
        await a.rx("811500000100001001")
        self.assertEqual([d[1:9] for d in a.tx], [bytes.fromhex(second_panel)])

    async def test_queued_global_write_rechecks_panel_type(self):
        from custom_components.thinkhome_p9s.const import HW_TYPE_P8C

        a = self.a
        async with a.client._tx_lock:
            tasks = [asyncio.create_task(a.service("set_kswitch_setting", tid=a.panel, setting=setting,
                                                   mode=2, rgb="1:2:3")) for setting in ("A3", "A4", "A5")]
            await asyncio.sleep(0)
            a.rt.terminals[a.panel].hw_type = HW_TYPE_P8C
        for task in tasks:
            with self.assertRaises(a.pkg.HomeAssistantError):
                await task
        self.assertFalse(a.tx)

    async def test_relay_is_not_a_panel_for_global_settings(self):
        from custom_components.thinkhome_p9s.const import HW_TYPE_P8C

        a = self.a
        a.rt.terminals[a.tid].hw_type = HW_TYPE_P8C
        with self.assertRaises(a.pkg.HomeAssistantError):
            await a.service("set_kswitch_setting", tid=a.tid, setting="A3", mode=2)
        self.assertFalse(a.tx)

    async def test_global_settings_require_discovered_panel_even_with_one_gateway(self):
        a = self.a
        del a.entries["second"]
        for setting in ("A3", "A4", "A5"):
            with self.subTest(setting=setting), self.assertRaises(a.pkg.HomeAssistantError):
                await a.service("set_kswitch_setting", tid=a.other, setting=setting, mode=2, rgb="1:2:3")
        self.assertFalse(a.tx)
        await a.service("set_kswitch_setting", tid=bytes.fromhex(a.panel).hex(":"), setting="A3", mode=2)
        self.assertEqual((a.tx[0][1:9], a.tx[0][18:21]), (bytes.fromhex(a.coord), bytes.fromhex("A30002")))


class TestGatewaySetupRollback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from custom_components import thinkhome_p9s as pkg

        self.pkg = pkg
        self.client = base.P9SClient("192.0.2.10")
        self.client._run_loop = AsyncMock(side_effect=asyncio.Event().wait)
        self.client.stop = AsyncMock(wraps=self.client.stop)
        self.factory = self.enterContext(patch.object(pkg, "P9SClient", return_value=self.client))
        self.enterContext(patch.object(pkg, "Store", None))
        self.unload = []
        self.stop_unsub, self.update_unsub = Mock(), Mock()
        self.entry = SimpleNamespace(
            title="客厅", entry_id="entry", data={"host": "192.0.2.10", "coord_id": "001AC10499998880"}, options={},
            async_on_unload=self.unload.append, add_update_listener=Mock(return_value=self.update_unsub),
        )
        self.forward = AsyncMock()
        self.rollback = AsyncMock(return_value=True)
        self.hass = SimpleNamespace(
            data={}, bus=SimpleNamespace(async_listen_once=Mock(return_value=self.stop_unsub)),
            config_entries=SimpleNamespace(async_forward_entry_setups=self.forward,
                                           async_unload_platforms=self.rollback),
        )

    def assert_rolled_back(self):
        self.assertNotIn("entry", self.hass.data[self.pkg.DOMAIN])
        self.client.stop.assert_awaited_once()
        self.assertIsNone(self.client._task)
        self.assertFalse(self.client._event_callbacks)
        self.rollback.assert_awaited_once_with(self.entry, self.pkg.PLATFORMS)

    async def test_gateway_title_upgrade_and_dhcp(self):
        self.entry.title = "ThinkHome P9S (192.0.2.10 · 8880)"
        from custom_components.thinkhome_p9s.discovery import DiscoveredGateway
        self.hass.config_entries.async_get_entry = lambda key: self.entry
        self.hass.config_entries.async_update_entry = lambda entry, **kw: vars(entry).update(kw) is None
        await self.pkg.async_setup_entry(self.hass, self.entry)
        self.addAsyncCleanup(self.client.stop)
        self.assertEqual(self.entry.title, "ThinkHome Local (192.0.2.10 · 8880)")
        move = self.factory.call_args.kwargs["on_host_changed"]
        def endpoint(host):
            return DiscoveredGateway(host, 3030, self.entry.data["coord_id"], "tcp3030", 1)
        self.assertTrue(move(("192.0.2.10", 3030), endpoint("192.0.2.11")))
        self.assertEqual(self.entry.title, "ThinkHome Local (192.0.2.11 · 8880)")
        self.entry.title = "ThinkHome P9S (书房)"
        self.assertTrue(move(("192.0.2.11", 3030), endpoint("192.0.2.12")))
        self.assertEqual(self.entry.data["host"], "192.0.2.12")
        self.assertEqual(self.entry.title, "ThinkHome P9S (书房)")

    async def test_platform_error_and_retry(self):
        self.forward.side_effect = ImportError("platform")
        with self.assertRaisesRegex(ImportError, "platform"):
            await self.pkg.async_setup_entry(self.hass, self.entry)
        self.assert_rolled_back()
        self.client._run_loop.assert_not_called()
        self.forward.side_effect = None
        self.assertTrue(await self.pkg.async_setup_entry(self.hass, self.entry))
        self.addAsyncCleanup(self.client.stop)
        await asyncio.sleep(0)
        self.client._run_loop.assert_awaited_once()
        self.assertEqual(len(self.client._event_callbacks), 1)
        for remove in reversed(self.unload):
            remove()
        self.assertFalse(self.client._event_callbacks)
        self.stop_unsub.assert_called_once()
        self.update_unsub.assert_called_once()

    async def test_cancel_during_platform_forwarding(self):
        entered = asyncio.Event()

        async def forward(entry, platforms):
            entered.set()
            await asyncio.Event().wait()

        self.forward.side_effect = forward
        task = asyncio.create_task(self.pkg.async_setup_entry(self.hass, self.entry))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assert_rolled_back()
        self.client._run_loop.assert_not_called()

    async def test_start_failure_stops_live_task_and_removes_listeners(self):
        start = self.client.start

        async def fail_after_start():
            await start()
            await asyncio.sleep(0)
            raise RuntimeError("partial start")

        self.client.start = fail_after_start
        with self.assertRaisesRegex(RuntimeError, "partial start"):
            await self.pkg.async_setup_entry(self.hass, self.entry)
        self.client._run_loop.assert_awaited_once()
        self.assert_rolled_back()
        self.stop_unsub.assert_called_once()
        self.update_unsub.assert_called_once()

    async def test_cancel_after_start_does_not_unload_replacement(self):
        started = asyncio.Event()
        start = self.client.start

        async def start_and_wait():
            await start()
            started.set()
            await asyncio.Event().wait()

        self.client.start = start_and_wait
        task = asyncio.create_task(self.pkg.async_setup_entry(self.hass, self.entry))
        await asyncio.wait_for(started.wait(), 1)
        entries = self.hass.data[self.pkg.DOMAIN]
        replacement = entries["entry"] = self.pkg.ThinkHomeRuntime(base.P9SClient("192.0.2.11"), "001AC10499998881")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIs(entries["entry"], replacement)
        self.rollback.assert_not_awaited()
        self.client.stop.assert_awaited_once()
        self.assertIsNone(self.client._task)
        self.assertFalse(self.client._event_callbacks)
        self.stop_unsub.assert_called_once()
        self.update_unsub.assert_called_once()


class TestPanelServiceBounds(base.ApplicationHarness, unittest.IsolatedAsyncioTestCase):
    """Run service registration, entry setup, client and persistent journal together."""

    async def asyncSetUp(self):
        from tempfile import TemporaryDirectory
        from test_panel_store import FileStore

        self.root = self.enterContext(TemporaryDirectory())
        self.admin = SimpleNamespace(id="admin", is_admin=True, is_active=True)
        self.entry = SimpleNamespace(
            title="Test", entry_id="entry", options={}, data={"host": "example.invalid", "coord_id": self.coord},
            async_on_unload=lambda fn: self.addCleanup(fn), add_update_listener=lambda fn: lambda: None,
        )
        self.hass = SimpleNamespace(
            data={}, auth=SimpleNamespace(async_get_user=AsyncMock(return_value=self.admin)),
            services=SimpleNamespace(async_register=lambda domain, name, fn: self.services.update({name: fn})),
            config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock(), async_get_entry=lambda _: self.entry),
            bus=SimpleNamespace(async_fire=Mock(), async_listen_once=lambda *args: lambda: None),
        )
        self.backend = FileStore(self.root, f"{self.pkg.STORAGE_KEY_BINDINGS}.entry")
        self.factory = self.enterContext(patch.object(self.pkg, "Store", return_value=self.backend))
        self.context = SimpleNamespace(user_id="admin")
        self.fields = dict(panel_tid=self.panel, key_num=3, target_type="switch", target_tid=self.tid, channel=3)
        await self.setup_runtime()

    async def setup_runtime(self):
        c = self.client
        c._writer.close = lambda: None
        c._owns_terminal = lambda tid: self.pkg._owns_terminal(self.hass, c, tid)
        c.state.fw_version = "1.2.3"
        for tid, kind in ((self.panel, 0x13), (self.tid, 0x0B)):
            term = c.state._ensure_discovered(tid)
            term.hw_type, term.fw_version, term.physical_num = kind, "1.3.4", 1
        with patch.object(self.pkg, "P9SClient", return_value=c), patch.object(c, "start", new_callable=AsyncMock):
            await self.pkg.async_setup_entry(self.hass, self.entry)
        self.rt = self.hass.data[self.pkg.DOMAIN]["entry"]
        self.authorize = self.pkg.panel_authorizer(self.hass, self.entry, self.rt, self.context.user_id)
        self.addAsyncCleanup(c.stop)

    async def invoke(self, name, **data):
        await self.services[name](SimpleNamespace(data=data, context=self.context))

    async def test_raw_panel_families_denied_at_both_boundaries(self):
        before = self.client.panel_snapshot()
        self.assertFalse(before["pending"] or before["records"] or any(before["evidence"].values()))
        with patch.object(self.client, "async_send_raw", new_callable=AsyncMock) as send:
            for family in (97, "97", "0x61", 100, "100", "0x64", " 0X64 "):
                with self.subTest(family=family), self.assertRaises(self.pkg.HomeAssistantError):
                    await self.invoke("send_raw_command", tid=self.panel, family=family)
            send.assert_not_awaited()
        for family in (0x61, 0x64):
            for selector in (0x10, 0x0F):
                with self.subTest(family=family, selector=selector), self.assertRaises(ValueError):
                    await self.client.async_send_raw(self.panel, family, sel=selector)
        self.assertFalse(self.tx)
        self.assertFalse(self.backend.saved)
        after = self.client.panel_snapshot()
        self.assertIsNone(after["pending"])
        self.assertEqual(after["revision"], before["revision"])

    async def test_raw_other_families_still_send_exact_payload_and_respect_read_only(self):
        await self.invoke("send_raw_command", tid=self.tid, family="0x11", route=2, d20=240, d21=255)
        await self.client.async_send_raw(self.tid, 0x71, 3, sel=0x10, d18=1, d19=2, d20=3, d21=4)
        prefix = bytes(1) + bytes.fromhex(self.tid) + bytes(4)
        self.assertEqual(self.tx, [prefix + bytes.fromhex(body) for body in (
            "10110000020000F0FF", "107100000301020304",
        )])
        self.rt.read_only = True
        with self.assertRaises(self.pkg.HomeAssistantError):
            await self.invoke("send_raw_command", tid=self.tid, family=17)
        self.assertEqual(len(self.tx), 2)
        self.assertIsNone(self.client.panel_snapshot()["pending"])

    async def test_press_publication_rechecks_live_entry_runtime_and_source(self):
        # Exercise the HA bridge independently of transport-level identity checks.
        await self.rx("816100000300000002", self.panel)
        event = self.client.state.last_panel_button_event
        fire = self.hass.bus.async_fire
        fire.assert_called_once()
        fire.reset_mock()
        entries = self.hass.data[self.pkg.DOMAIN]
        for changed in (
            patch.dict(entries, entry=self.pkg.ThinkHomeRuntime(self.client, self.coord)),
            patch.object(self.hass.config_entries, "async_get_entry", return_value=None),
            patch.dict(self.entry.data, coord_id=self.other),
            patch.object(self.rt, "client", object()),
            patch.object(self.rt, "coord_id", self.other),
            patch.object(self.client.state, "coord_id", self.other),
            patch.object(self.client, "expected_coord_id", self.other),
            patch.object(self.client.state, "connected", False),
            patch.object(self.client.state, "ready", False),
            patch.dict(self.hass.data, {self.pkg._TRANSITIONS: {"entry"}}),
        ):
            with changed:
                self.client._emit_event(event)
                fire.assert_not_called()
        self.rt.read_only = True
        await self.rx("816100000300000002", self.panel)
        fire.assert_called_once()
        self.assertFalse(self.tx)

    async def calibrate(self, gesture=1):
        from custom_components.thinkhome_p9s.protocol import PanelKeyBinding

        snap = self.client.panel_snapshot()

        def identity(tid):
            return {k: snap["terminals"][tid][k] for k in ("hw_type", "model", "fw_version", "physical_num")}

        key = dict(key_num=3, subpanel=0, position="top", page="main", basis="record",
                   kind="ordinary", reserved_reason="", gestures=[gesture])
        panel = dict(**identity(self.panel), layout=dict(name="test", orientation="front"),
                     keys=[key], rule_version=1, gateway_fw_version="1.2.3")
        light = dict(**identity(self.tid), channels=[2, 3])
        slot = dict(entry_id="entry", coord_id=self.coord, panel_tid=self.panel, hw_type=19, retain=0,
                    subpanel=0, panel_id="", panel_num=0, key_num=3, gesture=gesture)
        old = PanelKeyBinding(self.panel, 3, gesture, 16, 10, 0, self.tid, 2, label="sample-private")
        original = dict(slot=slot, binding=old.to_dict(), updated_at="2026-01-01T00:00:00", source="operator")
        evidence = dict(panels={self.panel: panel}, lights={self.tid: light}, originals=[original])
        return await self.client.async_save_panel_evidence(
            evidence, generation=snap["generation"], revision=snap["revision"], authorize=self.authorize)

    async def test_migrate_via_setup_and_only_press_reaches_event_bus(self):
        from custom_components.thinkhome_p9s.protocol import PanelKeyBinding
        from custom_components.thinkhome_p9s.sensor import DynamicSensorManager

        self.backend.seed(dict(key_bindings=[PanelKeyBinding(self.panel, 3, 3, 48).to_dict()]))
        await self.reload()
        self.assertEqual(self.factory.call_args.args[1:3], (2, self.backend.key))
        self.assertFalse(self.client.state.panel_key_bindings)
        sensors = []
        DynamicSensorManager(self.rt, sensors.extend).sync_live_entities()
        sensor = next(e for e in sensors if e._spec.key == "panel_bindings")
        self.assertEqual(sensor.native_value, 0)
        self.assertEqual(sensor.extra_state_attributes["history_count"], 1)
        for body in ("1f610000013000000303", "1f610000033000000303", "116100000300000003"):
            await self.rx(body, self.panel)
        self.hass.bus.async_fire.assert_not_called()
        for code, old, meaning in (("03", "long", "triple"), ("f0", "release", "long")):
            await self.rx("8161000003000000" + code, self.panel)
            event, payload = self.hass.bus.async_fire.call_args.args
            self.assertEqual(event, self.pkg.EVENT_PANEL_BUTTON_PRESS)
            self.assertEqual(payload["gesture"], int(code, 16))
            self.assertEqual((payload["gesture_name"], payload["gesture_semantic"]), (old, meaning))
        self.assertEqual(self.hass.bus.async_fire.call_count, 2)
        self.assertEqual(self.backend.saved, 1)

    async def reload(self):
        writer = self.client._writer
        await self.client.stop()
        self.client = base.P9SClient("example.invalid")
        self.client.state.connected = self.client.state.ready = True
        self.client.state.coord_id = self.coord
        self.client._session_bound.update((self.panel, self.tid))
        self.client._writer = writer
        await self.setup_runtime()

    async def test_inherited_keys_and_numeric_climate_restart_with_exact_relay(self):
        from custom_components.thinkhome_p9s.protocol import KSwitchBinding, PanelKeyBinding

        alias = self.panel[:8] + "\t" + self.panel[8:]
        self.backend.seed(dict(key_bindings=[
            PanelKeyBinding(alias, 2, 1, 48).to_dict(), PanelKeyBinding(self.panel, 1, 1, 48).to_dict(),
        ], kswitch_bindings=[
            KSwitchBinding(self.panel, 1, 0, self.tid, 3, 1).to_dict(),
            KSwitchBinding(self.panel, 2, 1, self.tid, 4, 0).to_dict(),
        ]))
        for n in (1, 2):
            await self.reload()
            snap = self.client.panel_snapshot()
            self.assertFalse(snap["storage_error"] or self.client.state.panel_key_bindings)
            self.assertEqual([r["state"] for r in snap["records"]], ["history", "history"])
            await self.rx("816200000111000001", self.panel)
            await self.rx("816200000221000000", self.panel)
            self.assertEqual(len(self.tx), n)
            self.assertEqual(self.tx[-1][1:9], bytes.fromhex(self.tid))
            self.assertEqual(self.tx[-1][13:].hex(), "101600000400040000")
            self.assertEqual(self.backend.saved, 1)

    async def test_broken_journal_rejects_all_mapping_entry_points_before_control(self):
        from custom_components.thinkhome_p9s.protocol import KSwitchBinding, PanelKeyBinding

        ac = KSwitchBinding(self.panel, 1, 0, self.tid, 3, False).to_dict()
        key = PanelKeyBinding(self.panel, 1, 1, 48).to_dict()
        for keys, mappings in (([key, dict(key, key_num="bad")], [ac]),
                               ([key], [ac, dict(ac, panel_route=0)])):
            self.backend.seed(dict(key_bindings=keys, kswitch_bindings=mappings))
            before = self.backend.path.read_bytes()
            await self.reload()
            self.assertTrue(self.client.panel_snapshot()["storage_error"])
            self.client._session_bound.clear()
            with patch.object(self.client, "_prepare_control", AsyncMock()) as prepare:
                for write in (False, True):
                    for name, extra in (("bind_kswitch_target", dict(target_tid=self.tid)),
                                        ("unbind_kswitch_target", {})):
                        with self.subTest(name=name, write=write), self.assertRaisesRegex(
                                self.pkg.HomeAssistantError, "存储"):
                            await self.invoke(name, panel_tid=self.panel, write_panel=write,
                                              wait_ack=True, **extra)
                    with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
                        await self.invoke("bind_panel_climate", panel_tid=self.panel, target_tid=self.tid,
                                          bind=write, wait_ack=False)
                    with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
                        await self.invoke("set_kswitch_setting", tid=self.panel, setting="A0",
                                          set_cmd=1 if write else 2, mapping_sequence=self.tid,
                                          mapping_route=1, mapping_type=1)
                with self.assertRaises(self.pkg.HomeAssistantError):
                    await self.invoke("send_raw_command", tid=self.panel, family=0x62, sel=15, d18=0xA0)
                await self.rx(f"1F62000001A00101{self.tid}0100", self.panel)
                await self.rx("816200000111000001", self.panel)
                prepare.assert_not_awaited()
            self.assertFalse(self.client.state.kswitch_bindings or self.tx or self.backend.saved)
            self.assertFalse(self.client._mapping_pending or self.client._mapping_saves)
            self.assertEqual(self.backend.path.read_bytes(), before)

    async def test_local_mapping_staged_until_verified_and_delete_failure_visible(self):
        args = dict(panel_tid=self.panel, write_panel=False)
        key = self.panel, 1, 0
        self.backend.resume.clear()
        try:
            task = asyncio.create_task(self.invoke("bind_kswitch_target", target_tid=self.tid, **args))
            await asyncio.wait_for(self.backend.entered.wait(), 1)
            self.assertFalse(task.done() or self.client.state.kswitch_bindings)
            await self.rx("816200000111000001", self.panel)
            with self.assertRaises(self.pkg.HomeAssistantError):
                await self.invoke("bind_kswitch_target", target_tid=self.tid, **args)
        finally:
            self.backend.resume.set()
        await task
        self.assertFalse(self.tx)
        before = self.backend.path.read_bytes()
        old = self.client.state.kswitch_bindings[key]
        self.backend.fail = True
        self.backend.entered.clear()
        self.backend.resume.clear()
        try:
            task = asyncio.create_task(self.invoke("unbind_kswitch_target", **args))
            await asyncio.wait_for(self.backend.entered.wait(), 1)
            await self.rx("816200000111000001", self.panel)
            await self.rx("811500000100001001")
            await self.rx("206200000111000000", self.panel)
            self.assertIs(self.client.state.kswitch_bindings[key], old)
        finally:
            self.backend.resume.set()
        with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
            await task
        self.assertIs(self.client.state.kswitch_bindings[key], old)
        self.assertEqual(self.backend.path.read_bytes(), before)
        await self.rx("816200000111000001", self.panel)
        self.assertFalse(self.tx)
        self.backend.fail = False
        await self.reload()
        self.assertEqual(self.client.state.kswitch_bindings[key], old)
        await self.invoke("unbind_kswitch_target", **args)
        await self.reload()
        self.assertFalse(self.client.state.kswitch_bindings or self.tx)

    async def test_local_save_exception_and_readback_failure_never_publish_or_send(self):
        for fail_after in (False, True):
            original = self.backend.async_save

            async def fail(data):
                if fail_after:
                    await original(data)
                else:
                    raise OSError("unwritable")

            async def read():
                if self.backend.saved:
                    raise OSError("unreadable")
                return None

            with patch.object(self.backend, "async_save", fail), patch.object(self.rt.bindings_store, "_read", read):
                with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
                    await self.invoke("bind_kswitch_target", panel_tid=self.panel, target_tid=self.tid,
                                      write_panel=False)
            with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
                await self.invoke("bind_kswitch_target", panel_tid=self.panel, target_tid=self.tid)
            await self.rx("816200000111000001", self.panel)
            self.assertFalse(self.client.state.kswitch_bindings or self.tx)
            if not fail_after:
                await self.reload()

    async def test_ack_save_failure_blocks_relay_reissue_and_does_not_hold_journal_over_ack(self):
        args = dict(panel_tid=self.panel, target_tid=self.tid, wait_ack=True)
        binding = asyncio.create_task(self.invoke("bind_kswitch_target", **args))
        await self.sent()
        store = self.rt.bindings_store
        block = dict(slot=None, expected={"op": 4}, reason="unknown")
        await asyncio.wait_for(store.isolate([block], revision=0), 1)
        before = self.backend.path.read_bytes()
        self.backend.fail = True
        self.backend.entered.clear()
        self.backend.resume.clear()
        echo = f"1F62000001A00101{self.tid}0100"
        try:
            await self.rx(echo, self.panel)
            await asyncio.wait_for(self.backend.entered.wait(), 1)
            self.assertFalse(binding.done())
            await self.rx(echo, self.panel)
            await self.rx("816200000111000001", self.panel)
            self.assertEqual(len(self.tx), 1)
        finally:
            self.backend.resume.set()
        with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
            await binding
        with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
            await self.invoke("bind_kswitch_target", **args)
        await self.rx(echo, self.panel)
        await self.rx("816200000111000001", self.panel)
        self.assertFalse(self.client.state.kswitch_bindings or self.client._mapping_pending)
        self.assertEqual(self.backend.path.read_bytes(), before)
        self.assertEqual((await store.load())["blocks"], [block])
        self.assertEqual(len(self.tx), 1)

    async def _local_route(self, route=1):
        await self.invoke("bind_kswitch_target", panel_tid=self.panel, target_tid=self.tid,
                          target_route=route, write_panel=False)

    async def _retarget(self, wait=True):
        await self._local_route()
        task = asyncio.create_task(self.invoke("bind_kswitch_target", panel_tid=self.panel,
                                               target_tid=self.tid, target_route=2, wait_ack=wait))
        self.assertEqual((await self.sent())[18], 0xA0)
        row, = (await self.backend.async_load())["kswitch_bindings"]
        self.assertIs(row["relay_suspended"], True)
        self.assertEqual(row["target_route"], 1)
        return task

    async def _check_paused(self):
        count = len(self.tx)
        await self.rx("811500000100001001")
        await self.rx("206200000111000000", self.panel)
        await self.rx("816200000111000001", self.panel)
        self.assertEqual(len(self.tx), count)

    async def test_unload_drains_claimed_mapping_before_removing_owner(self):
        task = await self._retarget()
        store = self.rt.bindings_store
        read = store._read
        entered, resume = asyncio.Event(), asyncio.Event()

        async def slow_read():
            entered.set()
            await resume.wait()
            return await read()

        self.hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        with patch.object(store, "_read", slow_read):
            await self.rx(f"1F62000001A00101{self.tid}0200", self.panel)
            await asyncio.wait_for(entered.wait(), 1)
            unloading = asyncio.create_task(self.pkg.async_unload_entry(self.hass, self.entry))
            try:
                await asyncio.wait_for(self.client._stop_event.wait(), 1)
                self.assertIs(self.hass.data[self.pkg.DOMAIN]["entry"], self.rt)
                self.assertFalse(await self.authorize())
                with self.assertRaises(self.pkg.HomeAssistantError):
                    await asyncio.wait_for(self._local_route(3), 1)
                self.assertFalse(unloading.done())
            finally:
                resume.set()
            self.assertTrue(await asyncio.wait_for(unloading, 1))
            await asyncio.wait_for(task, 1)
        self.assertNotIn("entry", self.hass.data[self.pkg.DOMAIN])
        await self.reload()
        await self.rx("816200000111000001", self.panel)
        self.assertEqual(len(self.tx), 2)
        self.assertEqual(self.tx[-1][17], 2)

    async def test_failed_platform_unload_reopens_mapping_service(self):
        async def decline(*args):
            with self.assertRaises(self.pkg.HomeAssistantError):
                await self._local_route()
            return False

        self.hass.config_entries.async_unload_platforms = decline
        self.assertFalse(await self.pkg.async_unload_entry(self.hass, self.entry))
        self.assertTrue(await self.authorize())
        await self._local_route()
        self.assertEqual(self.backend.saved, 1)

    async def _key_retry_after_retarget(self, wait):
        await self.calibrate()
        task = await self._retarget(wait)
        if not wait:
            await task
        key = asyncio.create_task(self.invoke("bind_panel_key", **self.fields))
        self.assertEqual((await self.sent())[14], 0x61)
        self.backend.fail = True
        await self.rx("1f61000001100b000301", self.panel)
        with self.assertRaises(self.pkg.HomeAssistantError):
            await key
        self.assertTrue(self.client.panel_snapshot()["storage_error"])
        self.backend.fail = False
        with self.assertLogs(base.P9SClient.__module__, level="WARNING") as logs:
            await self.rx(f"1F62000001A00101{self.tid}0200", self.panel)
            await asyncio.gather(*self.client._mapping_saves.values(), return_exceptions=True)
            if wait:
                with self.assertRaisesRegex(self.pkg.HomeAssistantError, "已确认.*未核实.*勿重发"):
                    await task
        self.assertIn("storage unverified", " ".join(logs.output))
        await self.client.async_retry_panel_save()
        self.assertFalse(self.client.panel_snapshot()["storage_error"])
        await self._check_paused()
        await self.reload()
        snap = self.client.panel_snapshot()
        self.assertFalse(snap["pending"] or snap["blocks"] or snap["storage_error"])
        self.assertEqual(snap["records"][0]["binding"]["target_channel"], 3)
        await self._check_paused()
        self.assertEqual(len(self.tx), 2)
        await self._local_route(2)
        await self.reload()
        await self.rx("816200000111000001", self.panel)
        self.assertEqual(len(self.tx), 3)
        self.assertEqual(self.tx[-1][17], 2)

    async def test_key_retry_cannot_resume_acknowledged_old_target(self):
        await self._key_retry_after_retarget(True)

    async def test_background_ack_survives_key_retry_without_old_relay(self):
        await self._key_retry_after_retarget(False)

    async def test_guard_save_failure_precedes_even_session_bind(self):
        await self._local_route()
        before = self.backend.path.read_bytes()
        self.client._session_bound.clear()
        self.backend.fail = True
        with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储.*未发送") as err:
            await self.invoke("unbind_kswitch_target", panel_tid=self.panel, wait_ack=True)
        self.assertNotIn("已确认", str(err.exception))
        self.assertFalse(self.tx or self.client._mapping_pending)
        self.assertEqual(self.backend.path.read_bytes(), before)

    async def test_guard_blocks_concurrent_use_and_survives_ack_timeout(self):
        await self._local_route()
        self.backend.entered.clear()
        self.backend.resume.clear()
        task = asyncio.create_task(self.client.async_unbind_kswitch_target(
            self.panel, 1, wait_ack=True, timeout=0.01))
        try:
            await asyncio.wait_for(self.backend.entered.wait(), 1)
            await self._check_paused()
            with self.assertRaises(self.pkg.HomeAssistantError):
                await self._local_route(3)
            self.assertFalse(self.tx)
        finally:
            self.backend.resume.set()
        self.assertFalse(await task)
        await self.reload()
        await self._check_paused()
        self.assertEqual(len(self.tx), 1)

    async def test_unbind_ack_write_refused_keeps_slot_paused_on_restart(self):
        await self._local_route()
        task = asyncio.create_task(self.invoke("unbind_kswitch_target", panel_tid=self.panel, wait_ack=True))
        await self.sent()
        self.backend.fail = True
        await self.rx(f"1F62000001A00201{self.tid}0100", self.panel)
        with self.assertRaisesRegex(self.pkg.HomeAssistantError, "已确认.*未核实.*勿重发"):
            await task
        self.backend.fail = False
        await self.reload()
        await self._check_paused()
        await self.invoke("unbind_kswitch_target", panel_tid=self.panel, write_panel=False)
        self.assertFalse((await self.backend.async_load())["kswitch_bindings"])
        self.assertEqual(len(self.tx), 1)

    async def test_ack_readback_failure_recovers_only_verified_disk_route(self):
        task = await self._retarget()
        store = self.rt.bindings_store
        read, saved = store._read, self.backend.saved

        async def fail_readback():
            if self.backend.saved > saved:
                raise OSError("readback failed")
            return await read()

        with patch.object(store, "_read", fail_readback):
            await self.rx(f"1F62000001A00101{self.tid}0200", self.panel)
            with self.assertRaisesRegex(self.pkg.HomeAssistantError, "已确认.*未核实.*勿重发"):
                await task
        self.assertTrue(store._climate_failed)
        await self._check_paused()
        await self.reload()
        await self.rx("816200000111000001", self.panel)
        self.assertEqual(len(self.tx), 2)
        self.assertEqual(self.tx[-1][17], 2)

    async def test_local_ownership_refusal_does_not_disable_healthy_slot(self):
        await self._local_route()
        await self.invoke("bind_kswitch_target", panel_tid=self.panel, panel_route=2,
                          target_tid=self.other, write_panel=False)
        other = base.ApplicationHarness()
        other.setUp()
        other.rt.coord_id = other.client.state.coord_id = "001AC10499998881"
        other.client.state._ensure_discovered(self.other)
        self.hass.data[self.pkg.DOMAIN]["second"] = other.rt
        with self.assertRaisesRegex(self.pkg.HomeAssistantError, "归属"):
            await self.invoke("unbind_kswitch_target", panel_tid=self.panel, panel_route=2, write_panel=False)
        self.assertEqual(self.backend.saved, 2)
        self.assertFalse(self.rt.bindings_store._climate_failed)
        await self.rx("816200000111000001", self.panel)
        self.assertEqual([frame[17] for frame in self.tx], [1])

    async def _ack_during_key_finish(self, wait_ack):
        await self.calibrate()
        queued = asyncio.Event()

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                if self.locked():
                    queued.set()
                return await super().acquire()

        self.rt.bindings_store._lock = ObservedLock()
        climate = asyncio.create_task(self.invoke("bind_panel_climate", panel_tid=self.panel,
                                                  target_tid=self.tid, route=3, wait_ack=wait_ack))
        await self.sent()
        key = asyncio.create_task(self.invoke("bind_panel_key", **self.fields))
        await self.sent()
        self.backend.entered.clear()
        self.backend.resume.clear()
        try:
            await self.rx("1f61000001100b000301", self.panel)
            await asyncio.wait_for(self.backend.entered.wait(), 1)
            await self.rx(f"1F62000001A00101{self.tid}0300", self.panel)
            await asyncio.wait_for(queued.wait(), 1)
            self.assertFalse(self.client.state.kswitch_bindings or self.client._mapping_pending)
            self.assertEqual(climate.done(), not wait_ack)
            self.assertFalse(key.done())
        finally:
            self.backend.resume.set()
        await asyncio.wait_for(asyncio.gather(key, climate), 1)
        await self.reload()  # stop also drains a non-waiting caller's save
        snap = self.client.panel_snapshot()
        self.assertFalse(snap["pending"] or snap["storage_error"] or snap["blocks"])
        self.assertEqual(snap["records"][0]["binding"]["target_channel"], 3)
        mapping, = self.client.state.kswitch_bindings.values()
        self.assertEqual((mapping.target_tid, mapping.target_route), (self.tid, 3))
        self.assertIs(mapping.direct_connection, True)
        self.assertEqual(len(self.tx), 2)

    async def test_waiting_climate_ack_queues_during_key_finish(self):
        await self._ack_during_key_finish(True)

    async def test_nonwaiting_climate_ack_queues_during_key_finish(self):
        await self._ack_during_key_finish(False)

    async def test_mapping_rechecks_disk_after_tx_queue(self):
        ready = asyncio.Event()

        async def prepared(tid):
            ready.set()

        with patch.object(self.client, "_prepare_control", prepared):
            async with self.client._tx_lock:
                task = asyncio.create_task(self.invoke("bind_kswitch_target", panel_tid=self.panel,
                                                       target_tid=self.tid))
                await asyncio.wait_for(ready.wait(), 1)
                self.backend.path.write_bytes(b"{")
            with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
                await task
        self.assertEqual(self.backend.path.read_bytes(), b"{")
        self.assertFalse(self.client._mapping_pending or self.tx or self.backend.saved)

    async def test_stale_disk_and_missing_backend_reject_mapping_before_tx(self):
        self.backend.path.write_bytes(b"{")
        with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
            await self.invoke("bind_kswitch_target", panel_tid=self.panel, target_tid=self.tid)
        self.assertEqual(self.backend.path.read_bytes(), b"{")
        with patch.object(self.pkg, "Store", None):
            await self.reload()
        with self.assertRaisesRegex(self.pkg.HomeAssistantError, "存储"):
            await self.invoke("bind_kswitch_target", panel_tid=self.panel, target_tid=self.tid, write_panel=False)
        self.assertFalse(self.tx or self.backend.saved or self.client.state.kswitch_bindings)

    async def test_legacy_service_after_reload_and_revocation(self):
        await self.calibrate()
        self.assertFalse(self.tx or self.client.state.panel_key_bindings)
        self.assertEqual(self.backend.saved, 1)
        before = self.authorize
        await self.reload()
        self.assertFalse(await before())
        task = asyncio.create_task(self.invoke("bind_panel_key", **self.fields))
        self.assertEqual((await self.sent())[13:].hex(), "0f61000001100b000301")
        await self.rx("1f61000001100b000301", self.panel)
        await task
        snap = self.client.panel_snapshot()
        self.assertEqual(self.backend.saved, 3)
        self.assertEqual(snap["records"][0]["previous"]["source"], "operator")
        self.assertFalse(snap["evidence"]["originals"])
        self.assertEqual(self.hass.bus.async_fire.call_count, 0)
        await self.reload()
        row = self.client.panel_snapshot()["records"][0]
        self.assertEqual(row, snap["records"][0])
        previous = row["previous"]["binding"]
        restore = dict(self.fields, target_tid=previous["target_tid"], channel=previous["target_channel"])
        task = asyncio.create_task(self.invoke("bind_panel_key", **restore))
        self.assertEqual((await self.sent())[13:].hex(), "0f61000001100a000301")
        await self.rx("1f61000001100a000301", self.panel)
        await task
        snap = self.client.panel_snapshot()
        restored, = snap["records"]
        self.assertEqual(restored["binding"]["target_channel"], 2)
        self.assertEqual(restored["previous"]["binding"], row["binding"])
        self.assertNotIn("previous", restored["previous"])
        self.assertFalse(snap["evidence"]["originals"] or snap["pending"] or snap["blocks"])
        with self.assertRaises(self.pkg.HomeAssistantError):
            await self.invoke("bind_panel_key", **restore)  # no change
        await self.client.async_save_panel_evidence(
            dict(panels={}, lights={}, originals=[]), revision=snap["revision"],
            generation=snap["generation"], authorize=self.authorize)
        with self.assertRaises(self.pkg.HomeAssistantError):
            await self.invoke("unbind_panel_key", panel_tid=self.panel, key_num=3)
        self.assertEqual(len(self.tx), 2)

    async def test_post_save_read_error_retries_locally_without_second_frame(self):
        await self.calibrate()
        store = self.rt.bindings_store
        read = store._read

        async def fail_on_confirmation():
            if self.backend.saved == 3:
                raise OSError("temporary readback failure")
            return await read()

        with patch.object(store, "_read", side_effect=fail_on_confirmation):
            task = asyncio.create_task(self.invoke("bind_panel_key", **self.fields))
            await self.sent()
            await self.rx("1f61000001100b000301", self.panel)
            with self.assertRaises(self.pkg.HomeAssistantError):
                await task
        snap = self.client.panel_snapshot()
        self.assertTrue(snap["storage_error"])
        self.assertFalse(snap["records"])
        disk = await self.backend.async_load()
        self.assertEqual(len(disk["records"]), 1)
        await self.client.async_retry_panel_save()
        snap = self.client.panel_snapshot()
        self.assertEqual(snap["records"], disk["records"])
        self.assertFalse(snap["storage_error"] or snap["pending"])
        self.assertEqual((len(self.tx), self.backend.saved), (1, 3))
        await self.reload()
        self.assertEqual(self.client.panel_snapshot()["records"], disk["records"])

    async def test_missing_identity_inactive_and_restricted_arguments(self):
        await self.calibrate()
        self.context = None
        with self.assertRaises(self.pkg.HomeAssistantError):
            await self.invoke("bind_panel_key", **self.fields, user_id="admin")
        self.context = SimpleNamespace(user_id="admin")
        self.admin.id = "other"
        with self.assertRaises(self.pkg.HomeAssistantError):
            await self.invoke("bind_panel_key", **self.fields)
        self.admin.id = "admin"
        for field in ("is_admin", "is_active"):
            setattr(self.admin, field, False)
            with self.assertRaises(self.pkg.HomeAssistantError):
                await self.invoke("bind_panel_key", **self.fields)
            setattr(self.admin, field, True)
        for extra in (dict(register_spare=True), dict(spare_grant=True), dict(gesture=True), dict(key_num=True),
                      dict(channel=True), dict(key_num=256), dict(panel_tid=self.other),
                      dict(target_tid=self.other), dict(global_ch=10), dict(gesture="0xFD")):
            with self.assertRaises(self.pkg.HomeAssistantError):
                await self.invoke("bind_panel_key", **{**self.fields, **extra})
        for fields in (dict(family=97), dict(family="0x61"), dict(family=353), dict(family=-159),
                       dict(family=17, d19=True), dict(family=17, d21=-1), dict(family=17, sel=256)):
            with self.assertRaises(self.pkg.HomeAssistantError):
                await self.invoke("send_raw_command", tid=self.panel, **fields)
        self.assertFalse(self.tx)
        self.assertEqual(self.backend.saved, 1)

    async def test_admin_or_read_only_change_in_send_queue(self):
        await self.calibrate()
        for change in ("revoke", "read_only", "unload"):
            self.backend.entered.clear()
            async with self.client._tx_lock:
                task = asyncio.create_task(self.invoke("bind_panel_key", **self.fields))
                await asyncio.wait_for(self.backend.entered.wait(), 1)
                if change == "revoke":
                    self.admin.is_admin = False
                elif change == "read_only":
                    self.entry.options[self.pkg.CONF_READ_ONLY] = True
                else:
                    self.hass.data[self.pkg.DOMAIN].pop("entry")
            with self.assertRaises(self.pkg.HomeAssistantError):
                await task
            self.admin.is_admin = True
            self.entry.options.clear()
            self.hass.data[self.pkg.DOMAIN]["entry"] = self.rt
            self.assertFalse(self.tx)
            self.assertIsNone(self.client.panel_snapshot()["pending"])

    async def test_gesture_aliases_and_authorized_wall_binding(self):
        for alias, code in (("long", 3), ("长按", 3), ("release", 240), ("释放", 240), ("240", 240)):
            with patch.object(self.client, "async_bind_panel_key", new_callable=AsyncMock) as bind:
                await self.invoke("bind_panel_key", **self.fields, gesture=alias)
                self.assertEqual(bind.call_args.kwargs["gesture"], code)
            with patch.object(self.client, "async_unbind_panel_key", new_callable=AsyncMock) as unbind:
                await self.invoke("unbind_panel_key", panel_tid=self.panel, key_num=3, gesture=alias)
                self.assertEqual(unbind.call_args.kwargs["gesture"], code)
        await self.calibrate(3)
        await self.invoke("set_wall_switch", tid=self.panel, set_cmd=1, category="30", switch_num=3, switch_act=3)
        self.assertEqual((await self.sent())[13:].hex(), "0f610000013000000303")
        await self.rx("1f610000013000000303", self.panel)
        await self.client._keys.flush()
        self.assertEqual(len(self.client.state.panel_key_bindings), 1)

    async def test_diagnostic_omits_ids_raw_frames_and_operator_labels(self):
        from custom_components.thinkhome_p9s.diagnostics import build_diagnostics_payload

        await self.calibrate()
        st = self.client.state
        st.cmd90_samples[self.panel, 31, 97, 1] = {"body_hex": "private-frame"}
        st.recent_frames.append({"fam": "0x61", "tid": self.panel, "body_hex": "private-frame"})
        diag = build_diagnostics_payload(self.rt, self.entry)
        self.assertEqual(diag["panel_bindings"]["operator_original_count"], 1)
        self.assertEqual(diag["panel_bindings"]["key_bindings_count"], 0)
        for value in ("private-frame", "sample-private", self.panel, self.coord, self.tid):
            self.assertNotIn(value, str(diag))
