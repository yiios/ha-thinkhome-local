"""Empty disk -> options UI -> real client, synthetic discovery and acknowledgements."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import test_thinkhome_p9s as base
from test_panel_store import FileStore

from custom_components.thinkhome_p9s import entity, panel_flow as ui
from custom_components.thinkhome_p9s.config_flow import ThinkHomeP9SOptionsFlow
from custom_components.thinkhome_p9s.panel_store import PanelStore


class TestPanelFlow(base.ApplicationHarness, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = FileStore(self.enterContext(TemporaryDirectory()))
        self.entry = NS(entry_id="entry", data={"coord_id": self.coord}, options={"keep": 42})
        self.user = NS(id="operator", is_active=True, is_admin=True)
        self.enterContext(patch.object(ui, "_request_user", side_effect=lambda: self.user.id))
        self.request = self.enterContext(patch.object(ui, "_current_request", return_value=None))
        self.enterContext(patch.object(ui, "_name", return_value=""))
        await self.attach()

    async def attach(self, light=True):
        self.hass.auth = NS(async_get_user=AsyncMock(return_value=self.user))
        self.hass.config_entries = NS(async_get_entry=lambda key: self.entry)
        self.hass.config = NS(language="en")
        self.client._writer.close = lambda: None
        owner = {"entry_id": "entry", "coord_id": self.coord}
        self.store = PanelStore(self.backend, self.client.state, **owner)
        await self.client.async_attach_panel_store(self.store, **owner)
        await self.discover(self.coord, "0002050000010203")
        await self.discover(self.panel, "000506001301030401")
        if light:
            await self.discover(self.tid, "000506000b01020101")

    async def restart(self, light=True):
        await self.client.stop()
        super().setUp()
        await self.attach(light)

    async def asyncTearDown(self):
        await self.client.stop()

    async def discover(self, tid, body):
        raw = base.build_5a(0, 7, bytes.fromhex(tid + body))
        await self.client._handle_frame(base.StreamParser5A().feed(raw)[0])

    def new_flow(self):
        self.flow = ThinkHomeP9SOptionsFlow(self.entry)
        self.flow.hass = self.hass
        self.flow.async_show_form = lambda **kw: kw

    async def open(self):
        self.new_flow()
        self.page = await self.flow.async_step_init({"panel": True, "repair": True, "rescan_now": True})
        return self.page

    def buttons(self):
        return self.page["data_schema"]["choice"]

    def token(self, label):
        return next(k for k, v in self.buttons().items() if v.startswith(label))

    async def choose(self, label, **fields):
        method = getattr(self.flow, "async_step_" + self.page["step_id"])
        self.page = await method(dict(choice=self.token(label), **fields))
        return self.page

    def detail(self):
        return self.page["description_placeholders"]["detail"]

    async def apply(self, field, **extra):
        return await self.choose("Apply", confirm=True, **{field: True}, **extra)

    async def position(self, **changes):
        await self.open()
        await self.choose("Registration")
        await self.choose("Verify key")
        await self.preview_position(**changes)

    async def preview_position(self, **changes):
        data = {"layout": "front v1", "orientation": "upright", "page": "main", "position": "right",
                    "number": "3", "kind": "ordinary", "basis": "installation", "g1": True, "g2": True, "verified": True}
        if "subpanel" in changes or "local_key" in changes:
            data.pop("number")
        await self.choose("Preview", **{**data, **changes})

    async def calibrate(self, **changes):
        await self.position(**changes)
        extra = {"page_change": True} if "page_change" in self.page["data_schema"] else {}
        await self.apply("local", **extra)
        self.assertIn("Local evidence saved", self.detail())

    async def light(self, channel):
        await self.open()
        await self.choose("Registration")
        label = next(v for v in self.buttons().values() if v.endswith(f"output {channel}"))
        await self.choose(label)
        await self.apply("ordinary_light")
        self.assertIn("Local evidence saved", self.detail())

    async def gesture(self, name="Single", key=3):
        await self.open()
        await self.choose(f"Key {key}")
        await self.choose(name)

    async def target(self, mode, channel=None):
        await self.gesture()
        await self.choose(mode)
        label = ("Send HA" if channel is None else
                 next(v for v in self.buttons().values() if v.endswith(f"output {channel}")))
        await self.choose(label)

    async def known(self):
        await self.calibrate()
        await self.light(2)
        await self.light(3)
        await self.target("Verify existing", 2)
        await self.apply("original")
        self.assertIn("Local evidence saved", self.detail())
        self.assertFalse(self.tx or self.snap()["records"])
        self.assertEqual(self.snap()["evidence"]["originals"][0]["source"], "operator")

    def snap(self):
        return self.client.panel_snapshot()

    async def write(self, body, field="current", **fields):
        before = len(self.tx)
        action = self.apply(field, **fields) if field else self.choose("Apply", **fields)
        task = asyncio.create_task(action)
        await asyncio.sleep(0)
        if task.done():
            await task
            self.fail(self.detail())
        frame = await self.sent()
        self.assertEqual(frame, bytes.fromhex("00" + self.panel + "000000000f610000" + body))
        await self.rx("1f610000" + body, self.panel)
        await task
        self.assertIn("Gateway confirmed", self.detail())
        self.assertEqual(len(self.tx), before + 1)

    def saved_state(self):
        snap = self.snap()
        return (self.backend.saved, self.backend.path.read_bytes() if self.backend.path.exists() else None,
                snap["evidence"], snap["records"], snap["pending"], snap["blocks"], list(self.tx))

    def panel_registry(self, *tids, legacy=False):
        devices, rows = {}, {}
        for i, tid in enumerate(tids, 1):
            device = NS(id=f"device-{i}", disabled=False, config_entries={"entry"}, config_entry_id="entry",
                        config_subentry_id=None, composite_device_id=None, sw_version="1.3.4")
            devices[ui.DOMAIN, tid if legacy else f"entry:entry:{tid}"] = device
            prefix = ui.DOMAIN + "_" if legacy else entity.terminal_prefix("entry")
            uid = prefix + tid.lower() + "_panel_key_settings"
            rows["button", ui.DOMAIN, uid] = NS(config_entry_id="entry", device_id=device.id, disabled_by=None)
        registry = NS(async_get_entity_id=lambda *key: key if key in rows else None, async_get=rows.get)
        if legacy:
            dr = NS(async_get_device=lambda identifiers: devices.get(next(iter(identifiers))))
        else:
            dr = NS(async_get_device_by_identifier=lambda key, owner: devices.get(key))
        self.enterContext(patch.object(entity.dr, "async_get", return_value=dr))
        self.enterContext(patch.object(entity.er, "async_get", return_value=registry))
        return list(devices.values()), list(rows.values())

    async def shortcut(self, *ids):
        self.new_flow()
        query = NS(items=lambda: [("thinkhome_panel", value) for value in ids])
        self.request.return_value = NS(query=query, headers={})
        self.page = await self.flow.async_step_init()
        return self.page

    async def test_device_shortcut_pins_second_panel_and_keeps_parallel_flow_separate(self):
        await self.discover(self.other, "000506001301030402")
        self.panel_registry(self.panel, self.other)
        before = self.saved_state()
        first = await self.shortcut("device-1")
        other_flow = self.flow
        await self.shortcut("device-2")
        self.assertEqual(self.page["step_id"], "panel_direct")
        self.assertEqual(list(self.page["data_schema"]), ["number", "gesture", "choice"])
        self.assertIn("#2", self.detail())
        self.assertEqual(await other_flow.async_step_panel_direct(), first)
        self.assertEqual(other_flow._editor.tid, self.panel)
        self.request.return_value = None
        await self.choose("Send HA", number="7", gesture="2")
        self.review_fields("overwrite")
        await self.choose("Back without applying")
        self.assertEqual(self.page["step_id"], "panel_direct")
        self.assertIn("#2", self.detail())
        await self.choose("Send HA", number="7", gesture="2")
        self.assertEqual(self.saved_state(), before)
        task = asyncio.create_task(self.choose("Apply", logical=True, overwrite=True))
        self.assertEqual(await self.sent(), bytes.fromhex("00" + self.other + "000000000f610000013000000702"))
        await self.rx("1f610000013000000702", self.other)
        await task
        self.assertIn("Gateway confirmed", self.detail())
        self.assertEqual(self.snap()["records"][0]["slot"]["panel_tid"], self.other)
        self.assertEqual(self.entry.options, {"keep": 42})
        self.assertEqual(self.page["step_id"], "panel_result")
        self.assertEqual(list(self.buttons().values()), ["Done"])
        self.assertEqual((await self.choose("Done"))["reason"], "panel_done")

    async def test_device_shortcut_result_only_offers_local_retry_when_needed(self):
        self.panel_registry(self.panel)
        await self.shortcut("device-1")
        await self.choose("Send HA", number="3", gesture="1")
        task = asyncio.create_task(self.choose("Apply", logical=True, overwrite=True))
        await self.sent()
        self.backend.fail = True
        await self.rx("1f610000013000000301", self.panel)
        await task
        self.assertEqual(list(self.buttons().values()), ["Retry local save only", "Done"])
        self.backend.fail = False
        await self.choose("Retry local")
        self.assertEqual(list(self.buttons().values()), ["Done"])
        self.assertEqual(len(self.tx), 1)
        self.assertEqual(self.snap()["records"][0]["state"], "bound")
        await self.direct(number="3")
        self.assertIn("Return to key", self.buttons().values())
        self.assertIn("Refresh", self.buttons().values())

    async def test_device_shortcut_query_only_on_init_and_no_fallback(self):
        self.panel_registry(self.panel, self.tid, legacy=True)
        before = self.saved_state()
        normal = await self.shortcut()
        self.assertEqual(normal["step_id"], "init")
        self.assertNotIn("thinkhome_panel", normal["data_schema"])
        self.request.return_value = NS(query={"thinkhome_panel": "device-1"}, headers={})
        self.assertEqual((await self.flow.async_step_init())["step_id"], "init")
        self.assertEqual((await self.flow.async_step_init({"panel": True}))["step_id"], "panel_keys")
        for ids in (("",), (None,), (" ",), ("device-1", "device-1"), ("device-1", ""), ("device-2",),
                    ("missing",), (self.panel,)):
            with self.subTest(ids=ids):
                self.assertEqual((await self.shortcut(*ids))["reason"], "panel_changed")
        self.assertEqual((await self.shortcut("device-1"))["step_id"], "panel_direct")
        self.assertEqual(self.saved_state(), before)

    async def test_device_shortcut_requires_enabled_unique_owner_and_live_admin(self):
        devices, rows = self.panel_registry(self.panel)
        device, row = devices[0], rows[0]
        before = self.saved_state()
        for obj, field, value in (
            (device, "disabled", True), (device, "config_entry_id", "other"), (device, "sw_version", "1.2.3"),
            (device, "composite_device_id", "old"), (row, "disabled_by", "user"), (row, "device_id", None),
            (row, "config_entry_id", "other"), (row, "config_subentry_id", "other"),
            (self.entry, "disabled_by", "user"), (self.user, "is_admin", False), (self.rt, "read_only", True),
            (self.client.state, "connected", False), (self.client.state, "ready", False),
            (self.client.state, "upgrading", True), (self.client._keys, "_gateway_stale", True),
        ):
            with self.subTest(field=field), patch.object(obj, field, value, create=True):
                self.assertEqual((await self.shortcut("device-1"))["reason"], "panel_changed")
        await self.discover(self.other, "000506001301030401")
        self.assertEqual((await self.shortcut("device-1"))["reason"], "panel_changed")
        await self.discover(self.other, "000506001301030402")
        devices, rows = self.panel_registry(self.panel, self.other)
        devices[1].id = rows[1].device_id = "device-1"
        self.assertEqual((await self.shortcut("device-1"))["reason"], "panel_changed")
        self.assertEqual(self.saved_state(), before)

    async def test_device_shortcut_rechecks_registry_before_apply(self):
        devices, rows = self.panel_registry(self.panel)
        before = self.saved_state()
        for obj, field, value in ((devices[0], "disabled", True), (rows[0], "device_id", "moved"),
                                  (rows[0], "disabled_by", "user"), (self.entry, "options", {"read_only": True})):
            await self.shortcut("device-1")
            await self.choose("Send HA", number="3", gesture="1")
            with self.subTest(field=field), patch.object(obj, field, value):
                result = await self.choose("Apply", logical=True, overwrite=True)
                self.assertEqual(result["reason"], "panel_changed")
                self.assertEqual(self.saved_state(), before)

    async def direct_form(self):
        await self.open()
        if self.page["step_id"] == "panel":
            await self.choose(self.flow._editor.device(self.panel))
        await self.choose("Set binding directly")
        self.assertEqual(self.page["step_id"], "panel_direct")
        self.assertEqual(list(self.page["data_schema"]), ["number", "gesture", "choice"])
        self.assertEqual(set(self.page["data_schema"]["gesture"]), {"1", "2", "3", "4", "240"})
        model = self.flow._editor.model
        self.assertCountEqual(self.buttons().values(), [
            *[self.flow._editor.target(key) for key in (*self.flow._editor.visible_routes(), *model.candidates)],
            *([self.flow._editor.scene_label()] if self.flow._editor.scene_available() else [])])

    async def direct(self, channel=None, number="7", gesture="1"):
        before = self.saved_state()
        await self.direct_form()
        key = ui.EVENT if channel is None else (ui.PANEL_TARGET_SWITCH, self.tid, channel)
        await self.choose(self.flow._editor.target(key), number=number, gesture=gesture)
        self.assertEqual(self.saved_state(), before)

    def review_fields(self, *fields):
        self.assertEqual(self.page["step_id"], "panel_review")
        self.assertEqual(set(self.page["data_schema"]), {"choice", "logical", *fields})
        self.assertEqual(set(self.buttons().values()), {"Apply", "Back without applying"})

    async def test_direct_single_pole_and_event_shortcut(self):
        self.panel_registry(self.panel)
        await self.discover(self.other, "000506001a01020109")
        await self.shortcut("device-1")
        label = self.flow._editor.target((16, self.other, 1))
        self.assertIn("1P breaker", label)
        await self.choose(label, number="1", gesture="2")
        self.review_fields("overwrite", "ordinary_light")
        meta = self.page["description_placeholders"]
        self.assertEqual(meta["submit_id"], self.token("Apply"))
        self.assertEqual(meta["direct_form_id"], self.token("Back"))
        await self.write("01106b000102", None, logical=True, overwrite=True, ordinary_light=True)
        await self.restart()
        await self.discover(self.other, "000506001a01020109")
        await self.shortcut("device-1")
        meta = self.page["description_placeholders"]
        self.assertEqual(json.loads(meta["bindings"]), [["1", "2", self.token(label)]])
        await self.choose("Send HA", number="1", gesture="2")
        await self.write("013000000102", None, logical=True, current=True)
        self.assertEqual(self.snap()["records"][0]["previous"]["binding"]["target_arg1"], 107)
        for tid, global_ch in [("", 107), (self.other, None)]:
            with self.assertRaises(ValueError):
                self.client._keys.legacy_target(16, tid, 1, global_ch, "")
        await self.shortcut("device-1")
        before = self.saved_state()
        await self.choose("Send HA", number="1", gesture="2")
        self.assertIn("platform: event", self.page["description_placeholders"]["trigger"])
        self.assertEqual(self.saved_state(), before)

    async def test_direct_gateway_scene_by_known_number(self):
        self.panel_registry(self.panel)
        await self.discover(self.other, "0005060038011d0100")
        await self.shortcut("device-1")
        scenes = json.loads(self.page["description_placeholders"]["scenes"])
        self.assertEqual(scenes, {})
        self.assertFalse(any("Gateway scene #" in label for label in self.buttons().values()))
        self.assertEqual(self.page["description_placeholders"]["manual_scene_id"], self.token("Advanced"))
        await self.choose("Advanced", number="1", gesture="2")
        for invalid in ("", "01", "-1", "0", "64", "1.2", 1):
            await self.choose("Next", scene_number=invalid)
            self.assertEqual(self.page["errors"]["base"], "panel_scene_invalid")
        await self.choose("Back")
        await self.choose("Advanced", number="1", gesture="2")
        await self.choose("Next", scene_number="63")
        self.review_fields("overwrite", "existing_scene")
        before = self.saved_state()
        await self.choose("Apply", logical=True, overwrite=True)
        self.assertEqual(self.saved_state(), before)
        await self.shortcut("device-1")
        await self.choose("Advanced", number="1", gesture="2")
        await self.choose("Next", scene_number="63")
        await self.write("01603f000102", None, logical=True, overwrite=True, existing_scene=True)
        await self.restart()
        await self.discover(self.other, "0005060038011d0100")
        await self.shortcut("device-1")
        binding = self.snap()["records"][0]["binding"]
        self.assertEqual((binding["target_arg1"], binding["target_channel"]), (63, 63))
        self.assertEqual(list(json.loads(self.page["description_placeholders"]["scenes"]).values()), [63])
        self.assertEqual(json.loads(self.page["description_placeholders"]["bindings"]),
                         [["1", "2", self.token("Gateway scene #63")]])

    async def test_native_scene_entry_does_not_offer_empty_slots(self):
        await self.discover(self.other, "0005060038011d0100")
        await self.calibrate()
        await self.gesture()
        await self.choose("Register spare")
        before = self.saved_state()
        self.assertFalse(any("Gateway scene #" in label for label in self.buttons().values()))
        await self.choose("Advanced")
        await self.choose("Back")
        self.assertEqual(self.page["step_id"], "panel_target")
        await self.choose("Advanced")
        await self.choose("Next", scene_number="1")
        self.assertIn("existing_scene", self.page["data_schema"])
        self.assertIn("Gateway scene #1", self.detail())
        self.assertEqual(self.saved_state(), before)

    async def test_native_scene_entry_shows_bound_keys_in_chinese(self):
        await self.discover(self.other, "0005060038011d0100")
        await self.direct(number="1", gesture="2")
        await self.write("013000000102", None, logical=True, overwrite=True)
        self.hass.config.language = "zh-Hans"
        await self.open()
        await self.choose("直接设置绑定")
        self.assertIn("图示版", self.detail())
        self.assertIn("1 · 双击 → 发送 HA", self.detail())
        self.assertFalse(any("网关本地场景 #" in label for label in self.buttons().values()))
        before = self.saved_state()
        await self.choose("高级 · 手动输入", number="1", gesture="1")
        self.assertEqual(self.page["step_id"], "panel_scene")
        await self.choose("返回")
        self.assertEqual(self.page["step_id"], "panel_direct")
        self.assertEqual(self.saved_state(), before)

    async def test_direct_three_way_output_persists_as_light(self):
        self.panel_registry(self.panel)
        await self.discover(self.other, "000506000701020104")
        await self.shortcut("device-1")
        label = self.flow._editor.target((16, self.other, 3))
        await self.choose(label, number="1", gesture="2")
        await self.write("0110c2000102", None, logical=True, ordinary_light=True, overwrite=True)
        await self.restart()
        await self.discover(self.other, "000506000701020104")
        await self.shortcut("device-1")
        self.assertEqual(json.loads(self.page["description_placeholders"]["bindings"]),
                         [["1", "2", self.token(label)]])
        await self.choose("Send HA", number="1", gesture="2")
        await self.write("013000000102", None, logical=True, current=True)
        self.assertEqual(self.snap()["records"][0]["previous"]["binding"]["target_arg1"], 194)

    async def test_scene_host_must_remain_identified(self):
        await self.discover(self.other, "0005060038011d0100")
        await self.direct_form()
        await self.choose("Advanced", number="1", gesture="2")
        await self.choose("Next", scene_number="63")
        task = asyncio.create_task(self.choose("Apply", logical=True, overwrite=True, existing_scene=True))
        await self.sent()
        await self.discover(self.other, "0005060038011d01")
        self.assertTrue(self.client.state.host_identification_pending)
        await self.rx("1f61000001603f000102", self.panel)
        await task
        self.assertTrue(self.snap()["blocks"])
        await self.direct_form()
        self.assertFalse(any(k[0] == 96 for k in self.flow._editor.model.routes))

    async def test_direct_light_bank_and_exclusions(self):
        for hw, count in [(0x1B, 0), (12, 0), (24, 0), (7, 3), (9, 4), (13, 4), (14, 8),
                          (5, 0), (10, 1), (26, 1)]:
            with self.subTest(hw=hw):
                await self.restart()
                await self.discover(self.other, f"00050600{hw:02x}01020101")
                await self.direct_form()
                self.assertEqual([k[2] for k in self.flow._editor.model.candidates if k[1] == self.other],
                                 list(range(1, count + 1)))

    async def test_direct_empty_and_logical_keys_keep_plain_numbers_and_localized_guidance(self):
        self.panel_registry(self.panel)
        numbers = [str(n) for n in range(1, 11)]
        await self.direct_form()
        self.assertEqual(self.page["data_schema"]["number"], numbers)
        self.assertIn("Use panel key numbers, not light channels", self.detail())
        self.assertNotIn("灯路", self.detail())
        await self.choose("Send HA", number="7", gesture="1")
        await self.write("013000000701", None, logical=True, overwrite=True)
        before = self.saved_state()
        self.hass.config.language = "zh-Hans"
        await self.shortcut("device-1")
        self.assertEqual(self.page["data_schema"]["number"], numbers)
        self.assertEqual(self.detail().count("灯路号与键号无关"), 1)
        self.assertNotIn("Light channels", self.detail())
        self.assertNotIn("Protocol", self.detail())
        self.assertNotIn("首次打开", self.detail())
        await self.choose("发送 HA", number="7", gesture="2")
        self.assertIn("原功能未知，覆盖后无法还原", self.detail())
        self.assertIn("overwrite", self.page["data_schema"])
        self.assertEqual(self.saved_state(), before)

    async def test_direct_positions_follow_panel_not_binding_or_gesture(self):
        await self.known()
        await self.discover(self.other, "000506001301030402")
        self.panel_registry(self.panel, self.other)
        before = self.saved_state()
        await self.direct_form()
        labels = self.page["data_schema"]["number"]
        self.assertEqual(list(labels), [str(n) for n in range(1, 11)])
        self.assertEqual((labels["1"], labels["3"], labels["10"]), ("1", "3 · main / right", "10"))
        self.assertNotIn("No positions", self.detail())
        await self.choose("Send HA", number="3", gesture="2")
        self.review_fields("overwrite")
        self.assertIn("Double", self.detail())
        self.assertNotIn("output 2", self.detail())
        await self.shortcut("device-1")
        self.assertEqual(self.page["data_schema"]["number"], labels)
        await self.shortcut("device-2")
        self.assertIn("No positions", self.detail())
        self.assertEqual(self.page["data_schema"]["number"], list(labels))
        self.assertEqual(self.saved_state(), before)

    async def test_direct_three_required_fields_cancel_and_missing_checks(self):
        before = self.saved_state()
        await self.open()
        # The HA stub drops defaults, so inspect the actual schema declarations.
        with patch.object(ui.vol, "Required", wraps=ui.vol.Required) as required:
            await self.choose("Set binding directly")
        self.assertCountEqual([c.args for c in required.call_args_list], [("number",), ("gesture",), ("choice",)])
        self.assertTrue(all("default" not in c.kwargs for c in required.call_args_list))
        with patch.object(ui.vol, "Optional", wraps=ui.vol.Optional) as optional:
            await self.choose(self.flow._editor.target((ui.PANEL_TARGET_SWITCH, self.tid, 3)),
                              number="7", gesture="1")
        self.review_fields("overwrite", "ordinary_light")
        checks = dict(logical=True, overwrite=True, ordinary_light=True)
        self.assertEqual({c.args[0] for c in optional.call_args_list}, checks.keys())
        self.assertTrue(all(c.kwargs.get("default") is False for c in optional.call_args_list))
        self.assertIn("output 3", self.detail())
        self.assertIn("Single", self.detail())
        self.assertIn("unknown", self.detail().lower())
        self.assertIn("cannot be restored", self.detail())
        await self.choose("Back without applying", **checks)
        self.assertEqual(self.saved_state(), before)
        for missing in checks:
            with self.subTest(missing=missing):
                await self.direct(3)
                await self.choose("Apply", **{k: True for k in checks if k != missing})
                self.assertEqual(self.saved_state(), before)
        await self.direct(3)
        await self.choose("Apply", target=ui.EVENT, **checks)
        self.assertEqual(self.saved_state(), before)

    async def test_direct_unknown_light_reload_change_and_add_gesture(self):
        await self.direct(3)
        self.review_fields("overwrite", "ordinary_light")
        approved = dict(logical=True, overwrite=True, ordinary_light=True)
        replay = dict(choice=self.token("Apply"), **approved)
        await self.write("01100b000701", None, **approved)
        self.assertEqual((await self.flow.async_step_panel_review(replay))["reason"], "expired")
        self.assertEqual(len(self.tx), 1)
        await self.restart()
        evidence = self.snap()["evidence"]
        panel = evidence["panels"][self.panel]
        self.assertEqual(panel["layout"], ui.panel_keys.LOGICAL_LAYOUT)
        row, = panel["keys"]
        self.assertEqual((row["key_num"], row["basis"], row["gestures"]), (7, "logical", [1]))
        await self.open()
        self.assertIn("physical position unverified", self.buttons()[self.token("Key 7")])
        self.assertEqual(evidence["lights"][self.tid]["channels"], [3])
        first, = self.snap()["records"]
        self.assertEqual((first["source"], first["binding"]["target_channel"]), ("gateway", 3))
        self.assertFalse(first["previous"] or evidence["originals"])
        self.assertNotIn("spare_grant", self.backend.path.read_text())
        await self.direct(3)
        self.assertIn("Unchanged", self.detail())
        await self.direct()
        self.review_fields("current")
        self.assertIn("output 3", self.detail())
        await self.write("013000000701", None, logical=True, current=True)
        self.assert_filter(7, "single")
        await self.restart()
        single, = self.snap()["records"]
        self.assertEqual(single["previous"]["binding"], first["binding"])
        await self.direct(3, gesture="240")
        self.review_fields("overwrite")
        await self.write("01100b0007f0", None, logical=True, overwrite=True)
        await self.restart()
        snap = self.snap()
        self.assertIn(single, snap["records"])
        self.assertEqual({r["slot"]["gesture"] for r in snap["records"]}, {1, 240})
        added, = snap["evidence"]["panels"][self.panel]["keys"]
        self.assertEqual(added["updated_at"], row["updated_at"])
        self.assertEqual(added["gesture_evidence"]["240"]["basis"], "logical")
        self.assertEqual(added["gestures"], [1, 240])

    async def reload_direct_records(self):
        # Rebuild backend, store and client using only the persisted file.
        path = self.backend.path
        raw = path.read_bytes()
        saved = json.loads(raw)["data"]
        self.assertEqual(saved["records"], self.snap()["records"])
        self.assertFalse(saved["pending"] or saved["blocks"])
        self.backend = FileStore(path.parent, key=path.name)
        await self.restart()
        snap = self.snap()
        self.assertFalse(self.tx or self.backend.saved or snap["storage_error"])
        self.assertFalse(snap["pending"] or snap["blocks"])
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(snap["records"], saved["records"])
        self.assertEqual(snap["evidence"], saved["evidence"])
        return snap["records"]

    async def test_direct_full_logical_panel_replaces_only_one_gesture_on_disk(self):
        # Protocol capacity only. This fixture makes no physical layout assumptions.
        slots = [(key, g) for key in range(1, 11) for g in (1, 2, 3, 4, 240)]

        async def reload_panel():
            rows = await self.reload_direct_records()
            self.assertCountEqual([(r["slot"]["key_num"], r["slot"]["gesture"]) for r in rows], slots)
            self.assertTrue(all(r["slot"]["panel_tid"] == self.panel and r["state"] == "bound" for r in rows))
            return {(r["slot"]["key_num"], r["slot"]["gesture"]): r for r in rows}

        for key, gesture in slots:
            await self.direct(number=str(key), gesture=str(gesture))
            self.review_fields("overwrite")
            await self.write(f"01300000{key:02x}{gesture:02x}", None, logical=True, overwrite=True)
        before = await reload_panel()
        for row in before.values():
            self.assertEqual(row["binding"]["target_type"], ui.PANEL_TARGET_HA_EVENT)
            self.assertIsNone(row["previous"])

        await self.direct(3, number="10", gesture="240")
        self.review_fields("current", "ordinary_light")
        await self.write("01100b000af0", None, logical=True, current=True, ordinary_light=True)
        after = await reload_panel()
        changed = after.pop((10, 240))
        old = before.pop((10, 240))
        self.assertEqual(after, before)
        self.assertEqual(changed["binding"]["target_type"], ui.PANEL_TARGET_SWITCH)
        self.assertEqual(changed["binding"]["target_channel"], 3)
        self.assertEqual(changed["previous"], {k: v for k, v in old.items() if k != "previous"})

    async def test_direct_unknown_event_reload_replace_light_and_restore_across_reloads(self):
        async def reload_records(*gestures):
            rows = await self.reload_direct_records()
            slots = [r["slot"] for r in rows]
            self.assertCountEqual([(s["panel_tid"], s["key_num"], s["gesture"]) for s in slots],
                                  [(self.panel, 7, g) for g in gestures])
            return {r["slot"]["gesture"]: r for r in rows}

        await self.direct()
        self.review_fields("overwrite")
        self.assertIn("unknown", self.detail().lower())
        await self.write("013000000701", None, logical=True, overwrite=True)
        event = (await reload_records(1))[1]
        self.assertEqual((event["source"], event["state"]), ("gateway", "bound"))
        self.assertEqual(event["binding"]["target_type"], ui.PANEL_TARGET_HA_EVENT)
        self.assertIsNone(event["previous"])
        await self.gesture(key=7)
        self.assert_filter(7, "single")
        self.assertFalse(any(v.startswith("Restore") for v in self.buttons().values()))

        await self.direct(2, gesture="2")
        await self.write("01100a000702", None, logical=True, overwrite=True, ordinary_light=True)
        double, = [r for r in self.snap()["records"] if r["slot"]["gesture"] == 2]
        self.assertEqual(double["binding"]["target_channel"], 2)
        await self.direct(3)
        self.review_fields("current", "ordinary_light")
        await self.write("01100b000701", None, logical=True, current=True, ordinary_light=True)
        records = await reload_records(1, 2)
        self.assertEqual(records[2], double)
        light = records[1]
        self.assertEqual(light["binding"]["target_channel"], 3)
        self.assertEqual(light["previous"], {k: v for k, v in event.items() if k != "previous"})

        await self.gesture(key=7)
        self.assertIn("Send HA", self.buttons()[self.token("Restore previous")])
        await self.choose("Restore previous")
        self.assertFalse(self.tx)
        await self.write("013000000701")
        restored = await reload_records(1, 2)
        self.assertEqual(restored[2], double)
        self.assertEqual(restored[1]["binding"]["target_type"], ui.PANEL_TARGET_HA_EVENT)
        self.assertEqual(restored[1]["previous"]["binding"], light["binding"])
        await self.gesture(key=7)
        self.assert_filter(7, "single")

    async def test_direct_verified_physical_original_requires_current_and_preserves_layout(self):
        await self.known()
        before = self.saved_state()
        panel = self.snap()["evidence"]["panels"][self.panel]
        await self.direct(3, "3")
        self.review_fields("current")
        for text in ("output 2", "output 3", "Operator verified"):
            self.assertIn(text, self.detail())
        await self.choose("Apply", logical=True, overwrite=True)
        self.assertEqual(self.saved_state(), before)
        await self.direct(3, "3")
        await self.write("01100b000301", None, logical=True, current=True)
        await self.restart()
        self.assertEqual(self.snap()["evidence"]["panels"][self.panel], panel)
        self.assertEqual(self.snap()["records"][0]["previous"]["source"], "operator")
        await self.gesture()
        await self.choose("Restore")
        await self.write("01100a000301")

    async def test_direct_reject_invalid_codes_forged_or_reused_target(self):
        before = self.saved_state()
        await self.direct_form()
        stale = self.token("Send HA")
        await self.choose("Send HA", number="7", gesture="1", target=self.tid)
        self.assertEqual(self.page["errors"]["base"], "panel_invalid")
        self.assertEqual(self.saved_state(), before)
        for number, gesture, choice in (("0", "1", None), ("11", "1", None), ("07", "1", None),
                                        ("7", "5", None), ("7", True, None), ("7", "1", stale),
                                        ("7", "1", "Send HA event")):
            with self.subTest(number=number, gesture=gesture, choice=choice):
                await self.direct_form()
                self.assertNotIn(stale, self.buttons())
                result = await self.flow.async_step_panel_direct(
                    dict(choice=choice or self.token("Send HA"), number=number, gesture=gesture))
                self.assertNotEqual(result.get("step_id"), "panel_review")
                if choice is None:
                    self.assertEqual(result["errors"]["base"], "panel_invalid")
                self.assertEqual(self.saved_state(), before)

    async def test_direct_device_deadline_includes_get_error_preview_and_same_form_return(self):
        self.panel_registry(self.panel)
        before = self.saved_state()
        with patch.object(ui, "monotonic", return_value=10) as clock:
            await self.shortcut("device-1")
            self.assertEqual(self.flow._editor.deadline, 310)
            self.assertNotIn("first opening", self.detail())
            clock.return_value = 60
            self.assertEqual(await self.flow.async_step_panel_direct(), self.page)
            await self.choose("Send HA", number="07", gesture="1")
            self.assertEqual(self.page["errors"]["base"], "panel_invalid")
            clock.return_value = 150
            await self.choose("Send HA", number="7", gesture="1")
            self.assertEqual(self.flow._editor.deadline, 310)
            await self.choose("Back without applying")
            clock.return_value = 309.99
            await self.choose("Send HA", number="7", gesture="1")
            self.review_fields("overwrite")
            self.assertEqual(await self.flow.async_step_panel_review(), self.page)
            self.assertEqual(self.flow._editor.deadline, 310)
            clock.return_value = 310
            result = await self.choose("Apply", logical=True, overwrite=True)
            self.assertEqual(result["reason"], "panel_changed")
        self.assertEqual(self.saved_state(), before)

    async def test_direct_gateway_back_starts_new_window_only_on_reentry(self):
        before = self.saved_state()
        with patch.object(ui, "monotonic", return_value=10) as clock:
            await self.direct()
            stale = dict(choice=self.token("Apply"), logical=True, overwrite=True)
            clock.return_value = 150
            await self.choose("Back without applying")
            self.assertEqual(self.page["step_id"], "panel_keys")
            self.assertIsNone(self.flow._editor.deadline)
            clock.return_value = 400
            await self.choose("Set binding directly")
            self.assertEqual(self.flow._editor.deadline, 700)
            await self.choose("Send HA", number="7", gesture="1")
            self.review_fields("overwrite")
            self.assertEqual((await self.flow.async_step_panel_review(stale))["reason"], "expired")
        self.assertEqual(self.saved_state(), before)

    async def test_direct_expiry_after_local_save_reports_saved_and_never_sends(self):
        save = self.client.async_save_panel_evidence
        with patch.object(ui, "monotonic", return_value=10) as clock:
            async def save_at_deadline(*args, **kwargs):
                saved = await save(*args, **kwargs)
                clock.return_value = 310
                return saved

            await self.direct()
            with patch.object(self.client, "async_save_panel_evidence", side_effect=save_at_deadline):
                await self.choose("Apply", logical=True, overwrite=True)
        self.assertIn("Not sent", self.detail())
        self.assertIn("Evidence saved locally", self.detail())
        self.assertIn(self.panel, self.snap()["evidence"]["panels"])
        self.assertFalse(self.tx or self.snap()["pending"] or self.snap()["records"])

    async def test_direct_review_expires_on_permission_session_or_target_change(self):
        for reason in ("admin", "deadline", "generation", "offline", "duplicate", "firmware"):
            with self.subTest(reason=reason):
                await self.restart()
                self.user.is_admin = True
                before = self.saved_state()
                await self.direct(3)
                self.review_fields("overwrite", "ordinary_light")
                if reason == "admin":
                    self.user.is_admin = False
                elif reason == "deadline":
                    self.flow._editor.deadline = 0
                elif reason == "generation":
                    self.client._keys.new_session()
                elif reason == "offline":
                    self.client.state.offline_relays.add((self.tid, 3))
                elif reason == "duplicate":
                    await self.discover(self.other, "000506000b01020101")
                else:
                    await self.discover(self.panel, "000506001301030501")
                result = await self.choose("Apply", logical=True, overwrite=True, ordinary_light=True)
                self.assertEqual(result["reason"], "panel_changed")
                self.assertEqual(self.saved_state(), before)

    async def test_direct_reject_reserved_and_non_common_physical_gesture(self):
        await self.calibrate(g2=False)
        await self.direct(number="3", gesture="2")
        self.assertEqual(self.page["errors"]["base"], "panel_gesture_unverified")
        await self.calibrate(page="second")
        await self.direct(number="3", gesture="2")
        self.assertEqual(self.page["errors"]["base"], "panel_gesture_unverified")
        self.assertEqual(self.page["data_schema"]["number"]["3"], "3 · Multiple pages")
        await self.direct(number="3")
        self.review_fields("overwrite")
        await self.calibrate(page="special", kind="reserved", reason="climate", g1=False, g2=False)
        await self.direct(number="3", gesture="2")
        self.assertEqual(self.page["errors"]["base"], "panel_reserved")
        self.assertEqual(self.page["data_schema"]["number"]["3"], "3 · Reserved")
        await self.direct(number="3")
        self.assertEqual(self.page["errors"]["base"], "panel_reserved")

    async def test_direct_ambiguous_positions_never_rewrite_or_clip_either_entry(self):
        pairs = {
            "3": ("main", "R_1", None),
            "4": ("main", "R 1", "main / R 1"),
            "5": ("main", "upper right A", "main / upper right A"),
            "6": ("main", "upper right B", "main / upper right B"),
            "7": ("main", "[Left]", None),
            "8": ("main", "Left", "main / Left"),
            "9": ("[Main]", "middle", None),
            "10": ("main / other", "south · east", None),
        }
        for number, (page, pos, _) in pairs.items():
            await self.calibrate(number=number, page=page, position=pos)
        self.panel_registry(self.panel)
        before = self.saved_state()
        for number, (_, _, full) in pairs.items():
            for device in (False, True):
                with self.subTest(device=device, number=number):
                    if device:
                        await self.shortcut("device-1")
                    else:
                        await self.direct_form()
                    labels = self.page["data_schema"]["number"]
                    self.assertEqual(list(labels), [str(n) for n in range(1, 11)])
                    short = full if number in ("4", "8") else "Registered, check position"
                    self.assertEqual(labels[number], f"{number} · {short}")
                    await self.choose("Send HA", number=number, gesture="1")
                    self.review_fields("overwrite")
                    self.assertEqual(self.flow._editor.slot["key_num"], int(number))
                    if full:
                        self.assertIn(full, self.detail())
                    else:
                        self.assertIn("Position hidden. Check the installation map", self.detail())
                        for misleading in ("R 1", "Left", "Main / middle", "south", "other"):
                            self.assertNotIn(misleading, self.detail())
        self.assertEqual(self.saved_state(), before)

    async def test_advanced_position_collisions_keep_slot_and_target(self):
        hidden = "Position hidden. Check the installation map"
        for number, pos in (("3", "R_1"), ("4", "R 1"), ("7", "[Left]"), ("8", "Left"),
                            ("9", "upper right A"), ("10", "upper right B")):
            await self.calibrate(number=number, position=pos)
        before = self.saved_state()
        await self.open()
        for key, location in ((3, hidden), (4, "main / R 1"), (7, hidden), (8, "main / Left"),
                              (9, "main / upper right A"), (10, "main / upper right B")):
            self.assertIn(f"Key {key} · {location}", self.buttons()[self.token(f"Key {key} ·")])
        for key, misleading in ((3, "R 1"), (7, "Left")):
            await self.gesture(key=key)
            for step in ("Verify existing", "Send HA", "Back"):
                self.assertIn(f"Key {key} · {hidden}", self.detail())
                self.assertNotIn(misleading, self.detail())
                self.assertEqual(self.flow._editor.slot["key_num"], key)
                await self.choose(step)
        self.assertEqual(self.saved_state(), before)
        await self.target("Verify existing")
        await self.apply("original")
        self.assertIn(hidden, self.buttons()[self.token("Continue")])
        await self.choose("Continue")
        await self.choose(next(v for v in self.buttons().values() if v.endswith("output 2")))
        self.assertIn(hidden, self.detail())
        await self.apply("ordinary_light")
        await self.choose("Continue")
        self.assertIn(f"Key 3 · {hidden} · Single", self.detail())
        await self.write("01100a000301")
        await self.gesture()
        await self.choose("Restore")
        self.assertIn(f"Key 3 · {hidden} · Single", self.detail())
        await self.write("013000000301")
        self.assert_filter(3, "single")

    async def test_advanced_page_ordinals_include_safe_and_fully_verified_rows(self):
        await self.calibrate(number="4", position="left")
        await self.calibrate(page="Front", g2=False)
        await self.calibrate(page="[Side]", g2=False, basis="record")
        await self.calibrate(page="Entry 2", g3=True, g4=True, g240=True)
        await self.position(page="{Side}", g2=False, basis="passive")
        self.assertIn("Entry 4", self.detail())
        self.assertNotIn("Side", self.detail())
        await self.apply("local", page_change=True)
        await self.restart()
        before = self.saved_state()
        for index, page, basis, source in ((2, "[Side]", "record", "Position record"),
                                           (4, "{Side}", "passive", "Passive report")):
            await self.open()
            label = self.buttons()[self.token("Key 3")]
            self.assertIn("Position hidden", label)
            self.assertNotIn("Front", label)
            await self.choose("Key 3")
            self.assertNotIn("Side", self.detail())
            self.assertIn("Front · Single", self.detail())
            self.assertIn("Entry 2 · Long press", self.detail())
            self.assertIn(f"Hidden · Entry {index} · Single · {source}", self.detail())
            options = [v for v in self.buttons().values() if v.startswith("Add verified")]
            self.assertEqual(len(options), 3)
            self.assertIn("Front / right", options[0])
            self.assertNotIn("Side", " ".join(options))
            option, = [v for v in options if f"Entry {index}" in v]
            with patch.object(ui.vol, "Required", wraps=ui.vol.Required) as required:
                await self.choose(option)
            defaults = {c.args[0]: c.kwargs.get("default") for c in required.call_args_list}
            self.assertEqual([defaults[k] for k in ("number", "page", "position", "basis")],
                             ["3", page, "right", basis])
            await self.preview_position(page=page, basis=basis, g1=False)
            self.assertIn(f"Entry {index}", self.detail())
            self.assertNotIn("Side", self.detail())
            draft = self.flow._editor.choices[self.token("Apply")][2]
            rows = [r for r in draft["panels"][self.panel]["keys"] if r["key_num"] == 3]
            self.assertEqual([r["page"] for r in rows], ["Front", "[Side]", "Entry 2", "{Side}"])
            self.assertEqual([r["page"] for r in rows if r.get("gesture_evidence")], [page])
            self.assertEqual(rows[index - 1]["gestures"], [1, 2])
            await self.choose("Back")
            self.assertEqual(self.saved_state(), before)

    async def test_advanced_hidden_reserved_keeps_address_and_event_filter(self):
        await self.discover(self.panel, "000506001601030401")
        addr = dict(subpanel="2", local_key="1")
        await self.calibrate(**addr)
        for page, reason in (("[Main]", "[]"), ("main / other", "普通")):
            await self.position(**addr, page=page, kind="reserved", reason=reason, g1=False, g2=False)
            self.assertIn("Reserved", self.detail())
            self.assertNotIn("main / other", self.detail())
            await self.apply("local", page_change=True)
        before = self.saved_state()
        await self.open()
        label = self.buttons()[self.token("Key 9")]
        self.assertIn("Key 9 (Panel 2 / 1)", label)
        self.assertIn("Reserved", label)
        self.assertNotIn("right", label)
        await self.choose("Existing HA")
        await self.rx("816100000900000001", self.panel)
        await self.choose("Read latest")
        self.assertIn(label, self.detail())
        self.assert_filter(9, "single")
        self.hass.config.language = "zh-Hans"
        await self.open()
        label = self.buttons()[self.token("第9键")]
        self.assertIn("子面板2 / 1", label)
        self.assertIn("保留", label)
        self.assertIn("位置无法完整显示", label)
        await self.choose("登记与校准")
        await self.choose(next(v for v in self.buttons().values() if v.endswith(" · #9")))
        self.assertIn(label, self.detail())
        self.assertEqual(self.saved_state(), before)

    async def test_direct_rejected_preview_names_original_and_only_suggests_fresh_gateway_choices(self):
        await self.calibrate(g2=False)
        self.panel_registry(self.panel)
        before = self.saved_state()
        with patch.object(ThinkHomeP9SOptionsFlow, "add_suggested_values_to_schema",
                          create=True, side_effect=lambda schema, values: schema) as suggest:
            await self.direct_form()
            suggest.assert_not_called()
            deadline = self.flow._editor.deadline
            lamp = self.flow._editor.target((ui.PANEL_TARGET_SWITCH, self.tid, 3))
            for _ in range(2):
                old = self.token(lamp)
                await self.choose(lamp, number="3", gesture="2")
                self.assertEqual(self.page["errors"]["base"], "panel_gesture_unverified")
                self.assertIn("key 3 · Double", self.detail())
                self.assertIn("Recheck the key, gesture and target", self.detail())
                self.assertNotIn(old, self.buttons())
                self.assertEqual(suggest.call_args.args[1],
                                 dict(number="3", gesture="2", choice=self.token(lamp)))
                self.assertEqual(self.flow._editor.deadline, deadline)
                self.assertEqual(await self.flow.async_step_panel_direct(), self.page)
            self.assertEqual(suggest.call_count, 2)
            await self.choose(lamp, number="3", gesture="1")
            self.review_fields("overwrite", "ordinary_light")
            self.assertNotIn("rejected", self.detail())
            await self.choose("Back without applying")
            await self.choose("Set binding directly")
            await self.choose(lamp, number="999", gesture="2")
            self.assertNotIn("999", self.detail())
            self.assertEqual(self.page["errors"]["base"], "panel_invalid")
            self.hass.config.language = "zh-Hans"
            await self.shortcut("device-1")
            await self.choose("发送 HA", number="3", gesture="2")
            self.assertIn("上次未能预览第3键 · 双击", self.detail())
            self.assertIn("请重新核对键号、手势和目标", self.detail())
            self.assertEqual(suggest.call_count, 2)
        self.assertEqual(self.saved_state(), before)

    async def test_direct_lost_ack_keeps_isolation_and_stops_both_retry_paths(self):
        self.panel_registry(self.panel)
        await self.shortcut("device-1")
        await self.choose("Send HA", number="3", gesture="2")
        task = asyncio.create_task(self.choose("Apply", logical=True, overwrite=True))
        await self.sent()
        self.client._keys.disconnect()
        await task
        self.assertIn("Unknown outcome", self.detail())
        self.assertIn("Do not resend", self.detail())
        self.assertEqual(len(self.tx), 1)
        await self.restart()
        before = self.saved_state()
        for device in (False, True):
            if device:
                await self.shortcut("device-1")
            else:
                await self.direct_form()
            await self.choose("Send HA", number="3", gesture="2")
            self.assertEqual(self.page["errors"], {"base": "panel_isolated"})
            self.assertIn("key 3 · Double", self.detail())
            await self.choose("Send HA", number="3", gesture="1")
            self.review_fields("overwrite")
            self.assertEqual(self.saved_state(), before)

    async def test_direct_model_errors_are_neither_missing_fields_nor_raw_messages(self):
        before = self.saved_state()
        await self.direct_form()
        with patch.object(self.flow._editor.model, "direct_evidence", side_effect=ValueError("private detail")):
            await self.choose("Send HA", number="7", gesture="1")
        self.assertEqual(self.page["errors"], {"base": "panel_unavailable"})
        self.assertNotIn("private detail", self.detail())
        self.assertEqual(self.saved_state(), before)

    async def test_direct_new_isolation_aborts_old_forms_and_fresh_retry_is_scoped(self):
        await self.known()
        self.panel_registry(self.panel)
        await self.shortcut("device-1")
        waiting = self.flow
        preview = dict(choice=self.token("Send HA"), number="3", gesture="1")
        await self.direct(number="3")
        self.review_fields("current")
        await self.rx("1f610000023000000301", self.panel)
        await self.client._keys.flush()
        before = self.saved_state()
        self.assertEqual((await waiting.async_step_panel_direct(preview))["reason"], "panel_changed")
        self.assertEqual((await self.choose("Apply", logical=True, current=True))["reason"], "panel_changed")
        await self.shortcut("device-1")
        await self.choose("Send HA", number="3", gesture="1")
        self.assertEqual(self.page["errors"]["base"], "panel_isolated")
        await self.choose("Send HA", number="3", gesture="2")
        self.review_fields("overwrite")
        snap = self.snap()
        with patch.object(self.client, "panel_snapshot", return_value=dict(snap, blocks=[{"slot": None}])):
            self.assertEqual((await self.shortcut("device-1"))["reason"], "panel_changed")
            await self.open()
            self.assertNotIn("Set binding directly", self.buttons().values())
        self.assertEqual(self.saved_state(), before)

    async def test_direct_history_cannot_be_overwritten_as_unknown(self):
        self.backend.seed({"key_bindings": [dict(panel_tid=self.panel, key_num=7, gesture=1, target_type=48)]})
        await self.restart()
        self.assertEqual(self.snap()["records"][0]["state"], "history")
        await self.direct(3)
        self.assertEqual(self.page["errors"]["base"], "panel_unavailable")

    async def report_during_registration(self, body, **fields):
        self.backend.entered.clear()
        self.backend.resume.clear()
        task = asyncio.create_task(self.choose("Apply", **fields))
        try:
            await asyncio.wait_for(self.backend.entered.wait(), 2)
            await self.rx(body, self.panel)
        finally:
            self.backend.resume.set()
            await asyncio.wait_for(task, 2)

    async def test_original_contradicted_while_saving_cannot_be_restored(self):
        await self.calibrate()
        await self.light(2)
        await self.target("Verify existing", 2)
        await self.report_during_registration("1f610000013000000301", original=True, confirm=True)
        self.assertNotIn("Local evidence saved", self.detail())
        self.assertFalse(self.tx)
        await self.restart()
        self.assertEqual(len(self.snap()["blocks"]), 1)
        await self.direct(3, "3")
        self.assertEqual(self.page["errors"]["base"], "panel_isolated")
        self.assertFalse(self.tx)

    async def test_first_direct_conflict_while_saving_blocks_before_send(self):
        await self.direct(3, "3")
        await self.report_during_registration(
            "1f61000001100a000301", logical=True, ordinary_light=True, overwrite=True)
        self.assertFalse(self.tx or self.snap()["records"])
        await self.restart()
        block, = self.snap()["blocks"]
        self.assertEqual(block["expected"]["target_arg1"], 10)
        await self.direct(3, "3")
        self.assertEqual(self.page["errors"]["base"], "panel_isolated")

    async def registration_readback_failure(self, *, original, cancel=False, persistent=False):
        if original:
            await self.calibrate()
            await self.light(2)
            await self.target("Verify existing", 2)
            fields = dict(original=True, confirm=True)
            report = "1f610000013000000301"
        else:
            await self.direct(3, "3")
            fields = dict(logical=True, ordinary_light=True, overwrite=True)
            report = "1f61000001100a000301"
        saved, read = self.backend.saved, self.store._read
        injected = False

        async def interrupted():
            nonlocal injected
            if self.backend.saved > saved and not injected:
                injected = True
                await self.rx(report, self.panel)
                raise asyncio.CancelledError if cancel else OSError
            if injected and persistent:
                raise OSError
            return await read()

        with patch.object(self.store, "_read", side_effect=interrupted):
            if cancel:
                with self.assertRaises(asyncio.CancelledError):
                    await self.choose("Apply", **fields)
            else:
                await self.choose("Apply", **fields)
            await self.client._keys.flush()
            self.assertTrue(injected)
            if persistent:
                await self.client.stop()
                self.assertTrue(self.store._registration.is_file())
            else:
                self.assertEqual(len(self.snap()["blocks"]), 1)
                self.assertFalse(self.snap()["storage_error"])
            self.assertFalse(self.tx)
        await self.restart()
        self.assertEqual(len(self.snap()["blocks"]), 1)
        self.assertFalse(self.store._registration.exists())
        await self.direct(3, "3")
        self.assertEqual(self.page["errors"]["base"], "panel_isolated")
        self.assertFalse(self.tx)

    async def test_registration_guard_failure_still_isolates_verified_revision(self):
        await self.direct(3, "3")
        with patch.object(self.store, "protect_registration", side_effect=OSError):
            await self.report_during_registration(
                "1f61000001100a000301", logical=True, ordinary_light=True, overwrite=True)
        await self.client._keys.flush()
        self.assertFalse(self.tx or self.snap()["storage_error"])
        await self.restart()
        self.assertEqual(len(self.snap()["blocks"]), 1)

    async def test_original_conflict_readback_failure(self):
        await self.registration_readback_failure(original=True)

    async def test_original_conflict_cancelled(self):
        await self.registration_readback_failure(original=True, cancel=True)

    async def test_first_direct_conflict_readback_failure(self):
        await self.registration_readback_failure(original=False)

    async def test_first_direct_conflict_cancelled(self):
        await self.registration_readback_failure(original=False, cancel=True)

    async def test_original_conflict_persistent_failure_reload(self):
        await self.registration_readback_failure(original=True, persistent=True)

    async def test_first_direct_conflict_persistent_failure_reload(self):
        await self.registration_readback_failure(original=False, persistent=True)

    async def test_first_direct_unrecorded_report_expires_only_that_preview(self):
        await self.direct(3, "3")
        await self.rx("1f61000001100a000301", self.panel)
        result = await self.choose("Apply", logical=True, ordinary_light=True, overwrite=True)
        self.assertEqual(result["reason"], "panel_changed")
        self.assertFalse(self.tx or self.snap()["blocks"] or self.snap()["records"])
        await self.direct(3, "3")
        await self.rx("1f61000001100a000302", self.panel)
        await self.write("01100b000301", None, logical=True, ordinary_light=True, overwrite=True)

    async def test_matching_report_during_original_registration_is_not_a_conflict(self):
        await self.calibrate()
        await self.light(2)
        await self.target("Verify existing", 2)
        await self.report_during_registration("1f61000001100a000301", original=True, confirm=True)
        self.assertIn("Local evidence saved", self.detail())
        self.assertFalse(self.tx or self.snap()["blocks"])

    async def test_direct_wrong_source_then_conflict_and_late_match_stays_isolated(self):
        await self.discover(self.other, "000506001301030402")
        await self.direct()
        self.review_fields("overwrite")
        task = asyncio.create_task(self.choose("Apply", logical=True, overwrite=True))
        frame = await self.sent()
        self.assertEqual(frame[13:].hex(), "0f610000013000000701")
        await self.rx("1f610000013000000701", self.other)
        await self.rx("1f610000013000000702", self.panel)
        self.assertTrue(self.snap()["pending"])
        self.assertFalse(task.done() or self.snap()["records"])
        await self.rx("1f61000001100b000701", self.panel)
        await self.rx("1f610000013000000701", self.panel)
        await task
        self.assertNotIn("Gateway confirmed", self.detail())
        self.assertNotIn("event_data:", self.detail())
        self.assertEqual(len(self.tx), 1)
        await self.restart()
        block, = self.snap()["blocks"]
        self.assertEqual((block["slot"]["key_num"], block["slot"]["gesture"]), (7, 1))
        await self.direct(3)
        self.assertEqual(self.page["errors"]["base"], "panel_isolated")
        await self.direct(gesture="2")
        self.review_fields("overwrite")
        await self.write("013000000702", None, logical=True, overwrite=True)
        self.assertEqual(self.snap()["blocks"], [block])

    async def test_calibration_verify_inline_replace_and_restore(self):
        await self.calibrate(g2=False)
        await self.choose("Continue")
        self.assertIn("No record does not prove", self.detail())
        await self.choose("Verify existing")
        await self.choose(next(v for v in self.buttons().values() if v.endswith("output 2")))
        await self.apply("ordinary_light")
        await self.choose("Continue")
        self.assertIn("original", self.page["data_schema"])
        self.assertIn("output 2", self.detail())
        await self.apply("original")
        await self.choose("Continue")
        await self.choose(next(v for v in self.buttons().values() if v.endswith("output 3")))
        await self.apply("ordinary_light")
        await self.choose("Continue")
        self.assertIn("output 2", self.detail())
        self.assertIn("output 3", self.detail())
        self.assertFalse(self.tx or self.snap()["records"])
        await self.write("01100b000301")
        await self.choose("Return to key")
        await self.choose("Single")
        await self.choose("Restore")
        await self.write("01100a000301")

    async def test_calibration_sparse_add_gesture_preserves_existing_original(self):
        await self.calibrate(g2=False)
        await self.choose("Continue")
        await self.choose("Verify existing")
        await self.choose("Send HA")
        await self.apply("original")
        original = self.snap()["evidence"]["originals"]
        await self.open()
        self.assertIn("Set binding directly", self.buttons().values())
        await self.choose("Key 3")
        await self.choose("Add verified gestures")
        await self.preview_position(page="other", g1=False)
        self.assertEqual(self.page["errors"]["base"], "panel_invalid")
        await self.preview_position(g1=False)
        self.assertIn("Keep existing · Single", self.detail())
        self.assertIn("Add gestures only · Double", self.detail())
        await self.apply("local")
        await self.choose("Continue")
        self.assertIn("Double", self.detail())
        self.assertIn("Register spare gesture", self.buttons().values())
        self.assertEqual(self.snap()["evidence"]["originals"], original)
        await self.restart()
        await self.open()
        await self.choose("Key 3")
        page = self.snap()["evidence"]["panels"][self.panel]["keys"][0]
        added = page["gesture_evidence"]["2"]
        self.assertNotEqual(added["updated_at"], page["updated_at"])
        self.assertIn("Single · Installation map · " + page["updated_at"], self.detail())
        self.assertIn("Double · Installation map · " + added["updated_at"], self.detail())
        await self.gesture()
        self.assertIn("Choose new action", self.buttons().values())
        self.assertFalse(self.tx)

    async def assert_existing_page_protected(self, expected):
        before = self.snap()
        await self.open()
        await self.choose("Key 3")
        await self.choose("Add verified gestures")
        await self.preview_position(page="second")
        self.assertEqual(self.page["step_id"], "panel_position")
        self.assertEqual(self.page["errors"]["base"], "panel_invalid")
        self.assertFalse(any(v.startswith("Apply") for v in self.buttons().values()))
        await self.position(page="second")
        self.assertIn(expected, self.detail())
        self.assertIn("Adding a page expires", self.detail())
        self.assertIn("page_change", self.page["data_schema"])
        await self.apply("local")
        self.assertIn("Cancelled", self.detail())
        after = self.snap()
        for field in ("revision", "records", "evidence", "blocks"):
            self.assertEqual(after[field], before[field])
        self.assertFalse(self.tx)

    async def test_existing_key_page_change_requires_calibration_and_separate_approval(self):
        await self.known()
        await self.assert_existing_page_protected("output 2 · Operator verified")
        await self.target("Choose new", 3)
        await self.write("01100b000301")
        await self.restart()
        await self.assert_existing_page_protected("Undo expires")
        await self.position(page="second")
        await self.apply("local", page_change=True)
        self.assertIn("Local evidence saved", self.detail())
        row, = self.snap()["records"]
        self.assertEqual((row["state"], row["previous"]["state"]), ("history", "history"))
        self.assertFalse(self.tx)

    async def test_existing_recovered_key_page_change_cannot_discard_originals(self):
        await self.conflict()
        await self.recovery_preview(light=True)
        await self.apply("recovery", retire=True)
        await self.gesture("Double")
        await self.choose("Verify existing")
        await self.choose("Send HA")
        await self.apply("original")
        self.assertEqual(len(self.snap()["evidence"]["originals"]), 2)
        await self.assert_existing_page_protected("Double · Send HA")
        await self.calibrate(page="second")
        await self.restart()
        self.assertFalse(self.snap()["evidence"]["originals"])
        for gesture in ("Single", "Double"):
            await self.gesture(gesture)
            self.assertIn("Verify existing binding", self.buttons().values())
            self.assertNotIn("Register spare gesture", self.buttons().values())
        self.assertFalse(self.tx)

    async def test_calibration_spare_light_still_requires_one_time_approval(self):
        await self.calibrate(g2=False)
        await self.choose("Continue")
        await self.choose("Register spare")
        deadline = self.flow._editor.deadline
        await self.choose(next(v for v in self.buttons().values() if v.endswith("output 2")))
        await self.apply("ordinary_light")
        await self.choose("Continue")
        self.assertEqual(self.flow._editor.deadline, deadline)
        await self.apply("idle")
        self.assertIn("Cancelled", self.detail())
        self.assertFalse(self.tx or self.snap()["records"])
        await self.target("Register spare", 2)
        await self.write("01100a000301", "idle", loss=True)

    async def test_calibration_event_no_light_and_changed_permissions_or_versions(self):
        await self.restart(light=False)
        await self.calibrate(g2=False)
        self.rt.read_only = True
        self.assertEqual((await self.choose("Continue"))["reason"], "panel_changed")
        await self.open()
        self.assertNotIn("Set binding directly", self.buttons().values())
        self.rt.read_only = False
        await self.gesture()
        await self.choose("Register spare")
        self.assertIn("No eligible lights", self.detail())
        await self.choose("Send HA")
        self.assertFalse(self.tx)
        await self.write("013000000301", "idle", loss=True)
        await self.calibrate(number="7", position="left", g1=False)
        self.client._keys.new_session()
        self.assertEqual((await self.choose("Continue"))["reason"], "panel_changed")
        self.assertEqual(len(self.tx), 1)

    async def test_operator_reboot_replace_reboot_restore_unbind_restore(self):
        await self.known()
        await self.restart()
        await self.target("Choose new", 2)
        self.assertIn("Unchanged", self.detail())
        self.assertFalse(self.tx)
        await self.target("Choose new", 3)
        self.assertIn("Operator verified", self.detail())
        await self.write("01100b000301")
        self.assertFalse(self.snap()["evidence"]["originals"])
        self.assertEqual(self.snap()["records"][0]["previous"]["source"], "operator")
        await self.restart()
        await self.gesture()
        await self.choose("Restore")
        await self.write("01100a000301")
        await self.gesture()
        await self.choose("Unbind")
        await self.write("023000000301")
        self.assertEqual(self.snap()["records"][0]["state"], "unbound")
        await self.gesture()
        await self.choose("Restore")
        await self.write("01100a000301")
        await self.gesture()
        await self.choose("Restore")
        await self.write("023000000301")
        self.assertEqual(len(self.snap()["records"]), 1)
        self.assertEqual(self.entry.options, {"keep": 42})

    async def test_spare_only_event_without_lights_and_no_replay(self):
        await self.restart(light=False)
        await self.calibrate()
        await self.target("Register spare")
        await self.apply("idle")
        self.assertIn("Cancelled", self.detail())
        self.assertFalse(self.tx or self.snap()["records"])
        await self.target("Register spare")
        code = self.token("Apply")
        await self.write("013000000301", "idle", loss=True)
        self.assertIsNone(self.snap()["records"][0]["previous"])
        self.assertNotIn("spare_grant", self.backend.path.read_text())
        replay = await self.flow.async_step_panel_review({"choice": code, "idle": True, "loss": True, "confirm": True})
        self.assertEqual(replay["reason"], "expired")
        self.assertEqual(len(self.tx), 1)

    async def test_spare_light_and_reopen(self):
        await self.calibrate()
        await self.light(2)
        await self.target("Register spare", 2)
        await self.write("01100a000301", "idle", loss=True)
        await self.restart()
        await self.light(3)
        await self.target("Choose new", 3)
        await self.write("01100b000301")
        await self.gesture("Double")
        self.assertIn("Register spare gesture", self.buttons().values())

    async def test_reject_fake_service_spare_and_legacy_calls_after_restart(self):
        await self.known()
        await self.restart()
        data = {"panel_tid": self.panel, "key_num": 3, "gesture": "single", "target_tid": self.tid, "channel": 3}
        call = NS(data=dict(data, register_spare=True), context=NS(user_id="operator"))
        with self.assertRaises(self.pkg.HomeAssistantError):
            await self.services["bind_panel_key"](call)
        self.assertFalse(self.tx)
        for action, body in (("bind", "01100b000301"), ("unbind", "023000000301")):
            call.data = data
            task = asyncio.create_task(self.services[action + "_panel_key"](call))
            frame = await self.sent()
            self.assertEqual(frame[13:].hex(), "0f610000" + body)
            await self.rx("1f610000" + body, self.panel)
            await task
        self.assertEqual(len(self.tx), 2)

    async def test_reserved_and_duplicate_position_and_sparse_permissions(self):
        await self.calibrate()
        await self.position(number="4")
        self.assertEqual(self.page["errors"]["base"], "panel_invalid")
        await self.calibrate(number="7", position="far")
        await self.calibrate(page="climate", kind="reserved", reason="climate", g1=False, g2=False)
        caps = self.snap()["terminals"][self.panel]["capabilities"]
        self.assertEqual(set(caps["writable"]), {(7, 1), (7, 2)})
        await self.open()
        await self.choose("Registration")
        await self.choose(next(v for v in self.buttons().values() if v.endswith(" · #3")))
        await self.apply("revoke")
        self.assertEqual(self.snap()["terminals"][self.panel]["capabilities"]["verified_keys"], [7])
        self.assertFalse(self.tx)

    async def test_changed_versions_and_revoked_route(self):
        await self.known()
        await self.target("Choose new", 3)
        await self.discover(self.panel, "000506001301030501")
        self.assertEqual((await self.apply("current"))["reason"], "panel_changed")
        await self.client._keys.flush()
        self.assertFalse(self.snap()["evidence"]["originals"] or self.tx)
        await self.restart()
        self.assertFalse(self.snap()["terminals"][self.panel]["capabilities"]["writable"])

    async def test_revoke_light_removes_only_its_original(self):
        await self.known()
        await self.open()
        await self.choose("Registration")
        await self.choose(next(v for v in self.buttons().values() if v.startswith("Revoke light") and v.endswith("2")))
        await self.apply("revoke")
        self.assertEqual(self.snap()["evidence"]["lights"][self.tid]["channels"], [3])
        self.assertFalse(self.snap()["evidence"]["originals"] or self.tx)

    async def test_no_identity_read_only_changed_admin_and_expiry(self):
        await self.calibrate()
        for reason in ("other", "revoked", "readonly", "expired", "closed"):
            self.user.id = "operator"
            self.user.is_admin = True
            self.rt.read_only = False
            await self.target("Register spare")
            if reason == "other":
                self.user.id = "different"
            elif reason == "revoked":
                self.user.is_admin = False
            elif reason == "readonly":
                self.rt.read_only = True
            elif reason == "expired":
                self.flow._editor.deadline = 0
            else:
                self.flow.async_remove()
            self.assertEqual((await self.apply("idle", loss=True))["type"], "abort")
        self.user.id = None
        await self.gesture()
        self.assertNotIn("Register spare gesture", self.buttons().values())
        self.assertFalse(self.tx or self.snap()["records"])

    async def test_calibration_failure_cancel_forgery_and_settings(self):
        await self.position()
        self.backend.fail = True
        await self.apply("local")
        self.assertIn("Registration failed", self.detail())
        self.assertFalse(self.snap()["evidence"]["panels"])
        self.backend.fail = False
        await self.position()
        await self.choose("Back")
        self.assertFalse(self.snap()["evidence"]["panels"] or self.tx)
        self.assertEqual((await self.flow.async_step_panel_keys({"choice": "forged"}))["type"], "abort")
        self.assertEqual(self.entry.options, {"keep": 42})
        result = await ThinkHomeP9SOptionsFlow(self.entry).async_step_init(
            {"panel": False, "repair": False, "rescan_now": True, "read_only": True, "ac_scan_once": True})
        self.assertEqual(result["data"], {"keep": 42, "rescan_now": True, "read_only": True, "ac_scan_once": True})

    async def test_unknown_or_duplicate_identity_not_selectable(self):
        await self.discover(self.other, "000506001301030401")
        await self.open()
        self.assertEqual(self.page["step_id"], "panel")
        await self.choose("Registration")
        self.assertFalse(any(v.startswith("Verify key") for v in self.buttons().values()))
        await self.discover(self.panel, "000506005701030401")
        await self.discover(self.other, "000506005701030401")
        await self.open()
        await self.choose("Registration")
        self.assertFalse(any(v.startswith("Verify key") for v in self.buttons().values()))
        self.assertFalse(self.tx)

    def test_language_negotiation(self):
        for header, expected in (
            ("zh-CN,zh;q=0.9,en;q=0.8", "zh"),
            ("en-GB;q=0.4, ZH-hans;q=0.8", "zh"),
            ("zh;q=0, en-US", "en"),
            ("en;q=0.9,zh;q=0.9", "en"),
            ("zh;q=NaN, en;q=1.2, *", None),
            ("", None),
        ):
            self.assertEqual(ui._browser_language(header), expected)

    def test_script_and_region_fallback_matches_static_languages(self):
        for tag in ("zh-Hans", "ZH_hans_CN", "zh-CN", "zh-SG", "zh_MY"):
            self.assertEqual(ui._language_tag(tag), "zh")
        for tag in ("zh-Hant", "zh-Hant-TW", "ZH_TW", "zh-HK", "zh-MO", "zh", "zh-XX", "de-DE"):
            self.assertEqual(ui._language_tag(tag), "en")
            self.assertEqual(ui._browser_language(f"{tag}, zh-CN;q=0.8"), "en")
        self.assertEqual(ui._browser_language("zh-Hant;q=0.5, zh-SG"), "zh")

    async def test_traditional_chinese_installation_falls_back_to_english(self):
        self.hass.config.language = "zh-Hant"
        await self.open()
        self.assertIn("Registration and calibration", self.buttons().values())
        self.assertIn("Numbers do not identify physical positions", self.detail())

    async def test_browser_locale_dynamic_steps_and_get(self):
        self.request.return_value = NS(headers={"Accept-Language": "zh-CN,en;q=0.6"})
        await self.open()
        self.assertIn("编号不代表实物位置", self.detail())
        self.assertEqual(list(self.buttons().values()), ["直接设置绑定", "登记与校准", "已有 HA 事件 · 提取触发条件", "刷新", "完成"])
        code = self.token("登记与校准")
        self.request.return_value.headers["Accept-Language"] = "en"
        self.page = await self.flow.async_step_panel_keys()
        self.assertEqual(self.token("登记与校准"), code)
        await self.choose("登记与校准")
        await self.choose("核实键位")
        self.assertIn("对应型号的安装键位表", self.page["data_schema"]["basis"].values())
        await self.choose("预览", layout="A", orientation="正面", page="单页", position="左侧",
                          number="3", kind="ordinary", basis="installation", g2=True, verified=True)
        self.assertIn("双击", self.detail())
        self.assertIn("不修改网关", self.detail())
        await self.choose("确认应用", local=True, confirm=True)
        self.assertIn("登记记录已保存", self.detail())
        await self.choose("返回本键")
        await self.choose("双击")
        await self.choose("登记备用手势")
        self.assertIn("旧功能无法自动恢复", self.detail())
        await self.choose("发送 HA 事件")
        self.assertIn("只修改此手势", self.detail())
        await self.choose("返回，不应用")
        self.assertIn("Refresh", self.buttons().values())
        self.assertFalse(self.tx)

    async def test_language_fallback_does_not_grant_access(self):
        self.hass.config.language = "zh-Hans"
        self.user.id = None
        self.request.return_value = NS(headers={"Accept-Language": "en-US"})
        await self.open()
        self.assertIn("View only", self.detail())
        self.request.return_value = None
        await self.choose("Refresh")
        self.assertIn("仅查看", self.detail())
        await self.choose("登记与校准")
        self.assertEqual(list(self.buttons().values()), ["返回"])
        self.assertFalse(self.tx)

    def test_translations(self):
        root = Path(ui.__file__).parent
        docs = [json.loads(p.read_text())["options"] for p in (
            root / "strings.json", root / "translations/en.json", root / "translations/zh-Hans.json")]
        for doc in docs:
            self.assertEqual(set(doc["step"]["panel_direct"]["data"]), {"number", "gesture", "choice"})
            for error in ("panel_isolated", "panel_reserved", "panel_gesture_unverified", "panel_unavailable"):
                self.assertTrue(doc["error"][error])
            self.assertNotIn("five minutes", doc["step"]["panel_review"]["description"])
            self.assertNotIn("五分钟", doc["step"]["panel_review"]["description"])
        for doc, stop, verify in zip(docs, ("Do not resend", "Do not resend", "禁止重发"),
                                     ("Add verified gestures", "Add verified gestures", "补充已核实手势"), strict=True):
            self.assertIn(stop, doc["error"]["panel_isolated"])
            self.assertIn(verify, doc["error"]["panel_gesture_unverified"])
        for step, data in docs[0]["step"].items():
            if step.startswith("panel"):
                for doc in docs:
                    self.assertEqual(set(data["data"]), set(doc["step"][step]["data"]))
                    self.assertIn("{detail}", doc["step"][step]["description"])

    async def test_special_page_and_positions_never_create_ordinary_access(self):
        for data in ({"kind": "special_page"}, {"number": "11"}, {"verified": False},
                     {"g1": False, "g2": False}, {"reason": "navigation"}):
            await self.position(**data)
            self.assertEqual(self.page["errors"]["base"], "panel_invalid")
        await self.calibrate(kind="special_page", reason="climate", g1=False, g2=False)
        self.assertFalse(self.snap()["terminals"][self.panel]["capabilities"]["writable"])
        self.assertFalse(self.tx)

    async def test_queued_revocation_zero_frames(self):
        await self.calibrate()
        await self.target("Register spare")
        async with self.client._tx_lock:
            task = asyncio.create_task(self.apply("idle", loss=True))
            async with asyncio.timeout(2):
                while not self.snap()["pending"]:
                    await asyncio.sleep(0.001)
            self.user.is_admin = False
        await task
        self.assertIn("Not sent", self.detail())
        self.assertFalse(self.tx or self.snap()["records"] or self.snap()["pending"])

    async def test_admin_retries_unsaved_isolation_without_pending(self):
        await self.known()
        original = self.snap()["evidence"]
        self.backend.fail = True
        await self.rx("1f610000023000000301", self.panel)
        await self.client._keys.flush()
        self.assertIsNone(self.snap()["pending"])
        await self.open()
        self.assertIn("Unsaved conflict records", self.detail())
        await self.choose("Retry local")
        self.assertIn("Unsaved conflict records", self.detail())
        self.assertTrue(self.snap()["storage_error"])
        self.user.is_admin = False
        self.assertEqual((await self.choose("Retry local"))["reason"], "panel_changed")
        await self.open()
        self.assertNotIn("Retry local save only", self.buttons().values())
        self.user.is_admin = True
        self.backend.fail = False
        await self.open()
        await self.choose("Retry local")
        self.assertIn("Saved locally", self.detail())
        self.assertNotIn("Retry local save only", self.buttons().values())
        self.assertFalse(self.snap()["storage_error"])
        await self.restart()
        await self.gesture()
        self.assertIn("Conflicting report", self.detail())
        self.assertFalse(any(v.startswith(("Choose new", "Restore", "Unbind")) for v in self.buttons().values()))
        self.assertEqual(self.snap()["evidence"], original)
        self.assertEqual(len(self.snap()["blocks"]), 1)
        self.assertFalse(self.tx or self.snap()["pending"])

    async def test_pending_conflict_warns_until_local_save_verified(self):
        await self.known()
        await self.target("Choose new", 3)
        async with self.client._tx_lock:
            task = asyncio.create_task(self.apply("current"))
            async with asyncio.timeout(2):
                while not self.snap()["pending"]:
                    await asyncio.sleep(0.001)
            self.backend.fail = True
            await self.rx("1f610000023000000301", self.panel)
            await self.client._keys.flush()
        await task
        self.assertIn("Not sent", self.detail())
        self.assertIn("lost on restart", self.detail())
        await self.open()
        self.assertIn("lost on restart", self.detail())
        await self.choose("Retry local")
        self.assertIn("lost on restart", self.detail())
        self.assertTrue(self.snap()["pending"] and self.snap()["storage_error"])
        self.backend.fail = False
        await self.choose("Retry local")
        self.assertIn("Saved locally", self.detail())
        self.assertNotIn("lost on restart", self.detail())
        self.assertFalse(self.tx or self.snap()["pending"] or self.snap()["storage_error"])
        self.assertEqual(len(self.snap()["blocks"]), 1)

    async def test_unsaved_retry_only_local(self):
        await self.calibrate()
        await self.target("Register spare")
        task = asyncio.create_task(self.apply("idle", loss=True))
        await self.sent()
        self.backend.fail = True
        await self.rx("1f610000013000000301", self.panel)
        await task
        self.assertIn("Local save failed", self.detail())
        self.backend.fail = False
        await self.choose("Retry local")
        self.assertIn("Saved locally", self.detail())
        self.assertEqual(len(self.tx), 1)
        self.assertEqual(self.snap()["records"][0]["state"], "bound")

    async def test_history_must_be_verified_before_takeover(self):
        self.backend.seed({"key_bindings": [{"panel_tid": self.panel, "key_num": 3, "gesture": 1,
                                                "target_type": 48}]})
        await self.restart()
        await self.calibrate()
        await self.gesture()
        self.assertIn("Unverified history", self.detail())
        self.assertNotIn("Register spare gesture", self.buttons().values())
        await self.light(2)
        await self.target("Verify existing", 2)
        await self.apply("original")
        await self.target("Choose new")
        await self.write("013000000301")
        self.assertEqual(self.snap()["records"][-1]["previous"]["source"], "operator")

    async def test_grant_cannot_be_reused_or_retargeted(self):
        await self.calibrate()
        await self.target("Register spare")
        editor = self.flow._editor
        intent = next(a[2] for a in editor.choices.values() if a[0] == "submit")
        grant = ui._SpareGrant(editor, intent)
        self.assertFalse(grant.consume(dict(intent, generation="changed")))
        self.assertFalse(grant.consume(intent))
        grant = ui._SpareGrant(editor, intent)
        self.assertTrue(grant.consume(intent))
        self.assertFalse(grant.consume(intent))
        grant = ui._SpareGrant(editor, intent)
        await self.choose("Back")
        self.assertFalse(grant.consume(intent))
        self.assertFalse(self.tx)

    def assert_filter(self, key, semantic):
        parts = self.detail().split("```")
        self.assertEqual(len(parts), 7)
        self.assertEqual(parts[1].strip(), self.pkg.EVENT_PANEL_BUTTON_PRESS)
        event = json.loads(parts[3])
        self.assertTrue(event == {"entry_id": self.entry.entry_id, "coord_id": self.coord,
                                      "terminal_id": self.panel, "key_num": key, "gesture_semantic": semantic})
        self.assertIs(type(event["key_num"]), int)
        self.assertIn("platform: event", parts[5])
        self.assertTrue(json.loads(parts[5].split("event_data: ")[1]) == event)

    async def test_confirmed_filter_visible_only_after_success_or_verified_reopen(self):
        await self.calibrate()
        await self.target("Register spare")
        self.assertNotIn("event_data:", self.detail())
        await self.write("013000000301", "idle", loss=True)
        self.assert_filter(3, "single")
        await self.restart()
        self.rt.read_only = True
        await self.gesture()
        self.assert_filter(3, "single")
        self.user.id = "another"
        self.assertEqual((await self.flow.async_step_panel_action())["type"], "abort")
        self.user.id = None
        await self.gesture()
        self.assertNotIn("event_data:", self.detail())
        self.assertFalse(self.tx)

    async def test_read_only_press_after_open_without_calibration_or_light(self):
        await self.restart(light=False)
        self.rt.read_only = True
        self.entry.options["read_only"] = True
        await self.rx("816100000300000003", self.panel)
        await self.open()
        await self.choose("Existing HA")
        self.assertNotIn("event_data:", self.detail())
        await self.rx("1f610000013000000303", self.panel)
        await self.choose("Read latest")
        self.assertNotIn("event_data:", self.detail())
        await self.rx("816100000300000003", self.panel)
        await self.choose("Read latest")
        self.assert_filter(3, "triple")
        await self.rx("8161000003000000f0", self.panel)
        await self.choose("Read latest")
        self.assert_filter(3, "long")
        self.assertFalse(self.tx or self.snap()["records"] or self.backend.path.exists())

    async def test_press_filter_reconnect_other_panel_and_gateway_conflict(self):
        await self.discover(self.other, "000506001301030402")
        await self.open()
        await self.choose(next(v for v in self.buttons().values() if " · #1 · " in v))
        await self.choose("Existing HA")
        await self.rx("816100000300000002", self.other)
        await self.choose("Read latest")
        self.assertNotIn("event_data:", self.detail())
        await self.rx("816100000300000002", self.panel)
        self.entries["duplicate"] = self.rt
        await self.choose("Read latest")
        self.assertEqual(self.page["type"], "abort")
        del self.entries["duplicate"]
        await self.open()
        await self.choose(next(v for v in self.buttons().values() if " · #1 · " in v))
        await self.choose("Existing HA")
        self.client._keys.new_session()
        await self.rx("816100000300000002", self.panel)
        self.assertEqual((await self.choose("Read latest"))["type"], "abort")
        self.assertFalse(self.tx)

    async def test_0016_press_filter_uses_logical_key_not_local_index(self):
        await self.discover(self.panel, "000506001601030401")
        await self.open()
        await self.choose("Existing HA")
        for key in (8, 9, 16, 17):
            await self.rx(f"81610000{key:02x}00000001", self.panel)
            await self.choose("Read latest")
            self.assert_filter(key, "single")
        self.assertFalse(self.tx)

    async def test_bridge_requires_both_physical_numbers_and_no_flat_guesses(self):
        await self.discover(self.panel, "000506001601030401")
        for invalid in ({"number": "9"}, {"local_key": "1"}, {"subpanel": "2"},
                        {"subpanel": "25", "local_key": "1"}, {"subpanel": "1", "local_key": "9"}):
            await self.position(**invalid)
            self.assertEqual(self.page["errors"]["base"], "panel_invalid")
        for group, local, number in ((1, 8, 8), (2, 1, 9), (2, 8, 16), (3, 1, 17), (24, 8, 192)):
            await self.position(subpanel=str(group), local_key=str(local))
            self.assertEqual(self.page["step_id"], "panel_review")
            self.assertIn(f"↔ #{number}", self.detail())
            self.assertIn("Read-only mapping", self.detail())
            await self.choose("Back")
        self.assertFalse(self.tx or self.snap()["records"])

    async def test_get_is_non_consuming_does_not_renew_or_skip_authorization(self):
        await self.calibrate()
        await self.target("Register spare")
        deadline = self.flow._editor.deadline
        token = self.token("Apply")
        for _ in range(2):
            self.page = await self.flow.async_step_panel_review()
            self.assertEqual(self.token("Apply"), token)
            self.assertEqual(self.flow._editor.deadline, deadline)
        self.user.is_admin = False
        self.assertEqual((await self.flow.async_step_panel_review())["type"], "abort")
        self.assertFalse(self.tx or self.snap()["records"])

    async def test_recalibration_does_not_revive_old_undo(self):
        await self.known()
        await self.target("Choose new", 3)
        await self.write("01100b000301")
        await self.open()
        await self.choose("Registration")
        await self.choose(next(v for v in self.buttons().values() if v.startswith("Revoke light") and v.endswith("2")))
        await self.apply("revoke")
        await self.light(2)
        await self.restart()
        await self.gesture()
        self.assertFalse(any(v.startswith("Restore") for v in self.buttons().values()))
        self.assertFalse(self.tx)

    async def test_add_light_preserves_original_for_other_channel(self):
        await self.known()
        before = self.snap()["evidence"]["originals"]
        await self.light(4)
        self.assertTrue(self.snap()["evidence"]["originals"] == before)
        await self.open()
        await self.choose("Registration")
        await self.choose(next(v for v in self.buttons().values() if v.startswith("Revoke light") and v.endswith("4")))
        await self.apply("revoke")
        await self.restart()
        self.assertTrue(self.snap()["evidence"]["originals"] == before)
        self.assertFalse(self.tx)

    async def test_return_to_key_and_revoke_source_after_event(self):
        await self.calibrate()
        await self.choose("Return to key")
        await self.choose("Single")
        await self.choose("Register spare")
        await self.choose("Send HA")
        await self.write("013000000301", "idle", loss=True)
        await self.choose("Return to key")
        await self.choose("Single")
        self.assert_filter(3, "single")
        await self.choose("Registration")
        await self.choose(next(v for v in self.buttons().values() if v.endswith(" · #3")))
        await self.apply("revoke")
        self.assertNotIn("Return to key", self.buttons().values())
        await self.calibrate()
        self.assertEqual(len(self.tx), 1)
        await self.restart()
        await self.gesture()
        self.assertNotIn("event_data:", self.detail())
        self.assertIn("Calibration changed", self.detail())
        self.assertIn("Verify existing binding", self.buttons().values())
        self.assertFalse(any(v.startswith(("Unbind", "Choose new", "Restore", "Register spare"))
                             for v in self.buttons().values()))
        self.assertFalse(self.tx)

    async def moved_key(self):
        await self.known()
        await self.calibrate(number="7", position="top")
        await self.gesture(key=7)
        await self.choose("Register spare")
        await self.choose("Send HA")
        await self.write("013000000701", "idle", loss=True)
        await self.target("Choose new", 3)
        await self.write("01100b000301")
        await self.open()
        await self.choose("Registration")
        await self.choose(next(v for v in self.buttons().values() if v.endswith(" · #3")))
        await self.apply("revoke")
        await self.restart()
        await self.calibrate(position="left")
        await self.restart()
        await self.gesture()

    async def test_moved_key_expires_both_values_preserves_neighbor(self):
        await self.moved_key()
        editor = self.flow._editor
        row = editor.model.current(editor.slot)
        self.assertFalse(editor.model.usable(editor.slot, row))
        self.assertFalse(editor.model.usable(editor.slot, row["previous"]))
        self.assertFalse(any(v.startswith(("Unbind", "Choose new", "Restore", "Register spare"))
                             for v in self.buttons().values()))
        await self.choose("Verify existing")
        await self.choose("Send HA")
        self.assertNotIn("event_data:", self.detail())
        await self.choose("Back")
        await self.gesture(key=7)
        self.assert_filter(7, "single")
        self.assertIn("Choose new action", self.buttons().values())
        self.assertFalse(self.tx)

    async def test_moved_key_reverify_then_edit_uses_new_operator_value(self):
        await self.moved_key()
        await self.choose("Verify existing")
        await self.choose("Send HA")
        await self.apply("original")
        self.assertIn("Local evidence saved", self.detail())
        self.assertFalse(self.tx)
        original = self.snap()["evidence"]["originals"][0]
        await self.restart()
        await self.gesture()
        self.assertIn("Operator verified", self.detail())
        self.assertNotIn("event_data:", self.detail())
        await self.target("Choose new", 2)
        await self.write("01100a000301")
        await self.restart()
        await self.gesture()
        editor = self.flow._editor
        row = editor.model.current(editor.slot)
        self.assertTrue(row["previous"] == original)
        self.assertTrue(any(v.startswith("Restore previous") and "Send HA" in v
                            for v in self.buttons().values()))
        self.assertFalse(self.snap()["evidence"]["originals"] or self.tx)

    async def test_history_never_recovers_by_timestamp_or_source(self):
        await self.known()
        await self.target("Choose new")
        await self.write("013000000301")
        await self.gesture()
        editor = self.flow._editor
        row = editor.model.current(editor.slot)
        for value in (row, row["previous"]):
            self.assertTrue(editor.model.usable(editor.slot, value))
            self.assertFalse(editor.model.usable(editor.slot, dict(value, state="history")))
        row["previous"]["state"] = "history"
        editor.action(editor.slot)
        self.assertFalse(any(action[:2] == ["change", "restore"] for action in editor.choices.values()))
        row["state"] = "history"
        self.assertFalse(editor.filter_text(editor.slot))

    async def test_recalibrated_unbound_is_history_not_spare_or_restorable(self):
        await self.known()
        await self.gesture()
        await self.choose("Unbind")
        await self.write("023000000301")
        await self.open()
        await self.choose("Registration")
        await self.choose(next(v for v in self.buttons().values() if v.endswith(" · #3")))
        await self.apply("revoke")
        await self.calibrate()
        await self.restart()
        await self.gesture()
        editor = self.flow._editor
        row = editor.model.current(editor.slot)
        self.assertEqual(row["state"], "history")
        self.assertIsNone(row["binding"])
        self.assertFalse(editor.model.usable(editor.slot, row))
        self.assertFalse(editor.model.usable(editor.slot, row["previous"]))
        self.assertIn("Verify existing binding", self.buttons().values())
        self.assertFalse(any(v.startswith(("Unbind", "Choose new", "Restore", "Register spare"))
                             for v in self.buttons().values()))
        self.assertFalse(self.tx)

    async def conflict(self):
        await self.known()
        await self.rx("1f610000023000000301", self.panel)
        await self.client._keys.flush()
        self.assertEqual(len(self.snap()["blocks"]), 1)

    async def recovery_preview(self, light=False):
        await self.gesture()
        self.assertFalse(any(v.startswith(("Register spare", "Unbind", "Choose new", "Restore", "Verify existing"))
                             for v in self.buttons().values()))
        await self.choose("Independently verify")
        self.assertFalse(any(v.startswith("Verify ordinary") for v in self.buttons().values()))
        self.assertFalse(any(v.endswith("output 1") for v in self.buttons().values()))
        if light:
            await self.choose(next(v for v in self.buttons().values() if v.endswith("output 3")))
            await self.choose("Evidence · Reliable")
        else:
            await self.choose("Send HA")
            await self.choose("Evidence · Current")
        for phrase in ("Key 3", "Single", "output 2", "Conflicting report", "Previous undo history",
                       "No gateway change", "output 3" if light else "HA event"):
            self.assertIn(phrase, self.detail())
        self.assertNotIn("idle", self.page["data_schema"])

    async def double_original_preview(self):
        await self.conflict()
        await self.restart()
        await self.gesture("Double")
        await self.choose("Verify existing")
        await self.choose("Send HA")
        self.assertIn("original", self.page["data_schema"])

    async def test_isolated_repeat_preserves_double_preview_and_direct_edit(self):
        await self.double_original_preview()
        before = self.snap()
        await self.rx("1f610000023000000301", self.panel)
        await self.apply("original")
        self.assertIn("Local evidence saved", self.detail())
        self.assertEqual([r["slot"]["gesture"] for r in self.snap()["evidence"]["originals"]], [1, 2])
        self.assertEqual(self.snap()["blocks"], before["blocks"])
        self.assertFalse(self.tx)

        # Start after a previous duplicate, then repeat during direct review.
        await self.rx("1f610000023000000301", self.panel)
        await self.gesture("Double")
        await self.choose("Choose new")
        await self.choose(next(v for v in self.buttons().values() if v.endswith("output 3")))
        await self.rx("1f610000023000000301", self.panel)
        await self.write("01100b000302")
        await self.restart()
        self.assertEqual(self.snap()["blocks"], before["blocks"])
        self.assertEqual(self.snap()["records"][-1]["slot"]["gesture"], 2)

    async def test_isolated_repeat_still_invalidates_same_slot_recovery(self):
        await self.conflict()
        await self.restart()
        await self.recovery_preview()
        before = self.backend.path.read_bytes()
        await self.rx("1f610000023000000301", self.panel)
        result = await self.apply("recovery", retire=True)
        self.assertEqual(result["reason"], "panel_changed")
        self.assertEqual(self.backend.path.read_bytes(), before)
        self.assertFalse(self.tx)

    async def test_isolated_distinct_echo_still_invalidates_double_preview(self):
        await self.double_original_preview()
        before = self.backend.path.read_bytes()
        await self.rx("1f610000013000000301", self.panel)
        await self.rx("1f610000023000000301", self.panel)
        self.assertEqual((await self.apply("original"))["reason"], "panel_changed")
        self.assertEqual(self.backend.path.read_bytes(), before)
        self.assertFalse(self.tx)

    async def test_recovery_local_only_proof_and_separate_preview(self):
        await self.conflict()
        await self.recovery_preview(light=True)
        client = self.client
        editor = self.flow._editor
        with patch.object(client, "async_recover_panel_slot", wraps=client.async_recover_panel_slot) as recover:
            versions = editor.model.versions
            await self.apply("recovery", retire=True)
            recover.assert_awaited_once_with(
                editor.slot, ui.target_for((ui.PANEL_TARGET_SWITCH, self.tid, 3)),
                **versions, proof="readback", authorize=editor.valid)
        self.assertIn("Verified locally", self.detail())
        self.assertFalse(any(v.startswith("Continue") for v in self.buttons().values()))
        self.assertFalse(self.tx or self.snap()["blocks"])
        await self.choose("Return to key")
        await self.choose("Single")
        self.assertIn("Operator verified", self.detail())
        self.assertIn("output 3", self.detail())
        self.assertFalse(any(v.startswith(("Restore", "Register spare")) for v in self.buttons().values()))
        await self.choose("Choose new")
        await self.choose("Send HA")
        self.assertIn("current", self.page["data_schema"])
        self.assertFalse(self.tx)

    async def test_retired_unbind_and_unbound_undo_are_hidden(self):
        await self.conflict()
        await self.recovery_preview()
        await self.apply("recovery", retire=True)
        await self.restart()
        await self.gesture()
        self.assertNotIn("Unbind this gesture", self.buttons().values())
        self.assertIn("Cannot unbind", self.detail())
        await self.choose("Choose new")
        await self.choose("Send HA")
        self.assertIn("Unchanged", self.detail())
        await self.target("Choose new", 3)
        await self.write("01100b000301")
        await self.restart()
        await self.gesture()
        self.assertTrue(any(v.startswith("Restore previous") for v in self.buttons().values()))

        # Older snapshots could already have left an unrepeatable unbound state.
        snap = self.snap()
        current = snap["records"][-1]
        prior = current["previous"]
        current["previous"] = dict(prior, source="gateway", state="unbound", binding=None)
        with patch.object(self.client, "panel_snapshot", return_value=snap):
            await self.gesture()
            self.assertFalse(any(v.startswith("Restore") for v in self.buttons().values()))
            self.assertIn("Cannot restore", self.detail())
            current.update(state="unbound", binding=None, previous=prior)
            await self.gesture()
            self.assertIn("cannot be written back", self.detail())
            self.assertFalse(any(v.startswith(("Choose new", "Unbind", "Restore")) for v in self.buttons().values()))
            await self.choose("Keep current")
            self.assertIn("Unchanged", self.detail())
        self.assertFalse(self.tx)

    async def test_retired_current_can_be_verified_and_kept_but_not_replaced(self):
        await self.known()
        await self.rx("1f610000013000000301", self.panel)
        await self.client._keys.flush()
        await self.recovery_preview()
        await self.apply("recovery", retire=True)
        self.assertIn("Verified locally", self.detail())
        await self.restart()
        await self.gesture()
        self.assertIn("cannot be written back", self.detail())
        self.assertFalse(any(v.startswith(("Choose new", "Unbind", "Restore")) for v in self.buttons().values()))
        await self.choose("Keep current")
        self.assertIn("Unchanged", self.detail())
        await self.gesture("Double")
        await self.choose("Register spare")
        await self.choose("Send HA")
        self.assertIn("idle", self.page["data_schema"])
        self.assertFalse(self.tx)

        before = self.saved_state()
        await self.direct(3, number="3")
        self.assertEqual(self.page["step_id"], "panel_action")
        self.assertIn("Keep current setting", self.buttons().values())
        self.panel_registry(self.panel)
        await self.shortcut("device-1")
        await self.choose(self.flow._editor.target((ui.PANEL_TARGET_SWITCH, self.tid, 3)), number="3", gesture="1")
        self.assertEqual(self.page["step_id"], "panel_result")
        self.assertIn("indistinguishable", self.detail())
        self.assertEqual(list(self.buttons().values()), ["Done"])
        self.assertEqual(self.saved_state(), before)

    async def test_retired_light_refused_before_review_other_target_allowed(self):
        await self.known()
        await self.rx("1f61000001100b000301", self.panel)
        await self.client._keys.flush()
        await self.recovery_preview()
        await self.apply("recovery", retire=True)
        await self.restart()
        await self.target("Choose new", 3)
        self.assertIn("indistinguishable", self.detail())
        self.assertNotEqual(self.page["step_id"], "panel_review")
        self.assertNotIn("confirm", self.page["data_schema"])
        await self.target("Choose new", 2)
        self.assertIn("current", self.page["data_schema"])
        self.assertFalse(self.tx)

    async def test_recovery_requires_exact_scope_admin_and_both_checks(self):
        await self.conflict()
        before = self.snap()["blocks"]
        self.rt.read_only = True
        await self.gesture()
        self.assertFalse(any(v.startswith("Independently") for v in self.buttons().values()))
        self.rt.read_only = False
        with patch.object(self.client, "async_recover_panel_slot") as recover:
            await self.recovery_preview()
            await self.apply("recovery")
            self.assertIn("Cancelled", self.detail())
            await self.recovery_preview()
            self.user.is_admin = False
            self.assertEqual((await self.apply("recovery", retire=True))["reason"], "panel_changed")
            self.user.is_admin = True
            await self.recovery_preview()
            self.flow._editor.deadline = 0
            self.assertEqual((await self.apply("recovery", retire=True))["reason"], "panel_changed")
            await self.recovery_preview()
            await self.rx("1f610000023000000301", self.panel)
            self.assertEqual((await self.apply("recovery", retire=True))["reason"], "panel_changed")
            recover.assert_not_awaited()
            for error in (ValueError, OSError):
                await self.recovery_preview()
                recover.side_effect = error
                await self.apply("recovery", retire=True)
                self.assertIn("Do not resend", self.detail())
                self.assertEqual(recover.await_args.kwargs["proof"], "installation")
                self.assertEqual(recover.await_args.args[1], ui.target_for(ui.EVENT))
                self.assertEqual(list(self.buttons().values()), ["Refresh", "Done"])
            await self.recovery_preview()
            self.client._keys.new_session()
            self.assertEqual((await self.apply("recovery", retire=True))["reason"], "panel_changed")
            self.assertEqual(recover.await_count, 2)
        self.assertEqual(self.snap()["blocks"], before)
        self.assertFalse(self.tx)

    async def test_recovery_no_global_or_ambiguous_scope_and_no_spare(self):
        await self.conflict()
        snap = self.snap()
        block, = snap["blocks"]
        for extra in (dict(block, slot=None), block):
            with patch.object(self.client, "panel_snapshot", return_value=dict(snap, blocks=[block, extra])):
                await self.gesture()
                self.assertFalse(any(v.startswith(("Independently", "Register spare", "Choose new"))
                                     for v in self.buttons().values()))
        await self.recovery_preview()
        await self.apply("recovery", retire=True)
        self.assertIn("Verified locally", self.detail())
        self.assertEqual(self.snap()["records"][0]["recovery"]["proof"], "installation")
        await self.restart()
        await self.gesture()
        self.assertIn("Operator verified", self.detail())
        self.assertNotIn("event_data:", self.detail())
        self.assertFalse(self.tx or self.snap()["blocks"])

    async def test_lost_ack_reopen_shows_unbind_and_first_spare(self):
        await self.calibrate()
        await self.target("Register spare")
        await self.write("013000000301", "idle", loss=True)
        for name, action in (("Single", "Unbind"), ("Double", "Bind HA event")):
            await self.gesture(name)
            if name == "Single":
                await self.choose("Unbind")
                task = asyncio.create_task(self.apply("current"))
            else:
                await self.choose("Register spare")
                await self.choose("Send HA")
                task = asyncio.create_task(self.apply("idle", loss=True))
            await self.sent()
            self.client._keys.disconnect()
            await task
            self.assertIn("Unknown outcome", self.detail())
            await self.restart()
            await self.gesture(name)
            self.assertIn(action + " · Unknown outcome", self.detail())
            self.assertIn("Do not resend", self.detail())
            self.assertNotIn("event_data:", self.detail())
            self.assertFalse(any(v.startswith(("Unbind", "Choose new", "Restore", "Register spare", "Verify"))
                                 for v in self.buttons().values()))
            self.assertFalse(self.tx)

    async def test_conflicting_report_does_not_look_like_a_timeout(self):
        await self.calibrate()
        await self.target("Register spare")
        await self.write("013000000301", "idle", loss=True)
        await self.rx("1f610000023000000301", self.panel)
        await self.client._keys.flush()
        await self.restart()
        await self.gesture()
        self.assertIn("Conflicting report", self.detail())
        self.assertNotIn("Unknown outcome", self.detail())
        self.assertNotIn("event_data:", self.detail())
        self.assertFalse(self.tx)
