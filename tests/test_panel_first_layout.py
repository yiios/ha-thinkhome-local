"""First physical registration after K8pro logical bindings, using the existing HA driver."""
from copy import deepcopy
import json
import unittest
from unittest.mock import AsyncMock, patch

import test_panel_flow as flow
from custom_components.thinkhome_p9s import panel_keys


class TestFirstLayout(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ui = ui = flow.TestPanelFlow()
        ui.addCleanup = self.addCleanup
        ui.setUp()
        await ui.asyncSetUp()
        self.addAsyncCleanup(ui.asyncTearDown)

    async def logical_eight(self):
        ui = self.ui
        await ui.direct(3, number="8")
        await ui.write("01100b000801", None, logical=True, overwrite=True, ordinary_light=True)
        await ui.direct(number="8")
        await ui.write("013000000801", None, logical=True, current=True)
        await ui.gesture(key=8)
        self.assertIn("output 3", ui.buttons()[ui.token("Restore previous")])

    async def revoke_seven(self):
        ui = self.ui
        await ui.open()
        await ui.choose("Registration")
        await ui.choose(next(v for v in ui.buttons().values() if v.startswith("Revoke") and v.endswith("#7")))
        await ui.apply("revoke")
        self.assertIn("Local evidence saved", ui.detail())

    async def position_form(self, expected):
        ui = self.ui
        await ui.open()
        await ui.choose("Registration")
        with patch.object(flow.ui.vol, "Required", wraps=flow.ui.vol.Required) as fields:
            await ui.choose("Verify key")
        defaults = {c.args[0]: c.kwargs.get("default") for c in fields.call_args_list}
        self.assertEqual((defaults["layout"], defaults["orientation"]), expected)

    async def test_revoke_seven_add_real_position_and_keep_eight_after_reload(self):
        ui = self.ui
        await ui.direct()
        await ui.write("013000000701", None, logical=True, overwrite=True)
        await self.logical_eight()
        await self.revoke_seven()
        await ui.restart()
        before = ui.snap()
        seven, eight = before["records"]
        self.assertEqual(seven["state"], "history")
        self.assertEqual(eight["previous"]["state"], "bound")
        saved = ui.backend.saved
        await self.position_form(("", ""))
        await ui.preview_position(number="7")
        self.assertIn("First physical layout", ui.detail())
        self.assertIn("front v1 / upright", ui.detail())
        self.assertIn("main / right", ui.detail())
        self.assertEqual(ui.backend.saved, saved)
        await ui.apply("local")
        self.assertEqual(ui.backend.saved, saved + 1)
        self.assertFalse(ui.tx)
        await ui.restart()
        after = ui.snap()
        panel = after["evidence"]["panels"][ui.panel]
        self.assertEqual(panel["layout"], dict(name="front v1", orientation="upright"))
        self.assertEqual(panel["keys"][:-1], before["evidence"]["panels"][ui.panel]["keys"])
        self.assertEqual(panel["keys"][-1]["key_num"], 7)
        self.assertEqual(after["records"], before["records"])
        self.assertEqual(after["revision"], before["revision"] + 1)
        await ui.gesture(key=7)
        self.assertIn("Verify existing binding", ui.buttons().values())
        self.assertFalse(any(v.startswith(("Restore", "Register spare")) for v in ui.buttons().values()))
        await ui.gesture(key=8)
        self.assertIn("physical position unverified", ui.detail())
        await ui.choose("Restore previous")
        self.assertIn("output 3", ui.detail())
        self.assertFalse(ui.tx)

    async def test_original_and_isolation_survive_independently(self):
        ui = self.ui
        await self.logical_eight()
        await ui.direct(number="9")
        await ui.write("013000000901", None, logical=True, overwrite=True)
        await ui.rx("1f610000023000000901", ui.panel)
        await ui.client._keys.flush()
        self.assertEqual(len(ui.snap()["blocks"]), 1)
        await ui.open()
        model = ui.flow._editor.model
        draft = model.direct_evidence(model.slot(ui.panel, 6, 1), flow.ui.EVENT)
        await self.save(draft)
        await ui.gesture(key=6)
        await ui.choose("Verify existing")
        await ui.choose("Send HA")
        await ui.apply("original")
        before = ui.snap()
        self.assertEqual(len(before["evidence"]["originals"]), 1)
        sent = list(ui.tx)
        await ui.position(number="7", kind="reserved", reason="climate", g1=False, g2=False)
        draft = ui.flow._editor.choices[ui.token("Apply")][2]
        with self.assertRaises(ValueError):
            await self.save(dict(draft, originals=[]))
        self.assertEqual(ui.snap()["revision"], before["revision"])
        await ui.apply("local")
        self.assertIn("Local evidence saved", ui.detail())
        self.assertEqual(ui.tx, sent)
        await ui.restart()
        after = ui.snap()
        self.assertEqual(after["blocks"], before["blocks"])
        self.assertEqual(after["records"], before["records"])
        self.assertEqual(after["evidence"]["originals"], before["evidence"]["originals"])
        await ui.direct(number="9")
        self.assertEqual(ui.page["errors"], {"base": "panel_isolated"})
        await ui.direct(number="7")
        self.assertEqual(ui.page["errors"], {"base": "panel_reserved"})
        self.assertFalse(ui.tx)

    async def test_empty_and_logical_first_preview_and_cancel(self):
        ui = self.ui
        for logical in (False, True):
            if logical:
                await self.logical_eight()
            before = ui.saved_state()
            await self.position_form(("", ""))
            for fields in (dict(verified=False), dict(verified=1), dict(layout="K8pro logical keys"),
                           dict(layout="  k8PRO   LOGICAL  keys "), dict(orientation="N/A"),
                           dict(orientation=" n / a "), dict(layout="Ｋ８ＰＲＯ logical Keys")):
                await ui.preview_position(number="7", **fields)
                self.assertEqual(ui.page["errors"], {"base": "panel_invalid"})
            for position, label in (("right", "main / right"), ("R_1", "Position hidden")):
                await ui.position(number="7", position=position)
                self.assertEqual(ui.page["step_id"], "panel_review")
                self.assertIn(label, ui.detail())
                self.assertNotIn("R 1", ui.detail())
                self.assertEqual("First physical layout" in ui.detail(), logical)
                await ui.choose("Back without applying")
                self.assertEqual(ui.saved_state(), before)

    async def test_legacy_mixed_keeps_layout_until_last_physical_row_removed(self):
        ui = self.ui
        await self.logical_eight()
        await ui.calibrate(number="7", g2=False)
        # Simulate the mixed image written by b7 when its defaults were accepted.
        raw = json.loads(ui.backend.path.read_text())["data"]
        raw["evidence"]["panels"][ui.panel]["layout"] = panel_keys.LOGICAL_LAYOUT
        ui.backend.seed(raw, 2)
        await ui.restart()
        before = ui.saved_state()
        await self.position_form(("K8pro logical keys", "N/A"))
        await ui.preview_position(number="6", position="other")
        self.assertEqual(ui.page["errors"], {"base": "panel_invalid"})
        self.assertEqual(ui.saved_state(), before)
        await ui.calibrate(number="7", layout="K8pro logical keys", orientation="N/A", g1=False)
        await self.revoke_seven()
        await ui.restart()
        await self.position_form(("", ""))
        await ui.calibrate(number="7")
        await ui.restart()
        await ui.gesture(key=8)
        self.assertIn("output 3", ui.buttons()[ui.token("Restore")])
        self.assertFalse(ui.tx)

    async def test_b7_partial_placeholder_after_last_physical_revoked(self):
        await self.check_legacy_layout("installed", "N/A")

    async def test_lookalike_stored_layout_only_accepts_exact_reentry(self):
        await self.check_legacy_layout("k8PRO logical Keys", "n / a")

    async def check_legacy_layout(self, name, orientation):
        ui = self.ui
        await self.logical_eight()
        await ui.calibrate(number="7")
        raw = json.loads(ui.backend.path.read_text())["data"]
        layout = dict(name=name, orientation=orientation)
        raw["evidence"]["panels"][ui.panel]["layout"] = layout
        ui.backend.seed(raw, 2)
        await ui.restart()
        await self.revoke_seven()
        await ui.restart()
        before = ui.saved_state()
        await self.position_form((name, orientation))
        changes = ((name.swapcase(), orientation), (name + " ", orientation), (name, orientation.swapcase()),
                   (name, orientation.replace("/", "／")), (name, "upright"), ("front v1", "upright"))
        for other, direction in changes:
            await ui.preview_position(number="7", layout=other, orientation=direction)
            self.assertEqual(ui.page["errors"], {"base": "panel_invalid"})
        await ui.preview_position(number="7", layout=name, orientation=orientation)
        self.assertEqual(ui.page["step_id"], "panel_review")
        self.assertNotIn("First physical layout", ui.detail())
        draft = ui.flow._editor.choices[ui.token("Apply")][2]
        for other, direction in changes:
            data = deepcopy(draft)
            data["panels"][ui.panel]["layout"] = dict(name=other, orientation=direction)
            with self.assertRaises(ValueError):
                await self.save(data)
            with self.assertRaises(OSError):
                await ui.store.save_evidence(data, revision=ui.snap()["revision"])
        self.assertEqual(ui.saved_state(), before)
        await ui.apply("local")
        self.assertEqual(ui.backend.saved, before[0] + 1)
        self.assertFalse(ui.tx)
        await ui.restart()
        self.assertEqual(ui.snap()["evidence"]["panels"][ui.panel]["layout"], layout)
        self.assertEqual(ui.snap()["records"], before[3])
        await ui.gesture(key=8)
        await ui.choose("Restore previous")
        self.assertIn("output 3", ui.detail())
        self.assertFalse(ui.tx)

    async def test_layout_confirmation_and_heading_are_lossless_in_both_languages(self):
        ui = self.ui
        for name, direction in (("V_1", "[Up]"), ("V 1", "Up")):
            before = ui.saved_state()
            for saved in (False, True):
                if saved:
                    await ui.calibrate(number="7", layout=name, orientation=direction)
                    await ui.restart()
                    self.assertEqual(ui.snap()["evidence"]["panels"][ui.panel]["layout"],
                                     dict(name=name, orientation=direction))
                for lang in ("zh-Hans", "en"):
                    zh = lang == "zh-Hans"
                    ui.hass.config.language = lang
                    await ui.open()
                    if not saved:
                        await ui.choose("登记与校准" if zh else "Registration")
                        await ui.choose("核实键位" if zh else "Verify key")
                        await ui.choose("预览" if zh else "Preview", layout=name, orientation=direction,
                                        page="main", position="right", number="7", kind="ordinary",
                                        basis="installation", g1=True, verified=True)
                    self.assertEqual(ui.page["step_id"], "panel_keys" if saved else "panel_review")
                    self.assertEqual("V 1 / Up" in ui.detail(), name == "V 1")
                    warning = "请核对原始输入" if zh else "Check the original input"
                    self.assertEqual(warning in ui.detail(), name == "V_1")
                    self.assertNotIn("V_1", ui.detail())
                    self.assertNotIn("[Up]", ui.detail())
                    if not saved:
                        await ui.choose("返回，不应用" if zh else "Back without applying")
                        self.assertEqual(ui.saved_state(), before)
            await self.revoke_seven()
            self.assertFalse(ui.tx)

    async def save(self, evidence):
        ui = self.ui
        snap = ui.snap()
        return await ui.client.async_save_panel_evidence(
            evidence, revision=snap["revision"], generation=snap["generation"], authorize=AsyncMock(return_value=True))

    async def test_reject_compound_drafts_even_below_form(self):
        ui = self.ui
        await self.logical_eight()
        before = ui.saved_state()
        for fields in (dict(number="8"), dict(number="7", position="Logical #8")):
            await ui.position(**fields)
            self.assertEqual(ui.page["errors"], {"base": "panel_invalid"})
        await ui.position(number="7")
        draft = ui.flow._editor.choices[ui.token("Apply")][2]
        for change in ("name", "orientation", "row", "extra", "order", "light", "panel", "identity", "bool", "proof"):
            with self.subTest(change=change):
                data = deepcopy(draft)
                panel = data["panels"][ui.panel]
                rows = panel["keys"]
                if change == "name":
                    panel["layout"]["name"] = " k8PRO logical   KEYS"
                elif change == "orientation":
                    panel["layout"]["orientation"] = " n / A "
                elif change == "row":
                    rows[0]["updated_at"] = "2020-01-01T00:00:00+00:00"
                elif change == "extra":
                    rows.append(dict(rows[-1], key_num=6, position="left"))
                elif change == "order":
                    rows.reverse()
                elif change == "light":
                    data["lights"][ui.tid]["channels"].append(2)
                elif change == "panel":
                    data["panels"][ui.other] = deepcopy(panel)
                elif change == "identity":
                    panel["physical_num"] += 1
                elif change == "proof":
                    rows[-1]["gesture_evidence"] = {"1": dict(basis="installation", updated_at=rows[-1]["updated_at"])}
                else:
                    rows[0]["gestures"] = [True]
                with self.assertRaises(ValueError):
                    await self.save(data)
                with self.assertRaises(OSError):
                    await ui.store.save_evidence(data, revision=ui.snap()["revision"])
                self.assertEqual(ui.saved_state(), before)

    async def test_expiry_from_review_and_no_replay(self):
        ui = self.ui
        await self.logical_eight()
        before = ui.saved_state()
        with patch.object(flow.ui, "monotonic", return_value=100) as clock:
            await self.position_form(("", ""))
            clock.return_value = 500
            await ui.preview_position(number="7")
            clock.return_value = 799
            self.assertEqual(await ui.flow.async_step_panel_review(), ui.page)
            clock.return_value = 800
            self.assertEqual((await ui.apply("local"))["reason"], "panel_changed")
        self.assertEqual(ui.saved_state(), before)
        await ui.position(number="7")
        old = dict(choice=ui.token("Apply"), local=True, confirm=True)
        await ui.choose("Back")
        self.assertEqual((await ui.flow.async_step_panel_review(old))["reason"], "expired")
        self.assertEqual(ui.saved_state(), before)

    async def test_real_layout_stays_locked_even_after_last_physical_key_revoked(self):
        ui = self.ui
        await self.logical_eight()
        await ui.calibrate(number="7")
        await self.revoke_seven()
        await ui.restart()
        before = ui.saved_state()
        await self.position_form(("front v1", "upright"))
        for fields in (dict(layout="different"), dict(orientation="inverted")):
            await ui.preview_position(number="7", **fields)
            self.assertEqual(ui.page["errors"], {"base": "panel_invalid"})
        self.assertEqual(ui.saved_state(), before)
        # An independent layout correction still expires both versions.
        draft = ui.snap()["evidence"]
        draft["panels"][ui.panel]["layout"]["orientation"] = "inverted"
        await self.save(draft)
        await ui.restart()
        row, = ui.snap()["records"]
        self.assertEqual((row["state"], row["previous"]["state"]), ("history", "history"))
        self.assertFalse(ui.tx)

    async def test_target_change_expires_only_previous_and_cannot_be_undone_by_registration(self):
        ui = self.ui
        await self.logical_eight()
        await ui.position(number="7")
        await ui.discover(ui.tid, "000506000b01020201")
        await ui.client._keys.flush()
        before = ui.saved_state()
        self.assertEqual((await ui.apply("local"))["reason"], "panel_changed")
        self.assertEqual(ui.saved_state(), before)
        await ui.restart()
        await ui.light(3)
        await ui.calibrate(number="7")
        await ui.restart()
        row, = ui.snap()["records"]
        self.assertEqual((row["state"], row["previous"]["state"]), ("bound", "history"))
        await ui.gesture(key=8)
        self.assertIn("Choose new action", ui.buttons().values())
        self.assertFalse(any(v.startswith("Restore") for v in ui.buttons().values()))
        self.assertFalse(ui.tx)

    async def test_failed_save_then_address_reuse_does_not_adopt_logical_values(self):
        ui = self.ui
        await self.logical_eight()
        before = ui.saved_state()
        await ui.position(number="7")
        ui.backend.fail = True
        await ui.apply("local")
        self.assertIn("Registration failed", ui.detail())
        self.assertEqual(ui.saved_state(), before)
        ui.backend.fail = False
        await ui.restart()
        await ui.position(number="7")
        await ui.discover(ui.other, "000506001301030401")
        await ui.client._keys.flush()
        invalidated = ui.saved_state()
        self.assertEqual((await ui.apply("local"))["reason"], "panel_changed")
        self.assertEqual(ui.saved_state(), invalidated)
        await ui.restart()
        self.assertFalse(ui.snap()["evidence"]["panels"])
        row, = ui.snap()["records"]
        self.assertEqual((row["state"], row["previous"]["state"]), ("history", "history"))
        self.assertFalse(ui.tx)
