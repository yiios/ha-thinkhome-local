"""Operator scenarios using the existing options helpers, file store and simulated wire."""

import unittest
from copy import deepcopy
from unittest.mock import patch

import test_panel_flow

from custom_components.thinkhome_p9s import panel_keys, panel_transactions


class TestLayoutFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Reuse the M2 driver without inheriting or rerunning its test methods.
        self.ui = ui = test_panel_flow.TestPanelFlow()
        # The nested driver has no unittest runner of its own.
        ui.addCleanup = self.addCleanup
        ui.setUp()
        await ui.asyncSetUp()
        self.addAsyncCleanup(ui.asyncTearDown)

    async def test_register_sparse_sizes_restart_no_implicit_keys(self):
        ui = self.ui
        order = (8, 3, 10, 6, 2, 9, 7, 5)
        for count, key in enumerate(order, 1):
            await ui.calibrate(number=str(key), position=f"face {count}", basis="record")
            if count % 2 == 0:
                self.assertFalse(ui.tx)
                await ui.restart()
                caps = ui.snap()["terminals"][ui.panel]["capabilities"]
                self.assertEqual(caps["verified_keys"], sorted(order[:count]))
                self.assertEqual(set(caps["writable"]), {(k, g) for k in order[:count] for g in (1, 2)})
                self.assertFalse(ui.snap()["records"] or ui.tx)
        await ui.target("Register spare")
        await ui.write("013000000301", "idle", loss=True)
        records = ui.snap()["records"]
        self.assertEqual([(r["slot"]["key_num"], r["slot"]["gesture"]) for r in records], [(3, 1)])

    async def test_page_intersection_reservation_and_revoke(self):
        ui = self.ui
        await ui.calibrate()
        await ui.calibrate(number="8", position="bottom")
        await ui.calibrate(page="second", g2=False)
        await ui.restart()
        await ui.open()
        await ui.choose("Key 3")
        self.assertTrue(any(label.startswith("Single") for label in ui.buttons().values()))
        self.assertFalse(any(label.startswith("Double") for label in ui.buttons().values()))
        await ui.calibrate(page="风速", kind="special_page", reason="HVAC", g1=False, g2=False)
        await ui.restart()
        caps = ui.snap()["terminals"][ui.panel]["capabilities"]
        self.assertEqual(set(caps["writable"]), {(8, 1), (8, 2)})
        await ui.open()
        await ui.choose("Registration")
        await ui.choose(next(v for v in ui.buttons().values() if v.startswith("Revoke") and v.endswith("#3")))
        await ui.apply("revoke")
        self.assertEqual(ui.snap()["terminals"][ui.panel]["capabilities"]["verified_keys"], [8])
        self.assertFalse(ui.tx)

    async def test_extend_preserves_single_original_and_previous_after_restart(self):
        ui = self.ui
        await ui.calibrate(g2=False)
        await ui.light(2)
        await ui.target("Verify existing", 2)
        await ui.apply("original")
        before = ui.snap()["evidence"]
        page = before["panels"][ui.panel]["keys"][0]
        self.assertNotIn("gesture_evidence", page)
        added = test_panel_flow.ui.timestamp()
        with patch.object(test_panel_flow.ui, "timestamp", return_value=added):
            await ui.calibrate(g1=False)
        self.assertFalse(ui.tx)
        await ui.restart()
        after = ui.snap()["evidence"]
        proofs = {"2": {"updated_at": added, "basis": page["basis"]}}
        self.assertEqual(after["panels"][ui.panel]["keys"], [dict(page, gestures=[1, 2], gesture_evidence=proofs)])
        self.assertEqual(after["originals"], before["originals"])
        await ui.gesture("Double")
        self.assertIn("Verify existing binding", ui.buttons().values())
        self.assertFalse(any(v.startswith(("Choose new", "Restore", "Unbind")) for v in ui.buttons().values()))
        call = test_panel_flow.NS(
            data=dict(panel_tid=ui.panel, key_num=3, gesture=2, target_tid=ui.tid, channel=2, wait_ack=False),
            context=test_panel_flow.NS(user_id=ui.user.id),
        )
        with self.assertRaises(ui.pkg.HomeAssistantError):
            await ui.services["bind_panel_key"](call)
        self.assertFalse(ui.tx)

        await ui.target("Choose new")
        await ui.write("013000000301")
        records = ui.snap()["records"]
        self.assertEqual(records[0]["previous"], before["originals"][0])
        third = test_panel_flow.ui.timestamp()
        with patch.object(test_panel_flow.ui, "timestamp", return_value=third):
            await ui.calibrate(g3=True)
        self.assertEqual(len(ui.tx), 1)
        await ui.restart()
        self.assertEqual(ui.snap()["records"], records)
        latest = ui.snap()["evidence"]["panels"][ui.panel]["keys"][0]
        self.assertEqual(latest, dict(page, gestures=[1, 2, 3], gesture_evidence={
            **proofs, "3": {"updated_at": third, "basis": page["basis"]},
        }))
        await ui.gesture()
        await ui.choose("Restore")
        await ui.write("01100a000301")

    async def test_extension_dates_are_per_gesture_and_strict_across_pages(self):
        ui = self.ui
        dates = [f"2025-01-0{day}T00:00:00+00:00" for day in range(1, 6)]
        with patch.object(test_panel_flow.ui, "timestamp", side_effect=dates[:4]):
            await ui.calibrate(g2=False, basis="record")
            await ui.calibrate(page="second", g2=False, basis="record")
            for page in ("main", "second"):
                await ui.calibrate(page=page, g1=False, g240=True, basis="record")
        await ui.restart()
        await ui.open()
        await ui.choose("Key 3")
        self.assertIn("main · Single · Position record · " + dates[0], ui.detail())
        self.assertIn("second · Double · Position record · " + dates[3], ui.detail())
        model = ui.flow._editor.model
        evidence = model.evidence
        changed = deepcopy(evidence)
        pages = changed["panels"][ui.panel]["keys"]
        for page, stamp in zip(pages, dates[2:4], strict=True):
            self.assertEqual(page["gesture_evidence"], {
                code: {"updated_at": stamp, "basis": "record"} for code in ("2", "240")
            })
        pages[1]["gesture_evidence"]["2"]["updated_at"] = dates[4]
        for gesture in (1, 2, 240):
            slot = model.slot(ui.panel, 3, gesture)
            row = dict(slot=slot, state="unbound", binding=None)
            deps = panel_transactions.calibration_dependencies
            self.assertEqual(deps(row, evidence) != deps(row, changed), gesture == 2)
            for date in dates[2:]:
                row["updated_at"] = date
                valid = gesture == 1 or date > dates[3]
                self.assertEqual(model.since_calibration(slot, row), valid)
                self.assertEqual(panel_transactions.since_calibration(row, evidence), valid)
        self.assertFalse(ui.tx)

    async def test_extension_rejects_stale_undo_on_reload_and_preserves_current(self):
        ui = self.ui
        await ui.calibrate(g2=False)
        await ui.calibrate(g1=False)
        await ui.gesture("Double")
        await ui.choose("Verify existing")
        await ui.choose("Send HA")
        await ui.apply("original")
        await ui.gesture("Double")
        await ui.choose("Unbind")
        await ui.write("023000000302")
        data = await ui.backend.async_load()
        page = data["evidence"]["panels"][ui.panel]["keys"][0]
        data["records"][0]["previous"]["updated_at"] = page["gesture_evidence"]["2"]["updated_at"]
        ui.backend.seed(data, 2)
        await ui.restart()
        record = ui.snap()["records"][0]
        self.assertEqual((record["state"], record["previous"]["state"]), ("unbound", "history"))
        await ui.gesture("Double")
        self.assertFalse(any(v.startswith("Restore") for v in ui.buttons().values()))
        self.assertFalse(ui.tx)

    async def test_extension_revoke_and_readd_cannot_reactivate_old_double(self):
        ui = self.ui
        await ui.calibrate(g2=False)
        await ui.calibrate(g1=False)
        await ui.gesture("Double")
        await ui.choose("Verify existing")
        await ui.choose("Send HA")
        await ui.apply("original")
        original, = ui.snap()["evidence"]["originals"]
        await ui.calibrate(g3=True)
        await ui.restart()
        self.assertEqual(ui.snap()["evidence"]["originals"], [original])
        await ui.open()
        await ui.choose("Registration")
        await ui.choose(next(v for v in ui.buttons().values() if v.startswith("Revoke") and v.endswith("#3")))
        await ui.apply("revoke")
        await ui.calibrate(g2=False)
        await ui.calibrate(g1=False)
        await ui.restart()
        await ui.gesture("Double")
        self.assertFalse(ui.snap()["evidence"]["originals"])
        self.assertEqual(ui.snap()["records"], [dict(original, state="history", previous=None)])
        self.assertIn("Verify existing binding", ui.buttons().values())
        self.assertFalse(any(v.startswith(("Register spare", "Restore", "Choose new")) for v in ui.buttons().values()))
        self.assertFalse(ui.tx)

    async def test_extension_legacy_undated_page_and_invalid_proofs(self):
        ui = self.ui
        await ui.calibrate(g2=False, basis="passive")
        data = await ui.backend.async_load()
        del data["evidence"]["panels"][ui.panel]["keys"][0]["updated_at"]
        ui.backend.seed(data, 2)
        await ui.restart()
        await ui.calibrate(g1=False, basis="passive")
        await ui.restart()
        await ui.open()
        model = ui.flow._editor.model
        panel = model.panels[ui.panel]
        page = panel["keys"][0]
        self.assertNotIn("updated_at", page)
        proof = page["gesture_evidence"]["2"]
        self.assertEqual(proof["basis"], "passive")
        for gesture in (1, 2):
            row = dict(slot=model.slot(ui.panel, 3, gesture), binding=None, updated_at=proof["updated_at"])
            self.assertEqual(panel_transactions.since_calibration(row, model.evidence), gesture == 1)
        term = model.terminals[ui.panel]
        for invalid in (
            None, [], {2: proof}, {"02": proof}, {"3": proof}, {"2": None},
            {"2": dict(proof, basis="record")}, {"2": dict(proof, extra=True)},
            {"2": {"basis": "passive"}}, {"2": dict(proof, updated_at="2025-01-01")},
            {"2": dict(proof, updated_at=False)},
        ):
            with self.subTest(invalid=invalid):
                bad = dict(panel, keys=[dict(page, gesture_evidence=invalid)])
                self.assertFalse(panel_keys.valid_calibration(term, bad))
                self.assertFalse(panel_keys.capabilities(term, bad)["writable"])
                self.assertFalse(panel_transactions.since_calibration(row, {"panels": {ui.panel: bad}}))
        self.assertFalse(ui.tx)

    async def test_extend_does_not_adopt_uncalibrated_or_expired_values(self):
        ui = self.ui
        await ui.known()
        await ui.target("Choose new")
        await ui.write("013000000301")
        await ui.gesture("Double")
        await ui.choose("Verify existing")
        await ui.choose("Send HA")
        await ui.apply("original")
        # Simulate an older snapshot containing a confirmation, undo and
        # operator original newer than the page but outside its gesture set.
        data = await ui.backend.async_load()
        data["evidence"]["panels"][ui.panel]["keys"][0]["gestures"] = [3]
        ui.backend.seed(data, 2)
        await ui.restart()
        self.assertEqual(ui.snap()["records"][0]["state"], "bound")
        self.assertEqual(ui.snap()["evidence"]["originals"][0]["slot"]["gesture"], 2)
        await ui.calibrate()
        await ui.calibrate(g4=True)
        self.assertFalse(ui.tx)
        await ui.restart()
        row = ui.snap()["records"][0]
        self.assertEqual((row["state"], row["previous"]["state"]), ("history", "history"))
        self.assertFalse(ui.snap()["evidence"]["originals"])
        for gesture in ("Single", "Double"):
            await ui.gesture(gesture)
            self.assertIn("Verify existing binding", ui.buttons().values())
            self.assertFalse(any(v.startswith(("Choose new", "Restore", "Unbind")) for v in ui.buttons().values()))
        self.assertFalse(ui.tx)

    async def test_extend_rejects_no_change_identity_drift_and_reserved_pages(self):
        ui = self.ui
        await ui.calibrate(g2=False)
        before = ui.snap()
        for change in (
            {"g2": False}, {"g1": False, "g2": False}, {"basis": "record"},
            {"layout": "other"}, {"orientation": "upside down"}, {"position": "left"},
            {"page": "MAIN"}, {"kind": "reserved", "reason": "special"},
        ):
            with self.subTest(change=change):
                await ui.position(**change)
                self.assertEqual(ui.page["errors"]["base"], "panel_invalid")
        self.assertEqual(ui.snap()["revision"], before["revision"])
        self.assertEqual(ui.snap()["evidence"], before["evidence"])
        model = ui.flow._editor.model
        panel = model.panels[ui.panel]
        row = panel["keys"][0]
        for changes in ({"gestures": [2, 2]}, {"gestures": [True, 2]}, {"gestures": [5]},
                        {"updated_at": None}, {"updated_at": "2000-01-01T00:00:00Z"}, {"gesture_evidence": {}},
                        {"subpanel": False}, {"revoked": True}, {"local_key": 3}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                model.with_key(ui.panel, panel["layout"], {**row, "gestures": [2], **changes})
        await ui.calibrate(page="second", g2=False)
        await ui.calibrate(g1=False)
        self.assertEqual(set(ui.snap()["terminals"][ui.panel]["capabilities"]["writable"]), {(3, 1)})
        await ui.calibrate(page="fan", kind="reserved", reason="HVAC", g1=False, g2=False)
        for page in ("main", "fan"):
            await ui.position(page=page, g3=True)
            self.assertEqual(ui.page["errors"]["base"], "panel_invalid")
        self.assertFalse(ui.snap()["terminals"][ui.panel]["capabilities"]["writable"] or ui.tx)

    async def test_no_preview_for_conflicting_or_untrusted_position(self):
        ui = self.ui
        await ui.calibrate()
        previous = ui.snap()["revision"]
        for changes in (
            {"page": "温控"},
            {"basis": "guessed"},
            {"page": "other", "position": "left"},
            {"page": "other", "number": "8", "position": "Ｒｉｇｈｔ"},
        ):
            await ui.position(**changes)
            self.assertEqual(ui.page["errors"]["base"], "panel_invalid")
        self.assertFalse(ui.tx)
        self.assertEqual(ui.snap()["revision"], previous)

    async def test_same_address_number_in_independent_hardware_ranges(self):
        ui = self.ui
        await ui.calibrate()
        await ui.discover(ui.other, "000506001601030401")
        await ui.client._keys.flush()
        self.assertIn((3, 1), ui.snap()["terminals"][ui.panel]["capabilities"]["writable"])
        # A different hardware range with the same global *output* is ambiguous.
        await ui.discover(ui.other, "000506000501030401")
        await ui.open()
        await ui.choose("Registration")
        self.assertFalse(any("output " in label for label in ui.buttons().values()))
        self.assertFalse(ui.tx)

    async def test_bridge_boundaries_registered_not_filled_or_writable(self):
        ui = self.ui
        await ui.discover(ui.panel, "000506001601030401")
        vectors = ((1, 8, 8), (2, 1, 9), (2, 3, 11), (2, 8, 16), (3, 1, 17), (24, 8, 192))
        for group, local, _ in vectors:
            await ui.calibrate(subpanel=str(group), local_key=str(local), position=f"P{local}")
        await ui.open()
        panel = ui.snap()["evidence"]["panels"][ui.panel]
        self.assertEqual(
            [(r["subpanel"], r["local_key"], r["key_num"]) for r in panel["keys"]], list(vectors)
        )
        caps = ui.snap()["terminals"][ui.panel]["capabilities"]
        self.assertEqual(caps["verified_keys"], [8, 9, 11, 16, 17, 192])
        self.assertFalse(caps["writable"])
        await ui.choose("Key 192")
        self.assertFalse(any(v.startswith("Single") for v in ui.buttons().values()))
        self.assertFalse(ui.tx or ui.snap()["records"])

    async def test_switch_input_eight_on_overlapping_slot_observation_only(self):
        ui = self.ui
        await ui.discover(ui.panel, "000506000701030404")
        await ui.calibrate(number="8")
        await ui.open()
        caps = ui.snap()["terminals"][ui.panel]["capabilities"]
        self.assertEqual(caps["verified_keys"], [8])
        self.assertEqual(caps["reason"], "overlapping_slots")
        self.assertFalse(caps["writable"])
        await ui.choose("Key 8")
        self.assertFalse(any(v.startswith("Single") for v in ui.buttons().values()))
        await ui.rx("1f610000013000000801", ui.panel)
        self.assertFalse(ui.tx or ui.snap()["records"])

    async def test_stored_out_of_range_reservation_leaves_neighbor_editable(self):
        ui = self.ui
        await ui.known()
        await ui.calibrate(number="8", position="Other")
        data = await ui.backend.async_load()
        rows = data["evidence"]["panels"][ui.panel]["keys"]
        bad = dict(rows[0], key_num=11, position="ＲＩＧＨＴ", page="mode",
                   kind="reserved", reserved_reason="mode", gestures=[])
        for first in (True, False):
            with self.subTest(first=first):
                rows.insert(0 if first else len(rows), bad)
                ui.backend.seed(data, 2)
                rows.remove(bad)
                await ui.restart()
                caps = ui.snap()["terminals"][ui.panel]["capabilities"]
                self.assertEqual(set(caps["writable"]), {(8, 1), (8, 2)})
                call = test_panel_flow.NS(
                    data={"panel_tid": ui.panel, "key_num": 3, "target_tid": ui.tid,
                          "channel": 3, "wait_ack": False},
                    context=test_panel_flow.NS(user_id=ui.user.id),
                )
                with self.assertRaises(ui.pkg.HomeAssistantError):
                    await ui.services["bind_panel_key"](call)
                self.assertFalse(ui.tx or ui.snap()["pending"])
                await ui.gesture(key=8)
                await ui.choose("Register spare")
                await ui.choose("Send HA")
                await ui.write("013000000801", "idle", loss=True)
                self.assertEqual([r["slot"]["key_num"] for r in ui.snap()["records"]], [8])

    async def test_mixed_valid_and_invalid_rows_cannot_be_saved(self):
        ui = self.ui
        await ui.calibrate()
        snap = ui.snap()
        rows = snap["evidence"]["panels"][ui.panel]["keys"]
        rows.append(dict(rows[0], position="extra", key_num=8, basis="unknown"))

        async def admin():
            return ui.user.is_admin

        with self.assertRaises(ValueError):
            await ui.client.async_save_panel_evidence(
                snap["evidence"], revision=snap["revision"], generation=snap["generation"], authorize=admin
            )
        self.assertEqual(ui.snap()["revision"], snap["revision"])
        self.assertEqual(len(ui.snap()["evidence"]["panels"][ui.panel]["keys"]), 1)
        self.assertFalse(ui.tx)
