"""Offline P9S host observations through entry setup, the client and HA diagnostics."""

import asyncio
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import test_thinkhome_p9s as base
from test_panel_automation import EVENT, press
from test_panel_store import FileStore

from custom_components.thinkhome_p9s.diagnostics import async_get_config_entry_diagnostics


class TestGatewayKeyReports(base.ApplicationHarness, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = FileStore(self.enterContext(TemporaryDirectory()))
        self.entry = NS(
            entry_id="entry", title="Test", data={"host": self.client.host, "coord_id": self.coord},
            options={"read_only": True}, async_on_unload=self.addCleanup,
            add_update_listener=lambda fn: lambda: None,
        )
        self.events = []
        self.registered = {}
        self.hass.bus = NS(async_listen_once=lambda *args: lambda: None,
                           async_fire=lambda name, data: self.events.append((name, data)))
        self.hass.config_entries = NS(
            async_get_entry=self.registered.get,
            async_forward_entry_setups=AsyncMock(),
            async_unload_platforms=AsyncMock(return_value=True),
        )
        # Keep the entry's real ownership and permission callbacks. Reuse the harness writer only.
        self.client = await self.attach(self.entry, self.backend, self.client._writer)
        self.rt = self.entries["entry"]
        self.state = self.client.state
        await self.identify(self.tid, 0x38)

    async def attach(self, entry, backend, writer):
        self.registered[entry.entry_id] = entry
        writer.close = lambda: None
        with (patch.object(self.pkg, "Store", return_value=backend),
              patch.object(base.P9SClient, "start", AsyncMock())):
            self.assertTrue(await self.pkg.async_setup_entry(self.hass, entry))
        client = self.entries[entry.entry_id].client
        self.addAsyncCleanup(client.stop)
        client._writer = writer
        client._session_bound.update((self.tid, self.other, self.panel))
        client.state.connected = client.state.ready = True
        await self.receive(7, entry.data["coord_id"] + "0002050038010203", client)
        return client

    async def second_gateway(self, coord=None):
        entry = NS(**vars(self.entry))
        entry.entry_id = "second"
        entry.data = {"host": "192.0.2.11", "coord_id": coord or "001AC10499998881"}
        backend = FileStore(self.enterContext(TemporaryDirectory()))
        return await self.attach(entry, backend, NS(**vars(self.client._writer)))

    async def unload_second(self):
        self.assertTrue(await self.pkg.async_unload_entry(self.hass, self.registered["second"]))
        self.assertNotIn("second", self.entries)

    async def receive(self, cmd, data, client=None):
        raw = base.build_5a(0, cmd, bytes.fromhex(data))
        frame, = base.StreamParser5A().feed(raw)
        return await (client or self.client)._handle_frame(frame)

    async def identify(self, tid, hw, client=None):
        await self.receive(7, tid + f"000506{hw:04X}01030400", client)

    async def check_reports(self, *expected, entry=None, ready=True):
        diag = await async_get_config_entry_diagnostics(self.hass, entry or self.entry)
        self.assertIs(diag.get("gateway_key_observation_ready"), ready)
        rows = diag.get("gateway_key_reports")
        self.assertIsInstance(rows, list, "Missing top-level gateway_key_reports list")
        self.assertEqual(rows, [dict(key_num=k, gesture=g, count=n) for k, g, n in expected])
        for row in rows:
            for value in row.values():
                self.assertIs(type(value), int)
        return diag

    async def test_download_adds_only_observation_ready_before_first_report(self):
        m21_fields = set("""
            integration entry gateway gateway_key_reports terminals ac_zones ac_scan floor_zones
            env_sensors power_meters resource_settings dimmer_groups driver_types fresh_airs
            legacy_locks kswitch_bindings water_heaters machinery_airs remote_controls
            system_settings raw_devices panel_bindings cmd07_samples cmd90_samples recent_frames
        """.split())
        diag = await self.check_reports()
        self.assertEqual(set(diag), m21_fields | {"gateway_key_observation_ready"})
        self.assertFalse(self.rt.write_allowed)
        await self.rx(press())
        await self.check_reports((3, 2, 1))
        self.assertFalse(self.events or self.tx)

    async def test_identification_and_session_readiness_in_either_order(self):
        for identify_first in (True, False):
            with self.subTest(identify_first=identify_first):
                peer = await self.second_gateway()
                entry = self.registered["second"]
                peer.state.ready = not identify_first
                if identify_first:
                    await self.identify(self.other, 0x38, peer)
                await self.check_reports(entry=entry, ready=False)
                await self.receive(0x90, self.other + "FFFE01" + press(121), peer)
                if identify_first:
                    peer.state.ready = True
                else:
                    await self.identify(self.other, 0x38, peer)
                await self.check_reports(entry=entry)
                await self.receive(0x90, self.other + "FFFE01" + press(121), peer)
                await self.check_reports((121, 2, 1), entry=entry)
                await self.unload_second()
        self.assertFalse(self.events or self.tx)

    async def test_repeated_downloads_are_passive_and_do_not_consume_reports(self):
        await self.identify(self.panel, 0x13)
        await self.rx(press(), self.panel)
        previous = self.state.last_panel_button_event.copy()
        self.events.clear()
        emitted = []
        self.addCleanup(self.client.add_event_listener(emitted.append))
        saved = self.backend.saved
        snapshot = self.client.panel_snapshot()
        for count in (0, 1, 2):
            if count:
                await self.rx(press())
            expected = [(3, 2, count)] if count else []
            with self.assertNoLogs(self.pkg.__name__, level="DEBUG"):
                for _ in range(2):
                    await self.check_reports(*expected)
                await asyncio.sleep(0)
            self.assertEqual(self.state.last_panel_button_event, previous)
            self.assertEqual(self.client.panel_snapshot(), snapshot)
            self.assertEqual(self.backend.saved, saved)
            self.assertFalse(self.events or emitted or self.tx or self.rt.write_allowed)

    async def test_identical_traffic_with_and_without_intermediate_downloads(self):
        peer = await self.second_gateway()
        entry = self.registered["second"]
        await self.identify(self.other, 0x38, peer)
        # Only the first entry is sampled while both receive identical key reports.
        for count in (1, 2):
            await self.rx(press(121))
            await self.receive(0x90, self.other + "FFFE01" + press(121), peer)
            await self.check_reports((121, 2, count))
        snapshot = await self.check_reports((121, 2, 2))
        await self.check_reports((121, 2, 2), entry=entry)
        await self.rx(press(121))
        await self.check_reports((121, 2, 3))
        await self.check_reports((121, 2, 2), entry=entry)
        self.assertEqual(snapshot["gateway_key_reports"][0]["count"], 2)
        self.assertFalse(self.events or self.tx)

    async def test_read_only_toggle_does_not_gate_observation(self):
        for count, read_only in enumerate((True, False, True), 1):
            self.entry.options["read_only"] = self.rt.read_only = read_only
            await self.rx(press())
            await self.check_reports((3, 2, count))
            self.assertIs(self.rt.write_allowed, not read_only)
        self.assertFalse(self.events or self.tx)

    async def test_one_ownership_decision_per_download_even_when_empty(self):
        for expected in ((), ((3, 2, 1),)):
            if expected:
                await self.rx(press())
            with (patch.object(self.hass.config_entries, "async_get_entry",
                               wraps=self.registered.get) as lookup,
                  patch.object(self.client, "panel_snapshot", wraps=self.client.panel_snapshot) as snapshot):
                await self.check_reports(*expected)
                lookup.assert_called_once_with(self.entry.entry_id)
                snapshot.assert_called_once_with()

    async def test_invalid_download_discards_old_total_even_without_another_press(self):
        for field, value in (("ready", False), ("host_tid", self.other)):
            with self.subTest(field=field):
                await self.rx(press())
                with patch.object(self.state, field, value):
                    await self.check_reports(ready=False)
                await self.check_reports()
        self.assertFalse(self.events or self.tx)

    async def test_numeric_order_and_repeated_frames_across_both_ranges(self):
        for key, gesture in ((240, 240), (121, 4), (120, 3), (1, 2), (121, 1), (121, 4), (1, 2)):
            await self.rx(press(key, gesture))
        await self.check_reports((1, 2, 2), (120, 3, 1), (121, 1, 1), (121, 4, 2), (240, 240, 1))

    async def test_full_logical_range_and_independent_gestures(self):
        gestures = (1, 2, 3, 4, 240)
        for gesture in reversed(gestures):
            for key in range(240, 0, -1):
                await self.rx(press(key, gesture))
        await self.check_reports(*((k, g, 1) for k in range(1, 241) for g in gestures))
        self.assertFalse(self.events or self.tx)

    async def test_count_saturates_per_pair(self):
        raw = base.build_5a(0, 0x90, bytes.fromhex(self.tid + "FFFE01" + press(240, 240)))
        frame, = base.StreamParser5A().feed(raw)
        for i in range(65534):
            await self.client._handle_frame(frame)
            if i % 512 == 0:
                await asyncio.sleep(0)
        await self.check_reports((240, 240, 65534))
        for _ in range(3):
            await self.client._handle_frame(frame)
        await self.rx(press(240, 1))
        await self.check_reports((240, 1, 1), (240, 240, 65535))

    async def test_only_exact_nine_byte_cmd90_suffix(self):
        valid = press(3, 2)
        await self.rx(valid)
        for body in (
            valid[:-2], valid + "00", valid + "01", valid + "0000", "00" + valid,
            "116100000300000002", "216100000300000002", "816200000300000002",
            "816101000300000002", "816100010300000002", "816100000301000002",
            "816100000300010002", "816100000300000102",
            press(0), press(241), press(255), press(gesture=0), press(gesture=5),
            press(gesture=239), press(gesture=241), press(gesture=255),
        ):
            with self.subTest(body=body):
                await self.rx(body)
                await self.check_reports((3, 2, 1))
        await self.receive(0x91, self.tid + "FFFE01" + valid)
        self.assertFalse(self.events or self.tx)
        self.assertIsNone(self.state.last_panel_button_event)
        await self.check_reports((3, 2, 1))

    async def test_debug_logging_does_not_disclose_gateway_keys(self):
        with self.assertLogs(self.pkg.__name__, level="DEBUG") as logs:
            # Use an unrelated RX as a logging control, even if host reports are silent.
            await self.identify(self.panel, 0x13)
            start = len(logs.output)
            await self.rx(press(237, 240))
        output = " ".join(logs.output[start:]).upper()
        for token in (self.tid, self.coord, press(237, 240), "237", "240", "KEY_NUM", "GESTURE"):
            self.assertNotIn(token, output)
        await self.check_reports((237, 240, 1))

    async def test_private_read_only_observation_leaves_wired_press_intact(self):
        await self.identify(self.panel, 0x13)
        await self.rx(press(), self.panel)
        self.assertEqual([name for name, _ in self.events], [EVENT])
        previous = self.state.last_panel_button_event.copy()
        self.events.clear()
        emitted = []
        self.addCleanup(self.client.add_event_listener(emitted.append))
        before = await async_get_config_entry_diagnostics(self.hass, self.entry)
        snapshot = self.client.panel_snapshot()
        saved = self.backend.saved
        with self.assertNoLogs(self.pkg.__name__, level="INFO"):
            await self.rx(press())
            await self.rx(press(237, 240))
            await asyncio.sleep(0)
        self.assertFalse(self.events or emitted or self.tx)
        self.assertEqual(self.state.last_panel_button_event, previous)
        self.assertEqual(self.client.panel_snapshot(), snapshot)
        self.assertFalse(self.rt.write_allowed)
        self.assertFalse(snapshot["terminals"][self.tid]["capabilities"]["writable"])
        self.assertEqual(self.backend.saved, saved)
        self.assertFalse(self.state.cmd90_samples or self.state.raw_devices)
        after = await self.check_reports((3, 2, 1), (237, 240, 1))
        for token in (self.coord, self.tid, press(237, 240)):
            self.assertNotIn(token, json.dumps(after).upper())
        # Only the aggregate and existing traffic counters may change in a download.
        for diag in (before, after):
            diag.pop("gateway_key_reports")
            for field in ("rx_frame_count", "rx_cmd90_count", "silent_seconds"):
                diag["gateway"].pop(field)
        self.assertEqual(after, before)

    async def test_wired_limits_padding_and_unidentified_compatibility(self):
        await self.rx(press())
        for hw, limit in ((None, 10), (0x13, 10), (0x07, 8), (0x16, 192), (0x9999, 0)):
            with self.subTest(hw=hw):
                if hw is not None:
                    await self.identify(self.panel, hw)
                self.events.clear()
                await self.rx(press(limit + 1), self.panel)
                self.assertFalse(self.events)
                if limit:
                    for tail in ("", "00"):
                        await self.rx(press(limit) + tail, self.panel)
                    event = dict(entry_id="entry", coord_id=self.coord, terminal_id=self.panel,
                                 key_num=limit, gesture=2, gesture_name="double", gesture_semantic="double")
                    self.assertEqual(self.events, [(EVENT, event)] * 2)
        self.assertFalse(self.tx)
        await self.check_reports((3, 2, 1))

    async def test_observation_never_authorizes_a_wired_binding(self):
        self.entry.options["read_only"] = self.rt.read_only = False
        for key in (3, 121):
            await self.rx(press(key))
            with self.subTest(key=key), self.assertRaises(ValueError):
                await self.client.async_bind_panel_key(
                    self.tid, key, 0x30, gesture=2, wait_ack=False, authorize=AsyncMock(return_value=True))
        await self.check_reports((3, 2, 1), (121, 2, 1))
        self.assertFalse(self.tx or self.events or self.client.panel_snapshot()["pending"])

    async def test_host_ack_still_completes_cancel_and_never_counts(self):
        # Enable the existing action only on the harness's in-memory writer.
        self.entry.options["read_only"] = self.rt.read_only = False
        await self.identify(self.panel, 0x13)
        task = asyncio.create_task(self.client.async_cancel_panel_key_learning(
            authorize=AsyncMock(return_value=True)))
        self.assertEqual((await self.sent())[13:].hex(), "0f610000043000000000")
        await self.rx(press())
        for tid in (self.tid, self.panel):
            for body in ("1F610000013000000302", "1F610000023000000302",
                         "1F61000101300000B5010000000101", "1F610003020100000000000001",
                         "1F6100000300000002"):
                await self.rx(body, tid)
        self.assertFalse(task.done())
        await self.rx("1F610000043000000000")
        self.assertTrue(await asyncio.wait_for(task, 1))
        self.assertEqual(len(self.tx), 1)
        self.assertFalse(self.events)
        self.assertIsNone(self.state.last_panel_button_event)
        await self.check_reports((3, 2, 1))

    async def test_not_ready_closed_wrong_gateway_or_mismatched_host(self):
        writer = self.client._writer
        wrong = "001AC10499998881"
        for obj, field, value in (
            (self.state, "ready", False), (self.state, "connected", False),
            (self.client._stop_event, "is_set", lambda: True),
            (self.client, "_writer", None), (writer, "is_closing", lambda: True),
            (self.state, "coord_id", None), (self.state, "coord_id", wrong),
            (self.client, "expected_coord_id", wrong),
            (self.state, "host_tid", None), (self.state, "host_tid", self.other),
        ):
            with self.subTest(field=field, value=value):
                with patch.object(obj, field, value):
                    await self.check_reports(ready=False)
                    await self.rx(press())
                await self.check_reports()
        # Even matching client and wire IDs cannot authorize a different entry's gateway.
        with patch.object(self.state, "coord_id", wrong), patch.object(self.client, "expected_coord_id", wrong):
            await self.check_reports(ready=False)
            await self.rx(press())
        await self.check_reports()
        await self.identify(self.other, 0x0B)
        with patch.object(self.state, "host_tid", self.other):
            await self.check_reports(ready=False)
            await self.rx(press(), self.other)
        self.assertFalse(self.events or self.tx)
        await self.check_reports()
        await self.rx(press())
        await self.check_reports((3, 2, 1))

    async def test_changed_gateway_challenge_invalidates_cached_counts(self):
        await self.rx(press())
        await self.check_reports((3, 2, 1))
        with self.assertRaises(ConnectionError):
            await self.receive(3, "001AC104999988810000")
        await self.rx(press())
        await self.check_reports(ready=False)
        self.assertFalse(self.events or self.tx)

    async def test_retired_entry_and_duplicate_coordinator_are_not_current(self):
        replacement = NS(**vars(self.entry))
        duplicate = self.pkg.ThinkHomeRuntime(base.P9SClient("192.0.2.11"), self.coord)
        for reason, change in (
            ("replaced", patch.object(self.hass.config_entries, "async_get_entry", lambda key: replacement)),
            ("unloading", patch.object(self.rt, "unloading", True)),
            ("changed", patch.dict(self.entry.data, coord_id="001AC10499998881")),
            ("duplicate", patch.dict(self.entries, second=duplicate)),
        ):
            with self.subTest(reason=reason):
                await self.rx(press())
                await self.check_reports((3, 2, 1))
                with change:
                    await self.check_reports(ready=False)
                    await self.rx(press())
                await self.check_reports()
        self.assertFalse(self.events or self.tx)

    async def test_silent_entry_loses_counts_when_peer_identifies_same_host_then_unloads(self):
        await self.rx(press())
        await self.rx(press())
        await self.check_reports((3, 2, 2))
        # A stays silent throughout the conflict. Even a diagnostics read could clear it.
        peer = await self.second_gateway()
        await self.identify(self.tid, 0x38, peer)
        self.assertEqual(peer.state.host_tid, self.tid)
        await self.unload_second()
        await self.rx(press())
        await self.check_reports((3, 2, 1))
        self.assertFalse(self.events or self.tx)

    async def test_unrelated_peer_identification_preserves_silent_entry_counts(self):
        await self.rx(press())
        peer = await self.second_gateway()
        await self.identify(self.other, 0x38, peer)
        await self.identify(self.panel, 0x13, peer)
        await self.unload_second()
        await self.rx(press())
        await self.check_reports((3, 2, 2))

    async def test_peer_discovery_alone_creates_a_cached_tid_conflict(self):
        await self.rx(press())
        peer = await self.second_gateway()
        await self.receive(9, peer.expected_coord_id + "0000" + self.tid, peer)
        self.assertIn(self.tid, peer.state.discovered_terminals)
        await self.unload_second()
        await self.rx(press())
        await self.check_reports((3, 2, 1))

    async def silent_peer_cycle(self, *, coord=None, report=None, tid=None, conflict=True):
        await self.rx(press())
        await self.rx(press())
        await self.check_reports((3, 2, 2))
        # No A traffic or diagnostics until B has disappeared.
        peer = await self.second_gateway(coord)
        if report:
            self.assertNotIn(tid, peer.state.discovered_terminals)
            await self.receive(0x90, tid + "FFFE01" + report, peer)
            self.assertIn(tid, peer.state.discovered_terminals)
        await self.unload_second()
        await self.rx(press())
        await self.check_reports((3, 2, 1 if conflict else 3))
        self.assertFalse(self.events or self.tx)

    async def test_silent_entry_conflict_on_peer_cmd90_switch_report(self):
        await self.silent_peer_cycle(tid=self.tid, report="8111000001000000FF")

    async def test_silent_entry_conflict_on_peer_cmd90_profile_without_state_event(self):
        await self.silent_peer_cycle(tid=self.tid, report="1F91000001DA15010300")

    async def test_silent_entry_conflict_on_duplicate_coordinator(self):
        await self.silent_peer_cycle(coord=self.coord)

    async def test_silent_entry_conflict_on_peer_coordinator_matching_host_tid(self):
        await self.silent_peer_cycle(coord=self.tid)

    async def test_failed_conflicting_setup_clears_counts_with_or_without_downloads(self):
        for coord in (self.coord, self.tid):
            for download in (False, True):
                with self.subTest(duplicate_coord=coord == self.coord, download=download):
                    await self.rx(press())
                    await self.check_reports((3, 2, 1))

                    async def fail_setup(entry, platforms):
                        if download:
                            await self.check_reports(ready=False)
                        raise RuntimeError("synthetic setup failure")

                    with (patch.object(self.hass.config_entries, "async_forward_entry_setups",
                                       side_effect=fail_setup),
                          self.assertRaisesRegex(RuntimeError, "synthetic setup failure")):
                        await self.second_gateway(coord)
                    self.assertNotIn("second", self.entries)
                    await self.check_reports()
        self.assertFalse(self.events or self.tx)

    async def test_unrelated_peer_cmd90_preserves_silent_entry_counts(self):
        await self.silent_peer_cycle(tid=self.other, report="8111000001000000FF", conflict=False)

    async def test_conflicting_entry_ownership_cannot_revive_previous_total(self):
        await self.rx(press())
        await self.check_reports((3, 2, 1))
        peer = await self.second_gateway()
        await self.identify(self.tid, 0x38, peer)
        await self.rx(press())
        await self.check_reports(ready=False)
        await self.check_reports(entry=self.registered["second"], ready=False)
        await self.unload_second()
        await self.check_reports()
        await self.identify(self.tid, 0x38)
        await self.rx(press())
        await self.check_reports((3, 2, 1))

    async def test_offline_and_unidentified_peer_cache_still_blocks_shared_tid(self):
        await self.rx(press())
        peer = await self.second_gateway()
        await self.identify(self.tid, 0x38, peer)
        writer = peer._writer
        await peer.stop()
        # A cached TID in another loaded entry still makes ownership ambiguous.
        self.assertIn(self.tid, peer.state.discovered_terminals)
        await self.rx(press())
        await self.check_reports(ready=False)
        await self.start_session(peer, writer)
        self.assertFalse(peer.panel_snapshot()["terminals"][self.tid]["online"])
        await self.rx(press())
        await self.check_reports(ready=False)
        await self.unload_second()
        await self.rx(press())
        await self.check_reports((3, 2, 1))
        self.assertFalse(self.events)

    async def test_second_live_host_invalidates_both_sources(self):
        await self.rx(press())
        await self.identify(self.other, 0x38)
        await self.rx(press())
        await self.rx(press(121), self.other)
        await self.check_reports(ready=False)
        await self.identify(self.other, 0x0B)
        await self.identify(self.tid, 0x38)
        await self.rx(press())
        await self.check_reports((3, 2, 1))
        self.assertFalse(self.events or self.tx)

    async def test_transient_conflict_between_frames_drops_the_old_total(self):
        await self.rx(press())
        await self.identify(self.other, 0x38)
        await self.identify(self.other, 0x0B)
        await self.identify(self.tid, 0x38)
        await self.rx(press())
        await self.check_reports((3, 2, 1))

    async def test_replacement_between_downloads_cannot_mix_hosts(self):
        await self.rx(press())
        await self.rx(press(240))
        await self.identify(self.tid, 0x0B)
        await self.identify(self.other, 0x38)
        await self.rx(press())
        await self.rx(press(), self.other)
        await self.identify(self.other, 0x38)
        await self.rx(press(), self.other)
        await self.check_reports((3, 2, 2))
        self.assertFalse(self.events or self.tx)

    async def reconnect(self):
        writer = self.client._writer
        await self.client.stop()
        await self.check_reports(ready=False)
        await self.start_session(self.client, writer)
        await self.check_reports(ready=False)

    async def start_session(self, client, writer):
        # Run the real session startup with a local StreamReader, no sockets or discovery.
        reader = asyncio.StreamReader()
        coord = client.expected_coord_id
        reader.feed_data(base.build_5a(0, 3, bytes.fromhex(coord + "0000")))
        writer.wait_closed = AsyncMock()
        client._connection_factory = AsyncMock(return_value=(reader, writer))
        client._rediscover_fn = AsyncMock(return_value=None)
        client.post_login_wait = 0
        await client.start()
        await client.wait_ready(timeout=2)
        await self.receive(7, coord + "0002050038010203", client)
        return reader

    async def test_eof_reconnect_without_intermediate_download_needs_fresh_host(self):
        writer = self.client._writer
        await self.client.stop()
        self.client.reconnect_delays = (0,)
        reader = await self.start_session(self.client, writer)
        await self.identify(self.tid, 0x38)
        await self.rx(press())
        await self.check_reports((3, 2, 1))

        # Synchronize on the next connection, not the previous session's ready flag.
        connecting = asyncio.Event()

        async def reconnect(*args):
            replacement = asyncio.StreamReader()
            replacement.feed_data(base.build_5a(0, 3, bytes.fromhex(self.coord + "0000")))
            connecting.set()
            return replacement, NS(**vars(writer))

        self.client._connection_factory = reconnect
        reader.feed_eof()
        await asyncio.wait_for(connecting.wait(), 2)
        await self.client.wait_ready(timeout=2)
        await self.receive(7, self.coord + "0002050038010203")
        await self.receive(9, self.coord + "0000" + self.tid)
        sent = len(self.tx)
        await self.rx(press())
        await self.identify(self.tid, 0x38)
        await self.rx(press())
        await self.check_reports((3, 2, 1))
        self.assertEqual(len(self.tx), sent)
        self.assertFalse(self.events)

    async def test_bad_host_info_then_recovery_with_or_without_downloads(self):
        for download in (False, True):
            with self.subTest(download=download):
                await self.rx(press())
                await self.rx(press(121))
                await self.receive(7, self.tid + "0005060038010304")
                if download:
                    await self.check_reports(ready=False)
                # No intervening press to drive invalidation.
                await self.identify(self.tid, 0x38)
                if download:
                    await self.check_reports()
                await self.rx(press())
                await self.check_reports((3, 2, 1))
        self.assertFalse(self.events or self.tx)

    async def report_model(self, hw, declared, actual):
        # Use a different version and physical number so even partial overwrites are visible.
        payload = bytes((hw >> 8, hw & 255, 9, 8, 7, 6, 5))[:actual]
        return await self.receive(7, self.tid + f"0005{declared:02X}" + payload.hex())

    def cached_identity(self):
        term = self.state.discovered_terminals[self.tid]
        return (term.hw_type, term.fw_version, term.physical_num,
                self.state.bound_terminals[self.tid].copy(), self.state.host_tid)

    async def test_malformed_retype_cannot_publish_or_replace_last_press(self):
        await self.identify(self.panel, 0x13)
        await self.rx(press(8), self.panel)
        previous = self.state.last_panel_button_event.copy()
        self.events.clear()
        emitted = []
        self.addCleanup(self.client.add_event_listener(emitted.append))
        sent, saved = len(self.tx), self.backend.saved
        for declared, actual in ((6, 5), (5, 6)):
            for download in (False, True):
                with self.subTest(declared=declared, download=download):
                    await self.identify(self.tid, 0x38)
                    await self.rx(press())
                    emitted.clear()
                    await self.report_model(0x13, declared, actual)
                    if download:
                        await self.check_reports(ready=False)
                    for tail in ("", "00"):
                        await self.rx(press() + tail)
                    self.assertEqual([e for e in emitted if e["type"] == "panel_button_press"], [])
                    self.assertEqual(self.events, [])
                    self.assertEqual(self.state.last_panel_button_event, previous)
                    self.assertEqual((len(self.tx), self.backend.saved), (sent, saved))
                    await self.check_reports(ready=False)

    async def test_malformed_retype_preserves_host_identity_even_via_unknown_model(self):
        original = self.cached_identity()
        for declared, actual in ((6, 5), (5, 6), (7, 6), (6, 7), (4, 4)):
            for models in ((0x13,), (0x9999, 0x13)):
                with self.subTest(declared=declared, actual=actual, models=models):
                    await self.identify(self.tid, 0x38)
                    await self.rx(press())
                    for hw in models:
                        self.assertEqual(await self.report_model(hw, declared, actual), [])
                        self.assertEqual(self.cached_identity(), original)
                        await self.check_reports(ready=False)
                    await self.rx(press())
                    self.assertEqual(self.events, [])
                    self.assertIsNone(self.state.last_panel_button_event)

    async def test_malformed_retype_invalidates_counts_without_intermediate_read_or_press(self):
        for declared, actual, size in ((6, 5, 5), (5, 6, 6), (4, 4, 7)):
            with self.subTest(size=size):
                await self.rx(press())
                await self.rx(press(121))
                await self.report_model(0x13, declared, actual)
                # No diagnostic read or press to trigger cleanup before reidentification.
                await self.report_model(0x38, size, size)
                await self.rx(press())
                await self.check_reports((3, 2, 1))
        self.assertFalse(self.events or self.tx)

    async def test_rebound_host_stays_isolated_across_reconnect_and_other_identification(self):
        await self.reconnect()
        await self.receive(9, self.coord + "0000" + self.tid)
        await self.report_model(0x13, 6, 5)
        self.assertFalse(self.client.panel_snapshot()["terminals"][self.tid]["online"])
        await self.rx(press())
        self.assertEqual(self.events, [])
        await self.reconnect()
        await self.identify(self.other, 0x07)
        await self.report_model(0x13, 5, 1)  # Not enough bytes to read a model.
        self.assertTrue(self.state.host_identification_pending)
        await self.rx(press() + "00")
        self.assertEqual(self.events, [])
        await self.check_reports(ready=False)
        await self.identify(self.tid, 0x38)
        await self.check_reports()

    async def test_malformed_previous_host_does_not_disturb_live_replacement(self):
        await self.reconnect_with_replacement()
        await self.rx(press(), self.other)
        original = self.cached_identity()
        for hw in (0x9999, 0x13):
            self.assertEqual(await self.report_model(hw, 5, 6), [])
            self.assertEqual(self.cached_identity(), original)
            await self.rx(press())
            self.assertFalse(self.client.panel_snapshot()["terminals"][self.tid]["online"])
            await self.check_reports((3, 2, 1))
        self.assertEqual(self.events, [])
        await self.identify(self.tid, 0x38)
        await self.check_reports(ready=False)

    async def test_complete_retype_restores_only_the_identified_model_key_range(self):
        for size in (5, 6):
            for hw, limit in ((0x07, 8), (0x13, 10), (0x16, 192), (0x9999, 0)):
                with self.subTest(size=size, hw=hw):
                    await self.identify(self.tid, 0x38)
                    await self.report_model(0x13, 5, 6)
                    await self.report_model(hw, size, size)
                    self.assertEqual(self.state.discovered_terminals[self.tid].hw_type, hw)
                    self.assertFalse(self.state.host_identification_pending)
                    # A stale host pointer must not quarantine a now ordinary wired panel.
                    await self.report_model(hw, 4, 4)
                    self.events.clear()
                    await self.rx(press(limit + 1))
                    self.assertEqual(self.events, [])
                    if limit:
                        for tail in ("", "00"):
                            await self.rx(press(limit) + tail)
                        self.assertEqual([(n, e["key_num"]) for n, e in self.events], [(EVENT, limit)] * 2)
                    await self.check_reports(ready=False)
        self.events.clear()
        await self.rx(press(), self.panel)  # Never identified, unlike the unsupported model.
        self.assertEqual([(n, e["terminal_id"]) for n, e in self.events], [(EVENT, self.panel)])
        self.assertFalse(self.tx)

    async def test_mismatched_cmd07_05_length_cannot_reidentify_a_cached_host(self):
        for declared, actual in ((6, 5), (5, 6), (7, 6), (6, 7)):
            with self.subTest(declared=declared, actual=actual):
                await self.reconnect()
                payload = "0038010304" + "00" * (actual - 5)
                await self.receive(7, self.tid + f"0005{declared:02X}" + payload)
                for key in (1, 3, 10, 121):
                    await self.rx(press(key))
                await self.check_reports(ready=False)
                self.assertIsNone(self.state.last_panel_button_event)
        self.assertFalse(self.events)

    async def test_cached_0013_cannot_publish_low_keys_after_truncated_0038_on_reconnect(self):
        client = await self.second_gateway()
        entry = self.registered["second"]
        tid = self.other
        discovery = client.expected_coord_id + "0000" + tid
        await self.receive(9, discovery, client)
        await self.receive(7, tid + "0005060013011D0100", client)
        self.assertTrue(client.panel_snapshot()["terminals"][tid]["online"])

        writer = client._writer
        await client.stop()
        await self.start_session(client, writer)
        await self.receive(9, discovery, client)
        cached = client.panel_snapshot()["terminals"][tid]
        self.assertEqual(cached["hw_type"], 0x13)
        self.assertFalse(cached["online"])
        sent = len(self.tx)
        emitted = []
        self.addCleanup(client.add_event_listener(emitted.append))

        # The same TID now reports 0038. Six bytes were declared, only five arrived.
        for tail in ("", "00"):
            await self.receive(7, tid + "0005060038011D01" + tail, client)
            for key in (1, 3, 10):
                await self.receive(0x90, tid + "FFFE01" + press(key, 1), client)
            self.assertEqual([ev for ev in emitted if ev["type"] == "panel_button_press"], [])
            self.assertEqual(self.events, [])
            self.assertIsNone(client.state.last_panel_button_event)
            self.assertEqual(len(self.tx), sent)
            if not tail:
                self.assertIsNone(client.state.host_tid)
                await self.check_reports(entry=entry, ready=False)
            else:
                await self.check_reports((1, 1, 1), (3, 1, 1), (10, 1, 1), entry=entry)

    async def test_truncated_cmd07_05_cannot_identify_a_new_host(self):
        peer = await self.second_gateway()
        await self.receive(7, self.other + "0005060038010304", peer)
        await self.receive(0x90, self.other + "FFFE01" + press(121), peer)
        entry = self.registered["second"]
        await self.check_reports(entry=entry, ready=False)
        # The same five payload bytes are valid when declared as five.
        await self.receive(7, self.other + "0005050038010304", peer)
        await self.receive(0x90, self.other + "FFFE01" + press(121), peer)
        await self.check_reports((121, 2, 1), entry=entry)
        self.assertFalse(self.events or self.tx)

    async def check_low_keys_after_bad_host_info(self, info):
        peer = await self.second_gateway()
        entry = self.registered["second"]
        await self.receive(7, self.other + info, peer)
        emitted = []
        self.addCleanup(peer.add_event_listener(emitted.append))
        for key in (1, 3, 10):
            for tail in ("", "00"):
                await self.receive(0x90, self.other + "FFFE01" + press(key) + tail, peer)
        await self.check_reports(entry=entry, ready=False)
        self.assertEqual(self.events, [])
        self.assertEqual(emitted, [])
        self.assertIsNone(peer.state.last_panel_button_event)
        self.assertFalse(self.tx)
        await self.identify(self.other, 0x38, peer)
        await self.receive(0x90, self.other + "FFFE01" + press(), peer)
        await self.check_reports((3, 2, 1), entry=entry)
        self.assertFalse(self.events)

    async def test_truncated_first_host_info_never_publishes_low_keys(self):
        await self.check_low_keys_after_bad_host_info("0005060038010304")

    async def test_padded_first_host_info_never_publishes_low_keys(self):
        await self.check_low_keys_after_bad_host_info("000505003801030400")

    async def test_short_host_info_after_discovery_isolated_from_unknown_and_wired_presses(self):
        await self.receive(9, self.coord + "0000" + self.other)
        await self.receive(7, self.other + "00050600380103")
        # An ordinary, still unidentified sender retains the legacy low-key event.
        await self.rx(press(3), self.panel)
        self.assertEqual([(name, data["terminal_id"]) for name, data in self.events], [(EVENT, self.panel)])
        previous = self.state.last_panel_button_event.copy()
        self.events.clear()
        for key in (1, 3, 10):
            await self.rx(press(key), self.other)
        self.assertFalse(self.events)
        self.assertEqual(self.state.last_panel_button_event, previous)
        await self.check_reports()
        # Positive identification as a wired panel restores both supported press lengths.
        await self.identify(self.other, 0x13)
        for tail in ("", "00"):
            await self.rx(press(10) + tail, self.other)
        self.assertEqual([(name, data["terminal_id"], data["key_num"]) for name, data in self.events],
                         [(EVENT, self.other, 10)] * 2)
        await self.check_reports()
        self.assertFalse(self.tx)

    async def test_exact_five_and_six_byte_cmd07_05_identify_hosts_and_wired_panels(self):
        for size, host_tail, panel_tail in ((5, "", ""), (6, "00", "01")):
            with self.subTest(size=size):
                await self.reconnect()
                prefix = f"0005{size:02X}"
                await self.receive(7, self.tid + prefix + "0038010304" + host_tail)
                await self.check_reports()
                await self.rx(press(121))
                await self.check_reports((121, 2, 1))
                # Model 0007 admits 1..8. An unidentified terminal would also admit 9.
                await self.receive(7, self.panel + prefix + "0007010304" + panel_tail)
                self.assertTrue(self.client.panel_snapshot()["terminals"][self.panel]["online"])
                self.events.clear()
                await self.rx(press(9), self.panel)
                await self.rx(press(8) + "00", self.panel)
                self.assertEqual([(name, data["key_num"]) for name, data in self.events], [(EVENT, 8)])
                await self.check_reports((121, 2, 1))

    async def test_reconnect_requires_fresh_identification_even_after_rebind(self):
        await self.rx(press())
        await self.reconnect()
        await self.receive(9, self.coord + "0000" + self.tid)
        await self.rx(press())
        await self.check_reports(ready=False)
        await self.identify(self.tid, 0x38)
        await self.check_reports()
        await self.rx(press())
        await self.check_reports((3, 2, 1))
        self.assertFalse(self.events)

    async def reconnect_with_replacement(self):
        await self.rx(press(120))
        await self.reconnect()
        await self.receive(9, self.coord + "0000" + self.other)
        await self.identify(self.other, 0x38)
        terminals = self.client.panel_snapshot()["terminals"]
        self.assertFalse(terminals[self.tid]["online"])
        self.assertTrue(terminals[self.other]["online"])
        self.assertEqual(self.state.host_tid, self.other)

    async def test_only_replacement_is_online_after_reconnect(self):
        await self.reconnect_with_replacement()
        await self.rx(press(121), self.other)
        await self.check_reports((121, 2, 1))
        await self.rx(press(120))
        await self.check_reports((121, 2, 1))
        self.assertFalse(self.events)

    async def test_replacement_does_not_relax_existing_cancel_write_guard(self):
        await self.reconnect_with_replacement()
        self.entry.options["read_only"] = self.rt.read_only = False
        sent = len(self.tx)
        await self.rx(press(121), self.other)
        with self.assertRaises(ValueError):
            await self.client.async_cancel_panel_key_learning(wait_ack=False, authorize=AsyncMock(return_value=True))
        self.assertEqual(len(self.tx), sent)
