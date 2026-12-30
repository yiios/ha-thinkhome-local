"""Offline configuration-flow and USR communication settings regression tests."""

import asyncio
from base64 import b64encode
from importlib.util import find_spec
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_gateway_discovery as fixtures
from custom_components.thinkhome_p9s import config_flow as cf, socket_repair as sr

HOST = fixtures.ONE
LOGIN = {"confirm_host": HOST, "username": "owner", "password": "test-only-value"}
APPLY = {"apply": True}
PAGE = b"""<script>
addCfg('net_mode',0x110c0200,'client');
addCfg('net_protocol',0x110b0200,'TCP');
addCfg('net_port',0x110d0100,'4196');
addCfg('net_ip',0x110e0200,'p-series.thinkhome.com.cn');
addCfg('tcp_ms',0x11100100,'24');
addCfg('tcp_to',0x110f0100,'90');
addCfg('tcp_pass',0x12030100,'0');
addCfg('netb_mode',0x11110100,'1');
addCfg('netb_protocol',0x112e0200,'TCP');
addCfg('netb_port',0x11120100,'18899');
addCfg('netb_ip',0x11130200,'10.10.100.100');
addCfg('tcpb_to',0x11140100,'300');
addCfg('unrelated',0x00000001,'should-not-save');
function Apply_3(){var f=document.form_net_setting;form2Cfg(f);subForm(f,'do_cmd.html',' Application Setting',cPage);}
</script><form method=post name=form_net_setting ><input name=net_port value=8899></form>"""


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    def test_live_settings_only_and_minimal_submission(self):
        before = sr.parse_network(PAGE)
        self.assertEqual(before["net_port"], "4196")
        self.assertNotIn("unrelated", before)
        self.assertEqual(sr.changes(before), {
            "CMD": "Application", "GO": "app_config.html",
            "SET0": "285999616=server", "SET1": "286064896=3030",
        })
        after = sr.target(before)
        self.assertEqual({k for k in before if before[k] != after[k]}, {"net_mode", "net_port"})

    def test_reject_unknown_missing_or_ambiguous_settings(self):
        for page in (PAGE[:-10], PAGE + PAGE, PAGE.replace(b"110c0200", b"110c0201"),
                     PAGE.replace(b"Application Setting", b"Other Setting"),
                     PAGE.replace(b"document.form_net_setting", b"document.other"),
                     PAGE.replace(b"4196", b"5050"), PAGE.replace(b"'TCP'", b"'UDP'"),
                     PAGE.replace(b"p-series", b"unknown"), PAGE.replace(b"12030100,'0'", b"12030100,'1'"),
                     PAGE.replace(b"10.10.100.100", b"invalid!"), b"<form></form>"):
            with self.assertRaises(sr.RepairError):
                sr.target(sr.parse_network(page))

    def test_no_rewrite_for_configured_server(self):
        with self.assertRaisesRegex(sr.RepairError, "already_server"):
            sr.target(sr.target(sr.parse_network(PAGE)))

    def test_module_address_and_no_credential_repr(self):
        for host in ("localhost", "127.0.0.1", "192.168.1.2:8080", "169.254.0.4", "203.0.113.5"):
            with self.assertRaises((ValueError, sr.RepairError)):
                sr.Module(host, "owner", LOGIN["password"])
        self.assertNotIn(LOGIN["password"], repr(sr.Module(HOST, "owner", LOGIN["password"])))

    async def test_unknown_result_does_not_retry(self):
        module = sr.Module(HOST, "owner", LOGIN["password"])
        before = sr.parse_network(PAGE)
        for responses in ([sr.RepairError("unreachable")], [None, before],
                          [None, dict(sr.target(before), netb_port="1234")]):
            with patch.object(sr.Module, "_request", AsyncMock(side_effect=responses)) as req:
                with self.assertRaisesRegex(sr.RepairError, "uncertain"):
                    await module.apply(before)
                self.assertEqual(sum(bool(call.args) for call in req.await_args_list), 1)


class FlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = fixtures.DiscoveryTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.flow = self.f.flow
        self.flow._retry_delays = (0, 0, 0)
        await self.f._announcement()
        self.enterContext(patch.dict(sys.modules, {"homeassistant.helpers.selector": SimpleNamespace(
            TextSelector=lambda kw: str, TextSelectorType=SimpleNamespace(PASSWORD="password")
        )}))
        self.before = sr.parse_network(PAGE)
        self.read = self.enterContext(patch.object(sr.Module, "read", AsyncMock(return_value=self.before)))
        self.apply = self.enterContext(patch.object(sr.Module, "apply", AsyncMock()))
        self.backup = self.enterContext(patch.object(cf, "backup", AsyncMock()))

    async def preview(self):
        result = await self.flow.async_step_module(LOGIN)
        self.assertEqual(result["step_id"], "module_confirm")
        self.assertNotIn(LOGIN["password"], repr(result))
        self.apply.assert_not_awaited()

    async def test_checked_address_and_explicit_confirmation(self):
        self.assertEqual((await self.flow.async_step_module())["step_id"], "module")
        wrong = await self.flow.async_step_module(dict(LOGIN, confirm_host=fixtures.TWO))
        self.assertEqual(wrong["errors"]["base"], "confirm_host")
        self.read.assert_not_awaited()
        await self.preview()
        self.assertIn("base", (await self.flow.async_step_module_confirm({"apply": False}))["errors"])
        self.apply.assert_not_awaited()
        self.backup.assert_not_awaited()
        self.flow.async_remove()
        self.assertIsNone(self.flow._pending)

    async def test_verified_success_uses_original_identity(self):
        await self.preview()

        async def write(data):
            self.backup.assert_awaited_once_with(self.f.hass, HOST, self.before)
            self.f.probe.side_effect = None

        self.apply.side_effect = write
        result = await self.flow.async_step_module_confirm(APPLY)
        self.assertEqual(result["data"], {"host": HOST, "port": 3030, "coord_id": fixtures.A})
        self.assertNotIn(LOGIN["password"], repr(result))
        self.assertIsNone(self.flow._pending)
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "expired")
        self.apply.assert_awaited_once()

    async def test_timeout_or_error_is_not_refusal(self):
        for err in (TimeoutError, OSError):
            self.f.probe.side_effect = err
            self.assertEqual((await self.flow.async_step_module(LOGIN))["reason"], "not_refused")
        self.read.assert_not_awaited()

    async def test_manual_change_before_login_skips_http(self):
        self.f.probe.side_effect = None
        result = await self.flow.async_step_module(LOGIN)
        self.assertEqual(result["data"]["coord_id"], fixtures.A)
        self.read.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_manual_change_to_wrong_gateway_fails_closed(self):
        await self.preview()
        self.f.probe.side_effect = None
        self.f.probe.return_value = fixtures.B
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["step_id"], "conflict")
        self.backup.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_auth_error_allows_manual_correction_only(self):
        self.read.side_effect = sr.RepairError("credentials")
        result = await self.flow.async_step_module(LOGIN)
        self.assertEqual((result["step_id"], result["errors"]["base"]), ("module", "credentials"))
        self.assertNotIn(LOGIN["password"], repr(result))
        self.read.assert_awaited_once()
        self.assertIsNone(self.flow._pending)
        self.read.side_effect = None
        await self.preview()

    async def test_already_configured_does_not_rewrite_or_abort(self):
        self.read.return_value = sr.target(self.before)
        result = await self.flow.async_step_module(LOGIN)
        self.assertEqual(result["step_id"], "module_ready")
        self.assertEqual(result["description_placeholders"], {"host": HOST})
        self.f.probe.side_effect = None
        self.assertEqual((await self.flow.async_step_module_ready({}))["data"]["coord_id"], fixtures.A)
        self.read.assert_awaited_once()
        self.backup.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_delayed_listener_pairs_once_without_resubmission(self):
        await self.preview()
        self.f.probe.reset_mock()
        self.f.probe.side_effect = [ConnectionRefusedError] * 3 + [fixtures.A]
        result = await self.flow.async_step_module_confirm(APPLY)
        self.assertEqual(result["data"]["coord_id"], fixtures.A)
        self.assertEqual(self.f.probe.await_count, 4)
        self.apply.assert_awaited_once()

    async def test_cancel_after_write_stops_wait(self):
        await self.preview()
        self.apply.side_effect = lambda *_: self.flow.async_remove()
        self.f.probe.reset_mock()
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "expired")
        self.f.probe.assert_awaited_once()
        self.apply.assert_awaited_once()

    async def test_offline_repair_never_contacts_an_unverified_module(self):
        entry, runtime = self.f.install(fixtures.A, HOST)
        self.f.s.local.clear()
        for address in (HOST, fixtures.TWO):
            opts = cf.ThinkHomeP9SOptionsFlow(entry)
            opts.hass = self.f.hass
            self.addCleanup(opts.async_remove)
            fields = {"host": address, "port": 3030}
            self.f.probe.side_effect = ConnectionRefusedError
            result = await opts.async_step_repair(fields)
            self.assertEqual(result["step_id"], "connection")
            self.assertFalse(hasattr(opts, "async_step_module"))
            self.assertFalse(hasattr(opts, "async_step_module_confirm"))
            # Even stale input from the old form cannot start module repair.
            result = await opts.async_step_connection({**fields, "module_repair": True})
            self.assertEqual(result["step_id"], "connection")
            self.f.probe.side_effect = None
            self.f.probe.return_value = fixtures.B
            result = await opts.async_step_connection(fields)
            self.assertEqual(result["errors"]["base"], "wrong_gateway")
            self.assertEqual((entry.data["host"], runtime.client.host), (HOST, HOST))
        self.f.probe.return_value = fixtures.A
        result = await opts.async_step_repair(fields)
        self.assertEqual(result["data"], entry.options)
        self.assertTrue(result["data"]["read_only"])
        self.assertEqual((entry.data["host"], runtime.client.host), (fixtures.TWO, fixtures.TWO))
        self.read.assert_not_awaited()
        self.backup.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_announced_identity_cannot_authorize_another_host(self):
        self.f.s.local.clear()
        fields = {"host": fixtures.TWO, "port": 3030}
        result = await self.flow.async_step_manual(fields)
        self.assertEqual(result["step_id"], "connection")
        result = await self.flow.async_step_module(dict(LOGIN, confirm_host=fixtures.TWO))
        self.assertEqual(result["reason"], "module_changed")
        self.read.assert_not_awaited()
        self.backup.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_known_announcement_survives_edits_expiry_and_retry(self):
        self.f.s.local.clear()
        self.f.entries[fixtures.A] = fixtures.entry(fixtures.A, fixtures.TWO)
        for expired in (False, True):
            with self.subTest(expired=expired):
                flow = self.f.make_flow()
                search = fixtures.d.GatewaySearch(self.f.service, [fixtures.NET])
                flow._search = search
                await self.f.service.subscribe(search)
                self.assertEqual((await flow.async_step_address())["step_id"], "address")
                self.f.service.observe(fixtures.A, HOST)
                if expired:
                    self.f.now += 301
                    self.assertFalse(search.candidates)
                    search.close()
                old = {"host": fixtures.TWO, "port": 3030}
                new = {"host": HOST, "port": 3030}
                self.assertEqual((await flow.async_step_address(old))["step_id"], "connection")
                self.assertFalse(self.f.service._subscriptions)
                self.assertEqual((await flow.async_step_connection(new))["step_id"], "connection")
                self.assertEqual((await flow.async_step_module(LOGIN))["reason"], "module_changed")
                # A fresh search may clear selection but must not discard a known address.
                again = fixtures.d.GatewaySearch(self.f.service, [fixtures.NET])
                again.scan = AsyncMock()
                cf.new_search.return_value = again
                progress = await flow.async_step_retry()
                await progress["task"]
                self.assertEqual((await flow.async_step_manual(new))["step_id"], "connection")
        self.read.assert_not_awaited()
        self.backup.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_known_direct_result_survives_manual_address_change(self):
        self.f.entries[fixtures.A] = fixtures.entry(fixtures.A, fixtures.TWO)
        flow = self.f.make_flow()
        flow._search = fixtures.d.GatewaySearch(self.f.service, [fixtures.NET])
        flow._search.verified[HOST] = fixtures.confirmed()
        result = await flow.async_step_manual({"host": HOST, "port": 3030})
        self.assertEqual(result["step_id"], "connection")
        self.read.assert_not_awaited()

    async def test_mismatch_then_refusal_does_not_offer_repair(self):
        self.f.probe.side_effect = None
        self.f.probe.return_value = fixtures.B
        self.assertEqual((await self.flow.async_step_recheck())["step_id"], "conflict")
        self.f.probe.side_effect = ConnectionRefusedError
        self.assertNotIn("module", (await self.flow.async_step_recheck())["menu_options"])
        self.assertEqual((await self.flow.async_step_module(LOGIN))["reason"], "module_changed")
        self.read.assert_not_awaited()

    async def test_first_setup_without_announcement_still_can_pair(self):
        self.flow = self.f.make_flow()
        fields = {"host": HOST, "port": 3030}
        self.assertEqual((await self.flow.async_step_manual(fields))["step_id"], "assist")
        await self.flow.async_step_assist({**fields, "module_repair": True})
        await self.preview()
        self.f.probe.side_effect = [ConnectionRefusedError, fixtures.A]
        result = await self.flow.async_step_module_confirm(APPLY)
        self.assertEqual(result["data"]["coord_id"], fixtures.A)
        self.apply.assert_awaited_once()

    async def test_stale_preview(self):
        await self.preview()
        self.read.return_value = dict(self.before, netb_port="9191")
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "module_changed")
        self.backup.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_existing_entry_appears_before_authorized_write(self):
        await self.preview()
        self.f.entries[fixtures.B] = fixtures.entry(fixtures.B, HOST)
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "module_changed")
        self.read.assert_awaited_once()
        self.backup.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_binding_changes_during_backup(self):
        await self.preview()
        self.backup.side_effect = lambda *_: setattr(self.flow, "_last_host", fixtures.TWO)
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "module_changed")
        self.apply.assert_not_awaited()

    async def test_connectivity_returns_before_write(self):
        await self.preview()
        self.f.probe.side_effect = None
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["data"]["coord_id"], fixtures.A)
        self.read.assert_awaited_once()
        self.backup.assert_not_awaited()
        self.apply.assert_not_awaited()

    async def test_cancel_during_backup(self):
        await self.preview()
        self.backup.side_effect = lambda *_: self.flow.async_remove()
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "module_changed")
        self.apply.assert_not_awaited()

    async def test_missing_backup(self):
        await self.preview()
        self.backup.side_effect = sr.RepairError("backup_failed")
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "backup_failed")
        self.apply.assert_not_awaited()

    async def test_wait_for_manual_restart_then_wrong_gateway(self):
        await self.preview()
        result = await self.flow.async_step_module_confirm(APPLY)
        self.assertEqual(result["step_id"], "module_result")
        self.f.probe.side_effect = None
        self.f.probe.return_value = fixtures.B
        self.assertEqual((await self.flow.async_step_module_result({}))["step_id"], "conflict")
        self.apply.assert_awaited_once()

    async def test_no_repeat_on_uncertain_response(self):
        await self.preview()
        self.apply.side_effect = sr.RepairError("uncertain")
        result = await self.flow.async_step_module_confirm(APPLY)
        self.assertEqual(result["step_id"], "module_uncertain")
        retry = await self.flow.async_step_module_uncertain({})
        self.assertEqual(retry["step_id"], "module_uncertain")
        self.assertEqual(retry["description_placeholders"], result["description_placeholders"])
        self.f.probe.side_effect = None
        self.assertEqual((await self.flow.async_step_module_uncertain({}))["data"]["coord_id"], fixtures.A)
        self.apply.assert_awaited_once()

    async def test_deadline_and_concurrent_write(self):
        await self.preview()
        module, before, _ = self.flow._pending
        self.flow._pending = (module, before, asyncio.get_running_loop().time() - 1)
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "module_changed")
        self.read.assert_awaited_once()
        self.backup.assert_not_awaited()
        await self.preview()
        self.f.hass.data[f"{sr.DOMAIN}_module_writes"] = {HOST}
        self.assertEqual((await self.flow.async_step_module_confirm(APPLY))["reason"], "module_changed")
        self.apply.assert_not_awaited()


