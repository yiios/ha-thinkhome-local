"""Offline, synthetic per-position evidence through the production key model and codec."""

import unittest
from copy import deepcopy

import test_thinkhome_p9s  # noqa: F401  Existing HA stubs.

from custom_components.thinkhome_p9s import panel_keys as keys
from custom_components.thinkhome_p9s import protocol
from custom_components.thinkhome_p9s.const import DiscoveredTerminal


def position(key, group=0, **changes):
    row = {
        "key_num": key,
        "subpanel": group,
        "page": "Main",
        "position": f"P{key}",
        "kind": "ordinary",
        "basis": "record",
        "reserved_reason": "",
        "gestures": [1, 2],
    }
    return {**row, **changes}


def source(*rows, hw=0x13, phy=1):
    term = DiscoveredTerminal("A1" * 8, hw, "1.3.4", phy)
    item = {
        "hw_type": hw,
        "physical_num": phy,
        "fw_version": term.fw_version,
        "model": term.model,
        "gateway_fw_version": "1.2.3",
        "rule_version": 1,
        "layout": {"name": "Sparse", "orientation": "front"},
        "keys": list(rows),
    }
    return term, item


class TestPanelLayout(unittest.TestCase):
    def test_terminal_bounds_and_missing_identity(self):
        for hw, maximum in ((0x13, 8), (7, 24), (0x16, 1)):
            row = position(1, int(hw == 0x16))
            for phy in (None, False, True, -1, 0, 1.0, "1", 1, maximum, maximum + 1, 255):
                term, item = source(row, hw=hw, phy=phy)
                valid = type(phy) is int and 1 <= phy <= maximum
                self.assertEqual(keys.valid_panel_terminal(term), valid)
                self.assertEqual(keys.valid_calibration(term, item), valid)
                self.assertEqual(keys.capabilities(term, item)["verified_keys"], [1] if valid else [])
        for hw in (None, 0x57, 0x99, 0x0B, 19.0, True):
            self.assertFalse(keys.valid_calibration(*source(position(1), hw=hw)))
        term, item = source(position(1))
        for value in ("", " ", "unknown", "1.0", "1.1.256", True):
            self.assertFalse(keys.valid_calibration(term, dict(item, gateway_fw_version=value)))
        for field in ("model", "layout", "fw_version", "physical_num", "gateway_fw_version", "rule_version"):
            bad = item.copy()
            del bad[field]
            self.assertFalse(keys.valid_calibration(term, bad))

    def test_sparse_reversed_positions_in_separate_groups(self):
        for count in (2, 4, 6, 8):
            local = (8, 2, 6, 4, 7, 1, 5, 3)[:count]
            rows = [position(n + 8, 2, position=f"P{i}", local_key=n) for i, n in enumerate(local)]
            term, item = source(*rows, position(17, 3, position="P0"), hw=0x16)
            before = deepcopy(item)
            self.assertTrue(keys.valid_calibration(term, item))
            caps = keys.capabilities(term, item)
            self.assertEqual(caps["verified_keys"], sorted([8 + n for n in local] + [17]))
            self.assertFalse(caps["writable"])
            self.assertEqual(item, before)

    def test_subpanel_boundaries_and_ambiguous_components(self):
        vectors = ((8, 1, 8), (9, 2, 1), (11, 2, 3), (16, 2, 8), (17, 3, 1), (192, 24, 8))
        for key, panel, local in vectors:
            row = position(key, panel, local_key=local)
            self.assertTrue(keys.valid_calibration(*source(row, hw=0x16)))
            for field, value in (
                ("subpanel", 0),
                ("subpanel", 25),
                ("subpanel", True),
                ("local_key", 0),
                ("local_key", 9),
                ("local_key", True),
                ("local_key", 1 if local != 1 else 8),
                ("key_num", 193),
            ):
                self.assertFalse(keys.valid_calibration(*source(dict(row, **{field: value}), hw=0x16)))
        self.assertFalse(keys.valid_calibration(*source(position(11), hw=0x16)))
        self.assertFalse(keys.valid_calibration(*source(position(11, 1), hw=0x16)))
        # Even a full synthetic installation yields no write capability.
        rows = [position(k, 1 + (k - 1) // 8, local_key=1 + (k - 1) % 8) for k in range(1, 193)]
        term, item = source(*rows, hw=0x16)
        self.assertTrue(keys.valid_calibration(term, item))
        self.assertEqual(keys.capabilities(term, item)["verified_keys"], list(range(1, 193)))
        self.assertFalse(keys.capabilities(term, item)["writable"])

    def test_switch_inputs_are_not_loads_and_overlap_is_quarantined(self):
        for phy in range(1, 25):
            term, item = source(position(1), position(8), hw=7, phy=phy)
            self.assertTrue(keys.valid_calibration(term, item))
            caps = keys.capabilities(term, item)
            self.assertEqual(caps["verified_keys"], [1, 8])
            self.assertFalse(caps["writable"])
            self.assertEqual(caps["reason"] == "overlapping_slots", 4 <= phy <= 11)
            self.assertIsNone(protocol.terminal_to_global_ch(7, phy, 8))
            self.assertFalse(keys.valid_calibration(term, dict(item, keys=[position(9)])))

    def test_mixed_addresses_invalid_basis_and_bad_rows(self):
        for changes in (
            {"panel_num": 1},
            {"panel_id": "01"},
            {"retain": 1},
            {"local_key": 3},
            {"subpanel": 1},
            {"global_ch": 11},
            {"target_channel": 1},
            {"hw_type": 7},
            {"basis": "unknown"},
            {"basis": " "},
            {"basis": "guessed"},
            {"basis": []},
            {"gestures": [1, 1]},
            {"gestures": [True]},
            {"gestures": [0xFD]},
            {"gestures": []},
            {"position": "\u200b"},
            {"page": "x" * 49},
            {"reserved_reason": "mode"},
            {"kind": "reserved", "reserved_reason": " "},
            {"revoked": True},
        ):
            term, item = source(position(3, **changes), position(8))
            self.assertFalse(keys.valid_calibration(term, item), changes)
            self.assertEqual(keys.capabilities(term, item)["verified_keys"], [8], changes)
        for bad in (None, {}, position(True), position("3"), position(3.0), position([])):
            term, item = source(position(3), bad)
            self.assertFalse(keys.valid_calibration(term, item))
            self.assertFalse(keys.capabilities(term, item)["writable"])
        for key in (0, 11):
            self.assertFalse(keys.valid_calibration(*source(position(3), position(key))))
        term, item = source(position(3))
        for extra in ({"panel_id": "01"}, {"channels": [1]}, {"layout": dict(item["layout"], retain=1)}):
            self.assertFalse(keys.valid_calibration(term, dict(item, **extra)))

    def test_cross_page_conflicts_are_symmetric_and_local(self):
        main = position(3, position="Top Left")
        for conflict in (
            position(3, page="ＭＡＩＮ", position="top left"),
            position(3, page="B", position="Elsewhere"),
            position(4, page="B", position="TOP  LEFT"),
            position(4, page="Main", position="ＴＯＰ　ＬＥＦＴ", basis="unknown"),
            position(4, page="B", position="Top Left", kind="reserved", reserved_reason="mode"),
        ):
            for rows in ((main, conflict), (conflict, main)):
                term, item = source(*rows, position(7))
                self.assertFalse(keys.valid_calibration(term, item))
                self.assertEqual(set(keys.capabilities(term, item)["writable"]), {(7, 1), (7, 2)})

    def test_out_of_range_claim_blocks_only_the_same_physical_position(self):
        for hw, panel, valid, overflow in ((0x13, 0, 3, 11), (7, 0, 3, 9), (0x16, 2, 11, 193)):
            main = position(valid, panel, position="right")
            neighbor = position(8, 1 if panel else 0, position="right" if panel else "other")
            for number in (-1, 0, overflow):
                bad = position(number, panel, page="mode", position=" ＲＩＧＨＴ ",
                               kind="reserved", reserved_reason="mode", gestures=[])
                for rows in ((bad, main, neighbor), (main, neighbor, bad)):
                    term, item = source(*rows, hw=hw)
                    self.assertFalse(keys.valid_calibration(term, item))
                    caps = keys.capabilities(term, item)
                    self.assertEqual(caps["reason"], "invalid_layout")
                    self.assertEqual(caps["verified_keys"], [8])
                    self.assertEqual(set(caps["writable"]), {(8, 1), (8, 2)} if hw == 0x13 else set())

    def test_special_use_and_gesture_intersection(self):
        for page in ("温控", "风速页", "模式切换", "翻页", "导航", "Climate", "Fan speed", "Mode"):
            self.assertFalse(keys.valid_calibration(*source(position(3, page=page, gestures=[240]))))
        self.assertFalse(keys.valid_calibration(*source(position(3, position="导航键"))))
        main = position(3, gestures=[1, 2, 240], basis="installation")
        secondary = position(3, page="B", gestures=[2, 3], basis="passive")
        term, item = source(main, secondary)
        self.assertTrue(keys.valid_calibration(term, item))
        self.assertEqual(keys.capabilities(term, item)["writable"], {(3, 2): {0x10, 0x30, 0x60}})
        reserved = position(3, page="风速", kind="reserved", reserved_reason="空调", gestures=[240])
        for rows in ((reserved, main), (main, reserved), (main, dict(secondary, gestures=[3]))):
            term, item = source(*rows)
            self.assertTrue(keys.valid_calibration(term, item))
            self.assertEqual(keys.capabilities(term, item)["verified_keys"], [3])
            self.assertFalse(keys.capabilities(term, item)["writable"])

    def test_unknown_or_read_only_echo_never_confirms_even_if_repeated(self):
        for hw, wire in (
            (None, "013000000101"),
            (0x16, "013000000B01"),
            (7, "013000000801"),
            (0x13, "017000000101"),
            (0x13, "014001000101"),
            (0x13, "016000000101"),
            (0x13, "016040000101"),
            (0x13, "013001000101"),
            (0x13, "011000000101"),
            (0x13, "01100B010101"),
            (0x13, "011083000101"),
            (0x13, "0110FF000101"),
        ):
            term, _ = source(hw=hw)
            state = protocol.P9SStateStore(discovered_terminals={term.tid: term})
            raw = protocol.build_5a(0, 0x90, bytes.fromhex(term.tid + "FFFE011F610000" + wire))
            (report,) = state.apply_frame(protocol.StreamParser5A().feed(raw)[0])
            self.assertEqual(keys.match(report.copy(), report), "ignore")
            self.assertFalse(state.panel_key_bindings)
