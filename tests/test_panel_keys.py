"""Synthetic 5A frames through the real panel codec, no network or HA instance."""

import unittest
from copy import deepcopy

import test_thinkhome_p9s  # noqa: F401  Install the existing HA stubs.

from custom_components.thinkhome_p9s import const as c
from custom_components.thinkhome_p9s import panel_keys as keys
from custom_components.thinkhome_p9s import protocol as p

PANEL = "A1" * 8
LIGHT = "B2" * 8
HOST = "C3" * 8
GESTURES = (1, 2, 3, 4, 240)


def ordinary(key=3, **changes):
    row = {
        "key_num": key,
        "subpanel": 0,
        "position": f"position-{key}",
        "page": "main",
        "kind": "ordinary",
        "reserved_reason": "",
        "basis": "record",
        "gestures": list(GESTURES),
    }
    row.update(changes)
    return row


class TestPanelCapabilities(unittest.TestCase):
    def setUp(self):
        self.term = c.DiscoveredTerminal(PANEL, c.HW_TYPE_K8PRO, "1.3.4", 1)
        self.ev = {
            "hw_type": self.term.hw_type,
            "model": self.term.model,
            "fw_version": self.term.fw_version,
            "physical_num": 1,
            "gateway_fw_version": "1.2.3",
            "rule_version": keys.RULE_VERSION,
            "layout": {"name": "sparse", "orientation": "front"},
            "keys": [ordinary(8, gestures=[240]), ordinary(3)],
        }

    def test_sparse_calibration_and_no_implicit_writes(self):
        self.assertFalse(keys.capabilities(self.term)["writable"])
        before = deepcopy(self.ev)
        caps = keys.capabilities(self.term, self.ev)
        self.assertEqual(caps["verified_keys"], [3, 8])
        self.assertEqual(set(caps["writable"]), {(3, g) for g in GESTURES} | {(8, 240)})
        self.assertEqual(caps["writable"][3, 1], {0x10, 0x30, 0x60})
        self.assertEqual(self.ev, before)
        self.ev["keys"].clear()
        self.assertEqual(caps["verified_keys"], [3, 8])
        self.assertFalse(keys.capabilities(self.term, self.ev)["writable"])

    def test_identity_version_and_revocation(self):
        for name, value in (
            ("hw_type", 7),
            ("model", "other"),
            ("fw_version", "1.3.5"),
            ("physical_num", True),
            ("physical_num", 2),
            ("rule_version", 0),
            ("gateway_fw_version", ""),
            ("revoked", True),
            ("layout", {}),
            ("layout", {"name": "main", "orientation": " "}),
        ):
            with self.subTest(field=name, value=value):
                self.assertFalse(keys.capabilities(self.term, {**self.ev, name: value})["writable"])
        for field in self.ev:
            changed = self.ev.copy()
            del changed[field]
            self.assertFalse(keys.capabilities(self.term, changed)["writable"])

    def test_page_intersection_reserved_and_invalid_do_not_unlock(self):
        for row in (
            ordinary(page="climate", kind="reserved", reserved_reason="mode", gestures=[]),
            ordinary(page="other", basis=""),
            ordinary(page=""),
            ordinary(page="other", revoked=True),
            ordinary(page="other", gestures=[True]),
            ordinary(page="other", gestures=[0xFD]),
            ordinary(page="other", subpanel=1),
            ordinary(page="other", reserved_reason="navigation"),
            ordinary(page="other", kind="special"),
            ordinary(position="other"),
            ordinary(page="other", position="other"),
        ):
            with self.subTest(row=row):
                for order in ([ordinary(), row], [row, ordinary()]):
                    caps = keys.capabilities(self.term, dict(self.ev, keys=[ordinary(7)] + order))
                    self.assertEqual(set(caps["writable"]), {(7, g) for g in GESTURES})
        self.ev["keys"].append(ordinary(page="other", gestures=[3, 4]))
        self.assertEqual(set(keys.capabilities(self.term, self.ev)["writable"]), {(8, 240), (3, 3), (3, 4)})

    def test_conflicting_position_blocks_both(self):
        self.ev["keys"].append(ordinary(4, position=" POSITION-3 "))
        self.assertEqual(set(keys.capabilities(self.term, self.ev)["writable"]), {(8, 240)})

    def test_model_boundaries_and_subpanel_roundtrip(self):
        for hw, limit in ((0x13, 10), (7, 8), (0x16, 192), (0x57, 0), (None, 0)):
            self.term.hw_type = hw
            caps = keys.capabilities(self.term, self.ev if hw != 0x13 else None)
            self.assertEqual(caps["max_key"], limit)
            self.assertFalse(caps["writable"])
        for panel in range(1, 25):
            for local in range(1, 9):
                logical = keys.logical_key(panel, local)
                self.assertEqual(logical, (panel - 1) * 8 + local)
                self.assertEqual(keys.subpanel_key(logical), (panel, local))
        for pair in ((0, 8), (1, 0), (1, 9), (25, 1), (True, 1), (None, 2)):
            with self.assertRaises(ValueError):
                keys.logical_key(*pair)
        for bad in (0, True, 193):
            with self.assertRaises(ValueError):
                keys.subpanel_key(bad)

    def test_recognized_read_only_inputs_and_subpanel_identity(self):
        for hw, key, panel in ((7, 8, 0), (0x16, 9, 2), (0x16, 192, 24)):
            self.term.hw_type = hw
            evidence = dict(self.ev, hw_type=hw, model=self.term.model, keys=[ordinary(key, subpanel=panel)])
            caps = keys.capabilities(self.term, evidence)
            self.assertEqual(caps["verified_keys"], [key])
            self.assertFalse(caps["writable"])
            evidence["keys"][0]["subpanel"] += 1
            self.assertFalse(keys.capabilities(self.term, evidence)["verified_keys"])

    def test_target_roundtrip_ambiguity_and_invalid_channels(self):
        terminals = {LIGHT: c.DiscoveredTerminal(LIGHT, c.HW_TYPE_P8C, physical_num=1)}
        target = {"target_tid": LIGHT.lower(), "target_channel": 3}
        for fields in (target, {"global_ch": 11}, dict(target, global_ch=11)):
            self.assertEqual(p.resolve_target(terminals, fields), (LIGHT, 3, 11))
        for fields in (
            {"global_ch": 8},
            {"global_ch": 11.0},
            dict(target, global_ch=12),
            dict(target, target_channel=True),
            dict(target, target_channel=9),
            dict(target, target_type=0x30),
            {"target_tid": PANEL, "target_channel": 1},
        ):
            with self.assertRaises(ValueError):
                p.resolve_target(terminals, fields)
        state = p.P9SStateStore(discovered_terminals=terminals)
        self.assertEqual(state.resolve_target_from_global_ch(11), (LIGHT, 3))
        terminals[PANEL] = c.DiscoveredTerminal(PANEL, c.HW_TYPE_RELAY_8CH_A, physical_num=1)
        self.assertIsNone(state.resolve_target_from_global_ch(11))
        for fields in (target, {"global_ch": 11}):
            with self.assertRaises(ValueError):
                p.resolve_target(terminals, fields)
        self.assertIsNotNone(p.terminal_to_global_ch(7, 1, 3))
        self.assertIsNone(p.terminal_to_global_ch(7, 1, 4))


