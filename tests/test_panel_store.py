"""Journal tests with real files in disposable, isolated directories."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import test_thinkhome_p9s as base
from custom_components.thinkhome_p9s.panel_store import PanelStore
from custom_components.thinkhome_p9s.protocol import KSwitchBinding, PanelKeyBinding


class FileStore:
    """Minimal HA Store envelope with controllable failures."""

    def __init__(self, root, key="test"):
        self.path = Path(root) / key
        self.key = key
        self.saved = 0
        self.fail = False
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    def seed(self, data, version=1):
        self.path.write_text(json.dumps(dict(version=version, minor_version=1, key=self.key, data=data)))

    async def async_load(self):
        if not self.path.exists():
            return None
        return json.loads(self.path.read_text())["data"]

    async def async_save(self, data):
        self.entered.set()
        await self.resume.wait()
        if self.fail:
            return  # Some Core releases log disk errors and return normally.
        self.seed(data, 2)
        self.saved += 1


class TestPanelStore(unittest.IsolatedAsyncioTestCase):
    panel = base.ApplicationHarness.panel
    target = base.ApplicationHarness.tid
    owner = dict(entry_id="entry", coord_id=base.ApplicationHarness.coord)

    def setUp(self):
        self.backend = FileStore(self.enterContext(TemporaryDirectory()))
        self.state = base.P9SStateStore()
        self.store = PanelStore(self.backend, self.state, **self.owner)
        self.slot = dict(**self.owner, panel_tid=self.panel, hw_type=19, retain=0,
                         subpanel=0, panel_id="", panel_num=0, key_num=3, gesture=1)
        self.old = dict(slot=self.slot, binding=self.binding(1), source="operator",
                        updated_at="2026-01-01T00:00:00")
        self.climate = KSwitchBinding(self.panel, 1, 0, self.target, 3, True)

    def evidence(self):
        identity = dict(fw_version="1.2.3", physical_num=1)
        key = dict(key_num=3, subpanel=0, position="top", page="main", basis="record",
                   kind="ordinary", reserved_reason="", gestures=[1])
        panel = dict(**identity, hw_type=19, model="panel", layout=dict(name="test", orientation="front"),
                     keys=[key], rule_version=1, gateway_fw_version="1.2.3")
        light = dict(**identity, hw_type=11, model="light", channels=[1, 2])
        return dict(panels={self.panel: panel}, lights={self.target: light}, originals=[deepcopy(self.old)])

    def binding(self, ch):
        return PanelKeyBinding(self.panel, 3, 1, 16, 8 + ch, 0, self.target, ch, "sample").to_dict()

    def pending(self, revision=0, old=None, action="bind"):
        return dict(tx_id=f"tx-{revision}", phase="direct", old=old,
                    expected={"op": 1 if action == "bind" else 2},
                    intent=dict(slot=self.slot, revision=revision, action=action))

    def result(self, channel=2):
        return dict(status="confirmed", slot=self.slot, reason="",
                    binding=self.binding(channel) if channel else None)

    def fresh(self):
        return PanelStore(self.backend, base.P9SStateStore(), **self.owner)

    async def test_v1_retains_history_and_merges_climate_once(self):
        old = dict(self.binding(2), gesture=240, label="legacy")
        climate = dict(panel_tid=self.panel, target_tid=self.target,
                       climate_type=1, updated_at="2025-01-01")
        self.backend.seed(dict(key_bindings=[old], climate_bindings=[climate],
                               kswitch_bindings=[dict(self.climate.to_dict(), updated_at="2025-01-02")]))
        data = await self.store.load()
        self.assertEqual(data["records"][0]["state"], "history")
        self.assertEqual(data["records"][0]["binding"]["gesture"], 240)
        self.assertEqual(data["records"][0]["binding"]["label"], "legacy")
        self.assertFalse(self.state.panel_key_bindings)
        self.assertEqual(self.state.kswitch_bindings[self.climate.key].target_route, 3)
        self.assertTrue(self.state.kswitch_bindings[self.climate.key].direct_connection)
        self.assertEqual(data, await self.fresh().load())
        self.assertEqual(self.backend.saved, 1)
        self.assertEqual(json.loads(self.backend.path.read_text())["version"], 2)

    async def test_legacy_wire_ids_numeric_direct_flags_and_distinct_slots_survive_restart(self):
        alias = self.panel[:8] + "\t" + self.panel[8:]
        key = dict(self.binding(2), panel_tid=alias, target_tid=bytes.fromhex(self.target).hex(":"),
                   gesture=240, gesture_name="release", updated_at="old", label="legacy")
        other = dict(self.binding(1), gesture=3)
        ac = dict(self.climate.to_dict(), direct_connection=1)
        floor = dict(ac, bound_type=1, panel_route=2, target_route=4, direct_connection=0)
        self.backend.seed(dict(key_bindings=[key, other], kswitch_bindings=[ac, floor]))
        data = await self.store.load()
        self.assertEqual([r["binding"] for r in data["records"]],
                         [dict(key, panel_tid=self.panel, target_tid=self.target), other])
        self.assertTrue(all(r["slot"] is None and r["state"] == "history" for r in data["records"]))
        self.assertFalse(self.state.panel_key_bindings)
        saved = await self.backend.async_load()
        self.assertIs(saved["kswitch_bindings"][0]["direct_connection"], True)
        self.assertIs(saved["kswitch_bindings"][1]["direct_connection"], False)
        state = base.P9SStateStore()
        self.assertEqual(await PanelStore(self.backend, state, **self.owner).load(), data)
        self.assertEqual(state.kswitch_bindings, self.state.kswitch_bindings)
        self.assertEqual(self.backend.saved, 1)

    async def test_legacy_rejects_ambiguous_or_unparseable_ids_and_coercion(self):
        key = self.binding(1)
        alias = self.panel[:8] + "\t" + self.panel[8:]
        ac = self.climate.to_dict()
        old = dict(panel_tid=self.panel, climate_type=1, target_tid=self.target)
        cases = [
            dict(key_bindings=[key, dict(key, panel_tid=alias, label="different")]),
            dict(kswitch_bindings=[ac, dict(ac, panel_tid=alias, target_route=4)]),
            dict(climate_bindings=[old], kswitch_bindings=[dict(ac, panel_tid=alias)]),
            dict(climate_bindings=[dict(old, panel_tid=alias)], kswitch_bindings=[ac]),
            dict(climate_bindings=[old, dict(old, panel_tid=alias)]),
            dict(kswitch_bindings=[dict(ac, panel_route=True)]),
            dict(kswitch_bindings=[dict(ac, target_tid=1234567890123456)]),
            dict(kswitch_bindings=[dict(ac, relay_suspended=True)]),
        ]
        for bad in (self.panel[:1] + "\t" + self.panel[1:], self.panel+"\u00a0", "X"*16,
                    self.panel[:-2], self.panel+"00", 1234567890123456, None):
            cases.append(dict(key_bindings=[dict(key, panel_tid=bad)]))
        for bad in (2, -1, "1", "false", 1.0, None):
            cases.append(dict(kswitch_bindings=[dict(ac, direct_connection=bad)]))
        for raw in cases:
            with self.subTest(raw=raw):
                self.backend.seed(raw)
                before = self.backend.path.read_bytes()
                with self.assertRaises(OSError):
                    await self.fresh().load()
                self.assertEqual(self.backend.path.read_bytes(), before)
        self.assertEqual(self.backend.saved, 0)

    async def test_v2_rejects_legacy_aliases_and_invalid_climate_on_every_write(self):
        self.backend.seed(dict(key_bindings=[self.binding(1)], kswitch_bindings=[self.climate.to_dict()]))
        await self.store.load()
        saved = await self.backend.async_load()
        alias = self.panel[:8] + "\t" + self.panel[8:]
        for field, value in (("panel_tid", alias), ("target_tid", alias), ("direct_connection", 0),
                             ("direct_connection", 1), ("panel_route", "1"), ("bound_type", False),
                             ("relay_suspended", 1), ("relay_suspended", "true")):
            raw = deepcopy(saved)
            raw["kswitch_bindings"][0][field] = value
            self.backend.seed(raw, 2)
            before = self.backend.path.read_bytes()
            with self.subTest(field=field), self.assertRaises(OSError):
                await self.fresh().load()
            self.assertEqual(before, self.backend.path.read_bytes())
        raw = deepcopy(saved)
        raw["records"][0]["binding"]["panel_tid"] = alias
        self.backend.seed(raw, 2)
        with self.assertRaises(OSError):
            await self.fresh().load()
        self.backend.seed(saved, 2)
        before = self.backend.path.read_bytes()
        self.state.kswitch_bindings[self.climate.key].direct_connection = 1
        with self.assertRaises(OSError):
            await self.store.prepare(self.pending())
        self.assertEqual(before, self.backend.path.read_bytes())
        self.assertEqual(self.backend.saved, 1)

    async def test_unknown_or_damaged_store_never_replaced_even_by_climate(self):
        for version, raw in ((1, {}), (1, {"key_bindings": [None]}),
                             (1, {"kswitch_bindings": [{}]}), (2, {"records": []}),
                             (9, {"key_bindings": []}), (None, None)):
            with self.subTest(version=version, raw=raw):
                if version:
                    self.backend.seed(raw, version)
                else:
                    self.backend.path.write_text("{")
                before = self.backend.path.read_bytes()
                store = self.fresh()
                with self.assertRaises(OSError):
                    await store.load()
                with self.assertRaises(OSError):
                    await store.save_climate()
                self.assertEqual(before, self.backend.path.read_bytes())
        self.assertEqual(self.backend.saved, 0)

    async def test_detached_snapshot_and_reject_wrong_owner_or_revision(self):
        data = await self.store.load()
        data["records"].append({})
        self.assertFalse((await self.store.load())["records"])
        await self.store.save_evidence(data["evidence"], revision=0)
        with self.assertRaises(OSError):
            await self.store.prepare(self.pending())
        with self.assertRaises(OSError):
            await self.store.save_evidence(data["evidence"], revision=0)
        with self.assertRaises(OSError):
            await PanelStore(self.backend, self.state, entry_id="other", coord_id=self.owner["coord_id"]).load()
        self.assertEqual(self.backend.saved, 1)

    async def test_missing_originals_in_older_evidence_means_unknown(self):
        await self.store.load()
        evidence = self.evidence()
        del evidence["originals"]
        data = await self.store.save_evidence(evidence, revision=0)
        self.assertEqual(data["evidence"]["originals"], [])
        self.assertNotIn("originals", evidence)
        self.assertEqual(data, await self.fresh().load())
        disk = await self.backend.async_load()
        del disk["evidence"]["originals"]
        self.backend.seed(disk, 2)
        self.assertEqual(data, await self.fresh().load())

    async def test_write_failure_keeps_previous_and_only_retries_local_commit(self):
        await self.store.load()
        self.backend.fail = True
        with self.assertRaises(OSError):
            await self.store.prepare(self.pending())
        self.assertIsNone((await self.store.load())["pending"])
        self.backend.fail = False
        await self.store.prepare(self.pending())
        self.backend.fail = True
        with self.assertRaises(OSError):
            await self.store.finish("tx-0", self.result())
        self.assertFalse((await self.store.load())["records"])
        self.backend.fail = False
        data = await self.store.finish("tx-0", self.result())
        with self.assertRaises(OSError):
            await self.store.finish("tx-0", self.result())
        self.assertEqual(data["revision"], 1)
        self.assertEqual(await self.fresh().load(), data)

    async def test_corrupt_calibration_cannot_be_replaced_by_climate_save(self):
        await self.store.load()
        await self.store.save_evidence(self.evidence(), revision=0)
        for name in ("channel", "page", "target", "source", "rule"):
            with self.subTest(name=name):
                evidence = self.evidence()
                panel = evidence["panels"][self.panel]
                old = evidence["originals"][0]
                if name == "channel":
                    evidence["lights"][self.target]["channels"] = [True]
                elif name == "page":
                    del panel["keys"][0]["page"]
                elif name == "target":
                    old["binding"]["target_tid"] = ""
                elif name == "source":
                    old["source"] = "gateway"
                else:
                    panel["rule_version"] = True
                raw = await self.backend.async_load()
                self.backend.seed(dict(raw, evidence=evidence), 2)
                before = self.backend.path.read_bytes()
                store = self.fresh()
                with self.assertRaises(OSError):
                    await store.load()
                with self.assertRaises(OSError):
                    await store.save_climate()
                self.assertEqual(before, self.backend.path.read_bytes())

    async def test_operator_evidence_survives_wrong_old_failed_commit_and_unknown(self):
        await self.store.load()
        self.backend.fail = True
        with self.assertRaises(OSError):
            await self.store.save_evidence(self.evidence(), revision=0)
        self.assertFalse((await self.store.load())["evidence"]["originals"])
        self.backend.fail = False
        await self.store.save_evidence(self.evidence(), revision=0)
        for old in (None, dict(self.old, binding=self.binding(2)), dict(self.old, source="gateway")):
            with self.assertRaises(OSError):
                await self.store.prepare(self.pending(1, old))
        await self.store.prepare(self.pending(1, self.old))
        self.backend.fail = True
        with self.assertRaises(OSError):
            await self.store.finish("tx-1", self.result())
        snapshot = await self.store.load()
        self.assertEqual(snapshot["pending"]["old"], self.old)
        self.assertEqual(snapshot["evidence"]["originals"], [self.old])
        self.backend.fail = False
        committed = await self.store.finish("tx-1", self.result())
        self.assertEqual(committed["records"][0]["previous"], self.old)
        await self.store.prepare(self.pending(2, committed["records"][0]))
        unknown = await self.store.finish("tx-2", dict(status="unknown", reason="timeout"))
        self.assertEqual(unknown["records"], committed["records"])
        self.assertEqual(unknown["blocks"][0]["slot"], self.slot)

    async def test_isolate_conflicts_deduplicates_and_keeps_confirmation(self):
        await self.store.load()
        await self.store.prepare(self.pending())
        block = dict(slot=self.slot, expected={"op": 2}, reason="conflict")
        with self.assertRaises(OSError):
            await self.store.isolate([block], revision=0)
        saved = await self.store.finish("tx-0", self.result())
        with self.assertRaises(OSError):
            await self.store.isolate([block], revision=0)
        with self.assertRaises(OSError):
            await self.store.isolate([block, dict(block, slot=dict(self.slot, entry_id="other"))], revision=1)
        with self.assertRaises(OSError):
            await self.store.isolate([dict(block, slot=dict(self.slot, page="other"))], revision=1)
        self.backend.fail = True
        with self.assertRaises(OSError):
            await self.store.isolate([block], revision=1)
        self.backend.fail = False
        self.assertEqual(saved, await self.store.load())
        self.state.kswitch_bindings[self.climate.key] = self.climate
        other = dict(block, slot=dict(self.slot, gesture=2))
        data = await self.store.isolate([block, block, other], revision=1)
        self.assertEqual(data["revision"], 2)
        self.assertEqual(data["records"], saved["records"])
        self.assertEqual(data["blocks"], [block, other])
        self.assertEqual(await self.store.isolate([block], revision=2), data)
        self.assertEqual(self.backend.saved, 3)
        block["expected"]["op"] = 1
        self.assertEqual(data["blocks"][0]["expected"]["op"], 2)
        self.assertEqual(await self.fresh().load(), data)
        self.assertEqual((await self.backend.async_load())["kswitch_bindings"], [self.climate.to_dict()])

    async def test_isolation_readback_retry_accepts_only_its_own_image(self):
        await self.store.load()
        before = await self.store.save_evidence(self.evidence(), revision=0)
        block = dict(slot=self.slot, expected={"op": 2}, reason="conflict")
        read = self.store._read

        async def fail_verification():
            if self.backend.saved == 2:
                raise OSError
            return await read()

        self.store._read = fail_verification
        with self.assertRaises(OSError):
            await self.store.isolate([block], revision=1)
        self.store._read = read
        self.assertEqual(await self.store.load(), before)
        written = self.backend.path.read_bytes()
        with self.assertRaises(OSError):
            await self.store.isolate([dict(block, expected={"op": 1})], revision=1)
        with self.assertRaises(OSError):
            await self.store.isolate([dict(block, slot=dict(self.slot, gesture=2))], revision=1)
        for change in ("revision", "old", "block"):
            external = json.loads(written)["data"]
            if change == "revision":
                external["revision"] += 1
            elif change == "old":
                external["evidence"]["originals"][0]["updated_at"] = "2026-02-02"
            else:
                external["blocks"][0]["slot"]["gesture"] = True
            self.backend.seed(external, 2)
            image = self.backend.path.read_bytes()
            with self.assertRaises(OSError):
                await self.store.isolate([block], revision=1)
            self.assertEqual(self.backend.path.read_bytes(), image)
            self.assertEqual(await self.store.load(), before)
        self.backend.path.write_bytes(written)
        saved = await self.store.isolate([block], revision=1)
        self.assertEqual(saved, dict(before, revision=2, blocks=[block]))
        self.assertEqual(await self.store.isolate([block], revision=2), saved)
        self.assertEqual(self.backend.saved, 2)
        self.assertEqual(await self.fresh().load(), saved)

    async def test_cancel_and_crossed_learning_report_commit_once(self):
        await self.store.load()
        await self.store.save_evidence(self.evidence(), revision=0)
        tx = dict(tx_id="learn", phase="learning", old=None, expected={"op": 1},
                  intent=dict(slot=None, revision=1, action="learn", target={"target_type": 48}))
        await self.store.prepare(tx)
        await self.store.prepare(dict(tx, phase="cancelling", expected={"op": 4}))
        conflict = dict(slot=self.slot, expected={"op": 1}, reason="crossed")
        result = dict(status="confirmed", slot=None, binding=None, blocks=[conflict, conflict])
        data = await self.store.finish("learn", result)
        self.assertEqual(data["revision"], 2)
        self.assertEqual(data["blocks"], [conflict])
        self.assertIsNone(data["pending"])
        self.assertEqual(data["evidence"]["originals"], [self.old])
        self.assertFalse(data["records"])
        with self.assertRaises(OSError):
            await self.store.finish("learn", result)
        self.assertEqual(self.backend.saved, 4)
        self.assertEqual(await self.fresh().load(), data)

    async def test_cancel_timeout_retains_gateway_and_slot_blocks(self):
        await self.store.load()
        tx = dict(tx_id="cancel", phase="cancelling", old=None, expected={"op": 4},
                  intent=dict(slot=None, revision=0, action="cancel"))
        await self.store.prepare(tx)
        conflict = dict(slot=self.slot, expected={"op": 1}, reason="crossed")
        data = await self.store.finish("cancel", dict(status="unknown", blocks=[conflict]))
        self.assertEqual([b["slot"] for b in data["blocks"]], [None, self.slot])
        self.assertEqual(await self.fresh().load(), data)

    async def failed_readback(self):
        await self.store.load()
        await self.store.save_evidence(self.evidence(), revision=0)
        await self.store.prepare(self.pending(1, self.old))
        original_read = self.store._read

        async def read():
            if self.backend.saved == 3:
                raise OSError("readback")
            return await original_read()

        self.store._read = read
        try:
            with self.assertRaises(OSError):
                await self.store.finish("tx-1", self.result())
        finally:
            self.store._read = original_read
        self.assertEqual(self.backend.saved, 3)
        self.assertFalse((await self.store.load())["records"])
        return await self.backend.async_load()

    async def test_readback_retry_adopts_exact_commit_without_writing_again(self):
        written = await self.failed_readback()
        with self.assertRaises(OSError):
            await self.store.finish("other", self.result())
        with self.assertRaises(OSError):
            await self.store.finish("tx-1", self.result(3))
        data = await self.store.finish("tx-1", self.result())
        self.assertEqual(self.backend.saved, 3)
        self.assertEqual(written["records"], data["records"])
        self.assertEqual(data["records"][0]["previous"], self.old)
        self.assertEqual(data["revision"], 2)
        self.assertIsNone(data["pending"])
        self.assertEqual(await self.fresh().load(), data)
        await self.store.save_climate()

    async def test_readback_retry_never_overwrites_external_edit(self):
        written = await self.failed_readback()
        written["records"][0]["slot"]["gesture"] = True
        self.backend.seed(written, 2)
        before = self.backend.path.read_bytes()
        with self.assertRaises(OSError):
            await self.store.finish("tx-1", self.result())
        self.assertEqual(before, self.backend.path.read_bytes())
        self.assertEqual((await self.store.load())["revision"], 1)

    async def test_readback_retry_merges_new_climate_with_original_timestamp(self):
        written = await self.failed_readback()
        self.state.kswitch_bindings[self.climate.key] = self.climate
        with self.assertRaises(OSError):
            await self.store.save_climate()
        data = await self.store.finish("tx-1", self.result())
        disk = await self.backend.async_load()
        self.assertEqual(disk["records"], written["records"])
        self.assertEqual(disk["kswitch_bindings"], [self.climate.to_dict()])
        self.assertEqual(data, await self.fresh().load())

    async def test_prepared_restart_preserves_original_and_quarantines(self):
        await self.store.load()
        await self.store.save_evidence(self.evidence(), revision=0)
        await self.store.prepare(self.pending(1, self.old))
        recovered = await self.fresh().load()
        self.assertEqual(recovered["blocks"][0]["slot"], self.slot)
        self.assertEqual(recovered["evidence"]["originals"], [self.old])
        self.assertIsNone(recovered["pending"])
        self.assertEqual(recovered, await self.fresh().load())
        with self.assertRaises(OSError):
            await self.store.save_climate()  # detached stale instance

    async def test_operator_previous_consumed_once_and_undo_without_recursion(self):
        await self.store.load()
        await self.store.save_evidence(self.evidence(), revision=0)
        store = self.fresh()
        await store.load()
        await store.prepare(self.pending(1, self.old))
        data = await store.finish("tx-1", self.result(2))
        self.assertEqual(data["records"][0]["previous"], self.old)
        self.assertEqual(data["records"][0]["source"], "gateway")
        self.assertFalse(data["evidence"]["originals"])
        store = self.fresh()
        current = (await store.load())["records"][0]
        await store.prepare(self.pending(2, current))
        restored = (await store.finish("tx-2", self.result(1)))["records"][0]
        self.assertEqual(restored["binding"], self.old["binding"])
        self.assertNotIn("previous", restored["previous"])
        await store.prepare(self.pending(3, restored, "unbind"))
        row = (await store.finish("tx-3", self.result(None)))["records"][0]
        self.assertEqual(row["state"], "unbound")
        self.assertIsNone(row["binding"])

    async def test_staged_climate_preserves_key_pending_blocks_and_other_routes(self):
        await self.store.load()
        block = dict(slot=None, expected={"op": 4}, reason="unknown")
        await self.store.isolate([block], revision=0)
        pending = self.pending(1)
        before = await self.store.prepare(pending)
        floor = KSwitchBinding(self.panel, 2, 1, self.target, 4, False)
        await asyncio.gather(self.store.save_climate(self.climate), self.store.save_climate(floor))
        self.assertEqual(before, await self.store.load())
        saved = await self.backend.async_load()
        self.assertEqual(saved["pending"], pending)
        self.assertEqual(saved["blocks"], [block])
        self.assertCountEqual(saved["kswitch_bindings"], [self.climate.to_dict(), floor.to_dict()])
        await self.store.finish("tx-1", self.result())
        state = base.P9SStateStore()
        data = await PanelStore(self.backend, state, **self.owner).load()
        self.assertIsNone(data["pending"])
        self.assertEqual(data["blocks"], [block])
        self.assertEqual(state.kswitch_bindings, {b.key: b for b in (self.climate, floor)})

    async def test_climate_and_panel_saves_do_not_clobber_each_other(self):
        await self.store.load()
        self.backend.resume.clear()
        preparing = asyncio.create_task(self.store.prepare(self.pending()))
        await asyncio.wait_for(self.backend.entered.wait(), 1)
        self.state.kswitch_bindings[self.climate.key] = self.climate
        saving = asyncio.create_task(self.store.save_climate())
        self.backend.resume.set()
        await asyncio.gather(preparing, saving)
        data = await self.store.finish("tx-0", self.result())
        other = base.P9SStateStore()
        self.assertEqual(await PanelStore(self.backend, other, **self.owner).load(), data)
        self.assertEqual(other.kswitch_bindings, self.state.kswitch_bindings)
        self.assertEqual(len(data["records"]), 1)

    async def test_learning_cancel_has_one_owner_restart_blocks_gateway(self):
        await self.store.load()
        tx = self.pending()
        tx.update(phase="learning", intent=dict(slot=None, revision=0, action="learn", target={"target_type": 48}))
        await self.store.prepare(tx)
        with self.assertRaises(OSError):
            await self.store.prepare(dict(tx, phase="cancelling", tx_id="foreign"))
        cancel = deepcopy(tx)
        cancel.update(phase="cancelling", expected={"op": 4})
        await self.store.prepare(cancel)
        restarted = await self.fresh().load()
        self.assertEqual(restarted["blocks"][0]["expected"], {"op": 4})
        self.assertIsNone(restarted["blocks"][0]["slot"])

    async def test_learning_keeps_other_gesture_and_not_sent_does_not_block(self):
        await self.store.load()
        await self.store.prepare(self.pending())
        first = (await self.store.finish("tx-0", self.result()))["records"][0]
        await self.store.prepare(self.pending(1, first, "unbind"))
        data = await self.store.finish("tx-1", dict(status="not_sent"))
        self.assertFalse(data["blocks"])
        tx = self.pending(2)
        tx.update(phase="learning", intent=dict(slot=None, revision=2, action="learn"))
        await self.store.prepare(tx)
        result = self.result(3)
        result["slot"] = dict(self.slot, gesture=2)
        result["binding"]["gesture"] = 2
        rows = (await self.store.finish("tx-2", result))["records"]
        self.assertEqual(len(rows), 2)
        self.assertIn(first, rows)
