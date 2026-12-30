"""Offline single-slot recovery. Synthetic wire echoes and isolated journals only."""
import asyncio
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import test_panel_flow
import test_panel_transactions as tx
from test_panel_store import FileStore
from custom_components.thinkhome_p9s.panel_editor import EVENT, VERSIONS, target_for
from custom_components.thinkhome_p9s.panel_recovery import recovery_options
from custom_components.thinkhome_p9s.panel_store import PanelStore
from custom_components.thinkhome_p9s.protocol import KSwitchBinding, P9SStateStore

UNBIND = "1f610000023000000301"
EVENT_ACK = "1f610000013000000301"
LIGHT_ACK = "1f61000001100b000301"


class TestRecovery(tx.base.ApplicationHarness, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = tx.TestPanelTransactions.asyncSetUp
    asyncTearDown = tx.TestPanelTransactions.asyncTearDown
    info = tx.TestPanelTransactions.info
    slot = tx.TestPanelTransactions.slot
    original = tx.TestPanelTransactions.original
    calibrate = tx.TestPanelTransactions.calibrate
    save_evidence = tx.TestPanelTransactions.save_evidence
    bind = tx.TestPanelTransactions.bind
    intent = tx.TestPanelTransactions.intent
    reopen = tx.TestPanelTransactions.reopen
    discover = tx.TestPanelTransactions.discover

    def snapshot(self):
        return self.client.panel_snapshot()

    def preview(self):
        snap = self.snapshot()
        return {k: snap[k] for k in VERSIONS}

    async def recover(self, **kwargs):
        options = dict(**self.preview(), slot=self.slot(), target=target_for(EVENT),
                       proof="readback", authorize=tx.admin)
        return await self.client.async_recover_panel_slot(**(options | kwargs))

    async def conflict(self, *, full=False):
        await self.calibrate(full=full)
        await self.rx(UNBIND, self.panel)
        await self.client._keys.flush()
        self.assertEqual(len(self.snapshot()["blocks"]), 1)

    async def test_operator_single_slot_and_retired_signature_across_reload(self):
        await self.conflict(full=True)
        await self.rx("1f610000023000000302", self.panel)
        await self.client._keys.flush()
        climate = KSwitchBinding(self.panel, 1, 0, self.tid, 1, relay_suspended=True)
        await self.store.save_climate(climate)
        before = self.snapshot()
        result = await self.recover()
        self.assertEqual(result["revision"], before["revision"] + 1)
        self.assertEqual(result["blocks"], before["blocks"][1:])
        self.assertIsNone(result["pending"])
        self.assertEqual(self.store.disk[1]["kswitch_bindings"], [climate.to_dict()])
        history, = result["records"]
        self.assertEqual(history["state"], "history")
        self.assertEqual(history["source"], "operator")
        self.assertEqual(history["binding"], self.original()["binding"])
        self.assertEqual(history["updated_at"], self.original()["updated_at"])
        self.assertEqual(history["recovery"]["block"], before["blocks"][0])
        self.assertEqual(history["recovery"]["proof"], "readback")
        def untouched(snap):
            return [r for r in snap["evidence"]["originals"] if r["slot"] != self.slot()]

        self.assertEqual(untouched(before), untouched(result))
        await self.reopen()
        await self.info(self.panel, 0x13)
        await self.info(self.tid, 0x0B)
        self.assertEqual(self.snapshot()["records"], result["records"])
        current, = [r for r in self.snapshot()["evidence"]["originals"] if r["slot"] == self.slot()]
        self.assertEqual(current["source"], "operator")
        self.assertNotIn("previous", current)
        self.assertFalse(self.client.state.panel_key_bindings)
        with self.assertRaises(ValueError):
            await self.client.async_unbind_panel_key(self.panel, 3, authorize=tx.admin)
        await self.rx(EVENT_ACK, self.panel)
        self.assertEqual(self.snapshot()["blocks"], result["blocks"])
        self.assertFalse(self.tx or self.client.state.panel_key_bindings)
        await self.rx(UNBIND, self.panel)
        await self.client._keys.flush()
        self.assertEqual(len(self.snapshot()["blocks"]), 2)

    async def test_gateway_chain_retired_then_distinct_direct_write(self):
        await self.calibrate()
        await self.bind(wait_ack=False)
        await self.rx(LIGHT_ACK, self.panel)
        await self.client._keys.flush()
        await self.rx(UNBIND, self.panel)
        await self.client._keys.flush()
        old, = self.snapshot()["records"]
        count = len(self.tx)
        result = await self.recover(target=target_for((16, self.tid, 2)), proof="installation")
        history, = result["records"]
        self.assertEqual(history["source"], "gateway")
        self.assertEqual(history["binding"], old["binding"])
        self.assertEqual(history["previous"], dict(old["previous"], state="history"))
        self.assertEqual(history["state"], "history")
        self.assertFalse(result["blocks"] or self.client.state.panel_key_bindings)
        verified, = result["evidence"]["originals"]
        self.assertEqual(verified["binding"]["target_arg1"], 10)
        self.assertNotIn("previous", verified)
        self.assertEqual(len(self.tx), count)
        await self.bind(wait_ack=False)
        await self.rx(LIGHT_ACK, self.panel)
        await self.client._keys.flush()
        self.assertEqual(len(self.tx), count + 1)
        self.assertEqual(self.snapshot()["records"][-1]["previous"], verified)

    async def test_first_spare_unknown_never_becomes_empty_or_replayable(self):
        await self.calibrate(originals=False)
        grant = unittest.mock.Mock()
        grant.consume.return_value = True
        await self.client.async_apply_key(self.intent(), authorize=tx.admin, wait_ack=False,
                                          spare_grant=grant)
        self.client._keys.disconnect()
        await self.client._keys.flush()
        self.assertFalse(self.snapshot()["records"])
        result = await self.recover()
        self.assertEqual(result["records"][0]["source"], "isolation")
        self.assertIsNone(result["records"][0]["binding"])
        await self.reopen()
        await self.info(self.panel, 0x13)
        await self.info(self.tid, 0x0B)
        with self.assertRaises(ValueError):
            await self.bind()
        evidence = self.snapshot()["evidence"]
        evidence["originals"].clear()
        await self.save_evidence(evidence)
        retry = await self.client.async_apply_key(self.intent(target=target_for(EVENT)),
                                                  authorize=tx.admin, spare_grant=grant)
        self.assertEqual(retry["status"], "not_sent")
        self.assertEqual(len(self.tx), 1)

    async def test_invalid_scope_proof_and_target_never_unlock(self):
        await self.conflict()
        before = self.snapshot()
        self.assertEqual(set(recovery_options(before, self.slot())), {16, 48, 96})
        for change in (dict(blocks=[]), dict(blocks=before["blocks"] * 2),
                       dict(blocks=before["blocks"] + [dict(slot=None)]),
                       dict(pending={"tx_id": "busy"}), dict(learning_active=True),
                       dict(storage_error="broken"), dict(storage_retry="isolation")):
            self.assertFalse(recovery_options(before | change, self.slot()))
        for change in (dict(gesture=True), dict(key_num=4), dict(hw_type=22), dict(retain=False),
                       dict(panel_id="extra"), dict(entry_id="other"), dict(coord_id="other")):
            slot = self.slot() | change
            self.assertFalse(recovery_options(before, slot))
            with self.assertRaises(ValueError):
                await self.recover(slot=slot)
        for change in (dict(proof="ack"), dict(proof=None), dict(authorize=None), dict(target=None),
                       dict(target=target_for((16, self.tid, 4))), dict(target=target_for((32, "", 0))),
                       dict(target=target_for(EVENT) | {"target_arg1": 0}),
                       dict(target=target_for(EVENT) | {"target_channel": False}),
                       dict(revision=True), dict(generation="expired"), dict(capability_revision="stale")):
            with self.assertRaises(ValueError):
                await self.recover(**change)
        self.client.state.panel_learning_active = True
        with self.assertRaises(ValueError):
            await self.recover()
        self.assertEqual(before["blocks"], self.snapshot()["blocks"])
        self.assertFalse(self.tx)

    async def test_duplicate_after_preview_and_revocation_under_lock(self):
        await self.conflict()
        before = deepcopy(self.store.disk)
        versions = self.preview()
        await self.rx(UNBIND, self.panel)
        with self.assertRaises(ValueError):
            await self.recover(**versions)
        denied = AsyncMock(side_effect=[True, False])
        with self.assertRaises(ValueError):
            await self.recover(authorize=denied)
        self.assertEqual(denied.await_count, 2)
        self.assertEqual(before, self.store.disk)
        self.assertFalse(self.tx or self.snapshot()["storage_error"])

    async def test_concurrent_recovery_and_late_report_during_write(self):
        await self.conflict()
        before = deepcopy(self.store.disk)
        started, resume = asyncio.Event(), asyncio.Event()
        save = self.store.async_save

        async def paused(raw):
            started.set()
            await resume.wait()
            await save(raw)

        with patch.object(self.store, "async_save", paused):
            task = asyncio.create_task(self.recover())
            await asyncio.wait_for(started.wait(), 1)
            with self.assertRaises(ValueError):
                await self.recover()
            await self.rx(LIGHT_ACK, self.panel)
            resume.set()
            with self.assertRaises(ValueError):
                await task
        self.assertEqual(before, self.store.disk)
        await self.reopen()
        self.assertEqual(self.snapshot()["blocks"], before[1]["blocks"])
        self.assertFalse(self.tx)

    async def test_neighbor_during_write_survives_rollback(self):
        await self.conflict(full=True)
        save = self.store.async_save

        async def echo(raw):
            await save(raw)
            if not raw["blocks"]:
                await self.rx("1f610000023000000302", self.panel)

        with patch.object(self.store, "async_save", echo):
            with self.assertRaises(ValueError):
                await self.recover()
        await self.client._keys.flush()
        await self.reopen()
        self.assertEqual([b["slot"]["gesture"] for b in self.snapshot()["blocks"]], [1, 2])
        self.assertFalse(self.tx)

    async def test_refused_save_freezes_until_reload(self):
        await self.conflict()
        with patch.object(self.store, "async_save", AsyncMock()):
            with self.assertRaises(OSError):
                await self.recover()
        self.assertTrue(self.snapshot()["storage_error"])
        with self.assertRaises(ValueError):
            await self.recover()
        await self.reopen()
        self.assertTrue(self.snapshot()["blocks"])
        self.assertFalse(self.tx)

    async def test_file_readback_failure_reloads_quarantined(self):
        await self.conflict()
        backend = FileStore(self.enterContext(TemporaryDirectory()))
        backend.seed(self.store.disk[1], 2)
        store = PanelStore(backend, self.client.state, entry_id="entry", coord_id=self.coord)
        await store.load()
        self.client._keys.store = store
        read = store._read

        async def broken_readback():
            if backend.saved:
                raise OSError
            return await read()

        with patch.object(store, "_read", broken_readback):
            with self.assertRaises(OSError):
                await self.recover()
        self.assertTrue(self.snapshot()["storage_error"])
        fresh = PanelStore(backend, P9SStateStore(), entry_id="entry", coord_id=self.coord)
        self.assertEqual((await fresh.load())["blocks"], self.snapshot()["blocks"])
        self.assertFalse(list(backend.path.parent.glob("*.recovering-*")))
        self.assertFalse(self.tx)

    async def test_ack_inside_final_authorization_skips_save(self):
        await self.conflict()
        before = deepcopy(self.store.disk)
        calls = 0

        async def auth():
            nonlocal calls
            calls += 1
            if calls == 2:
                await self.rx(EVENT_ACK, self.panel)
            return True

        with patch.object(self.store, "async_save", wraps=self.store.async_save) as save:
            with self.assertRaises(ValueError):
                await self.recover(authorize=auth)
            save.assert_not_awaited()
        self.assertEqual(before, self.store.disk)
        self.assertFalse(self.tx)

    async def test_new_report_during_readback_keeps_old_quarantine(self):
        await self.conflict()
        before = deepcopy(self.store.disk)
        read = self.store._read

        async def echo():
            image = await read()
            if not image[1]["blocks"]:
                await self.rx(UNBIND, self.panel)
            return image

        with patch.object(self.store, "_read", echo):
            with self.assertRaises(ValueError):
                await self.recover()
        await self.reopen()
        self.assertEqual(before, self.store.disk)
        self.assertEqual(self.snapshot()["blocks"], before[1]["blocks"])
        self.assertFalse(self.tx)

    async def test_cancel_during_save_and_stop_join_rollback(self):
        await self.conflict()
        started, resume = asyncio.Event(), asyncio.Event()
        before = deepcopy(self.store.disk)
        save = self.store.async_save

        async def pause(raw):
            await save(raw)
            started.set()
            await resume.wait()

        with patch.object(self.store, "async_save", pause):
            task = asyncio.create_task(self.recover())
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            stopping = asyncio.create_task(self.client.stop())
            await asyncio.sleep(0)
            self.assertFalse(stopping.done())
            resume.set()
            await asyncio.wait_for(stopping, 1)
        self.assertEqual(before, self.store.disk)
        self.assertFalse(self.tx)

    async def test_session_change_inside_save_rolls_back(self):
        await self.conflict()
        before = deepcopy(self.store.disk)
        save = self.store.async_save

        async def changed(raw):
            await save(raw)
            if not raw["blocks"]:
                self.client._keys.new_session()

        with patch.object(self.store, "async_save", changed):
            with self.assertRaises(ValueError):
                await self.recover()
        self.assertEqual(before, self.store.disk)
        self.assertFalse(self.tx)

    async def test_bad_scope_and_read_only_rejected_by_client(self):
        await self.conflict()
        keys = self.client._keys
        for bad in (dict(slot=None), dict(expected={"op": 2}), dict(slot=dict(self.slot(), subpanel=1))):
            with patch.dict(keys.data, blocks=[self.snapshot()["blocks"][0] | bad]):
                with self.assertRaises(ValueError):
                    await self.recover()
        with patch.object(self.client, "_control_allowed", return_value=False):
            with self.assertRaises(ValueError):
                await self.recover()
        self.client.state.offline_relays.add((self.tid, 2))
        with self.assertRaises(ValueError):
            await self.recover(target=target_for((16, self.tid, 2)))
        self.assertTrue(self.snapshot()["blocks"])
        self.assertFalse(self.tx)

    async def test_external_change_not_overwritten(self):
        await self.conflict()
        self.store.disk[1]["revision"] += 1
        external = deepcopy(self.store.disk)
        with self.assertRaises(OSError):
            await self.recover()
        self.assertTrue(self.snapshot()["storage_error"])
        self.assertEqual(external, self.store.disk)
        self.assertFalse(self.tx)


    async def test_neighbor_survives_failed_first_readback(self):
        await self.conflict(full=True)
        read = self.store._read
        injected = False

        async def interrupted():
            nonlocal injected
            image = await read()
            if not injected and not image[1]["blocks"]:
                injected = True
                await self.rx("1f610000023000000302", self.panel)
                raise OSError
            return image

        with patch.object(self.store, "_read", interrupted):
            with self.assertRaises(OSError):
                await self.recover()
        self.assertTrue(self.snapshot()["storage_error"])
        await self.reopen()
        self.assertEqual([b["slot"]["gesture"] for b in self.snapshot()["blocks"]], [1, 2])
        self.assertFalse(self.tx)


class TestRecoveryFiles(unittest.IsolatedAsyncioTestCase):
    """Exercise real v2 files through the options flow and the client."""

    async def asyncSetUp(self):
        ui = self.ui = test_panel_flow.TestPanelFlow()
        ui.addCleanup = self.addCleanup
        ui.setUp()
        await ui.asyncSetUp()
        self.addAsyncCleanup(ui.asyncTearDown)
        await ui.known()
        self.original, = ui.snap()["evidence"]["originals"]
        self.slot = self.original["slot"]

    def fresh(self):
        return PanelStore(self.ui.backend, P9SStateStore(), entry_id="entry", coord_id=self.ui.coord)

    async def refused_isolation(self, phase):
        """Allow clean B to reach disk, reject every quarantine through stop."""
        ui = self.ui
        save, read = ui.backend.async_save, ui.store._read
        refused = 0
        written = False
        injected = False
        guard = ui.store._direct_guard(ui.snap()["revision"] + 1)

        async def conflict():
            nonlocal injected
            self.assertFalse(injected)
            injected = True
            await ui.rx(EVENT_ACK, ui.panel)

        async def intercept(data):
            nonlocal refused, written
            if data["blocks"]:
                refused += 1
                raise OSError("quarantine unavailable")
            if data["pending"] is None:
                self.assertTrue(guard.exists())
                if phase == "write":
                    await conflict()
                written = True
            await save(data)

        async def readback():
            disk = await read()
            if written and not injected and phase == "readback":
                await conflict()
            return disk

        async def drain():
            if phase == "CB":
                await conflict()
            await ui.rx(LIGHT_ACK, ui.panel)
            if phase == "BC":
                await conflict()
            if phase == "return":
                await ui.client._keys.flush()
                self.assertIsNone(ui.client._keys.flight)
                self.assertTrue(guard.exists())
                await conflict()

        intent = dict(action="bind", slot=self.slot, **{k: ui.snap()[k] for k in VERSIONS},
                      target=dict(target_type=16, target_tid=ui.tid, target_channel=3))
        with (patch.object(ui.backend, "async_save", intercept),
              patch.object(ui.store, "_read", readback),
              patch.object(ui.client._writer, "drain", drain)):
            result = await ui.client.async_apply_key(intent, authorize=tx.admin)
            await ui.client._keys.flush()
            self.assertEqual(result["status"], "unknown")
            self.assertTrue(injected and ui.snap()["storage_retry"])
            self.assertEqual(len(ui.tx), 1)
            await ui.client.stop()
            self.assertEqual(refused, 2)
            self.assertTrue(guard.exists())
            disk = await ui.backend.async_load()
            self.assertEqual(bool(disk["pending"]), phase in ("BC", "CB"))
            with self.assertRaises(OSError):
                await self.fresh().load()
            self.assertTrue(guard.exists())
            self.assertEqual(await ui.backend.async_load(), disk)

        for _ in range(2):
            await ui.restart()
            self.assertFalse(guard.exists() or ui.snap()["pending"])
            block, = ui.snap()["blocks"]
            self.assertEqual(block["slot"], self.slot)
            self.assertEqual(block["expected"]["target_arg1"], 11)
            self.assertEqual(block["observed"]["target_type"], 48)
            await ui.gesture()
            self.assertFalse(any(v.startswith(("Restore", "Choose new", "Unbind", "Register spare"))
                                 for v in ui.buttons().values()))
            self.assertFalse(ui.tx)

    async def test_persistent_refusal_after_ack_then_conflict(self):
        await self.refused_isolation("BC")

    async def test_persistent_refusal_after_conflict_then_ack(self):
        await self.refused_isolation("CB")

    async def test_persistent_refusal_during_confirm_write(self):
        await self.refused_isolation("write")

    async def test_persistent_refusal_during_confirm_readback(self):
        await self.refused_isolation("readback")

    async def test_persistent_refusal_after_finish_before_return(self):
        await self.refused_isolation("return")

    async def assert_retired(self):
        ui = self.ui
        for reload in (False, True):
            if reload:
                await ui.restart()
            await ui.gesture()
            snap = ui.snap()
            self.assertEqual(snap["records"], [dict(self.original, state="history", previous=None)])
            self.assertFalse(snap["evidence"]["originals"] or snap["blocks"] or snap["pending"])
            self.assertFalse(ui.client.state.panel_key_bindings)
            self.assertIn("Verify existing binding", ui.buttons().values())
            self.assertFalse(any(v.startswith(("Revoke original", "Choose new", "Unbind", "Restore",
                                               "Register spare")) for v in ui.buttons().values()))
            grant = unittest.mock.Mock()
            grant.consume.return_value = True
            intent = dict(slot=self.slot, action="bind", target=target_for(EVENT),
                          **{k: snap[k] for k in VERSIONS})
            result = await ui.client.async_apply_key(intent, authorize=tx.admin, spare_grant=grant,
                                                     wait_ack=False)
            self.assertEqual(result["status"], "not_sent")
            self.assertFalse(ui.tx or ui.snap()["pending"])
        await ui.gesture("Double")
        self.assertIn("Register spare gesture", ui.buttons().values())

    async def test_revoke_original_then_only_fresh_verification_can_be_previous(self):
        ui = self.ui
        await ui.gesture()
        await ui.choose("Revoke original")
        await ui.apply("revoke")
        await self.assert_retired()
        snap = ui.snap()
        with self.assertRaises((ValueError, OSError)):
            await ui.client.async_save_panel_evidence(
                dict(snap["evidence"], originals=[self.original]), revision=snap["revision"],
                generation=snap["generation"], authorize=tx.admin)
        await ui.target("Verify existing", 2)
        await ui.apply("original")
        fresh, = ui.snap()["evidence"]["originals"]
        self.assertNotEqual(fresh["updated_at"], self.original["updated_at"])
        self.assertFalse(ui.tx)
        await ui.target("Choose new", 3)
        await ui.write("01100b000301")
        self.assertEqual(ui.snap()["records"][-1]["previous"], fresh)
        await ui.gesture()
        await ui.choose("Restore")
        await ui.write("01100a000301")
        self.assertEqual(len(ui.tx), 2)

    async def test_replace_original_keeps_old_source_and_current_separate(self):
        ui = self.ui
        await ui.gesture()
        draft = ui.flow._editor.model.original(self.slot, EVENT)
        snap = ui.snap()
        await ui.client.async_save_panel_evidence(
            draft, revision=snap["revision"], generation=snap["generation"], authorize=tx.admin)
        self.assertFalse(ui.tx)
        await ui.restart()
        self.assertEqual(ui.snap()["records"], [dict(self.original, state="history", previous=None)])
        self.assertEqual(ui.snap()["evidence"]["originals"], draft["originals"])
        await ui.gesture()
        self.assertFalse(any(v.startswith(("Restore", "Register spare")) for v in ui.buttons().values()))

    async def test_refused_revoke_keeps_original_and_no_partial_history(self):
        ui = self.ui
        before = ui.backend.path.read_bytes()
        await ui.gesture()
        await ui.choose("Revoke original")
        ui.backend.fail = True
        await ui.apply("revoke")
        self.assertFalse(ui.tx or ui.snap()["records"])
        self.assertEqual(ui.backend.path.read_bytes(), before)
        await ui.restart()
        self.assertEqual(ui.snap()["evidence"]["originals"], [self.original])
        self.assertFalse(ui.snap()["records"])

    async def test_revoke_position_then_reenroll(self):
        ui = self.ui
        await ui.open()
        await ui.choose("Registration")
        await ui.choose(next(v for v in ui.buttons().values() if v.endswith(" · #3")))
        await ui.apply("revoke")
        await ui.calibrate()
        await self.assert_retired()

    async def test_revoke_light_then_reenroll(self):
        ui = self.ui
        await ui.open()
        await ui.choose("Registration")
        await ui.choose(next(v for v in ui.buttons().values() if v.startswith("Revoke light") and v.endswith("2")))
        await ui.apply("revoke")
        await ui.light(2)
        await self.assert_retired()

    async def test_other_page_retires_original_even_if_gesture_remains_allowed(self):
        await self.ui.calibrate(page="second")
        await self.assert_retired()

    async def test_expired_v2_original_stays_history_after_next_save(self):
        ui = self.ui
        data = await ui.backend.async_load()
        data["evidence"]["panels"][ui.panel]["keys"][0]["updated_at"] = self.original["updated_at"]
        ui.backend.seed(data, 2)
        await ui.restart()
        await ui.light(4)
        await self.assert_retired()

    async def test_slotless_history_rejects_reserved_field_before_publication(self):
        ui = self.ui
        data = await ui.backend.async_load()
        legacy = dict(slot=None, previous=None, state="history", source="v1",
                      binding=self.original["binding"], updated_at="old")
        for bad in (None, {}, {"block": {}}):
            ui.backend.seed(dict(data, records=[dict(legacy, recovery=bad)]), 2)
            raw = ui.backend.path.read_bytes()
            with self.assertRaises(OSError):
                await self.fresh().load()
            self.assertEqual(ui.backend.path.read_bytes(), raw)
        ui.backend.seed(dict(data, records=[legacy]), 2)
        self.assertEqual((await self.fresh().load())["records"], [legacy])

    async def isolate(self):
        ui = self.ui
        await ui.rx(UNBIND, ui.panel)
        await ui.client._keys.flush()
        snap = ui.snap()
        self.blocks = snap["blocks"]
        self.assertEqual(len(self.blocks), 1)
        self.guard = ui.store._recovery_guard(snap["revision"] + 1)
        return ui.client.async_recover_panel_slot(
            self.slot, target_for(EVENT), proof="readback", authorize=tx.admin,
            **{k: snap[k] for k in VERSIONS})

    async def test_last_precommit_echo_rollback_and_retouch_failure_survive_restart(self):
        ui = self.ui
        request = await self.isolate()
        write, touch = ui.store._write, Path.touch
        touches = 0

        def once(path, *args, **kwargs):
            nonlocal touches
            touches += 1
            if touches > 1:
                raise OSError("marker cannot be recreated")
            return touch(path, *args, **kwargs)

        async def interrupt(*args, **kwargs):
            image = await write(*args, **kwargs)
            self.assertTrue(self.guard.exists())
            await ui.rx(LIGHT_ACK, ui.panel)
            ui.backend.fail = True  # also refuse the rollback
            return image

        with patch.object(Path, "touch", once), patch.object(ui.store, "_write", interrupt):
            with self.assertRaises(OSError):
                await request
        self.assertEqual(touches, 1)
        self.assertTrue(self.guard.exists())
        self.assertTrue(ui.snap()["storage_error"])
        self.assertFalse((await ui.backend.async_load())["blocks"])
        with self.assertRaises(OSError):
            await self.fresh().load()
        self.assertTrue(self.guard.exists())
        ui.backend.fail = False
        for _ in range(2):
            await ui.restart()
            self.assertEqual(ui.snap()["blocks"], self.blocks)
            await ui.gesture()
            self.assertFalse(any(v.startswith(("Register spare", "Choose new", "Unbind"))
                                 for v in ui.buttons().values()))
        self.assertFalse(ui.tx or self.guard.exists())

    async def test_unlink_failure_keeps_old_quarantine_without_recreating_marker(self):
        ui = self.ui
        request = await self.isolate()
        before = await ui.backend.async_load()
        with patch.object(Path, "unlink", side_effect=OSError):
            with self.assertRaises(OSError):
                await request
        self.assertEqual(await ui.backend.async_load(), before)
        self.assertEqual((await self.fresh().load())["blocks"], self.blocks)
        self.assertFalse(ui.tx)

    async def test_echo_queued_at_unlink_observes_published_value_and_reisolates(self):
        ui = self.ui
        request = await self.isolate()
        loop, unlink = asyncio.get_running_loop(), Path.unlink
        observed = loop.create_future()

        def on_echo():
            observed.set_result(ui.snap())
            ui.client._keys.report(dict(self.blocks[0]["expected"]))

        def commit(path, *args, **kwargs):
            if path == self.guard:
                self.assertIs(asyncio.get_running_loop(), loop)
                loop.call_soon(on_echo)
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", commit):
            await request
        published = await asyncio.wait_for(observed, 1)
        self.assertFalse(published["blocks"])
        self.assertEqual(published["evidence"]["originals"][0]["binding"]["target_type"], 48)
        await ui.client._keys.flush()
        self.assertFalse(ui.tx or self.guard.exists())
        await ui.restart()
        self.assertEqual([b["slot"] for b in ui.snap()["blocks"]], [self.slot])
