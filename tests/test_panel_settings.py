"""Offline device shortcut tests. No HA server, browser or gateway."""
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_thinkhome_p9s as base

from custom_components import thinkhome_p9s as pkg
from custom_components.thinkhome_p9s import button
from custom_components.thinkhome_p9s.const import DiscoveredTerminal, HW_TYPE_K8PRO, HW_TYPE_P8C


class TestPanelSettings(base.ApplicationHarness, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(self.client.stop)
        self.client.state.fw_version = "1.2.3"
        self.rt.terminals[self.panel] = DiscoveredTerminal(self.panel, HW_TYPE_K8PRO, "1.3.4", 1)
        self.rt.terminals[self.tid] = DiscoveredTerminal(self.tid, HW_TYPE_P8C, "1.0.0", 1)
        self.added = []
        entry = NS(entry_id="entry", async_on_unload=self.addCleanup)
        await button.async_setup_entry(self.hass, entry, self.added.extend)
        self.shortcut, = self.shortcuts()

    def shortcuts(self):
        return [b for b in self.added if isinstance(b, button.ThinkHomePanelKeySettingsButton)]

    async def test_dynamic_per_device_no_duplicates(self):
        self.rt.terminals[self.other] = DiscoveredTerminal(self.other)
        self.client._notify()
        self.assertEqual(self.shortcuts(), [self.shortcut])
        self.rt.terminals[self.other] = DiscoveredTerminal(self.other, HW_TYPE_K8PRO, "1.3.4", 2)
        self.client._notify()
        self.client._notify()
        first, second = self.shortcuts()
        self.assertNotEqual(first.unique_id, second.unique_id)
        for entity, tid in ((first, self.panel), (second, self.other)):
            self.assertTrue(entity.available)
            self.assertEqual(entity.entity_category, "config")
            self.assertEqual(entity.device_info["identifiers"], {(pkg.DOMAIN, tid)})
            self.assertTrue(entity.unique_id.endswith("_panel_key_settings"))
            self.assertEqual(entity.extra_state_attributes, {"thinkhome_panel_entry": "entry"})
        del self.rt.terminals[self.other]
        self.client._notify()
        self.assertFalse(second.available)
        self.assertTrue(first.available)
        self.assertFalse(self.tx)

    async def test_unavailable_and_press_are_never_control(self):
        b = self.shortcut
        st = self.client.state
        self.assertTrue(b.available)
        with self.assertRaisesRegex(pkg.HomeAssistantError, "Configure.*Panel keys.*Set binding directly"):
            await b.async_press()
        for obj, key, value in (
            (self.rt, "read_only", True), (self.rt, "unloading", True),
            (st, "connected", False), (st, "ready", False), (st, "upgrading", True),
            (st, "fw_version", None), (self.rt.terminals[self.panel], "hw_type", HW_TYPE_P8C),
            (b, "device_entry", NS(disabled=True)),
        ):
            with self.subTest(field=key), patch.object(obj, key, value, create=True):
                self.assertFalse(b.available)
        self.client._keys.new_session()
        self.assertFalse(b.available)
        self.client._keys.identified(None)
        self.assertFalse(b.available)
        self.client._keys.identified(self.panel)
        self.assertTrue(b.available)
        self.assertFalse(self.tx)

    def test_shortcut_translations(self):
        folder = Path(button.__file__).parent
        key = self.shortcut._attr_translation_key
        for path, title, route in (
            ("strings.json", "Panel key settings", "Set binding directly"),
            ("translations/en.json", "Panel key settings", "Set binding directly"),
            ("translations/zh-Hans.json", "按键功能设置", "直接设置绑定"),
        ):
            data = json.loads((folder / path).read_bytes())
            self.assertEqual(data["entity"]["button"][key]["name"], title)
            self.assertIn(route, data["exceptions"][key]["message"])


class TestPanelFrontend(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.when_setup = Mock()
        self.add_url = Mock()
        self.hass = NS(data={}, http=NS(), async_add_executor_job=AsyncMock(return_value=b"export {};"))
        self.enterContext(patch.dict(sys.modules, {
            "homeassistant.setup": NS(async_when_setup=self.when_setup),
            "homeassistant.components.frontend": NS(add_extra_js_url=self.add_url),
            "homeassistant.components.http": NS(StaticPathConfig=lambda *args: args),
        }))

    async def test_deferred_once_for_multiple_entries_and_reload(self):
        register = self.hass.http.async_register_static_paths = AsyncMock()
        for _ in range(2):
            pkg._setup_panel_frontend(self.hass)
        self.when_setup.assert_called_once_with(self.hass, "frontend", pkg._async_register_panel_frontend)
        register.assert_not_called()
        self.add_url.assert_not_called()
        await self.when_setup.call_args.args[2](self.hass, "frontend")
        pkg._setup_panel_frontend(self.hass)
        self.when_setup.assert_called_once()
        url = "/thinkhome_p9s/panel_settings.js"
        path = Path(pkg.__file__).with_name("panel_settings.js")
        register.assert_awaited_once_with([(url, str(path), False)])
        self.hass.async_add_executor_job.assert_awaited_once()
        read = self.hass.async_add_executor_job.await_args.args[0]
        self.assertEqual(read.__self__, path)
        self.assertIs(read.__func__, Path.read_bytes)
        version = sha256(b"export {};").hexdigest()[:16]
        self.add_url.assert_called_once_with(self.hass, f"{url}?v={version}")

    async def test_legacy_static_path_and_changed_contents(self):
        register = self.hass.http.register_static_path = Mock()
        self.hass.async_add_executor_job.return_value = b"changed"
        await pkg._async_register_panel_frontend(self.hass, "frontend")
        url = "/thinkhome_p9s/panel_settings.js"
        register.assert_called_once_with(
            url, str(Path(pkg.__file__).with_name("panel_settings.js")), cache_headers=False
        )
        version = sha256(b"changed").hexdigest()[:16]
        self.add_url.assert_called_once_with(self.hass, f"{url}?v={version}")

    async def test_missing_frontend_or_file_leaves_integration_usable(self):
        with patch.dict(sys.modules, {"homeassistant.setup": None}):
            pkg._setup_panel_frontend(self.hass)
        self.when_setup.assert_not_called()
        self.hass.async_add_executor_job.side_effect = FileNotFoundError()
        with self.assertLogs(pkg.__name__, level="WARNING"):
            await pkg._async_register_panel_frontend(self.hass, "frontend")
        self.add_url.assert_not_called()
