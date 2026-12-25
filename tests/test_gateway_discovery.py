"""Discovery, flow lifetime and endpoint migration. Never contacts a LAN."""

import asyncio
import unittest
from ipaddress import IPv4Network
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import test_thinkhome_p9s as base

from custom_components import thinkhome_p9s as ha
from custom_components.thinkhome_p9s import config_flow as cf
from custom_components.thinkhome_p9s import discovery as d

A = "001AC10499998888"
B = "001AC10499998889"
ONE = "192.168.1.1"
TWO = "192.168.1.2"
NET = IPv4Network("192.168.1.0/30")


def beacon(host=ONE, cid=A):
    b = bytes.fromhex("6116000d01") + d.IPv4Address(host).packed + bytes.fromhex(cid)
    return b + bytes([255 - sum(b[4:]) % 256]) + b"\x71\x17"


def entry(cid=A, ip=ONE):
    return SimpleNamespace(
        entry_id=cid,
        title="Home",
        data={"host": ip, "port": 3030, "coord_id": cid},
        options={"read_only": True},
        unique_id=cid,
    )


def confirmed(host=ONE, cid=A, port=3030):
    return d.DiscoveredGateway(host, port, cid, "tcp3030", monotonic())


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = Mock()
        self.listener = AsyncMock(return_value=(self.transport, None))
        self.probe = AsyncMock(return_value=A)
        self.now = 1000.0
        self.service = d.GatewayDiscovery(probe=self.probe, listener=self.listener, clock=lambda: self.now)
        self.addCleanup(self.service.stop)
        self.s = d.GatewaySearch(self.service, [NET], local=[TWO])
        self.entries = {}
        self.hass = SimpleNamespace(
            data={ha._DISCOVERY_KEY: self.service, ha.DOMAIN: {}},
            async_create_task=asyncio.create_task,
            config_entries=SimpleNamespace(
                async_entries=lambda domain: list(self.entries.values()),
                async_get_entry=self.entries.get,
                async_update_entry=Mock(side_effect=lambda e, **kw: vars(e).update(kw) is None),
                async_unload_platforms=AsyncMock(return_value=False),
            ),
        )
        self.flow = self.make_flow()
        self.enterContext(patch.object(cf, "new_search", AsyncMock(return_value=self.s)))

    def make_flow(self):
        flow = cf.ThinkHomeP9SConfigFlow()
        flow.hass = self.hass
        self.addCleanup(flow.async_remove)
        return flow

    async def test_strict_beacon_and_source_validation(self):
        await self.service.subscribe(self.s)
        udp = d._UDP1011Protocol(self.service)
        for b in (
            beacon()[:-1],
            beacon() + b"0",
            beacon()[:-3] + b"\x01q\x17",
            beacon(cid="00" * 8),
            beacon(cid="FF" * 8),
            beacon("127.0.0.1"),
            beacon("224.0.0.1"),
            beacon("255.255.255.255"),
            b"\xff" * 40,
        ):
            self.assertIsNone(d.parse_udp1011_beacon(b))
        for host in (TWO, "192.168.1.3", "192.168.1.0", "192.168.2.4"):
            udp.datagram_received(beacon(host), (host, 1011))
            udp.datagram_received(beacon(), (host, 1011))
        self.assertFalse(self.s.candidates)
        udp.datagram_received(beacon().hex().upper().encode() + b"\r\n", (ONE, 1011))
        self.assertEqual(self.s.candidates, {(A, ONE)})
        self.assertFalse(self.s.results())
        self.now += 300
        self.assertFalse(self.s.candidates)

    async def test_udp_alone_does_not_add_or_migrate(self):
        self.probe.side_effect = ConnectionRefusedError
        await self.service.subscribe(self.s)
        self.service.observe(A, ONE)
        await self.s.scan(rounds=1)
        self.flow._search = self.s
        self.assertEqual((await self.flow.async_step_result())["step_id"], "announced")
        self.assertFalse(self.s.results())
        self.hass.config_entries.async_update_entry.assert_not_called()
        self.assertFalse(self.service._subscriptions)

    async def _announcement(self):
        self.flow._search = self.s
        self.s.complete = True
        await self.service.subscribe(self.s)
        self.service.observe(A, ONE)
        self.probe.side_effect = ConnectionRefusedError
        return await self.flow.async_step_result()

    async def test_recheck_uses_only_announced_host_after_search_closes(self):
        result = await self._announcement()
        self.assertEqual(result["description_placeholders"], {"host": ONE, "suffix": A[-6:]})
        self.assertEqual(result["menu_options"][0], "recheck")
        self.assertTrue(self.s.closed)
        self.now += 350
        self.assertEqual((await self.flow.async_step_recheck())["step_id"], "announced")
        self.probe.side_effect = None
        result = await self.flow.async_step_recheck()
        self.assertEqual(result["data"], {"host": ONE, "port": 3030, "coord_id": A})
        self.assertEqual([call.args for call in self.probe.await_args_list], [(ONE, 3030)] * 3)
        self.listener.assert_awaited_once()
        self.assertFalse(self.service._subscriptions)

    async def test_wrong_device_after_repair_cannot_replace_announcement(self):
        await self._announcement()
        self.probe.side_effect = None
        self.probe.return_value = B
        self.assertEqual((await self.flow.async_step_recheck())["step_id"], "conflict")
        result = await self.flow.async_step_manual({"host": TWO, "port": 3031})
        self.assertEqual(result["step_id"], "conflict")
        self.probe.return_value = A
        result = await self.flow.async_step_manual({"host": TWO, "port": 3031})
        self.assertEqual(result["data"], {"host": TWO, "port": 3031, "coord_id": A})

    async def test_changed_ip_is_not_presented_as_announced_and_id_stays_pinned(self):
        await self._announcement()
        self.s.local.clear()
        fields = {"host": TWO, "port": 3030}
        result = await self.flow.async_step_manual(fields)
        self.assertEqual(result["step_id"], "connection")
        self.assertEqual(result["description_placeholders"], {"host": TWO})
        self.probe.side_effect = None
        self.probe.return_value = B
        self.assertEqual((await self.flow.async_step_connection(fields))["step_id"], "conflict")

    async def test_already_configured_while_guide_open_skips_probe(self):
        await self._announcement()
        self.entries[A] = entry()
        result = await self.flow.async_step_recheck()
        self.assertEqual(result["reason"], "already_configured")
        self.probe.assert_awaited_once()

    async def test_retry_clears_pinned_candidate(self):
        await self._announcement()
        self.probe.side_effect = None
        self.probe.return_value = B
        new = d.GatewaySearch(self.service, [NET], local=[TWO])
        cf.new_search.return_value = new
        progress = await self.flow.async_step_retry()
        await progress["task"]
        self.assertEqual((await self.flow.async_step_user())["step_id"], "result")
        self.assertEqual((await self.flow.async_step_result())["data"]["coord_id"], B)

    async def test_manual_assistance_without_announcement(self):
        fields = {"host": ONE, "port": 3030}
        self.probe.side_effect = TimeoutError
        result = await self.flow.async_step_manual(fields)
        self.assertEqual(result["step_id"], "connection")
        self.assertEqual(result["description_placeholders"], {"host": ONE})
        self.assertEqual((await self.flow.async_step_connection(fields))["step_id"], "connection")
        self.probe.side_effect = None
        result = await self.flow.async_step_connection(fields)
        self.assertEqual(result["data"], {**fields, "coord_id": A})
        self.listener.assert_not_awaited()

    async def test_recheck_hides_repair_on_timeout(self):
        self.assertIn("module", (await self._announcement())["menu_options"])
        self.probe.side_effect = TimeoutError
        self.assertNotIn("module", (await self.flow.async_step_recheck())["menu_options"])

    async def test_ip_during_wait_pins_late_announcement(self):
        self.flow._search = self.s
        self.s.complete = True
        await self.service.subscribe(self.s)
        self.assertEqual((await self.flow.async_step_address())["step_id"], "address")
        self.service.observe(A, ONE)
        self.probe.return_value = B
        result = await self.flow.async_step_address({"host": ONE})
        self.assertEqual(result["step_id"], "conflict")
        self.assertTrue(self.s.closed)

    async def test_typed_ip_skips_wait_and_can_be_rechecked_after_manual_fix(self):
        self.flow._search = self.s
        self.s.complete = True
        await self.service.subscribe(self.s)
        self.probe.side_effect = ConnectionRefusedError
        self.assertEqual((await self.flow.async_step_address({"host": ONE}))["step_id"], "assist")
        self.assertTrue(self.s.closed)
        self.probe.side_effect = None
        result = await self.flow.async_step_assist({"host": ONE, "port": 3030})
        self.assertEqual(result["data"]["coord_id"], A)

    async def test_no_admin_link_for_invalid_out_of_scope_local_busy_or_nondefault(self):
        self.probe.side_effect = ConnectionRefusedError
        for host, port in [(ONE, 3031), (TWO, 3030), ("192.168.1.0", 3030),
                           ("192.168.1.3", 3030), ("192.168.2.1", 3030),
                           ("127.0.0.1", 3030), ("192.168.1.1/path", 3030), ("", 3030)]:
            result = await self.flow.async_step_manual({"host": host, "port": port})
            self.assertEqual(result["step_id"], "manual")
            self.assertNotIn("description_placeholders", result)
        self.service.busy = lambda *_: True
        busy = await self.flow.async_step_manual({"host": ONE, "port": 3030})
        self.assertEqual(busy["reason"], "already_configured")
        self.assertEqual((await self._announcement())["reason"], "already_configured")
        self.assertTrue(self.s.closed)

    async def test_recheck_cancellation_cannot_save(self):
        await self._announcement()

        async def cancel(*args, **kwargs):
            self.flow.async_remove()
            return A

        self.probe.side_effect = cancel
        self.assertEqual((await self.flow.async_step_recheck())["reason"], "expired")

    async def test_assisted_offline_repair_keeps_id_and_options(self):
        self.s.local.clear()
        e, rt = self.install(A, ONE)
        opts = cf.ThinkHomeP9SOptionsFlow(e)
        opts.hass = self.hass
        fields = {"host": TWO, "port": 3030}
        self.probe.side_effect = ConnectionRefusedError
        result = await opts.async_step_repair(fields)
        self.assertEqual(result["step_id"], "connection")
        self.assertEqual(result["description_placeholders"], {"host": TWO})
        self.probe.side_effect = None
        self.probe.return_value = B
        self.assertEqual((await opts.async_step_connection(fields))["errors"]["base"], "wrong_gateway")
        self.hass.config_entries.async_update_entry.assert_not_called()
        self.probe.return_value = A
        self.assertEqual((await opts.async_step_connection(fields))["data"], e.options)
        self.assertEqual((e.data["coord_id"], rt.client.host), (A, TWO))

    async def test_conflicting_announcement_during_refusal_does_not_offer_link(self):
        async def changed(*args, **kwargs):
            self.service.observe(B, ONE)
            raise ConnectionRefusedError

        self.flow._search = self.s
        self.s.complete = True
        await self.service.subscribe(self.s)
        self.service.observe(A, ONE)
        self.probe.side_effect = changed
        self.assertEqual((await self.flow.async_step_result())["step_id"], "conflict")

    async def test_observation_never_overwrites_direct_evidence(self):
        await self.s.scan(rounds=1)
        self.service.observe(A, ONE)
        self.assertEqual(self.s.results()[0].source, "tcp3030")
        self.service.observe(B, ONE)
        self.assertFalse(self.s.results())
        self.assertEqual(self.s.verified[ONE].coord_id, A)
        self.flow._search = self.s
        self.assertEqual((await self.flow.async_step_result())["step_id"], "conflict")

    async def test_single_flow_and_refresh(self):
        first = await self.flow.async_step_user()
        self.assertEqual(first["type"], "progress")
        again = await self.flow.async_step_user()
        self.assertIs(first["task"], again["task"])
        await first["task"]
        self.assertEqual((await self.flow.async_step_user())["step_id"], "result")
        result = await self.flow.async_step_result()
        self.assertEqual(result["data"], {"host": ONE, "port": 3030, "coord_id": A})
        self.assertIsNone(self.flow._updates)
        self.probe.assert_awaited_once()
        self.transport.close.assert_called_once()

    async def test_bind_failure_keeps_direct_path(self):
        self.listener.side_effect = OSError
        await self.s.scan(rounds=1)
        self.assertFalse(self.s.listening)
        self.assertEqual(self.s.results()[0].coord_id, A)

    async def test_incomplete_requires_target_confirmation(self):
        self.flow._search = self.s
        await self.s.check(ONE)
        result = await self.flow.async_step_result()
        self.assertEqual(result["step_id"], "select_gateway")
        self.now += 50
        result = await self.flow.async_step_select_gateway({"host": ONE})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(self.probe.await_count, 2)

    async def test_new_gateway_during_final_check_prevents_auto_add(self):
        self.s.local.clear()
        self.flow._search = self.s
        await self.service.subscribe(self.s)
        self.s.complete = True
        await self.s.check(ONE)

        async def unique(cid):
            if cid:
                self.service.observe(B, TWO)

        self.flow.async_set_unique_id = unique
        result = await self.flow.async_step_result()
        self.assertEqual(result["step_id"], "select_gateway")
        self.assertEqual(set(self.flow._choices), {ONE, TWO})

    async def test_late_announcement_repeated_once(self):
        for delay in (201, 261):
            with self.subTest(delay=delay):
                s = d.GatewaySearch(self.service, [NET])
                flow = self.make_flow()
                flow._search = s
                s.complete = True
                await self.service.subscribe(s)
                wait = asyncio.create_task(flow._watch())
                await asyncio.sleep(0)
                self.now += delay
                self.service.observe(A, ONE)
                self.service.observe(A, ONE)
                await asyncio.wait_for(wait, 1)
                self.assertEqual((await flow.async_step_result())["type"], "create_entry")
        self.assertEqual(self.probe.await_count, 2)

    async def test_shared_deadline_299_302(self):
        started, resume = asyncio.Event(), asyncio.Event()

        async def slow(*args, **kwargs):
            started.set()
            await resume.wait()
            return A

        self.probe.side_effect = slow
        self.flow._search = self.s
        self.s.complete = True
        await self.service.subscribe(self.s)
        recovery = d.GatewaySearch(self.service, [NET])
        await self.service.subscribe(recovery)
        self.now += 299
        self.service.observe(A, ONE)
        attempt = asyncio.create_task(self.flow.async_step_result())
        await started.wait()
        restore = asyncio.create_task(recovery.check(ONE))
        await asyncio.sleep(0)
        self.now += 3
        self.s.close()
        resume.set()
        self.assertNotEqual((await attempt)["type"], "create_entry")
        self.assertEqual((await restore).coord_id, A)
        self.assertTrue(recovery.listening)
        recovery.close()
        self.assertFalse(self.service._checks)
        self.probe.assert_awaited_once()
        self.transport.close.assert_called_once()

    async def test_cancelling_one_waiter_does_not_cancel_shared_check(self):
        event = asyncio.Event()

        async def slow(*args, **kwargs):
            await event.wait()
            return A

        self.probe.side_effect = slow
        first, second = [asyncio.create_task(self.service.verify(ONE, 3030)) for _ in range(2)]
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        event.set()
        self.assertEqual((await second).coord_id, A)
        self.probe.assert_awaited_once()

    async def test_cancellation_prevents_commit(self):
        self.flow._search = self.s
        await self.s.scan(rounds=1)
        self.flow.async_set_unique_id = AsyncMock(side_effect=lambda _: self.flow.async_remove())
        self.assertEqual((await self.flow.async_step_result())["type"], "abort")
        self.assertTrue(self.s.closed)

    async def test_stop_without_any_entry(self):
        self.hass.data.clear()
        self.hass.bus = SimpleNamespace(async_listen_once=Mock())
        service = ha.gateway_discovery(self.hass)
        service._listener = self.listener
        s = d.GatewaySearch(service, [NET])
        await service.subscribe(s)
        self.hass.bus.async_listen_once.call_args.args[1](None)
        self.assertTrue(s.closed)
        self.assertIsNone(await service.verify(ONE, 3030))
        self.transport.close.assert_called_once()

    async def test_known_id_and_new_target(self):
        self.entries[A] = entry()
        self.s.local.clear()
        self.probe.side_effect = lambda host, *a, **kw: A if host == ONE else B
        self.flow._search = self.s
        await self.s.scan(rounds=1)
        self.assertEqual((await self.flow.async_step_result())["data"]["coord_id"], B)
        self.hass.config_entries.async_update_entry.assert_not_called()

    async def test_invalid_callback_results_and_rejected_persistence(self):
        move = Mock(return_value=False)
        client = base.P9SClient(ONE, expected_coord_id=A, on_host_changed=move)
        for result in (
            confirmed(TWO, B),
            confirmed(TWO, A, 5050),
            confirmed(TWO),
            d.DiscoveredGateway(TWO, 3030, A, "udp1011", monotonic()),
        ):
            client._rediscover_fn = AsyncMock(return_value=result)
            self.assertFalse(await client._try_rediscover_host(force=True))
        move.assert_not_called()
        client._rediscover_fn = AsyncMock(side_effect=lambda *_: confirmed(TWO))
        self.assertFalse(await client._try_rediscover_host(force=True))
        move.assert_called_once()
        self.assertEqual((client.host, client.ip_migration_count), (ONE, 0))

    def install(self, cid, host):
        e = self.entries[cid] = entry(cid, host)
        client = base.P9SClient(host, expected_coord_id=cid)
        rt = ha.ThinkHomeRuntime(client, cid)
        self.hass.data[ha.DOMAIN][cid] = rt
        return e, rt

    async def test_swap_offline_and_protect_active(self):
        for reverse in (False, True):
            a, ra = self.install(A, ONE)
            b, rb = self.install(B, TWO)
            changes = [(a, ra, ONE, confirmed(TWO)), (b, rb, TWO, confirmed(ONE, B))]
            rb.client.state.connected = True
            self.assertFalse(ha.commit_endpoint(self.hass, a, ra, (ONE, 3030), confirmed(TWO)))
            rb.client.state.connected = False
            if reverse:
                changes.reverse()
            for e, rt, old, gw in changes:
                self.assertTrue(ha.commit_endpoint(self.hass, e, rt, (old, 3030), gw))
                self.assertFalse(ha.commit_endpoint(self.hass, e, rt, (old, 3030), gw))
            self.assertEqual((ra.client.host, rb.client.host), (TWO, ONE))

    async def test_original_entry_repair_and_rejected_change(self):
        e, rt = self.install(A, ONE)
        opts = cf.ThinkHomeP9SOptionsFlow(e)
        opts.hass = self.hass
        self.hass.data[ha._TRANSITIONS] = {A}
        fields = {"host": TWO, "port": 3031}
        self.assertEqual((await opts.async_step_repair(fields))["errors"]["base"], "changed")
        self.hass.data[ha._TRANSITIONS].clear()
        self.probe.return_value = B
        self.assertEqual((await opts.async_step_repair(fields))["errors"]["base"], "wrong_gateway")
        self.probe.return_value = A
        self.assertEqual((await opts.async_step_repair(fields))["data"], e.options)
        self.assertEqual((e.title, rt.client.host, rt.client.port), ("Home", TWO, 3031))
        self.assertEqual(e.data["coord_id"], A)

    async def test_unload_failure_keeps_runtime(self):
        e, rt = self.install(A, ONE)
        rt.client.stop = AsyncMock()
        self.assertFalse(await ha.async_unload_entry(self.hass, e))
        self.assertIs(self.hass.data[ha.DOMAIN][A], rt)
        rt.client.stop.assert_not_called()
        self.assertFalse(self.hass.data[ha._TRANSITIONS])

    async def test_loading_before_binding_read_excludes_repair(self):
        e = self.entries[A] = entry()
        entered = asyncio.Event()

        async def loading():
            entered.set()
            await asyncio.Event().wait()

        store = Mock()
        store.async_load = loading
        with patch.object(ha, "Store", return_value=store):
            task = asyncio.create_task(ha.async_setup_entry(self.hass, e))
            await asyncio.wait_for(entered.wait(), 1)
            self.assertFalse(ha.commit_endpoint(self.hass, e, None, (ONE, 3030), confirmed(TWO), repair=True))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.hass.data[ha._TRANSITIONS])
        self.assertTrue(ha.commit_endpoint(self.hass, e, None, (ONE, 3030), confirmed(TWO), repair=True))

    async def test_cancelled_repair_cannot_write(self):
        e, rt = self.install(A, ONE)
        opts = cf.ThinkHomeP9SOptionsFlow(e)
        opts.hass = self.hass

        async def cancel(*args, **kwargs):
            opts.async_remove()
            return A

        self.probe.side_effect = cancel
        result = await opts.async_step_repair({"host": TWO, "port": 3031})
        self.assertEqual(result["type"], "abort")
        self.assertEqual(rt.client.host, ONE)
        self.hass.config_entries.async_update_entry.assert_not_called()

    async def test_healthy_endpoint_is_not_probed(self):
        _, rt = self.install(A, ONE)
        rt.client.state.connected = True
        self.service.busy = lambda h, p: ha._occupied(self.hass, h, p)
        await self.s.scan(rounds=1)
        self.probe.assert_not_called()
        self.assertFalse(self.s.results())

    async def test_repair_supersedes_pending_connection(self):
        client = base.P9SClient(ONE, expected_coord_id=A)
        writer = Mock()

        async def connect(*args):
            client.accept_endpoint(TWO, 3031)
            return None, writer

        client._connection_factory = connect
        with self.assertRaises(ConnectionError):
            await client._run_single_session()
        writer.close.assert_called_once()
        writer.write.assert_not_called()

    async def test_conflict_recheck_is_bounded_and_fail_closed(self):
        await self.service.subscribe(self.s)
        await self.s.check(ONE)
        self.service.observe(B, ONE)
        self.probe.return_value = B
        await self.s.recheck_conflicts()
        await self.s.recheck_conflicts()
        self.assertEqual(self.probe.await_count, 2)
        self.assertFalse(self.s.results())