@unittest.skipUnless(find_spec("aiohttp"), "requires the HA HTTP client")
class HttpTests(unittest.IsolatedAsyncioTestCase):
    """Send real HTTP requests only to a private loopback test server."""

    async def asyncSetUp(self):
        import aiohttp
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        self.posts = []
        self.requests = []
        self.realm = 'Basic realm="USR_module"'
        self.read_status = 200
        self.module = sr.Module(HOST, LOGIN["username"], LOGIN["password"])
        auth = "Basic " + b64encode(f"{LOGIN['username']}:{LOGIN['password']}".encode()).decode()

        async def respond(req):
            self.requests.append((req.method, req.path, "Authorization" in req.headers))
            if req.headers.get("Authorization") != auth:
                return web.Response(status=401, headers={"WWW-Authenticate": self.realm})
            if req.method == "POST" and req.path == "/CN/do_cmd.html":
                self.posts.append(dict(await req.post()))
                return web.Response(status=302, headers={"Location": "/unexpected"})
            if req.path != "/CN/app_config.html":
                return web.Response(status=404)
            page = PAGE
            if self.posts:
                page = page.replace(b"'client'", b"'server'").replace(b"'4196'", b"'3030'")
            return web.Response(body=page, status=self.read_status, headers={"Location": "/unexpected"})

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", respond)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        request = aiohttp.ClientSession.request

        def local(session, method, url, **kwargs):
            page = "/CN/do_cmd.html" if method == "POST" else "/CN/app_config.html"
            self.assertEqual(url, f"http://{HOST}{page}")
            return request(session, method, server.make_url(page), **kwargs)

        self.enterContext(patch.object(aiohttp.ClientSession, "request", local))

    async def test_http_submit_once_and_read_back(self):
        before = await self.module.read()
        self.assertFalse(self.posts)
        await self.module.apply(before)
        self.assertEqual(self.posts, [sr.changes(before)])
        self.assertEqual(self.requests, [
            ("GET", sr.PAGE, False), ("GET", sr.PAGE, True),
            ("POST", sr.SAVE, True), ("GET", sr.PAGE, True),
        ])

    async def test_unrecognized_challenge_gets_no_password(self):
        self.realm = 'Basic realm="other"'
        with self.assertRaisesRegex(sr.RepairError, "unsupported"):
            await self.module.read()
        self.assertEqual(self.requests, [("GET", sr.PAGE, False)])

    async def test_no_retry_or_redirect_on_auth_or_read_failure(self):
        for status, reason in ((401, "credentials"), (302, "unsupported")):
            self.requests.clear()
            self.read_status = status
            with self.assertRaisesRegex(sr.RepairError, reason):
                await self.module.read()
            self.assertEqual(self.requests, [("GET", sr.PAGE, False), ("GET", sr.PAGE, True)])
        self.assertFalse(self.posts)
