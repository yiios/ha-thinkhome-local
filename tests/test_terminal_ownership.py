"""Per-row decisions before HA registers a terminal. No Core or network required."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import test_thinkhome_p9s  # noqa: F401  Install the same offline HA stubs.

from custom_components.thinkhome_p9s import entity as e, panel_flow


TID = "CD" * 8
SCOPED = f"entry:A:{TID}"
BARE = (e.DOMAIN, TID)
KEY = (e.DOMAIN, SCOPED)


def row(device, *, owner="A", disabled=None):
    return NS(config_entry_id=owner, config_subentry_id=None, device_id=device, disabled_by=disabled)


def part(owner, *, bare=True, split="old", disabled=False):
    return NS(id=owner + ("-old" if bare else "-new"), config_entry_id=owner,
              config_subentry_id=None, identifiers={BARE if bare else KEY},
              composite_device_id=split, has_composite_identifiers=False, disabled=disabled)


class TestTerminalOwnership(unittest.TestCase):
    def setUp(self):
        self.entries = {k: NS(entry_id=k, domain=e.DOMAIN) for k in "AB"}
        self.hass = NS(config_entries=NS(async_get_entry=self.entries.get))
        self.parts = [part("A"), part("B")]
        self.devices = {BARE: self.parts[0]}
        self.children = {}
        self.dr = NS(
            async_get_device_by_identifier=lambda key, owner: self.devices.get(key),
            async_get_child_device_by_identifier=lambda key, owner: self.children.get(key),
            async_get_devices_for_composite_device_id=lambda key: self.parts if key == "old" else [],
        )
        self.rows = {}
        registry = NS(async_get_entity_id=lambda domain, platform, uid:
                      (domain, uid) if (domain, uid) in self.rows else None, async_get=self.rows.get)
        self.enterContext(patch.object(e.dr, "async_get", return_value=self.dr))
        self.enterContext(patch.object(e.er, "async_get", return_value=registry))

    def old_core(self, owners, *, disabled=False):
        del self.dr.async_get_device_by_identifier
        del self.dr.async_get_child_device_by_identifier
        self.dr.async_get_device = lambda identifiers: self.devices.get(next(iter(identifiers)))
        self.devices[BARE] = NS(id="shared", config_entries=set(owners), disabled=disabled)

    def choose(self, original=None):
        return e.resolve_device(self.hass, "A", TID, row=original)

    def test_split_key_is_not_the_one_shot_migration_flag(self):
        self.assertEqual(self.choose(), (SCOPED, None))
        self.assertEqual(self.choose(row("A-old", disabled="user")), (SCOPED, None))
        self.assertEqual(self.choose(row("A-old", disabled="integration")), (SCOPED, None))
        self.assertEqual(e.resolve_device(self.hass, "A", TID, gateway=True), (TID, self.parts[0]))
        self.parts[1].disabled = True
        self.assertEqual(self.choose(), (SCOPED, None))

    def test_missing_or_conflicting_split_evidence(self):
        for parts in ([self.parts[0]], [part("B"), part("C")], [part("A"), part("A")],
                      [part("A"), part("B", bare=False)], [part("A"), part("B", split="other")]):
            self.parts = parts
            self.assertEqual(self.choose(), (None, None))
        self.parts = [part("A"), part("B")]
        self.entries["B"].domain = "other"
        self.assertEqual(self.choose(), (None, None))

    def test_both_versions_keep_exclusive_bare_row(self):
        self.parts[0].composite_device_id = None
        for old in (False, True):
            if old:
                self.old_core("A", disabled=True)
            source = self.devices[BARE]
            self.assertEqual(self.choose(row(source.id)), (TID, source))
            self.assertEqual(self.choose(), (TID, source))

    def test_old_core_shared_disabled_and_foreign_bare(self):
        self.old_core("AB", disabled=True)
        self.assertEqual(self.choose(), (None, None))
        self.assertEqual(self.choose(row("shared", disabled="device")), (None, None))
        self.devices[BARE].disabled = False
        self.assertEqual(self.choose(row("shared", disabled="device")), (None, None))
        self.assertEqual(self.choose(row("shared")), (SCOPED, None))
        self.devices[BARE].config_entries = {"B"}
        self.devices[BARE].disabled = True
        self.assertEqual(self.choose(), (SCOPED, None))
        self.assertEqual(self.choose(row("shared")), (None, None))

    def test_core_2024_row_without_subentry_in_batch_and_editor(self):
        self.old_core("A")
        self.devices[BARE].area_id = None
        self.devices[BARE].name_by_user = "Original"
        runtime = NS(client=NS(state=NS(discovered_terminals={}, bound_terminals={})))
        lights = [e.ThinkHomeEntity(runtime, TID, f"ch{i}") for i in (1, 2)]
        original = NS(config_entry_id="A", device_id="shared", disabled_by=None,
                      area_id=None, name="Desk")
        self.rows["light", lights[0]._attr_unique_id] = original
        sent = []
        e.guarded_add_entities(self.hass, "A", "light", sent.extend)(lights)
        self.assertEqual(sent, lights)
        lights[0].hass = self.hass
        lights[0].platform = NS(domain="light", config_entry=self.entries["A"])
        self.assertEqual(lights[0].device_info["identifiers"], {BARE})
        with patch.dict("sys.modules", {"homeassistant.helpers.area_registry": NS()}):
            self.assertEqual(panel_flow._name(self.hass, self.entries["A"], TID, 1), "Desk")
        original.config_subentry_id = "unexpected"
        self.assertEqual(self.choose(original), (None, None))

    def test_shared_disabled_source_after_first_scoped_registration(self):
        self.old_core("AB", disabled=True)
        target = self.devices[KEY] = NS(id="A-new", config_entries={"A"}, disabled=False)
        self.assertEqual(self.choose(row(target.id)), (SCOPED, target))
        self.assertEqual(self.choose(row("shared")), (None, None))
        self.assertEqual(self.choose(), (None, None))
        self.devices[BARE].disabled = False
        self.assertEqual(self.choose(row("shared", disabled="device")), (None, None))
        self.assertEqual(self.choose(row("shared", disabled="user")), (SCOPED, target))
        self.assertEqual(self.choose(), (SCOPED, target))

    def test_device_move_keeps_row_key_without_copying_old_device_values(self):
        runtime = NS(client=NS(state=NS(discovered_terminals={}, bound_terminals={})))
        light = e.ThinkHomeEntity(runtime, TID, "ch1")
        light.hass = self.hass
        light.platform = NS(domain="light", config_entry=self.entries["A"])
        original = row("A-old", disabled="user")
        self.rows["light", light._attr_unique_id] = original
        self.parts[0].name_by_user = "Old name"
        self.parts[0].area_id = "Old area"
        before = vars(original).copy()
        info = light.device_info
        self.assertEqual(info["identifiers"], {KEY})
        self.assertNotIn("via_device", info)
        self.assertNotIn("connections", info)
        self.assertNotIn("suggested_area", info)
        self.assertNotEqual(info["name"], self.parts[0].name_by_user)
        self.assertEqual(light.unique_id, light._attr_unique_id)
        self.assertEqual(vars(original), before)

    def test_scoped_collision_and_child_cannot_fall_back(self):
        self.children[BARE] = object()
        self.assertEqual(self.choose(), (None, None))
        self.children.clear()
        self.devices[KEY] = part("A", bare=False)
        self.assertEqual(self.choose(row("A-new")), (None, None))
        self.old_core("A")
        for owners in ("B", "AB"):
            self.devices[KEY] = NS(id="A-new", config_entries=set(owners))
            self.assertEqual(self.choose(), (None, None))

    def test_disabled_destination_keeps_its_key_and_foreign_rows_are_rejected(self):
        target = self.devices[KEY] = part("A", bare=False, split=None, disabled=True)
        self.assertEqual(self.choose(row(target.id, disabled="device")), (SCOPED, target))
        self.assertEqual(self.choose(), (SCOPED, target))
        self.assertEqual(self.choose(row(target.id, owner="B")), (None, None))
        self.assertEqual(self.choose(row("other")), (None, None))
        self.assertEqual(self.choose(row(None)), (None, None))
        for state in ("device", "config_entry"):
            self.assertEqual(self.choose(row("A-old", disabled=state)), (None, None))

    def test_filter_and_editor_recheck_each_channel_after_first_registration(self):
        runtime = NS(client=NS(state=NS(discovered_terminals={}, bound_terminals={})))
        lights = [e.ThinkHomeEntity(runtime, TID, f"ch{i}") for i in range(1, 5)]
        self.rows["light", lights[1]._attr_unique_id] = row("A-old", disabled="device")
        self.rows["light", lights[3]._attr_unique_id] = row("B-old", owner="B", disabled="user")
        self.rows["switch", lights[0]._attr_unique_id] = row("A-old", disabled="device")
        sent = []
        submit = e.guarded_add_entities(self.hass, "A", "light", sent.extend)
        submit(lights[:1])
        target = self.devices[KEY] = part("A", bare=False, split=None)
        self.rows["light", e.terminal_prefix("A") + TID.lower() + "_ch1"] = row(target.id)
        with self.assertLogs(e.__name__, "WARNING"):
            submit(lights[1:])
        self.assertEqual(sent, [lights[0], lights[2], lights[3]])
        self.parts[0].disabled = True
        sent.clear()
        submit(lights)
        self.assertEqual(sent, lights[:1])
        with patch.dict("sys.modules", {"homeassistant.helpers.area_registry": NS()}):
            self.assertEqual(panel_flow._name(self.hass, self.entries["A"], TID, 2), "")
        # State changed between submission and Core reading the actual device info.
        late = lights[2]
        late.hass = self.hass
        late.platform = NS(domain="light", config_entry=self.entries["A"])
        with self.assertRaises(e.HomeAssistantError):
            _ = late.device_info
