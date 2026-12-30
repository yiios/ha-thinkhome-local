"""Offline transactions through the real client, wire codec and model."""
import asyncio
from copy import deepcopy
import unittest
from unittest.mock import AsyncMock

import test_thinkhome_p9s as base
from custom_components.thinkhome_p9s import panel_recovery, protocol
from custom_components.thinkhome_p9s.panel_store import PanelStore


async def admin():
    return True


class MemoryStore(PanelStore):
    """Exercise the real persistence rules, replacing only disk and timing."""

    def __init__(self, client, coord):
        super().__init__(self, client.state, entry_id="entry", coord_id=coord)
        self.disk = None
        self.prepared = asyncio.Event()
        self.finish_started = asyncio.Event()
        self.save = asyncio.Event()
        self.save.set()
        self.finishes = []
        self.fail = ""

    @property
    def data(self):
        return self._current()

    async def _read(self):
        return deepcopy(self.disk)

    async def async_save(self, data):
        self.disk = (2, deepcopy(data))

    async def prepare(self, pending):
        if self.fail == "prepare":
            raise OSError
        data = await super().prepare(pending)
        self.prepared.set()
        return data

    async def finish(self, tx_id, result):
        self.finish_started.set()
        await self.save.wait()
        if self.fail == "finish":
            raise OSError
        data = await super().finish(tx_id, result)
        self.finishes.append(result)
        return data


