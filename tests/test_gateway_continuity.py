"""Exercise five independent HA entries over socket pairs without a LAN."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_thinkhome_p9s as fx
from custom_components import thinkhome_p9s as pkg


class TestGatewayContinuity(unittest.IsolatedAsyncioTestCase):
    async def test_foreign_beats_disconnects_and_reload_are_isolated(self):
        hass = SimpleNamespace(
            data={}, bus=SimpleNamespace(async_listen_once=lambda *args: lambda: None),
            config_entries=SimpleNamespace(
                async_update_entry=lambda *args, **kwargs: None,
                async_forward_entry_setups=AsyncMock(),
                async_unload_platforms=AsyncMock(return_value=True),
            ),
        )
        hosts = [f"192.0.2.{i}" for i in range(1, 6)]
        ids = [f"{i:016X}" for i in range(101, 106)]
        entries = [
            SimpleNamespace(
                data={"host": host, "coord_id": coord}, entry_id=str(i), title="Test",
                options={"read_only": True, "early_ack_trial": i in (1, 4)},
                async_on_unload=self.addCleanup, add_update_listener=lambda fn: lambda: None,
            )
            for i, (host, coord) in enumerate(zip(hosts, ids))
        ]
        gateways = [
            fx.InMemoryMockP9S(coord_id=coord, devices=[
                (f"{i:016X}", fx.HW_TYPE_P9S, (1, 27, 42), 0, False)
            ])
            for i, coord in enumerate(ids, 201)
        ]
        clients = []

        def create(**kwargs):
            gateway = gateways[hosts.index(kwargs["host"])]
            client = fx.P9SClient(
                **kwargs, connection_factory=gateway.connect, post_login_wait=.02,
                bind_interval=.001, reconnect_delays=(.04,), discovery_window=.16, read_timeout=8,
            )
            clients.append(client)
            return client

        async def wait_for(predicate):
            async with asyncio.timeout(5):
                while not predicate():
                    await asyncio.sleep(.01)

        async def check(expected):
            current = [pkg.get_runtime(hass, entry).client for entry in entries]
            await wait_for(lambda: all(c.state.ready for c in current))
            self.assertEqual([g.login_count for g in gateways], expected)
            self.assertEqual([c.state.coord_id for c in current], ids)
            self.assertEqual([c.heartbeat_diagnostics()["early_ack_enabled"] for c in current],
                             [False, True, False, False, True])
            before = [g.hb_acks_received for g in gateways]
            for i, gateway in enumerate(gateways):
                writer = gateway._writers[-1]
                for coord in (ids[(i + 1) % len(ids)], ids[i]):
                    writer.write(fx.build_5a(0, 4, bytes.fromhex(coord)))
                await writer.drain()
            await wait_for(lambda: [g.hb_acks_received for g in gateways] == [n + 1 for n in before])
            for client in current:
                stats = client.heartbeat_diagnostics()["current"]
                self.assertEqual(stats["unmatched_heartbeats"], stats["heartbeat_rx"])
                self.assertEqual(stats["normal_writes"], stats["heartbeat_rx"])

        try:
            with patch.object(pkg, "P9SClient", side_effect=create):
                await asyncio.gather(*(pkg.async_setup_entry(hass, e) for e in entries))
                expected = [1] * 5
                await check(expected)
                for i in (1, 4, 1, 4):
                    expected[i] += 1
                    gateways[i]._writers[-1].close()
                    await wait_for(lambda: gateways[i].login_count == expected[i])
                    await check(expected)
                self.assertTrue(await pkg.async_unload_entry(hass, entries[1]))
                self.assertTrue(await pkg.async_setup_entry(hass, entries[1]))
                await check([1, 4, 1, 1, 3])
                self.assertFalse(any(g.cmd10_received for g in gateways))
        finally:
            for client in clients:
                await client.stop()
            for gateway in gateways:
                await gateway.stop()


class TestHeartbeatPreference(unittest.IsolatedAsyncioTestCase):
    """Real entry setup and frame handler, with isolated storage and a synthetic clock."""

    def setUp(self):
        from custom_components.thinkhome_p9s import client as mod

        self.mod = mod
        self.clock = self.enterContext(patch.object(mod, "monotonic", return_value=51))
        self.enterContext(patch.object(mod.P9SClient, "start", new_callable=AsyncMock))
        self.hass = SimpleNamespace(
            data={}, bus=SimpleNamespace(async_listen_once=lambda *args: lambda: None),
            config_entries=SimpleNamespace(
                async_update_entry=lambda entry, *, data: setattr(entry, "data", data),
                async_forward_entry_setups=AsyncMock(),
            ),
        )
        self.entries = [
            SimpleNamespace(
                data={"host": f"192.0.2.{i}", "coord_id": f"{i:016X}"}, entry_id=str(i),
                title="Gateway", options={}, async_on_unload=self.addCleanup,
                add_update_listener=lambda fn: lambda: None,
            ) for i in (1, 2)
        ]

    async def load(self, index=0):
        entry = self.entries[index]
        await pkg.async_setup_entry(self.hass, entry)
        client = pkg.get_runtime(self.hass, entry).client
        client._send_raw = AsyncMock()
        client.state.connected = client.state.ready = True
        return client

    def early(self, client):
        for _ in range(2):
            client._finish_heartbeat_session(self.mod._HeartbeatSession(
                started=0, ready=1, received=1, normal_writes=1, first_beat=21,
                last_beat=21, last_rx=21, outcome="ConnectionResetError"))

    def begin(self, client):
        client._hb_session = self.mod._HeartbeatSession(
            started=0, ready=1, mode=client.heartbeat_diagnostics()["mode"])

    async def receive(self, client, version=None, coord=None):
        data = bytes.fromhex(coord or client.expected_coord_id)
        if version:
            data += bytes((0, 2, 5, 0, 0, *version))
        frame, = fx.StreamParser5A().feed(fx.build_5a(0, 7 if version else 4, data))
        await client._handle_frame(frame)

    async def learn(self, client):
        self.early(client)
        self.assertEqual(client.heartbeat_diagnostics()["mode"], "cmd06_trial")
        self.begin(client)
        await self.receive(client, (3, 15, 1))
        for offset in (20, 40, 65, 85, 105, 125):
            self.assertNotIn("cmd06_preference", self.entries[0].data)
            self.clock.return_value = offset
            await self.receive(client)
        self.assertEqual(client.heartbeat_diagnostics()["mode"], "cmd06")
        self.assertEqual(client._send_raw.await_count, 6)
        self.assertEqual(self.entries[0].data["cmd06_preference"],
                         dict(coord_id=client.expected_coord_id, fw="3.15.1", early=True))

    async def test_automatic_reload_dhcp_and_isolated_revert(self):
        first, peer = await self.load(), await self.load(1)
        await self.learn(first)
        self.assertNotIn("cmd06_preference", self.entries[1].data)
        self.entries[0].data["host"] = "192.0.2.8"
        restored = await self.load()
        self.assertTrue(restored.heartbeat_diagnostics()["cmd06_restored"])
        self.begin(restored)
        await self.receive(restored)
        restored._send_raw.assert_awaited_once_with(bytes.fromhex("5AA5000106F95BB5"))
        restored._hb_session.outcome = "read_timeout"
        restored._finish_heartbeat_session(restored._hb_session)
        self.assertEqual(restored.heartbeat_diagnostics()["cooldown_s"], 1800)
        self.assertNotIn("cmd06_preference", self.entries[0].data)
        self.assertEqual((await self.load()).heartbeat_diagnostics()["mode"], "normal")
        self.assertEqual(peer.heartbeat_diagnostics()["cooldown_s"], 0)
        self.assertEqual(peer.heartbeat_diagnostics()["mode"], "normal")
        peer._send_raw.assert_not_awaited()

    async def test_explicit_opt_out_and_other_gateway_cannot_inherit(self):
        entry = self.entries[0]
        entry.options["early_ack_trial"] = False
        client = await self.load()
        self.early(client)
        self.assertEqual(client.heartbeat_diagnostics()["mode"], "normal")
        entry.options["early_ack_trial"] = True
        await self.learn(client)
        entry.data["coord_id"] = "F" * 16
        self.assertEqual((await self.load()).heartbeat_diagnostics()["mode"], "normal")
        entry.data["coord_id"] = client.expected_coord_id
        restored = await self.load()
        self.assertEqual(restored.heartbeat_diagnostics()["mode"], "cmd06")
        entry.options["early_ack_trial"] = False
        await pkg._async_update_listener(self.hass, entry)
        self.assertNotIn("cmd06_preference", entry.data)
        self.assertEqual((await self.load()).heartbeat_diagnostics()["mode"], "normal")

    async def test_changed_firmware_before_first_ack_and_after_reply(self):
        await self.learn(await self.load())
        entry = self.entries[0]
        original = entry.data.copy()
        for already_sent in (False, True):
            entry.data = original.copy()
            client = await self.load()
            self.begin(client)
            await self.receive(client, (4, 0, 0), "F" * 16)
            self.assertEqual(client.heartbeat_diagnostics()["mode"], "cmd06")
            if already_sent:
                await self.receive(client)
            await self.receive(client, (4, 0, 0))
            self.assertNotIn("cmd06_preference", entry.data)
            await self.receive(client)
            expected = 6 if already_sent else 0x16
            self.assertEqual([call.args[0][4] for call in client._send_raw.await_args_list],
                             [expected] * (1 + already_sent))
            client._hb_session.outcome = "rescan"
            client._finish_heartbeat_session(client._hb_session)
            self.assertEqual(client.heartbeat_diagnostics()["mode"], "normal")

    async def test_verified_mode_survives_planned_stop_and_failed_challenge(self):
        await self.learn(await self.load())
        client = await self.load()
        for result in ("stopped", "rescan", "control_reconnect", "_WrongGatewayError"):
            client._finish_heartbeat_session(self.mod._HeartbeatSession(
                started=0, mode="cmd06", outcome=result))
            self.assertIn("cmd06_preference", self.entries[0].data)
            self.assertEqual(client.heartbeat_diagnostics()["mode"], "cmd06")
        client._finish_heartbeat_session(self.mod._HeartbeatSession(
            started=0, ready=1, mode="cmd06", outcome="read_timeout"))
        self.assertNotIn("cmd06_preference", self.entries[0].data)
        self.assertEqual(client.heartbeat_diagnostics()["mode"], "normal")
