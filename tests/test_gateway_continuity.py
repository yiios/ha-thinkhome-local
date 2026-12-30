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