class TestPanelTransactions(base.ApplicationHarness, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = MemoryStore(self.client, self.coord)
        self.client._writer.close = lambda: None
        self.client._owns_terminal = lambda tid: tid in self.client.state.discovered_terminals
        self.client.state.fw_version = "1.2.3"
        await self.client.async_attach_panel_store(self.store, entry_id="entry", coord_id=self.coord)
        await self.info(self.panel, 0x13)
        await self.info(self.tid, 0x0B)
        await self.info(self.other, 0x38, phy=0)
        self.assertFalse(self.tx)

    async def asyncTearDown(self):
        self.store.save.set()
        await self.client.stop()

    async def info(self, tid, kind, phy=1, version="010304"):
        data = bytes.fromhex(tid + f"000506{kind:04x}{version}{phy:02x}")
        frame = base.StreamParser5A().feed(base.build_5a(0, 7, data))[0]
        await self.client._handle_frame(frame)

    def slot(self, key=3, gesture=1):
        return dict(entry_id="entry", coord_id=self.coord, panel_tid=self.panel, hw_type=0x13,
                    retain=0, subpanel=0, panel_id="", panel_num=0, key_num=key, gesture=gesture)

    def original(self, key=3, gesture=1):
        binding = protocol.PanelKeyBinding(
            self.panel, key, gesture, 0x10, 10, 0, self.tid, 2, label="synthetic-old"
        ).to_dict()
        return dict(slot=self.slot(key, gesture), binding=binding, updated_at="2026-01-01T00:00:00",
                    source="operator")

    def intent(self, action="bind", target=None):
        snap = self.client.panel_snapshot()
        values = {k: snap[k] for k in ("revision", "generation", "capability_revision")}
        if target is None and action == "bind":
            target = dict(target_type=16, target_tid=self.tid, target_channel=3, label="synthetic-label")
        return dict(**values, action=action, target=target,
                    slot=self.slot() if action in ("bind", "unbind") else None)

    async def save_evidence(self, evidence):
        snap = self.client.panel_snapshot()
        return await self.client.async_save_panel_evidence(
            evidence, revision=snap["revision"], generation=snap["generation"], authorize=admin)

    async def calibrate(self, *, full=False, originals=True):
        snap = self.client.panel_snapshot()

        def identity(tid):
            return {k: snap["terminals"][tid][k] for k in ("hw_type", "model", "fw_version", "physical_num")}

        keys = range(1, 11) if full else [3]
        gestures = [1, 2, 3, 4, 240] if full else [1]
        panel = dict(**identity(self.panel), gateway_fw_version="1.2.3", rule_version=1,
                     layout=dict(name="test", orientation="front"),
                     keys=[dict(key_num=n, subpanel=0, position=str(n), page="main", basis="record",
                                reserved_reason="", kind="ordinary", gestures=gestures) for n in keys])
        light = dict(**identity(self.tid), channels=[2, 3])
        return await self.save_evidence(dict(
            panels={self.panel: panel}, lights={self.tid: light},
            originals=[self.original(n, g) for n in keys for g in gestures] if originals else []))

    async def bind(self, **kwargs):
        return await self.client.async_bind_panel_key(
            self.panel, 3, 0x10, target_tid=self.tid, channel=3, authorize=admin, **kwargs)

    async def settle(self):
        await asyncio.wait_for(self.store.finish_started.wait(), 1)
        await self.client._keys.flush()

    async def reopen(self):
        old = self.client
        c = base.P9SClient("example.invalid", owns_terminal=lambda _: True)
        store = MemoryStore(c, self.coord)
        store._read = self.store._read
        store.async_save = self.store.async_save
        await c.async_attach_panel_store(store, entry_id="entry", coord_id=self.coord)
        self.client = c
        c._keys.new_session()
        c._writer = old._writer
        c._session_bound.update((self.tid, self.panel, self.other))
        c.state.coord_id = self.coord
        c.state.connected = c.state.ready = True
        await self.discover(7, self.coord + "0002050000010203")

    async def discover(self, command, payload):
        raw = base.build_5a(0, command, bytes.fromhex(payload))
        await self.client._handle_frame(base.StreamParser5A().feed(raw)[0])

    async def test_interleaved_discovery_preserves_calibration_both_orders(self):
        saved = await self.calibrate()
        devices = [(self.panel, 0x13), (self.tid, 0x0B)]
        for first, last in (devices, devices[::-1]):
            await self.reopen()
            for tid, _ in devices:
                await self.discover(9, self.coord + "0000" + tid)
            await self.info(*first)
            await self.client._keys.flush()
            self.assertFalse(self.client.panel_snapshot()["terminals"][last[0]]["online"])
            with self.assertRaises(ValueError):
                await self.bind()
            await self.info(*last)
            await self.client._keys.flush()
            snap = self.client.panel_snapshot()
            self.assertEqual(snap["revision"], saved["revision"])
            self.assertEqual(snap["evidence"], saved["evidence"])
            self.assertFalse(self.tx)

    async def test_last_press_cannot_cross_sessions(self):
        await self.rx("816100000300000001", self.panel)
        self.assertTrue(self.client.state.last_panel_button_event)
        self.client._keys.new_session()
        self.assertIsNone(self.client.state.last_panel_button_event)

    def independent_position(self):
        evidence = self.client.panel_snapshot()["evidence"]
        keys = evidence["panels"][self.panel]["keys"]
        keys.append(dict(keys[0], key_num=7, position="edge", gestures=[2]))
        return evidence

    async def test_missing_unrelated_light_keeps_original_and_independent_position(self):
        saved = await self.calibrate()
        await self.reopen()
        await self.info(self.panel, 0x13)
        snap = await self.save_evidence(self.independent_position())
        self.assertNotIn(self.tid, snap["terminals"])
        self.assertEqual(snap["revision"], saved["revision"] + 1)
        await self.reopen()
        await self.info(self.panel, 0x13)
        snap = self.client.panel_snapshot()
        self.assertIn((7, 2), snap["terminals"][self.panel]["capabilities"]["writable"])
        for name in ("lights", "originals"):
            self.assertEqual(snap["evidence"][name], saved["evidence"][name])
        # No write may depend on the absent old load, even for a new event.
        with self.assertRaises(ValueError):
            await self.client.async_bind_panel_key(self.panel, 3, 48, authorize=admin, wait_ack=False)
        with self.assertRaises(ValueError):
            await self.client.async_unbind_panel_key(self.panel, 3, authorize=admin, wait_ack=False)
        self.assertFalse(self.tx or self.client.panel_snapshot()["pending"])
        await self.info(self.tid, 0x0B)
        await self.bind(wait_ack=False)
        await self.rx("1f61000001100b000301", self.panel)
        await self.client._keys.flush()
        self.assertEqual(len(self.tx), 1)
        self.assertEqual(self.client.panel_snapshot()["records"][0]["previous"], self.original())

    async def test_missing_light_cannot_be_modified_removed_or_used_by_new_evidence(self):
        saved = await self.calibrate()
        c = self.client
        c._keys.new_session()
        await self.discover(7, self.coord + "0002050000010203")
        await self.info(self.panel, 0x13)
        self.assertFalse(c.panel_snapshot()["terminals"][self.tid]["online"])
        image = deepcopy(self.store.disk)
        for change in ("edit", "remove", "type", "add", "revoke", "replace", "move", "timestamp"):
            with self.subTest(change=change):
                draft = self.independent_position()
                lights = draft["lights"]
                old = draft["originals"][0]
                if change == "edit":
                    lights[self.tid]["channels"].append(4)
                elif change == "remove":
                    lights.clear()
                    draft["originals"].clear()
                elif change == "type":
                    lights[self.tid]["physical_num"] = True
                elif change == "add":
                    draft["originals"].append(self.original(7, 2))
                elif change == "revoke":
                    draft["originals"].clear()
                elif change == "replace":
                    old["binding"] = protocol.PanelKeyBinding(self.panel, 3, 1, 48).to_dict()
                elif change == "move":
                    draft["panels"][self.panel]["keys"][0]["position"] = "changed"
                else:
                    old["updated_at"] = "2026-02-01T00:00:00"
                with self.assertRaises(ValueError):
                    await self.save_evidence(draft)
                self.assertEqual(self.store.disk, image)
                self.assertEqual(c.panel_snapshot()["revision"], saved["revision"])
        await self.save_evidence(self.independent_position())
        self.assertFalse(self.tx)

    async def test_absent_panel_preserved_during_independent_light_registration(self):
        saved = await self.calibrate()
        await self.reopen()
        await self.info(self.tid, 0x0B)
        draft = deepcopy(saved["evidence"])
        draft["lights"][self.tid]["channels"].append(4)
        snap = await self.save_evidence(draft)
        self.assertEqual(snap["evidence"], draft)
        self.assertNotIn(self.panel, snap["terminals"])
        for change in ("edit", "remove", "original", "source"):
            with self.subTest(change=change):
                changed = deepcopy(draft)
                if change == "edit":
                    changed["panels"][self.panel]["keys"][0]["position"] = "away"
                elif change == "remove":
                    changed["panels"].clear()
                    changed["originals"].clear()
                elif change == "original":
                    changed["originals"].clear()
                else:
                    changed["originals"][0]["binding"]["target_channel"] = 3
                    changed["originals"][0]["binding"]["target_arg1"] = 11
                with self.assertRaises(ValueError):
                    await self.save_evidence(changed)
        with self.assertRaises(ValueError):
            await self.bind(wait_ack=False)
        self.assertEqual((await self.rediscover())["evidence"], draft)
        self.assertFalse(self.tx)

    async def test_offline_channel_frozen_independently_of_other_outputs(self):
        saved = await self.calibrate()
        self.client.state.offline_relays.add((self.tid, 2))
        draft = saved["evidence"]
        draft["lights"][self.tid]["channels"].append(4)
        self.assertEqual((await self.save_evidence(draft))["evidence"], draft)
        for change in ("revoke", "duplicate", "date"):
            with self.subTest(change=change):
                changed = deepcopy(draft)
                light = changed["lights"][self.tid]
                if change == "revoke":
                    light["channels"].remove(2)
                elif change == "duplicate":
                    light["channels"].append(2)
                else:
                    light["channel_verified_at"] = {"2": "2026-03-01T00:00:00"}
                with self.assertRaises(ValueError):
                    await self.save_evidence(changed)
        with self.assertRaises(ValueError):
            await self.bind(wait_ack=False)
        self.assertFalse(self.tx)

    async def test_queued_calibration_loses_required_light_before_save(self):
        saved = await self.calibrate(originals=False)
        draft = saved["evidence"]
        draft["originals"].append(self.original())
        entered = asyncio.Event()

        async def authorize():
            entered.set()
            return True

        async with self.store._lock:
            task = asyncio.create_task(self.client.async_save_panel_evidence(
                draft, revision=saved["revision"], generation=saved["generation"], authorize=authorize))
            await asyncio.wait_for(entered.wait(), 1)
            self.client.state.offline_relays.add((self.tid, 2))
        with self.assertRaises((OSError, ValueError)):
            await task
        self.assertFalse(self.tx or self.store.data["evidence"]["originals"])

    async def test_changed_gateway_stops_presses_and_quarantines_pending(self):
        c = self.client
        c.expected_coord_id = self.coord
        await self.calibrate()
        events = []
        c.add_event_listener(events.append)
        await self.discover(3, self.coord + "0000")
        await self.rx("816100000300000001", self.panel)
        self.assertIsNotNone(c.state.last_panel_button_event)
        events.clear()
        await self.bind(wait_ack=False)
        with self.assertRaises(ConnectionError):
            await self.discover(3, self.other + "0000")
        await self.rx("816100000300000001", self.panel)
        await self.settle()
        self.assertEqual(c.state.coord_id, self.coord)
        self.assertFalse(c.state.ready or events)
        self.assertIsNone(c.state.last_panel_button_event)
        self.assertEqual([b["slot"] for b in self.store.data["blocks"]], [self.slot()])
        self.assertEqual(len(self.tx), 1)

    async def test_press_requires_live_entry_gateway_even_with_cached_terminal(self):
        c = self.client
        events = []
        c.add_event_listener(events.append)
        for expected, actual in ((self.other, self.coord), (None, self.other)):
            c.expected_coord_id = expected
            c.state.coord_id = actual
            self.assertEqual(await self.rx("816100000300000001", self.panel), [])
            self.assertIsNone(c.state.last_panel_button_event)
        self.assertFalse(events)
        c.state.coord_id = self.coord
        await self.rx("816100000300000001", self.panel)
        self.assertEqual([e["type"] for e in events], ["panel_button_press"])

    async def test_evidence_queue_rechecks_flow_admin_readonly_and_connection(self):
        saved = await self.calibrate()
        draft = deepcopy(saved["evidence"])
        draft["panels"][self.panel]["keys"][0]["gestures"].append(2)
        image = deepcopy(self.store.disk)
        c = self.client
        for change in ("delete", "demote", "readonly", "session"):
            with self.subTest(change=change):
                entered = asyncio.Event()
                permissions = {"delete": True, "demote": True, "readonly": True}
                checks = []

                async def authorize():
                    checks.append(self.store._lock.locked())
                    entered.set()
                    return permissions["delete"] and permissions["demote"]

                c._control_allowed = lambda: permissions["readonly"]
                async with self.store._lock:
                    task = asyncio.create_task(c.async_save_panel_evidence(
                        draft, revision=saved["revision"], generation=saved["generation"],
                        authorize=authorize))
                    await asyncio.wait_for(entered.wait(), 1)
                    self.assertFalse(task.done())
                    if change == "session":
                        c._keys.new_session()
                    else:
                        permissions[change] = False
                with self.assertRaises((ValueError, OSError)):
                    await task
                self.assertEqual(checks, [True, True])
                self.assertEqual(self.store.disk, image)
                self.assertEqual(c.panel_snapshot()["evidence"], saved["evidence"])
                self.assertFalse(self.tx)
        await self.reopen()
        self.assertEqual(self.client.panel_snapshot()["evidence"], saved["evidence"])

    async def test_evidence_revocation_during_disk_preflight_prevents_save(self):
        saved = await self.calibrate()
        image = deepcopy(self.store.disk)
        read = self.store._read
        active = True

        async def changed():
            nonlocal active
            active = False
            return await read()

        async def authorize():
            return active

        self.store._read = changed
        with self.assertRaises((ValueError, OSError)):
            await self.client.async_save_panel_evidence(
                dict(panels={}, lights={}, originals=[]), revision=saved["revision"],
                generation=saved["generation"], authorize=authorize)
        self.assertEqual(self.store.disk, image)
        self.assertFalse(self.tx)

    async def rediscover(self):
        await self.reopen()
        await self.info(self.panel, 0x13)
        await self.info(self.tid, 0x0B)
        return self.client.panel_snapshot()

    async def test_revoke_move_reverify_only_fresh_value_becomes_previous(self):
        saved = await self.calibrate()
        draft = saved["evidence"]
        keys = draft["panels"][self.panel]["keys"]
        keys.append(dict(keys[0], key_num=4, position="other"))
        draft["originals"].append(self.original(4))
        await self.save_evidence(draft)
        for key in (3, 4):
            await self.client.async_bind_panel_key(self.panel, key, 48, authorize=admin, wait_ack=False)
            await self.rx(f"1f61000001300000{key:02x}01", self.panel)
            await self.client._keys.flush()
        before, neighbor = self.store.data["records"]
        draft = self.store.data["evidence"]
        removed = draft["panels"][self.panel]["keys"].pop(0)
        await self.save_evidence(draft)
        draft = (await self.rediscover())["evidence"]
        draft["panels"][self.panel]["keys"].append(dict(removed, position="moved"))
        await self.save_evidence(draft)
        snap = await self.rediscover()
        archived, unchanged = snap["records"]
        self.assertEqual(unchanged, neighbor)
        self.assertEqual(archived["binding"], before["binding"])
        self.assertEqual(archived["state"], "history")
        self.assertEqual(archived["previous"]["state"], "history")
        self.assertEqual(list(self.client.state.panel_key_bindings), [(self.panel, 4, 1)])
        with self.assertRaises(ValueError):
            await self.client.async_unbind_panel_key(self.panel, 3, authorize=admin)
        with self.assertRaises(ValueError):
            await self.bind()
        draft = snap["evidence"]
        draft["originals"] = [before["previous"]]
        with self.assertRaises(ValueError):
            await self.save_evidence(draft)
        self.assertEqual(len(self.tx), 2)
        fresh = dict(self.original(), updated_at="2026-02-01T00:00:00+00:00")
        draft["originals"] = [fresh]
        await self.save_evidence(draft)
        await self.rediscover()
        await self.bind(wait_ack=False)
        self.assertEqual(self.client.panel_snapshot()["pending"]["old"], fresh)
        await self.rx("1f61000001100b000301", self.panel)
        await self.client._keys.flush()
        rows = (await self.rediscover())["records"]
        self.assertEqual(rows[:2], [archived, neighbor])
        self.assertEqual(rows[2]["previous"], fresh)
        self.assertEqual(len(self.tx), 3)

    async def test_reenrolling_identical_source_does_not_revive_unbound(self):
        await self.calibrate()
        await self.client.async_unbind_panel_key(self.panel, 3, wait_ack=False, authorize=admin)
        await self.rx("1f610000023000000301", self.panel)
        await self.settle()
        original = self.store.data["evidence"]
        await self.save_evidence(dict(original, panels={}))
        await self.save_evidence(original)
        row, = (await self.rediscover())["records"]
        self.assertEqual(row["state"], "history")
        self.assertIsNone(row["binding"])
        with self.assertRaises(ValueError):
            await self.bind()
        self.assertEqual(len(self.tx), 1)

    async def test_only_revoked_previous_target_expires_current_stays_valid(self):
        await self.calibrate()
        await self.bind(wait_ack=False)
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        original = self.store.data["evidence"]
        draft = deepcopy(original)
        draft["lights"][self.tid]["channels"].remove(2)
        await self.save_evidence(draft)
        await self.save_evidence(original)
        row, = (await self.rediscover())["records"]
        self.assertEqual(row["state"], "bound")
        self.assertEqual(row["previous"]["state"], "history")
        self.assertEqual(row["previous"]["binding"]["target_channel"], 2)
        self.assertEqual(self.client.state.panel_key_bindings[self.panel, 3, 1].target_channel, 3)
        draft = deepcopy(original)
        draft["lights"][self.tid]["channels"].remove(3)
        await self.save_evidence(draft)
        await self.save_evidence(original)
        self.assertEqual((await self.rediscover())["records"][0]["state"], "history")
        with self.assertRaises(ValueError):
            await self.client.async_unbind_panel_key(self.panel, 3, authorize=admin)
        self.assertEqual(len(self.tx), 1)

    async def test_dated_original_expires_per_channel_and_cannot_be_replayed(self):
        draft = (await self.calibrate(originals=False))["evidence"]
        first = "2026-01-01T00:00:00+00:00"
        checked = "2026-01-02T00:00:00+00:00"
        later = "2026-01-03T00:00:00+00:00"
        draft["panels"][self.panel]["keys"][0]["updated_at"] = first
        times = draft["lights"][self.tid]["channel_verified_at"] = {"2": first, "3": first}
        draft["originals"] = [dict(self.original(), updated_at=checked)]
        await self.save_evidence(draft)
        times["3"] = later
        self.assertEqual((await self.save_evidence(draft))["evidence"]["originals"], draft["originals"])
        times["2"] = later
        self.assertFalse((await self.save_evidence(draft))["evidence"]["originals"])
        await self.rediscover()
        with self.assertRaises(ValueError):
            await self.save_evidence(draft)
        with self.assertRaises(ValueError):
            await self.bind()
        self.assertFalse(self.tx)

    async def test_pre_continuity_v2_confirmation_is_history_after_load(self):
        await self.calibrate()
        await self.bind(wait_ack=False)
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        del self.store.disk[1]["records"][0]["calibration_revision"]
        row, = (await self.rediscover())["records"]
        self.assertEqual(row["state"], "history")
        self.assertEqual(row["previous"]["state"], "history")
        with self.assertRaises(ValueError):
            await self.client.async_unbind_panel_key(self.panel, 3, authorize=admin)
        self.assertEqual(len(self.tx), 1)

    async def test_standalone_cancel_keeps_manual_conflict_across_reload(self):
        saved = await self.calibrate()
        c = self.client
        self.assertTrue(await c.async_cancel_panel_key_learning(wait_ack=False, authorize=admin))
        self.assertEqual((await self.sent())[13:].hex(), "0f610000043000000000")
        self.assertEqual(c.panel_snapshot()["pending"]["phase"], "cancelling")
        for _ in range(2):
            await self.rx("1f610000023000000301", self.panel)
        immediate = c.panel_snapshot()
        self.assertEqual([b["slot"] for b in immediate["blocks"]], [self.slot()])
        self.assertFalse(immediate["records"] or self.store.finishes)
        await self.rx("1f610000043000000000", self.other)
        await self.settle()
        result, = self.store.finishes
        self.assertEqual(result["status"], "confirmed")
        self.assertIsNone(result["slot"])
        self.assertEqual(result["blocks"], immediate["blocks"])
        snap = await self.rediscover()
        self.assertEqual(snap["revision"], saved["revision"] + 1)
        self.assertEqual(snap["blocks"], immediate["blocks"])
        self.assertEqual(snap["evidence"], saved["evidence"])
        self.assertFalse(snap["pending"] or snap["records"])
        with self.assertRaises(ValueError):
            await self.bind(wait_ack=False)
        self.assertEqual(len(self.tx), 1)

    async def test_standalone_cancel_without_conflict_keeps_slot_writable(self):
        saved = await self.calibrate()
        task = asyncio.create_task(self.client.async_cancel_panel_key_learning(authorize=admin))
        await self.sent()
        await self.rx("1f61000001100a000301", self.panel)  # same value
        await self.rx("1f610000023000010301", self.panel)  # invalid unbind
        await self.rx("1f610000023000000301", self.tid)  # wrong source
        await self.rx("1f610000043000000000", self.other)
        self.assertTrue(await task)
        snap = await self.rediscover()
        self.assertEqual(snap["evidence"], saved["evidence"])
        self.assertFalse(snap["blocks"] or snap["pending"] or snap["records"])
        await self.bind(wait_ack=False)
        await self.rx("1f61000001100b000301", self.panel)
        await self.client._keys.flush()
        self.assertEqual([r["slot"] for r in self.client.panel_snapshot()["records"]], [self.slot()])
        self.assertEqual(len(self.tx), 2)

    async def test_cancel_ack_does_not_hide_conflict_during_finish(self):
        saved = await self.calibrate()
        c = self.client
        self.store.save.clear()
        await c.async_cancel_panel_key_learning(wait_ack=False, authorize=admin)
        await self.rx("1f610000043000000000", self.other)
        await asyncio.wait_for(self.store.finish_started.wait(), 1)
        await self.rx("1f610000023000000301", self.panel)
        immediate = c.panel_snapshot()["blocks"]
        self.store.save.set()
        await self.settle()
        self.assertEqual([b["slot"] for b in immediate], [self.slot()])
        snap = await self.rediscover()
        self.assertEqual(snap["blocks"], immediate)
        self.assertEqual(snap["evidence"], saved["evidence"])
        self.assertFalse(snap["records"] or snap["pending"])
        self.assertEqual(len(self.tx), 1)

    async def test_cancel_deadline_does_not_swallow_first_conflicting_report(self):
        await self.calibrate()
        c = self.client
        await c.async_cancel_panel_key_learning(wait_ack=False, authorize=admin)
        # The reader can run before the scheduled timeout callback.
        c._keys.flight.deadline = asyncio.get_running_loop().time()
        await self.rx("1f610000023000000301", self.panel)
        await self.settle()
        self.assertEqual(self.store.finishes[0]["status"], "unknown")
        snap = await self.rediscover()
        self.assertCountEqual([b["slot"] for b in snap["blocks"]], [None, self.slot()])
        self.assertFalse(snap["pending"] or snap["records"])
        self.assertEqual(len(self.tx), 1)

    async def test_learning_conflict_spares_matching_ack_on_neighbor(self):
        await self.calibrate(full=True)
        c = self.client
        await c.async_start_panel_key_learning(48, authorize=admin)
        await self.rx("1f610000023000000301", self.panel)
        self.assertEqual([b["slot"] for b in c.panel_snapshot()["blocks"]], [self.slot()])
        self.assertTrue(c.state.panel_learning_active)
        await self.rx("1f610000013000000401", self.panel)
        await self.settle()
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertEqual([r["slot"] for r in snap["records"]], [self.slot(4)])
        self.assertIn(self.original(), snap["evidence"]["originals"])
        self.assertEqual(len(self.tx), 1)

    async def test_cancel_queued_crossing_is_atomic_and_survives_reload(self):
        saved = await self.calibrate(full=True)
        c = self.client
        events = []
        c.add_event_listener(events.append)
        await c.async_start_panel_key_learning(48, authorize=admin)
        await self.sent()
        self.store.prepared.clear()
        async with c._tx_lock:
            task = asyncio.create_task(c.async_cancel_panel_key_learning(authorize=admin))
            await asyncio.wait_for(self.store.prepared.wait(), 1)
            self.assertEqual(len(self.tx), 1)
            await self.rx("1f610000013000010301", self.panel)  # malformed
            await self.rx("1f61000001100a000301", self.panel)  # unchanged
            self.assertFalse(c.panel_snapshot()["blocks"])
            # A valid different lamp contradicts the original independently
            # of the learning echo that crosses cancellation on key 3.
            await self.rx("1f61000001100b000401", self.panel)
            before_crossing = c.panel_snapshot()["blocks"]
            for _ in range(2):
                await self.rx("1f610000013000000301", self.panel)
            await self.rx("816100000300000001", self.panel)
        await self.sent()
        await self.rx("1f610000043000000000", self.other)
        self.assertTrue(await task)
        self.assertEqual([e["type"] for e in events], ["panel_button_press"])
        self.assertEqual([b["slot"] for b in before_crossing], [self.slot(4)])
        self.assertEqual(len(self.store.finishes), 1)
        blocked = [self.slot(4), self.slot()]
        self.assertEqual([b["slot"] for b in self.store.finishes[0]["blocks"]], blocked)
        await self.reopen()
        await self.info(self.panel, 0x13)
        await self.info(self.tid, 0x0B)
        snap = self.client.panel_snapshot()
        self.assertEqual(snap["revision"], saved["revision"] + 1)
        self.assertEqual([b["slot"] for b in snap["blocks"]], blocked)
        self.assertEqual(snap["evidence"], saved["evidence"])
        self.assertFalse(snap["pending"] or snap["records"])
        with self.assertRaises(ValueError):
            await self.bind()
        self.assertEqual(len(self.tx), 2)

    async def fail_isolation(self, *, first_auth=False, full=False):
        before = await self.calibrate(full=full)
        save = self.store.async_save
        self.store.async_save = AsyncMock(side_effect=OSError)

        async def conflict():
            await self.rx("1f610000023000000301", self.panel)
            return True

        if first_auth:
            result = await self.client.async_apply_key(self.intent(), authorize=conflict, wait_ack=False)
            self.assertEqual(result["status"], "not_sent")
        else:
            await conflict()
        await self.client._keys.flush()
        snap = self.client.panel_snapshot()
        self.assertTrue(snap["storage_error"])
        self.assertIsNone(snap["pending"])
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertEqual(snap["evidence"], before["evidence"])
        self.assertFalse(self.tx)
        return before, save

    async def test_first_authorization_isolation_retry_and_second_retry_refused(self):
        before, save = await self.fail_isolation(first_auth=True)
        self.store.async_save = save
        await self.client.async_retry_panel_save()
        self.assertFalse(self.client.panel_snapshot()["storage_error"])
        with self.assertRaises(ValueError):
            await self.client.async_retry_panel_save()
        await self.check_prewrite_block(before)

    async def test_idle_isolation_persistent_failure_drift_and_recovery(self):
        before, save = await self.fail_isolation()
        c = self.client
        with self.assertRaises(OSError):
            await c.async_retry_panel_save()
        self.assertTrue(c.panel_snapshot()["storage_error"])
        with self.assertRaises(ValueError):
            await self.bind(wait_ack=False)
        self.store.async_save = save
        original = deepcopy(self.store.disk)
        self.store.disk[1]["revision"] += 1
        drift = deepcopy(self.store.disk)
        with self.assertRaises(OSError):
            await c.async_retry_panel_save()
        self.assertEqual(self.store.disk, drift)
        self.assertTrue(c.panel_snapshot()["storage_error"])
        self.store.disk = original
        await c.async_retry_panel_save()
        self.assertFalse(c.panel_snapshot()["storage_error"])
        await self.check_prewrite_block(before)

    async def test_stop_recovers_isolation_without_explicit_retry(self):
        before, save = await self.fail_isolation()
        self.store.async_save = save
        await self.client.stop()
        self.assertFalse(self.client.panel_snapshot()["storage_error"])
        await self.check_prewrite_block(before)

    async def test_stop_joins_manual_isolation_retry_before_last_attempt(self):
        before, save = await self.fail_isolation()
        c = self.client
        entered, release = asyncio.Event(), asyncio.Event()

        async def fail_again(data):
            entered.set()
            await release.wait()
            self.store.async_save = save
            raise OSError

        self.store.async_save = fail_again
        retry = asyncio.create_task(c.async_retry_panel_save())
        await asyncio.wait_for(entered.wait(), 1)
        stop = asyncio.create_task(c.stop())
        await asyncio.wait_for(c._stop_event.wait(), 1)
        self.assertFalse(stop.done())
        release.set()
        with self.assertRaises(OSError):
            await retry
        await asyncio.wait_for(stop, 1)
        self.assertFalse(c.panel_snapshot()["storage_error"])
        await self.check_prewrite_block(before)

    async def test_later_isolation_failure_keeps_writes_frozen_until_all_saved(self):
        before, save = await self.fail_isolation(full=True)
        c = self.client
        await self.rx("1f610000023000000401", self.panel)

        async def fail_second(data):
            if len(data["blocks"]) == 2:
                raise OSError
            await save(data)

        self.store.async_save = fail_second
        with self.assertRaises(OSError):
            await c.async_retry_panel_save()
        self.assertTrue(c.panel_snapshot()["storage_error"])
        self.assertEqual([b["slot"] for b in self.store.data["blocks"]], [self.slot()])
        self.assertEqual([b["slot"] for b in c.panel_snapshot()["blocks"]], [self.slot(), self.slot(4)])
        with self.assertRaises(ValueError):
            await c.async_bind_panel_key(self.panel, 5, 48, authorize=admin, wait_ack=False)
        self.store.async_save = save
        await c.async_retry_panel_save()
        self.assertFalse(c.panel_snapshot()["storage_error"])
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot(), self.slot(4)])
        self.assertEqual(snap["evidence"], before["evidence"])
        self.assertEqual(snap["revision"], before["revision"] + 2)
        self.assertFalse(snap["pending"] or snap["records"] or self.tx)

    async def test_isolation_readback_fault_and_new_conflicts_during_retry(self):
        before = await self.calibrate(full=True)
        c = self.client
        read = self.store._read

        async def fail_once():
            if self.store.disk[1]["blocks"]:
                self.store._read = read
                raise OSError
            return await read()

        self.store._read = fail_once
        await self.rx("1f610000023000000301", self.panel)
        await c._keys.flush()
        self.assertTrue(c.panel_snapshot()["storage_error"])
        await self.rx("1f610000023000000401", self.panel)
        entered, release = asyncio.Event(), asyncio.Event()
        save = self.store.async_save

        async def pause(data):
            entered.set()
            await release.wait()
            await save(data)

        self.store.async_save = pause
        retry = asyncio.create_task(c.async_retry_panel_save())
        await asyncio.wait_for(entered.wait(), 1)
        await self.rx("1f610000023000000501", self.panel)
        await self.rx("1f610000023000000301", self.panel)
        with self.assertRaises(ValueError):
            await c.async_retry_panel_save()
        self.assertTrue(c.panel_snapshot()["storage_error"])
        release.set()
        await retry
        self.assertFalse(c.panel_snapshot()["storage_error"])
        after = await self.rediscover()
        self.assertEqual([b["slot"] for b in after["blocks"]], [self.slot(n) for n in (3, 4, 5)])
        self.assertEqual(after["evidence"], before["evidence"])
        self.assertFalse(after["pending"] or after["records"] or self.tx)

    async def test_idle_conflict_quarantines_once_without_changing_record(self):
        await self.calibrate()
        await self.bind(wait_ack=False)
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        saved = self.store.data
        for body in ("1f61000001100b000301", "1f610000023000010301", "1f610000023000000302",
                     "1f6100010230000003010000000101", "1f61000002100a000301"):
            await self.rx(body, self.panel)
        await self.rx("1f610000023000000301", self.tid)
        self.client._owns_terminal = lambda _: False
        await self.rx("1f610000023000000301", self.panel)
        self.client._owns_terminal = lambda _: True
        self.assertFalse(self.client.panel_snapshot()["blocks"])
        for _ in range(2):
            await self.rx("1f610000023000000301", self.panel)
        self.assertEqual(len(self.client.panel_snapshot()["blocks"]), 1)
        await self.reopen()
        await self.info(self.panel, 0x13)
        await self.info(self.tid, 0x0B)
        snap = self.client.panel_snapshot()
        self.assertEqual(snap["records"], saved["records"])
        self.assertEqual(snap["revision"], saved["revision"] + 1)
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        with self.assertRaises(ValueError):
            await self.client.async_unbind_panel_key(self.panel, 3, authorize=admin)
        self.assertEqual(len(self.tx), 1)

    async def test_other_key_manual_conflict_commits_with_ack_and_survives_reload(self):
        saved = await self.calibrate(full=True)
        c = self.client
        await self.bind(wait_ack=False)
        await self.rx("1f610000023000000401", self.tid)  # wrong source
        await self.rx("1f610000023000010401", self.panel)  # invalid unbind
        await self.rx("1f61000001100a000401", self.panel)  # unchanged
        self.assertFalse(c.panel_snapshot()["blocks"])
        for _ in range(2):
            await self.rx("1f610000023000000401", self.panel)
        immediate = c.panel_snapshot()
        self.assertEqual([b["slot"] for b in immediate["blocks"]], [self.slot(4)])
        self.assertEqual(immediate["pending"]["intent"]["slot"], self.slot())
        self.assertFalse(immediate["records"] or self.store.finishes)
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        self.assertEqual(len(self.store.finishes), 1)
        self.assertEqual(self.store.finishes[0]["blocks"], immediate["blocks"])
        snap = await self.rediscover()
        self.assertEqual(snap["revision"], saved["revision"] + 1)
        self.assertEqual(snap["blocks"], immediate["blocks"])
        self.assertIsNone(snap["pending"])
        record, = snap["records"]
        self.assertEqual(record["slot"], self.slot())
        self.assertEqual(record["binding"]["target_channel"], 3)
        self.assertEqual(record["previous"], self.original())
        expected = saved["evidence"]
        expected["originals"].remove(self.original())
        self.assertEqual(snap["evidence"], expected)
        with self.assertRaises(ValueError):
            await self.client.async_bind_panel_key(self.panel, 4, 48, authorize=admin, wait_ack=False)
        self.assertEqual(len(self.tx), 1)

    async def test_other_gesture_conflict_during_authorization_spares_current_and_neighbor(self):
        await self.calibrate(full=True)
        c = self.client

        async def authorize():
            if not self.store.prepared.is_set():
                await self.rx("1f61000001100b000301", self.panel)  # early echo
                await self.rx("1f610000023000000302", self.panel)  # same key, other gesture
            return True

        result = await c.async_apply_key(self.intent(), authorize=authorize, wait_ack=False)
        self.assertEqual(result["status"], "sent")
        self.assertEqual([b["slot"] for b in c.panel_snapshot()["blocks"]], [self.slot(3, 2)])
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot(3, 2)])
        self.assertEqual([r["slot"] for r in snap["records"]], [self.slot()])
        await self.client.async_bind_panel_key(self.panel, 4, 48, authorize=admin, wait_ack=False)
        await self.rx("1f610000013000000401", self.panel)
        await self.client._keys.flush()
        after = self.client.panel_snapshot()
        self.assertEqual([r["slot"] for r in after["records"]], [self.slot(), self.slot(4)])
        self.assertEqual(after["blocks"], snap["blocks"])
        self.assertEqual(len(self.tx), 2)

    async def test_learning_echo_after_exit_cannot_reuse_manual_original(self):
        await self.calibrate(full=True)
        c = self.client
        await c.async_start_panel_key_learning(48, authorize=admin)
        await self.sent()
        task = asyncio.create_task(c.async_cancel_panel_key_learning(authorize=admin))
        await self.sent()
        await self.rx("1f610000043000000000", self.other)
        self.assertTrue(await task)
        await self.rx("1f61000001100a000301", self.panel)
        self.assertFalse(c.panel_snapshot()["blocks"])
        await self.rx("1f610000013000000301", self.panel)
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertFalse(snap["records"])
        with self.assertRaises(ValueError):
            await self.bind()
        self.assertEqual(len(self.tx), 2)

    async def test_conflict_while_unbind_settles_uses_claimed_value(self):
        await self.calibrate()
        self.store.save.clear()
        await self.client.async_unbind_panel_key(self.panel, 3, wait_ack=False, authorize=admin)
        await self.rx("1f610000023000000301", self.panel)
        await asyncio.wait_for(self.store.finish_started.wait(), 1)
        await self.rx("1f610000023000000301", self.panel)
        self.assertFalse(self.client.panel_snapshot()["blocks"])
        await self.rx("1f61000001100a000301", self.panel)
        self.store.save.set()
        await self.settle()
        self.assertEqual(self.store.data["records"][0]["state"], "unbound")
        self.assertEqual([b["slot"] for b in self.store.data["blocks"]], [self.slot()])

    async def test_retry_after_readback_failure_accepts_same_disk_image(self):
        await self.calibrate(full=True)
        read = self.store._read

        async def readback():
            if self.store.disk[1]["records"]:
                self.store._read = read
                raise OSError
            return await read()

        self.store._read = readback
        task = asyncio.create_task(self.client.async_apply_key(self.intent(), authorize=admin))
        await self.sent()
        await self.rx("1f610000023000000401", self.panel)
        await self.rx("1f61000001100b000301", self.panel)
        self.assertEqual((await task)["status"], "unsaved")
        image = deepcopy(self.store.disk)
        self.assertEqual([b["slot"] for b in image[1]["blocks"]], [self.slot(4)])
        self.assertEqual(self.client.panel_snapshot()["blocks"], image[1]["blocks"])
        self.assertFalse(self.client.panel_snapshot()["records"])
        await self.client.async_retry_panel_save()
        self.assertEqual(self.store.disk, image)
        self.assertEqual(self.client.panel_snapshot()["blocks"], image[1]["blocks"])
        self.assertEqual(self.client.panel_snapshot()["records"], image[1]["records"])
        self.assertFalse(self.client.panel_snapshot()["storage_error"])
        self.assertEqual(len(self.tx), 1)

    async def blocked_drain(self, early_ack):
        await self.calibrate()
        c = self.client
        c._writer.drain = asyncio.Event().wait
        task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin, timeout=0.05))
        await self.sent()
        if early_ack:
            await self.rx("1f61000001100b000301", self.panel)
        result = await asyncio.wait_for(task, 1)
        expected = "confirmed" if early_ack else "unknown"
        self.assertEqual(result["status"], expected)
        self.assertFalse(c._tx_lock.locked())
        self.assertEqual([r["status"] for r in self.store.finishes], [expected])
        self.assertEqual(bool(self.store.data["blocks"]), not early_ack)
        self.assertEqual(len(self.tx), 1)

    async def test_slow_drain_releases_lock_and_quarantines(self):
        await self.blocked_drain(False)

    async def test_slow_drain_cannot_overrule_claimed_ack(self):
        await self.blocked_drain(True)

    async def test_reject_unauthorized_or_unclassified_before_subscription(self):
        self.client._session_bound.clear()
        c = self.client
        for call in (
            self.bind(), c.async_bind_panel_key(self.panel, 3, 48),
            c.async_bind_panel_key(self.panel, 3, 32, authorize=admin),
            c.async_bind_panel_key(self.panel, 3, 32, wait_ack=False, authorize=admin),
            c.async_send_raw(self.panel, 0x61), c.async_send_raw(self.panel, 0x161),
            c.async_send_raw(self.panel, 0x15, d18=-1), c.async_send_raw(self.panel, 0x15, d20=True),
            c.async_set_wall_switch(self.panel, 5, 1, authorize=admin),
            c.async_set_wall_switch(self.panel, 1, 48, layout="wireless", authorize=admin),
            c.async_start_panel_key_learning(48, authorize=admin),
        ):
            with self.assertRaises(ValueError):
                await call
        self.assertFalse(self.tx)
        self.assertFalse(self.store.prepared.is_set())

    async def test_independent_status_and_led(self):
        await self.client.async_set_wall_switch(self.panel, 1, 0, switch_num=2, layout="status")
        await self.client.async_set_panel_key_led(self.panel, 3, True, wait_ack=False)
        self.assertEqual([f[13:17].hex() for f in self.tx], ["0f610003"] * 2)
        self.assertFalse(self.store.prepared.is_set())

    async def test_original_not_confirmed_exact_ack_only_and_duplicate_ignored(self):
        await self.calibrate()
        c = self.client
        self.assertFalse(c.state.panel_key_bindings)
        snap = c.panel_snapshot()
        snap["evidence"]["panels"].clear()
        self.assertTrue(c.panel_snapshot()["evidence"]["panels"])
        self.assertFalse(self.tx)
        with self.assertLogs(c.__module__, "DEBUG") as log:
            task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin))
            frame = await self.sent()
            self.assertEqual(frame[13:].hex(), "0f61000001100b000301")
            self.assertEqual(self.store.data["pending"]["old"]["source"], "operator")
            await self.rx("1f61000001100b000301", self.tid)
            for bad in ("000101100b000301", "000002100b000301", "000001100b000302",
                        "000001100b000401", "000001100a000301", "000001100b030301",
                        "000001300b000301"):
                await self.rx("1f61" + bad, self.panel)
            self.assertFalse(self.store.finishes or task.done() or c.state.panel_key_bindings)
            for _ in range(2):
                await self.rx("1f61000001100b000301", self.panel)
            self.assertEqual((await task)["status"], "confirmed")
        self.assertEqual(len(self.store.finishes), 1)
        self.assertEqual(len(c.state.panel_key_bindings), 1)
        self.assertEqual(c.state.panel_key_bindings[self.panel, 3, 1].target_channel, 3)
        self.assertEqual(c.panel_snapshot()["records"][0]["previous"]["source"], "operator")
        for marker in (self.tid, self.panel, frame.hex(), "synthetic", "01100B000301"):
            self.assertNotIn(marker.lower(), str(log.output).lower())

    async def check_sent_conflict(self, intent, conflict, ack, grant=None):
        c = self.client
        before = c.panel_snapshot()
        sent = len(self.tx)
        task = asyncio.create_task(c.async_apply_key(intent, authorize=admin, spare_grant=grant))
        await self.sent()
        expected = c.panel_snapshot()["pending"]["expected"]
        await self.rx(conflict, self.panel)
        await self.rx(ack, self.panel)
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("冲突", result["reason"])
        await c._keys.flush()
        self.assertEqual(self.store.finishes[-1]["status"], "unknown")
        await self.rediscover()
        await self.rx(ack, self.panel)
        snap = self.client.panel_snapshot()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        # Local recovery must retire the attempted command's signature.
        self.assertEqual(snap["blocks"][0]["expected"], expected)
        self.assertNotEqual(snap["blocks"][0]["observed"], expected)
        self.assertEqual(snap["records"], before["records"])
        self.assertEqual(snap["evidence"], before["evidence"])
        self.assertIsNone(snap["pending"])
        with self.assertRaises(ValueError):
            await self.bind(wait_ack=False)
        self.assertEqual(len(self.tx), sent + 1)

    async def test_sent_operator_conflict_beats_later_ack(self):
        await self.calibrate()
        await self.check_sent_conflict(self.intent(), "1f61000001100c000301", "1f61000001100b000301")

    async def test_sent_gateway_conflict_beats_unbind_ack(self):
        await self.calibrate()
        await self.bind(wait_ack=False)
        await self.sent()
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        await self.check_sent_conflict(self.intent("unbind"), "1f610000013000000301", "1f610000023000000301")

    async def test_sent_spare_conflict_beats_later_ack(self):
        from unittest.mock import Mock

        await self.calibrate(originals=False)
        intent = self.intent()
        grant = Mock()
        grant.consume.side_effect = lambda value: value == intent
        await self.check_sent_conflict(intent, "1f610000013000000301", "1f61000001100b000301", grant)
        grant.consume.assert_called_once_with(intent)

    async def test_sent_new_panel_wrong_source_then_correct_ack(self):
        await self.calibrate()
        task = asyncio.create_task(self.client.async_apply_key(self.intent(), authorize=admin))
        await self.sent()
        other = "BB" * 8
        await self.info(other, 0x13, phy=2)
        ack = "1f61000001100b000301"
        await self.rx(ack, other)
        await self.rx("1f61000001100a000301", self.panel)  # repeat of original
        await self.rx("1f61000001100c010301", self.panel)  # malformed
        self.assertFalse(self.client._keys.flight.settlement or self.client.panel_snapshot()["blocks"])
        await self.rx(ack, self.panel)
        self.assertEqual((await task)["status"], "confirmed")
        snap = await self.rediscover()
        row, = snap["records"]
        self.assertEqual(row["slot"], self.slot())
        self.assertEqual(row["binding"]["target_channel"], 3)
        self.assertEqual(row["previous"], self.original())
        self.assertFalse(snap["blocks"] or snap["pending"])
        self.assertEqual(len(self.tx), 1)

    async def test_sent_same_number_other_panel_only_blocks_its_own_slot(self):
        other = "BB" * 8
        await self.info(other, 0x13, phy=2)
        evidence = (await self.calibrate())["evidence"]
        evidence["panels"][other] = dict(evidence["panels"][self.panel], physical_num=2)
        neighbor = self.original()
        neighbor["slot"]["panel_tid"] = neighbor["binding"]["panel_tid"] = other
        evidence["originals"].append(neighbor)
        await self.save_evidence(evidence)
        task = asyncio.create_task(self.client.async_apply_key(self.intent(), authorize=admin))
        await self.sent()
        ack = "1f61000001100b000301"
        await self.rx(ack, other)
        self.assertFalse(self.client._keys.flight.settlement)
        await self.rx(ack, self.panel)
        self.assertEqual((await task)["status"], "confirmed")
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [neighbor["slot"]])
        self.assertEqual([r["slot"] for r in snap["records"]], [self.slot()])
        self.assertEqual(snap["evidence"]["originals"], [neighbor])
        self.assertEqual(len(self.tx), 1)

    async def test_sent_conflict_during_finish_does_not_show_success(self):
        await self.calibrate()
        self.store.save.clear()
        task = asyncio.create_task(self.client.async_apply_key(self.intent(), authorize=admin))
        await self.sent()
        await self.rx("1f61000001100b000301", self.panel)
        await asyncio.wait_for(self.store.finish_started.wait(), 1)
        try:
            await self.rx("1f610000023000000301", self.panel)
            await self.rx("1f61000001100b000301", self.panel)
            self.assertFalse(task.done())
        finally:
            self.store.save.set()
        result = await asyncio.wait_for(task, 1)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("冲突", result["reason"])
        await self.client._keys.flush()
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertEqual(snap["blocks"][0]["expected"]["target_arg1"], 11)
        self.assertEqual(snap["blocks"][0]["observed"]["op"], 2)
        self.assertFalse(snap["pending"])
        with self.assertRaises(ValueError):
            await self.client.async_unbind_panel_key(self.panel, 3, authorize=admin)
        self.assertEqual(len(self.tx), 1)

    async def test_sent_conflict_failed_finish_then_late_ack_and_local_retry(self):
        before = await self.calibrate()
        self.store.fail = "finish"
        await self.bind(wait_ack=False)
        await self.rx("1f610000023000000301", self.panel)
        await self.settle()
        self.assertEqual(self.client.panel_snapshot()["storage_retry"], "transaction")
        await self.rx("1f61000001100b000301", self.panel)
        self.store.fail = ""
        await self.client.async_retry_panel_save()
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertEqual(snap["blocks"][0]["expected"]["target_arg1"], 11)
        self.assertEqual(snap["blocks"][0]["observed"]["op"], 2)
        self.assertEqual(snap["evidence"], before["evidence"])
        self.assertFalse(snap["records"] or snap["pending"] or snap["storage_error"])
        self.assertEqual(len(self.tx), 1)

    async def verify_after_conflict(self, order, channel, *, full=False, after_finish=False):
        await self.calibrate(full=full)
        c = self.client
        echoes = {"B": "1f61000001100b000301", "C": "1f610000013000000301"}

        async def drain():
            for code in order:
                await self.rx(echoes[code], self.panel)
                if after_finish and code == "B":
                    await c._keys.flush()
                    self.assertIsNone(c._keys.flight)

        original = c._writer.drain
        c._writer.drain = drain
        try:
            result = await c.async_apply_key(self.intent(), authorize=admin)
        finally:
            c._writer.drain = original
        self.assertEqual(result["status"], "unknown")
        self.assertEqual((await self.sent())[13:].hex(), "0f61000001100b000301")
        await c._keys.flush()
        snap = await self.rediscover()
        block, = snap["blocks"]
        self.assertEqual(block["expected"]["target_arg1"], 11)
        self.assertEqual(block["observed"]["target_type"], 48)
        self.assertTrue(panel_recovery.valid_block(block, self.slot()))
        for invalid in (block["expected"], dict(block["observed"], gesture=2), {}):
            self.assertFalse(panel_recovery.valid_block(dict(block, observed=invalid), self.slot()))
        versions = {k: snap[k] for k in ("generation", "revision", "capability_revision")}
        current = dict(target_type=16, target_tid=self.tid, target_channel=channel, label="")
        await self.client.async_recover_panel_slot(self.slot(), current, proof="readback",
                                                   authorize=admin, **versions)
        snap = await self.rediscover()
        self.assertFalse(snap["blocks"] or snap["pending"])
        history, = snap["records"]
        self.assertEqual(history["recovery"]["block"], block)
        self.assertEqual(len(self.tx), 1)
        return snap

    async def test_ack_then_conflict_retires_only_sent_action_across_recovery(self):
        snap = await self.verify_after_conflict("BC", 2, full=True)
        records = snap["records"]
        sent = dict(target_type=16, target_arg1=11)
        self.assertTrue(panel_recovery.retired_action(records, self.slot(), sent))
        for slot in (self.slot(4), self.slot(3, 2), dict(self.slot(), panel_tid="BB" * 8)):
            self.assertFalse(panel_recovery.retired_action(records, slot, sent))
        self.assertFalse(panel_recovery.retired_action(records, self.slot(), None))
        self.assertFalse(panel_recovery.retired_action(records, self.slot(), dict(target_type=48, target_arg1=0)))
        result = await self.client.async_apply_key(self.intent(), authorize=admin, wait_ack=False)
        self.assertEqual(result["status"], "not_sent")
        with self.assertRaisesRegex(ValueError, "旧回执"):
            await self.bind(wait_ack=False)
        with self.assertRaisesRegex(ValueError, "旧回执"):
            await self.client.async_start_panel_key_learning(16, target_tid=self.tid, channel=3, authorize=admin)
        self.assertEqual(len(self.tx), 1)
        # The observed event was never sent. It remains a distinct valid edit.
        intent = self.intent(target=dict(target_type=48))
        task = asyncio.create_task(self.client.async_apply_key(intent, authorize=admin))
        await self.sent()
        await self.rx("1f610000013000000301", self.panel)
        self.assertEqual((await task)["status"], "confirmed")
        self.assertEqual(len(self.tx), 2)

    async def test_conflict_then_ack_recovered_current_cannot_be_lost(self):
        await self.verify_after_conflict("CB", 3, full=True)
        c = self.client
        unchanged = await c.async_apply_key(self.intent(), authorize=admin)
        self.assertIn("用途未改变", unchanged["reason"])
        for intent in (self.intent("unbind"), self.intent(target=dict(target_type=48)),
                       self.intent(target=dict(target_type=16, target_tid=self.tid, target_channel=2))):
            result = await c.async_apply_key(intent, authorize=admin, wait_ack=False)
            self.assertEqual(result["status"], "not_sent")
            self.assertIn("无法恢复", result["reason"])
        with self.assertRaisesRegex(ValueError, "无法恢复"):
            await c.async_unbind_panel_key(self.panel, 3, authorize=admin, wait_ack=False)
        with self.assertRaisesRegex(ValueError, "无法恢复"):
            await c.async_start_panel_key_learning(48, authorize=admin)
        self.assertFalse(c.panel_snapshot()["pending"])
        self.assertEqual(len(self.tx), 1)

    async def test_ack_published_during_drain_retains_request_until_caller_returns(self):
        await self.verify_after_conflict("BC", 2, after_finish=True)
        with self.assertRaisesRegex(ValueError, "旧回执"):
            await self.bind(wait_ack=False)
        self.assertEqual(len(self.tx), 1)

    async def test_sent_unrelated_discovery_does_not_extend_ack_deadline(self):
        await self.calibrate()
        await self.bind(wait_ack=False)
        await self.info("BB" * 8, 0x13, phy=2)
        self.client._keys.flight.deadline = asyncio.get_running_loop().time() - 1
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertFalse(snap["records"] or snap["pending"])
        self.assertEqual(len(self.tx), 1)

    async def test_sent_direct_rechecks_both_lights_source_and_gateway(self):
        # Each branch starts with the same verified journal. Change from
        # bank 1 output 2 to bank 2 output 3, so the two TIDs are independent.
        new, third = "BB" * 8, "CC" * 8
        await self.info(new, 0x0B, phy=2)
        evidence = (await self.calibrate())["evidence"]
        evidence["lights"][new] = dict(evidence["lights"][self.tid], physical_num=2)
        await self.save_evidence(evidence)
        seed = deepcopy(self.store.disk)
        changes = ("source-duplicate", "old-duplicate", "new-duplicate", "old-offline", "new-offline",
                   "source-fw", "old-fw", "new-fw", "gateway-fw", "host-fw", "host-replaced",
                   "source-disowned", "old-disowned", "new-disowned", "unrelated")
        for change in changes:
            with self.subTest(change=change):
                self.store.disk = deepcopy(seed)
                await self.rediscover()
                await self.info(new, 0x0B, phy=2)
                await self.info(self.other, 0x38, phy=0)
                c = self.client
                intent = self.intent(target=dict(target_type=16, target_tid=new, target_channel=3))
                task = asyncio.create_task(c.async_apply_key(intent, authorize=admin))
                self.assertEqual((await self.sent())[13:].hex(), "0f610000011013000301")
                if change.endswith("-duplicate"):
                    await self.info(third, 0x13 if change == "source-duplicate" else 0x05,
                                    phy=2 if change == "new-duplicate" else 1)
                elif change.endswith("-offline"):
                    c.state.offline_relays.add((new, 3) if change == "new-offline" else (self.tid, 2))
                elif change.endswith("-disowned"):
                    lost = {"source-disowned": self.panel, "old-disowned": self.tid, "new-disowned": new}[change]
                    c._owns_terminal = lambda tid: tid != lost
                elif change == "gateway-fw":
                    await self.discover(7, self.coord + "0002050000010204")
                elif change == "host-replaced":
                    await self.info(third, 0x38, phy=0)
                elif change == "unrelated":
                    await self.info(third, 0x0B, phy=3)
                    c.state.offline_relays.add((self.tid, 3))
                else:
                    tid = {"source-fw": self.panel, "old-fw": self.tid, "new-fw": new, "host-fw": self.other}[change]
                    term = c.state.discovered_terminals[tid]
                    await self.info(tid, term.hw_type, term.physical_num, version="010305")
                await self.rx("1f610000011013000301", self.panel)
                result = await asyncio.wait_for(task, 1)
                await c._keys.flush()
                snap = c.panel_snapshot()
                self.assertFalse(snap["pending"] or snap["storage_error"])
                if change == "unrelated":
                    self.assertEqual(result["status"], "confirmed")
                    self.assertEqual(snap["records"][0]["binding"]["target_tid"], new)
                    self.assertFalse(snap["blocks"])
                else:
                    self.assertEqual(result["status"], "unknown")
                    self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
                    retired = change in {"source-duplicate", "old-duplicate", "source-fw", "old-fw", "gateway-fw"}
                    history = dict(self.original(), state="history", previous=None)
                    self.assertEqual(snap["records"], [history] if retired else [])
                    self.assertEqual(snap["evidence"]["originals"], [] if retired else [self.original()])
        self.assertEqual(len(self.tx), len(changes))

    async def test_unrelated_discovery_still_invalidates_presend_and_learning(self):
        await self.calibrate(full=True)
        c = self.client
        async with c._tx_lock:
            task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin))
            await asyncio.wait_for(self.store.prepared.wait(), 1)
            await self.info("BB" * 8, 0x0B, phy=2)
        self.assertEqual((await task)["status"], "not_sent")
        self.assertFalse(self.tx or self.store.data["pending"] or self.store.data["blocks"])
        self.store.finish_started.clear()
        await c.async_start_panel_key_learning(48, authorize=admin)
        await self.info("CC" * 8, 0x13, phy=2)
        await self.rx("1f610000013000000301", self.panel)
        await self.settle()
        self.assertFalse(self.store.data["records"])
        self.assertEqual([b["slot"] for b in self.store.data["blocks"]], [None])
        self.assertEqual(len(self.tx), 1)

    async def test_unbind_timeout_keeps_confirmation_and_blocks_late_retry_after_reload(self):
        await self.calibrate()
        c = self.client
        await self.bind(wait_ack=False)
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        with self.assertRaises(OSError):
            await c.async_unbind_panel_key(self.panel, 3, authorize=admin, timeout=0.01)
        await self.rx("1f610000023000000301", self.panel)
        self.assertEqual(len(c.state.panel_key_bindings), 1)
        self.assertEqual(len(c.panel_snapshot()["blocks"]), 1)
        other = base.P9SClient("example.invalid", owns_terminal=lambda _: True)
        other.state.discovered_terminals = deepcopy(c.state.discovered_terminals)
        other.state.coord_id = self.coord
        other.state.fw_version = c.state.fw_version
        other.state.connected = other.state.ready = True
        other._writer = c._writer
        reloaded = MemoryStore(other, self.coord)
        reloaded.disk = self.store.disk
        await other.async_attach_panel_store(reloaded, entry_id="entry", coord_id=self.coord)
        self.assertNotEqual(other.panel_snapshot()["generation"], c.panel_snapshot()["generation"])
        with self.assertRaises(ValueError):
            await other.async_unbind_panel_key(self.panel, 3, authorize=admin)
        self.assertEqual(len(self.tx), 2)

    async def test_unbind_requires_exact_echo(self):
        await self.calibrate()
        task = asyncio.create_task(self.client.async_unbind_panel_key(self.panel, 3, authorize=admin))
        self.assertEqual((await self.sent())[13:].hex(), "0f610000023000000301")
        await self.rx("1f61000002100a000301", self.panel)
        self.assertFalse(task.done())
        await self.rx("1f610000023000000301", self.panel)
        self.assertTrue(await task)
        self.assertEqual(self.store.data["records"][0]["state"], "unbound")
        self.assertFalse(self.client.state.panel_key_bindings)

    async def check_prewrite_block(self, before, frames=0):
        await self.client._keys.flush()
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertEqual(snap["revision"], before["revision"] + 1)
        self.assertEqual(snap["records"], before["records"])
        self.assertEqual(snap["evidence"], before["evidence"])
        self.assertIsNone(snap["pending"])
        with self.assertRaises(ValueError):
            await self.client.async_bind_panel_key(self.panel, 3, 48, authorize=admin, wait_ack=False)
        self.assertEqual(len(self.tx), frames)

    async def queued_conflict(self, *, revoke=False, action="bind", report="1f610000023000000301"):
        c = self.client
        before = c.panel_snapshot()
        sent = len(self.tx)
        allowed = AsyncMock(side_effect=[True, not revoke])
        async with c._tx_lock:
            task = asyncio.create_task(c.async_apply_key(self.intent(action), authorize=allowed, wait_ack=False))
            async with asyncio.timeout(1):
                while not c.panel_snapshot()["pending"]:
                    await asyncio.sleep(0)
            for _ in range(2):
                await self.rx(report, self.panel)
            immediate = c.panel_snapshot()["blocks"]
            await c._keys.flush()
            on_disk = self.store.data
        self.assertEqual((await task)["status"], "not_sent")
        self.assertEqual([b["slot"] for b in immediate], [self.slot()])
        self.assertEqual(on_disk["blocks"], immediate)
        self.assertIsNone(on_disk["pending"])
        self.assertEqual(self.store.finishes[-1]["status"], "not_sent")
        await self.check_prewrite_block(before, sent)

    async def test_queued_manual_unbind_report_prevents_bind(self):
        await self.calibrate()
        await self.queued_conflict()
        self.assertFalse(self.tx)

    async def test_queued_manual_conflict_survives_later_revocation(self):
        await self.calibrate()
        await self.queued_conflict(revoke=True)

    async def test_queued_unbind_rejects_distinct_binding_report(self):
        await self.calibrate()
        await self.queued_conflict(action="unbind", report="1f61000001100b000301")

    async def test_queued_gateway_bound_conflict_preserves_previous(self):
        await self.calibrate()
        await self.bind(wait_ack=False)
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        await self.queued_conflict(action="unbind", report="1f61000001100a000301")

    async def test_queued_gateway_unbound_conflict_preserves_previous(self):
        await self.calibrate()
        await self.client.async_unbind_panel_key(self.panel, 3, authorize=admin, wait_ack=False)
        await self.rx("1f610000023000000301", self.panel)
        await self.settle()
        await self.queued_conflict(report="1f61000001100a000301")

    async def test_queued_spare_cannot_overwrite_observed_binding(self):
        from time import monotonic
        from types import SimpleNamespace
        from unittest.mock import patch
        from custom_components.thinkhome_p9s import panel_flow

        before = await self.calibrate(originals=False)
        c = self.client
        editor = SimpleNamespace(user_id="operator", deadline=monotonic() + 5)
        editor.flow = SimpleNamespace(_editor=editor, _removed=False)
        intent = self.intent()
        with patch.object(panel_flow, "_request_user", return_value=editor.user_id):
            grant = panel_flow._SpareGrant(editor, intent)
            async with c._tx_lock:
                task = asyncio.create_task(c.async_apply_key(
                    intent, authorize=admin, spare_grant=grant, wait_ack=False))
                await asyncio.wait_for(self.store.prepared.wait(), 1)
                await self.rx("1f61000001100a000301", self.panel)
            self.assertEqual((await task)["status"], "not_sent")
            await self.check_prewrite_block(before)
            intent = self.intent()
            fresh = panel_flow._SpareGrant(editor, intent)
            result = await self.client.async_apply_key(intent, authorize=admin, spare_grant=fresh, wait_ack=False)
            self.assertEqual(result["status"], "not_sent")
            self.assertFalse(self.tx)

    async def test_queued_conflict_finish_failure_retries_only_isolation(self):
        before = await self.calibrate()
        c = self.client
        self.store.fail = "finish"
        async with c._tx_lock:
            task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin, wait_ack=False))
            await asyncio.wait_for(self.store.prepared.wait(), 1)
            await self.rx("1f610000023000000301", self.panel)
        self.assertEqual((await task)["status"], "not_sent")
        self.assertTrue(c.panel_snapshot()["storage_error"])
        self.assertEqual([b["slot"] for b in c.panel_snapshot()["blocks"]], [self.slot()])
        self.store.fail = ""
        await c.async_retry_panel_save()
        self.assertFalse(c.panel_snapshot()["storage_error"])
        await self.check_prewrite_block(before)

    async def fail_queued_settlement(self, *, neighbor_first=False):
        before = await self.calibrate(full=True)
        c = self.client
        async with c._tx_lock:
            task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin, wait_ack=False))
            await asyncio.wait_for(self.store.prepared.wait(), 1)
            save = self.store.async_save
            self.store.async_save = AsyncMock(side_effect=OSError)
            if neighbor_first:
                await self.rx("1f610000023000000401", self.panel)
            await self.rx("1f610000023000000301", self.panel)
            await c._keys.flush()
            self.store.async_save.assert_awaited_once()
            self.store.async_save = save
        self.assertEqual((await task)["status"], "not_sent")
        if not neighbor_first:
            await self.rx("1f610000023000000401", self.panel)
        await c._keys.flush()
        snap = c.panel_snapshot()
        self.assertEqual(snap["storage_retry"], "transaction")
        self.assertTrue(snap["pending"] and snap["storage_error"])
        self.assertCountEqual([b["slot"] for b in snap["blocks"]], [self.slot(), self.slot(4)])
        self.assertFalse(self.tx or self.store.disk[1]["blocks"])
        return before

    async def check_stopped_conflicts(self, before, keys, revisions):
        self.assertFalse(self.client.panel_snapshot()["storage_error"] or self.tx)
        snap = await self.rediscover()
        self.assertEqual(snap["revision"], before["revision"] + revisions)
        self.assertEqual(snap["evidence"], before["evidence"])
        self.assertFalse(snap["pending"] or snap["records"] or snap["storage_retry"])
        self.assertCountEqual([b["slot"] for b in snap["blocks"]], [self.slot(k) for k in keys])
        for key in keys:
            intent = dict(self.intent(), slot=self.slot(key))
            result = await self.client.async_apply_key(intent, authorize=admin, wait_ack=False)
            self.assertEqual(result["status"], "not_sent")
        self.assertFalse(self.tx)

    async def test_stop_retries_settlement_including_earlier_neighbor(self):
        before = await self.fail_queued_settlement(neighbor_first=True)
        await self.client.stop()
        await self.check_stopped_conflicts(before, [3, 4], 1)

    async def test_stop_retries_settlement_then_late_neighbor(self):
        before = await self.fail_queued_settlement()
        await self.client.stop()
        await self.check_stopped_conflicts(before, [3, 4], 2)

    async def test_stop_joins_transaction_retry_and_recovers_second_batch(self):
        before = await self.fail_queued_settlement()
        c = self.client
        started, resume = asyncio.Event(), asyncio.Event()
        save = self.store.async_save

        async def paused(data):
            if len(data["blocks"]) == 1:
                started.set()
                await resume.wait()
                await save(data)
            else:
                self.store.async_save = save
                raise OSError

        self.store.async_save = paused
        retry = asyncio.create_task(c.async_retry_panel_save())
        await asyncio.wait_for(started.wait(), 1)
        await self.rx("1f610000023000000501", self.panel)
        stop = asyncio.create_task(c.stop())
        await asyncio.wait_for(c._stop_event.wait(), 1)
        self.assertFalse(stop.done())
        resume.set()
        with self.assertRaises(OSError):
            await retry
        await asyncio.wait_for(stop, 1)
        await self.check_stopped_conflicts(before, [3, 4, 5], 2)

    async def test_stop_limits_failed_transaction_retry_and_warns(self):
        await self.fail_queued_settlement()
        disk = deepcopy(self.store.disk)
        self.store.async_save = AsyncMock(side_effect=OSError)
        with self.assertLogs("custom_components.thinkhome_p9s.panel_transactions", "WARNING") as logs:
            await asyncio.wait_for(self.client.stop(), 1)
            await self.client._keys.flush()
        self.assertEqual(len(logs.records), 1)
        self.store.async_save.assert_awaited_once()
        snap = self.client.panel_snapshot()
        self.assertTrue(snap["storage_error"] and snap["pending"])
        self.assertEqual(snap["storage_retry"], "transaction")
        self.assertEqual(len(snap["blocks"]), 2)
        self.assertEqual(self.store.disk, disk)
        self.assertFalse(self.tx)

    async def test_stop_rejects_same_revision_external_change(self):
        await self.fail_queued_settlement()
        self.store.disk[1]["evidence"]["originals"][0]["binding"]["label"] = "external"
        disk = deepcopy(self.store.disk)
        self.store.async_save = AsyncMock()
        with self.assertLogs("custom_components.thinkhome_p9s.panel_transactions", "WARNING"):
            await self.client.stop()
        self.store.async_save.assert_not_awaited()
        self.assertEqual(self.store.disk, disk)
        self.assertTrue(self.client.panel_snapshot()["storage_error"])
        self.assertFalse(self.tx)

    async def test_stop_waits_for_prepare_before_settling_neighbor(self):
        before = await self.calibrate(full=True)
        c = self.client
        started, resume = asyncio.Event(), asyncio.Event()
        save = self.store.async_save

        async def paused(data):
            if data["pending"]:
                started.set()
                await resume.wait()
            await save(data)

        self.store.async_save = paused
        task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin, wait_ack=False))
        await asyncio.wait_for(started.wait(), 1)
        await self.rx("1f610000023000000401", self.panel)
        stop = asyncio.create_task(c.stop())
        await asyncio.wait_for(c._stop_event.wait(), 1)
        returned_early = stop.done()
        resume.set()
        await asyncio.wait_for(stop, 1)
        self.assertEqual((await task)["status"], "not_sent")
        self.assertFalse(returned_early)
        await self.check_stopped_conflicts(before, [4], 1)

    async def test_stop_saves_neighbor_without_waiting_for_authorization(self):
        before = await self.calibrate(full=True)
        entered, resume = asyncio.Event(), asyncio.Event()

        async def authorize():
            entered.set()
            await resume.wait()
            return True

        task = asyncio.create_task(self.client.async_apply_key(self.intent(), authorize=authorize))
        await asyncio.wait_for(entered.wait(), 1)
        await self.rx("1f610000023000000401", self.panel)
        await asyncio.wait_for(self.client.stop(), 1)
        disk = deepcopy(self.store.disk)
        resume.set()
        self.assertEqual((await task)["status"], "not_sent")
        self.assertEqual([b["slot"] for b in disk[1]["blocks"]], [self.slot(4)])
        self.assertFalse(self.store.prepared.is_set())
        await self.check_stopped_conflicts(before, [4], 1)

    async def test_stop_verifies_unknown_readback_once_without_replay(self):
        before = await self.calibrate(full=True)
        c = self.client
        task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin))
        await self.sent()
        await self.rx("1f610000023000000401", self.panel)
        read = self.store._read

        async def fail_readback():
            if self.store.disk[1]["blocks"]:
                self.store._read = read
                raise OSError
            return await read()

        self.store._read = fail_readback
        self.store.async_save = AsyncMock(wraps=self.store.async_save)
        await c.stop()
        self.assertEqual((await task)["status"], "unknown")
        self.store.async_save.assert_awaited_once()
        self.assertIs(self.store._read, read)
        self.assertFalse(c.panel_snapshot()["storage_error"])
        await self.rx("1f61000001100b000301", self.panel)
        snap = await self.rediscover()
        self.assertEqual(snap["revision"], before["revision"] + 1)
        self.assertEqual(snap["evidence"], before["evidence"])
        self.assertFalse(snap["pending"] or snap["records"])
        self.assertCountEqual([b["slot"] for b in snap["blocks"]], [self.slot(), self.slot(4)])
        self.assertEqual(len(self.tx), 1)

    async def test_stop_preserves_late_conflict_against_unsaved_confirmation(self):
        before = await self.calibrate()
        c = self.client
        self.store.fail = "finish"
        task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin))
        await self.sent()
        await self.rx("1f61000001100b000301", self.panel)
        self.assertEqual((await task)["status"], "unsaved")
        await self.rx("1f61000001100b000301", self.panel)
        self.assertFalse(c.panel_snapshot()["blocks"])
        await self.rx("1f61000001100a000301", self.panel)
        self.assertEqual([b["slot"] for b in c.panel_snapshot()["blocks"]], [self.slot()])
        self.store.fail = ""
        await c.stop()
        snap = await self.rediscover()
        self.assertFalse(snap["pending"] or snap["storage_error"])
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertEqual(snap["blocks"][0]["expected"]["target_arg1"], 11)
        self.assertEqual(snap["blocks"][0]["observed"]["target_arg1"], 10)
        record, = snap["records"]
        self.assertEqual(record["binding"]["target_channel"], 3)
        self.assertEqual(record["previous"], before["evidence"]["originals"][0])
        self.assertEqual(len(self.tx), 1)

    async def test_conflict_while_authorizing_persists_before_caller_cancellation(self):
        before = await self.calibrate()
        entered = asyncio.Event()

        async def stalled():
            entered.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(self.client.async_apply_key(self.intent(), authorize=stalled))
        await asyncio.wait_for(entered.wait(), 1)
        await self.rx("1f610000023000000301", self.panel)
        await self.client._keys.flush()
        disk = self.store.data
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.store.prepared.is_set())
        self.assertEqual([b["slot"] for b in disk["blocks"]], [self.slot()])
        await self.check_prewrite_block(before)

    async def test_conflict_in_connection_prepare_rejects_before_journal(self):
        before = await self.calibrate()
        c = self.client
        prepare = c._prepare_control

        async def conflict(tid):
            await prepare(tid)
            await self.rx("1f61000001100b000301", self.panel)  # exact early echo
            await self.rx("1f610000013000000301", self.panel)  # distinct legal binding

        c._prepare_control = conflict
        result = await c.async_apply_key(self.intent(), authorize=admin, wait_ack=False)
        self.assertEqual(result["status"], "not_sent")
        self.assertFalse(self.store.prepared.is_set())
        await self.check_prewrite_block(before)

    async def test_conflict_during_journal_write_survives_cancellation(self):
        before = await self.calibrate()
        started, release = asyncio.Event(), asyncio.Event()
        save = self.store.async_save

        async def paused(data):
            if data["pending"]:
                started.set()
                await release.wait()
            await save(data)

        self.store.async_save = paused
        task = asyncio.create_task(self.bind())
        await asyncio.wait_for(started.wait(), 1)
        await self.rx("1f610000023000000301", self.panel)
        immediate = self.client.panel_snapshot()["blocks"]
        task.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual([b["slot"] for b in immediate], [self.slot()])
        self.assertEqual([r["status"] for r in self.store.finishes], ["not_sent"])
        await self.check_prewrite_block(before)

    async def test_conflict_inside_locked_authorization_survives_denial(self):
        before = await self.calibrate()
        c = self.client

        async def authorize():
            if c._tx_lock.locked():
                await self.rx("1f610000023000000301", self.panel)
                return False
            return True

        result = await c.async_apply_key(self.intent(), authorize=authorize, wait_ack=False)
        self.assertEqual(result["status"], "not_sent")
        await self.check_prewrite_block(before)

    async def test_prewrite_conflict_releases_only_its_own_flight(self):
        await self.calibrate(full=True)
        c = self.client
        entered, release = asyncio.Event(), asyncio.Event()

        async def stalled():
            entered.set()
            await release.wait()
            return True

        task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=stalled, wait_ack=False))
        await asyncio.wait_for(entered.wait(), 1)
        await self.rx("1f610000023000000301", self.panel)
        await c._keys.flush()
        await c.async_bind_panel_key(self.panel, 4, 48, authorize=admin, wait_ack=False)
        release.set()
        self.assertEqual((await task)["status"], "not_sent")
        await self.rx("1f610000013000000401", self.panel)
        await self.settle()
        snap = await self.rediscover()
        self.assertEqual([b["slot"] for b in snap["blocks"]], [self.slot()])
        self.assertEqual([r["slot"] for r in snap["records"]], [self.slot(4)])
        self.assertEqual(len(self.tx), 1)

    async def test_queued_exact_early_echo_and_invalid_reports_do_not_replace_ack(self):
        await self.calibrate()
        c = self.client
        async with c._tx_lock:
            task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin))
            await asyncio.wait_for(self.store.prepared.wait(), 1)
            await self.rx("1f610000023000000301", self.tid)
            for body in ("1f61000001100a000301", "1f610000023000010301", "1f610001023000000301",
                         "1f61000001100b000301"):
                await self.rx(body, self.panel)
            self.assertFalse(self.tx or self.store.finishes or c.panel_snapshot()["blocks"])
        await self.sent()
        self.assertFalse(task.done() or self.store.finishes)
        await self.rx("1f61000001100b000301", self.panel)
        self.assertEqual((await task)["status"], "confirmed")
        self.assertEqual(len(self.tx), 1)
        self.assertFalse(c.panel_snapshot()["blocks"])

    async def test_early_echo_revoked_admin_read_only_and_session_replacement(self):
        await self.calibrate()
        c = self.client
        for change in ("admin", "readonly", "generation", "mapping"):
            self.store.prepared.clear()
            allowed = AsyncMock(side_effect=[True, change != "admin"])
            async with c._tx_lock:
                task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=allowed))
                await asyncio.wait_for(self.store.prepared.wait(), 1)
                await self.rx("1f61000001100b000301", self.panel)
                self.assertFalse(self.store.finish_started.is_set())
                if change == "readonly":
                    c._control_allowed = lambda: False
                elif change == "generation":
                    c._keys.new_session()
                elif change == "mapping":
                    c.state.discovered_terminals[self.tid].physical_num = 2
            self.assertEqual((await task)["status"], "not_sent")
            self.assertFalse(self.tx or self.store.data["pending"] or self.store.data["blocks"])
            c._control_allowed = lambda: True
            if change == "generation":
                self.client._keys.identified(None)
                await self.info(self.panel, 0x13)
                await self.info(self.tid, 0x0B)
            self.store.finish_started.clear()

    async def test_ack_inside_drain_survives_cancellation_disconnect_and_slow_save(self):
        await self.calibrate()
        c = self.client
        events = []
        c.add_event_listener(events.append)
        self.store.save.clear()
        c._writer.drain = asyncio.Event().wait
        task = asyncio.create_task(self.bind())
        await self.sent()
        await self.rx("1f61000001100b000301", self.panel)
        await asyncio.wait_for(self.store.finish_started.wait(), 1)
        await self.rx("816100000300000001", self.panel)
        self.assertEqual([e["type"] for e in events], ["panel_button_press"])
        self.assertFalse(c.state.panel_key_bindings)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        c._cancel_pending_acks(ConnectionError())
        self.store.save.set()
        await self.settle()
        self.assertEqual([r["status"] for r in self.store.finishes], ["confirmed"])

    async def test_wall_write_no_wait_exclusive_until_done(self):
        await self.calibrate()
        c = self.client
        self.assertTrue(await c.async_set_wall_switch(
            self.panel, 1, 16, device_num=11, switch_num=3, switch_act=1, authorize=admin))
        with self.assertRaises(ValueError):
            await self.bind()
        with self.assertRaises(ValueError):
            await self.save_evidence(self.store.data["evidence"])
        self.assertEqual(len(self.tx), 1)
        self.assertFalse(c.state.panel_key_bindings)
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        self.assertEqual(len(c.state.panel_key_bindings), 1)

    async def test_disk_failures_retry_only_local(self):
        await self.calibrate()
        c = self.client
        self.store.fail = "prepare"
        self.assertEqual((await c.async_apply_key(self.intent(), authorize=admin))["status"], "not_sent")
        self.assertFalse(self.tx)
        self.store.fail = "finish"
        task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin))
        await self.sent()
        await self.rx("1f61000001100b000301", self.panel)
        self.assertEqual((await task)["status"], "unsaved")
        self.assertFalse(c.state.panel_key_bindings)
        with self.assertRaises(ValueError):
            await self.bind()
        self.store.fail = ""
        await c.async_retry_panel_save()
        self.assertEqual(len(c.state.panel_key_bindings), 1)
        self.assertEqual(len(self.tx), 1)

    async def test_learning_requires_full_scope_and_uses_local_then_global(self):
        await self.calibrate()
        c = self.client
        with self.assertRaises(ValueError):
            await c.async_start_panel_key_learning(16, target_tid=self.tid, channel=3, authorize=admin)
        self.assertFalse(self.tx)
        await self.calibrate(full=True)
        await c.async_start_panel_key_learning(16, target_tid=self.tid, channel=3, authorize=admin)
        self.assertEqual((await self.sent())[13:].hex(), "0f610000011003000000")
        self.assertTrue(c.state.panel_learning_active)
        await self.rx("1f610000011003000301", self.panel)
        self.assertFalse(self.store.finish_started.is_set())
        await self.rx("1f61000001100b000301", self.panel)
        with self.assertRaises(ValueError):
            await c.async_cancel_panel_key_learning(authorize=admin)
        await self.settle()
        self.assertFalse(c.state.panel_learning_active)
        self.assertEqual(len(self.store.data["evidence"]["originals"]), 49)
        self.assertEqual(len(self.store.finishes), 1)
        self.assertEqual(len(self.tx), 1)
        self.assertEqual(c.state.panel_key_bindings[self.panel, 3, 1].target_channel, 3)

    async def test_cancel_wins_once_host_identity_and_both_arguments_required(self):
        await self.calibrate(full=True)
        c = self.client
        await c.async_start_panel_key_learning(48, authorize=admin)
        await self.sent()
        tx = self.store.data["pending"]
        with self.assertRaises(ValueError):
            await c.async_cancel_panel_key_learning(authorize=AsyncMock(return_value=False))
        self.assertEqual(tx, self.store.data["pending"])
        task = asyncio.create_task(c.async_cancel_panel_key_learning(authorize=admin))
        self.assertEqual((await self.sent())[13:].hex(), "0f610000043000000000")
        self.assertEqual(tx["tx_id"], self.store.data["pending"]["tx_id"])
        self.assertEqual(tx["intent"], self.store.data["pending"]["intent"])
        await self.rx("1f610000013000000301", self.panel)
        await self.rx("1f610000043000000000", self.panel)
        await self.rx("1f610000043000010000", self.other)
        self.assertFalse(task.done() or self.store.finishes)
        await self.rx("1f610000043000000000", self.other)
        self.assertTrue(await task)
        self.assertFalse(c.state.panel_learning_active or c.state.panel_key_bindings)
        self.assertEqual(len(self.store.finishes), 1)
        self.assertEqual([b["slot"] for b in self.store.data["blocks"]], [self.slot()])

    async def test_cancel_timeout_gateway_quarantine_and_delayed_echo(self):
        await self.calibrate(full=True)
        c = self.client
        await c.async_start_panel_key_learning(48, authorize=admin)
        with self.assertRaises(OSError):
            await c.async_cancel_panel_key_learning(authorize=admin, timeout=0.01)
        self.assertFalse(c.state.panel_learning_active)
        c._keys.new_session()
        await self.info(self.other, 0x38, phy=0)
        await self.info(self.panel, 0x13)
        await self.info(self.tid, 0x0B)
        c._keys.identified(None)
        with self.assertRaises(ValueError):
            await c.async_cancel_panel_key_learning(authorize=admin)
        await self.rx("1f610000043000000000", self.other)
        with self.assertRaises(ValueError):
            await self.bind()
        with self.assertRaises(ValueError):
            await c.async_start_panel_key_learning(48, authorize=admin)
        self.assertEqual(len(self.tx), 2)
        self.assertIsNone(self.store.data["blocks"][0]["slot"])

    async def test_cancel_or_stop_after_write_is_unknown_not_replayed(self):
        await self.calibrate()
        task = asyncio.create_task(self.bind())
        await self.sent()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.client.stop()
        await self.rx("1f61000001100b000301", self.panel)
        self.assertEqual(len(self.tx), 1)
        self.assertEqual([r["status"] for r in self.store.finishes], ["unknown"])
        self.assertFalse(self.client.state.panel_key_bindings)

    async def test_stale_intents_raw_inputs_and_ambiguous_target_rejected_before_prepare(self):
        await self.calibrate()
        c = self.client
        c._session_bound.clear()
        for field in ("generation", "capability_revision", "revision"):
            intent = self.intent()
            intent[field] = -1
            self.assertEqual((await c.async_apply_key(intent, authorize=admin))["status"], "not_sent")
        for call in (
            c.async_bind_panel_key(self.panel, 3, 16, global_ch=10, authorize=admin),
            c.async_bind_panel_key(self.panel, 3, 16, global_ch=9, authorize=admin),
            c.async_bind_panel_key(self.panel, 3, 16, target_tid=self.tid, channel=3,
                                   global_ch=10, authorize=admin),
            c.async_bind_panel_key(self.panel, 3, 48, gesture=True, authorize=admin),
            c.async_bind_panel_key(self.panel, 3, 48, gesture=253, authorize=admin),
            c.async_bind_panel_key(self.panel, 3, 48),
        ):
            with self.assertRaises(ValueError):
                await call
        await self.info("AB" * 8, 0x0B)
        with self.assertRaises(ValueError):
            await self.bind()
        self.assertFalse(self.tx or self.store.prepared.is_set())

    async def test_layout_change_revokes_only_affected_original_and_no_boolean_bypass(self):
        snap = await self.calibrate(full=True)
        evidence = snap["evidence"]
        keys = evidence["panels"][self.panel]["keys"]
        keys.append(dict(keys[2], page="climate", kind="reserved", reserved_reason="mode"))
        updated = await self.save_evidence(evidence)
        self.assertEqual(len(updated["evidence"]["originals"]), 45)
        self.assertNotEqual(updated["capability_revision"], snap["capability_revision"])
        with self.assertRaises(ValueError):
            await self.bind()
        forged = dict(self.intent(), register_spare=True)
        self.assertEqual((await self.client.async_apply_key(forged, authorize=admin))["status"], "not_sent")
        self.assertFalse(self.tx)
        await self.client.async_bind_panel_key(self.panel, 4, 48, wait_ack=False, authorize=admin)
        self.assertEqual(len(self.tx), 1)
        await self.rx("1f610000013000000401", self.panel)
        await self.settle()
        records = self.store.data["records"]
        self.assertEqual(records[:-1], [dict(self.original(3, g), state="history", previous=None)
                                        for g in (1, 2, 3, 4, 240)])
        self.assertEqual((records[-1]["slot"], records[-1]["state"]), (self.slot(4), "bound"))

    async def test_firmware_change_revokes_evidence_durably(self):
        await self.calibrate()
        await self.info(self.panel, 0x13, version="010305")
        await self.client._keys.flush()
        await self.info(self.panel, 0x13)
        self.assertFalse(self.store.data["evidence"]["panels"] or self.store.data["evidence"]["originals"])
        self.assertTrue(self.store.data["evidence"]["lights"])
        with self.assertRaises(ValueError):
            await self.bind()
        self.assertFalse(self.tx)

    async def test_original_survives_reload_and_restore_is_a_new_transaction(self):
        await self.calibrate()
        c = self.client
        await self.bind(wait_ack=False)
        await self.rx("1f61000001100b000301", self.panel)
        await self.settle()
        saved = self.store.data["records"][0]
        self.assertEqual(saved["previous"], self.original())
        self.assertFalse(self.store.data["evidence"]["originals"])
        other = base.P9SClient("example.invalid", owns_terminal=lambda _: True)
        other.state.discovered_terminals = deepcopy(c.state.discovered_terminals)
        other.state.coord_id = self.coord
        other.state.fw_version = c.state.fw_version
        other.state.connected = other.state.ready = True
        other._session_bound.add(self.panel)
        other._writer = c._writer
        reloaded = MemoryStore(other, self.coord)
        reloaded.disk = self.store.disk
        await other.async_attach_panel_store(reloaded, entry_id="entry", coord_id=self.coord)
        self.assertEqual(len(self.tx), 1)
        await other.async_bind_panel_key(self.panel, 3, 16, global_ch=10, wait_ack=False, authorize=admin)
        self.assertEqual(len(self.tx), 2)
        self.assertEqual(self.tx[-1][13:].hex(), "0f61000001100a000301")
        self.client = other
        await self.rx("1f61000001100a000301", self.panel)
        await other._keys.flush()
        self.assertEqual(reloaded.data["records"][0]["previous"]["binding"]["target_channel"], 3)

    async def test_spare_event_without_light_consumed_once_never_persisted(self):
        from time import monotonic
        from types import SimpleNamespace
        from unittest.mock import patch
        from custom_components.thinkhome_p9s import panel_flow

        snap = await self.calibrate(originals=False)
        evidence = snap["evidence"]
        evidence["lights"].clear()
        await self.save_evidence(evidence)
        del self.client.state.discovered_terminals[self.tid]
        intent = self.intent(target=dict(target_type=48, target_channel=0, target_tid="", label=""))
        editor = SimpleNamespace(user_id="operator", deadline=monotonic() + 5)
        editor.flow = SimpleNamespace(_editor=editor, _removed=False)

        async def submit(grant, **kwargs):
            result = await self.client.async_apply_key(intent, authorize=admin, spare_grant=grant, **kwargs)
            return result["status"]

        with patch.object(panel_flow, "_request_user", return_value=editor.user_id) as user:
            self.assertEqual(await submit(True), "not_sent")
            self.assertEqual(await submit(None), "not_sent")
            expired = panel_flow._SpareGrant(editor, intent)
            user.return_value = "different"
            self.assertEqual(await submit(expired), "not_sent")
            user.return_value = editor.user_id
            self.assertEqual(await submit(expired), "not_sent")
            wrong = panel_flow._SpareGrant(editor, dict(intent, slot=self.slot(2)))
            self.assertEqual(await submit(wrong), "not_sent")
            self.assertFalse(self.tx)
            self.store.fail = "prepare"
            once = panel_flow._SpareGrant(editor, intent)
            self.assertEqual(await submit(once), "not_sent")
            self.store.fail = ""
            self.assertEqual(await submit(once), "not_sent")
            self.assertFalse(self.tx)
            grant = panel_flow._SpareGrant(editor, intent)
            self.assertEqual(await submit(grant, wait_ack=False), "sent")
            self.assertEqual(self.store.data["pending"]["intent"], intent)
            self.assertIsNone(self.store.data["pending"]["old"])
            self.assertEqual((await self.sent())[13:].hex(), "0f610000013000000301")
            await self.rx("1f610000013000000301", self.panel)
            await self.settle()
            self.assertEqual(await submit(grant), "not_sent")
            self.assertEqual(len(self.tx), 1)
            self.assertIsNone(self.store.data["records"][0]["previous"])

    async def test_cancel_during_prepare_cleans_unwritten_pending(self):
        await self.calibrate()
        saved = asyncio.Event()
        release = asyncio.Event()
        prepare = self.store.prepare

        async def paused(pending):
            result = await prepare(pending)
            saved.set()
            await release.wait()
            return result

        self.store.prepare = paused
        task = asyncio.create_task(self.bind())
        await asyncio.wait_for(saved.wait(), 1)
        task.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(self.store.data["pending"])
        self.assertFalse(self.tx or self.store.data["blocks"])
        self.assertEqual([r["status"] for r in self.store.finishes], ["not_sent"])

    async def test_queued_disconnect_with_pending_does_not_send_after_reconnect(self):
        await self.calibrate()
        c = self.client
        async with c._tx_lock:
            task = asyncio.create_task(c.async_apply_key(self.intent(), authorize=admin))
            while not c.panel_snapshot()["pending"]:
                await asyncio.sleep(0)
            c._keys.new_session()
            await c._keys.flush()
            self.assertFalse(c.panel_snapshot()["pending"])
        self.assertEqual((await task)["status"], "not_sent")
        self.assertFalse(self.tx or self.store.data["blocks"])

    async def test_cancel_revoked_in_tx_queue_retains_learning_for_explicit_cancel(self):
        await self.calibrate(full=True)
        c = self.client
        await c.async_start_panel_key_learning(48, authorize=admin)
        original = c.panel_snapshot()["pending"]
        await self.sent()
        with self.assertRaises(ValueError):
            await c.async_cancel_panel_key_learning(authorize=AsyncMock(side_effect=[True, False]))
        await self.rx("1f610000043000000000", self.other)
        pending = c.panel_snapshot()["pending"]
        await self.rx("1f610000023000000401", self.panel)
        await self.rx("1f610000013000000301", self.panel)
        self.assertEqual(pending["tx_id"], original["tx_id"])
        self.assertEqual(pending["intent"], original["intent"])
        self.assertTrue(c.state.panel_learning_active)
        self.assertEqual(len(self.tx), 1)
        task = asyncio.create_task(c.async_cancel_panel_key_learning(authorize=admin))
        await self.sent()
        await self.rx("1f610000043000000000", self.other)
        self.assertTrue(await task)
        self.assertFalse(c.state.panel_learning_active)
        self.assertEqual(len(self.store.finishes), 1)
        self.assertEqual([b["slot"] for b in self.store.data["blocks"]], [self.slot(4), self.slot()])
        self.assertEqual(len(self.tx), 2)

    async def test_explicit_cancel_after_learning_timeout_cannot_unlock_gateway(self):
        await self.calibrate(full=True)
        c = self.client
        intent = self.intent("learn", target=dict(target_type=48, target_tid="", target_channel=0))
        result = await c.async_apply_key(intent, authorize=admin, timeout=0.01)
        self.assertEqual(result["status"], "sent")
        await self.sent()
        await self.settle()
        blocks = self.store.data["blocks"]
        self.assertEqual(len(blocks), 1)
        task = asyncio.create_task(c.async_cancel_panel_key_learning(authorize=admin))
        await self.sent()
        await self.rx("1f610000043000000000", self.other)
        self.assertTrue(await task)
        self.assertEqual(self.store.data["blocks"], blocks)
        with self.assertRaises(ValueError):
            await self.bind()
        self.assertEqual(len(self.tx), 2)

    async def test_reconnect_waits_for_current_identity_and_replacement_cannot_inherit(self):
        snap = await self.calibrate()
        c = self.client
        c._keys.new_session()
        self.assertNotEqual(snap["generation"], c.panel_snapshot()["generation"])
        self.assertFalse(c.panel_snapshot()["terminals"][self.panel]["online"])
        await self.info(self.panel, 0x13)
        with self.assertRaises(ValueError):
            await self.bind()
        data = bytes.fromhex(self.coord + "0002050000010203")
        await c._handle_frame(base.StreamParser5A().feed(base.build_5a(0, 7, data))[0])
        self.assertTrue(c.panel_snapshot()["terminals"][self.panel]["capabilities"]["writable"])
        with self.assertRaises(ValueError):
            await self.bind()
        await self.info("AB" * 8, 0x0B)
        await c._keys.flush()
        self.assertFalse(self.store.data["evidence"]["lights"])
        self.assertFalse(self.store.data["evidence"]["originals"])
        self.assertTrue(self.store.data["evidence"]["panels"])
        self.assertFalse(self.tx)

    async def test_gateway_version_change_revokes_before_cached_panel_reports(self):
        await self.calibrate()
        c = self.client
        c._keys.new_session()
        data = bytes.fromhex(self.coord + "0002050000010204")
        await c._handle_frame(base.StreamParser5A().feed(base.build_5a(0, 7, data))[0])
        await c._keys.flush()
        self.assertFalse(self.store.data["evidence"]["panels"])
        self.assertFalse(self.store.data["evidence"]["originals"])
        self.assertTrue(self.store.data["evidence"]["lights"])
        self.assertFalse(self.tx)