class TestPanelReports(unittest.TestCase):
    def setUp(self):
        self.state = p.P9SStateStore()
        self.term = self.state._ensure_discovered(PANEL)
        self.term.hw_type = c.HW_TYPE_K8PRO
        self.state._ensure_discovered(HOST).hw_type = c.HW_TYPE_P9S

    def rx(self, suffix, tid=PANEL):
        raw = p.build_5a(0, 0x90, bytes.fromhex(tid + "FFFE01" + suffix))
        return self.state.apply_frame(p.StreamParser5A().feed(raw)[0])

    def test_all_slots_both_press_lengths_and_legacy_names(self):
        old = ("single", "double", "long", "quad", "release")
        new = ("single", "double", "triple", "quad", "long")
        for key in range(1, 11):
            for g, legacy, semantic in zip(GESTURES, old, new):
                wire = f"{key:02X}{g:02X}"
                (ack,) = self.rx("1F61000001300000" + wire)
                self.assertEqual(keys.match(ack, ack.copy()), "match")
                for end in ("", "00"):
                    (press,) = self.rx(f"81610000{key:02X}000000{g:02X}" + end)
                    self.assertEqual(press["type"], "panel_button_press")
                    self.assertEqual((press["key_num"], press["gesture"]), (key, g))
                    self.assertEqual((press["gesture_name"], press["gesture_semantic"]), (legacy, semantic))
                    self.assertEqual(self.state.last_panel_button_event, press)
                (unbind,) = self.rx("1F61000002300000" + wire)
                self.assertEqual(keys.match(unbind, unbind.copy()), "match")
                self.assertFalse(self.state.panel_key_bindings)

    def test_legacy_wire_names_and_strict_encoders(self):
        for name, value in (("long", 3), ("长按", 3), ("release", 240), ("释放", 240)):
            gesture = c.NAME_TO_PANEL_GESTURE[name]
            self.assertEqual(p.build_cmd10_panel_key_bind(0, PANEL, 48, 0, 0, 1, gesture)[27], value)
            self.assertEqual(p.build_cmd10_panel_key_unbind(0, PANEL, 1, gesture)[27], value)
        for key, gesture in ((True, 1), (1, True), (11, 1), (1, 0xFD), (1, 1.5), (0, 1)):
            with self.assertRaises(ValueError):
                p.build_cmd10_panel_key_bind(0, PANEL, 48, 0, 0, key, gesture)
            with self.assertRaises(ValueError):
                p.build_cmd10_panel_key_unbind(0, PANEL, key, gesture)
        for arg in (-1, 256, True):
            with self.assertRaises(ValueError):
                p.build_cmd10_panel_key_bind(0, PANEL, 16, arg, 0, 1)

    def test_malformed_and_unrelated_frames_never_press_or_leak(self):
        (saved,) = self.rx("816100000100000001")
        for suffix in (
            "116100000200000001",
            "216100000200000001",
            "1F610000033000000201",
            "816100030200000001",
            "816100010200000001",
            "816100000000000001",
            "8161000002000001",
            "816100000200010001",
            "8161000002000000FD",
            "816100000200000005",
            "81610000020000000101",
            "8161000002000000010000",
            "1F6100010501",
            "1F61000001300000010100",
            "1F6100000130000001",
        ):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.rx(suffix), [])
        (led,) = self.rx("1F610003020100000000000001")
        self.assertEqual(led["type"], "panel_key_led")
        self.assertFalse(self.state.cmd90_samples)
        self.assertFalse(self.state.recent_frames)
        self.assertFalse(self.state.raw_devices)
        self.rx("816200000200000001")
        self.assertEqual(self.state.last_panel_button_event, saved)

    def test_bind_then_press_does_not_mutate_learning_or_cache(self):
        prior = p.PanelKeyBinding(PANEL, 3, 1, 16, 11, 0, LIGHT, 3, "fixture")
        self.state.panel_key_bindings[prior.panel_tid, 3, 1] = prior
        self.state.panel_learning_active = True
        self.state.panel_learning_target = {"label": "fixture"}
        (ack,) = self.rx("1F610000013000000301")
        self.assertNotIn("learned", ack)
        self.assertIsNone(self.state.last_panel_button_event)
        (press,) = self.rx("816100000300000001")
        self.assertEqual(press["type"], "panel_button_press")
        (unbind,) = self.rx("1F610000023000000301")
        (cancel,) = self.rx("1F610000043000000000", HOST)
        for ev in (unbind, cancel):
            self.assertEqual(keys.match(ev, ev), "match")
            self.assertEqual(keys.match(ev, dict(ev, target_arg1=1)), "ignore")
        self.assertTrue(self.state.panel_learning_active)
        self.assertEqual(self.state.panel_learning_target, {"label": "fixture"})
        self.assertEqual(self.state.panel_key_bindings, {(PANEL, 3, 1): prior})

    def test_compare_all_fields_and_lossy_echo(self):
        (ack,) = self.rx("1F61000001100B000301")
        for field, other in {
            "tid": HOST,
            "hw_type": 7,
            "retain": 1,
            "subpanel": 1,
            "panel_id": "other",
            "panel_num": 1,
            "key_num": 1,
            "gesture": 2,
            "op": 2,
            "target_type": 48,
            "target_arg1": 12,
            "target_arg2": 3,
            "route": 2,
            "type": "panel_key_learn",
        }.items():
            with self.subTest(field=field):
                self.assertEqual(keys.match(ack, dict(ack, **{field: other})), "ignore")
                partial = ack.copy()
                del partial[field]
                self.assertEqual(keys.match(ack, partial), "ignore")
        self.assertEqual(keys.match(ack, dict(ack, gesture=True)), "ignore")
        (curtain,) = self.rx("1F610000012000030301")
        self.assertEqual(keys.match(dict(curtain, target_arg1=1), curtain), "ambiguous")
        self.assertEqual(keys.match(dict(curtain, target_arg2=1), curtain), "ignore")

    def test_status_cancel_and_extended_frames_cannot_impersonate_wired_ack(self):
        for suffix in ("1F610000043000000101", "1F6100010130000003010000000001",
                       "1F6100020130000003010000000100", "1F610003020200000000000001"):
            self.assertFalse(self.rx(suffix))
        (extended,) = self.rx("1F6100010130000003010000000101")
        self.assertEqual(keys.match(extended, extended), "ignore")
        (wrong_host,) = self.rx("1F610000043000000000")
        self.assertEqual(keys.match(wrong_host, wrong_host), "ignore")
        (wrong_category,) = self.rx("1F610000021000000301")
        self.assertEqual(keys.match(wrong_category, wrong_category), "ignore")
        self.assertIsNone(self.state.last_panel_button_event)
        self.assertFalse(self.state.panel_key_leds)

    def test_source_limits_and_extended_identity(self):
        for hw, last in ((0x13, 10), (7, 8), (0x16, 192)):
            self.term.hw_type = hw
            for key in (0, last, last + 1):
                bind = self.rx(f"1F61000001300000{key:02X}01")
                press = self.rx(f"81610000{key:02X}00000001")
                self.assertEqual(len(bind), int(key == last))
                self.assertEqual(len(press), int(key == last))
        for key in (1, 8, 9, 11, 16, 17, 192):
            (ev,) = self.rx(f"81610000{key:02X}00000001")
            self.assertEqual((ev["subpanel"], ev["local_key"]), keys.subpanel_key(key))
        for retain in (1, 2):
            prefix = f"1F6100{retain:02X}01300000B501"
            self.assertFalse(self.rx(prefix))
            (first,) = self.rx(prefix + "0000000101")
            (second,) = self.rx(prefix + "0000000201")
            self.assertEqual(first["subpanel"], 0)
            self.assertEqual((first["key_num"], first["panel_num"]), (181, 1))
            self.assertNotEqual(first["panel_id"], second["panel_id"])
            self.assertEqual(keys.match(first, second), "ignore")
        self.term.hw_type = None
        (press,) = self.rx("816100000300000003")
        self.assertIsNone(press["hw_type"])
        (ack,) = self.rx("1F610000013000000301")
        self.assertEqual(keys.match(ack, ack), "ignore")
