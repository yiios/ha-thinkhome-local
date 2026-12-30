"""Exercise the real HA flow manager with isolated configuration and simulated devices."""

import asyncio
import json
import sys
import tempfile
from ipaddress import IPv4Network
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from homeassistant import bootstrap, config_entries, const, core, loader


async def test(path):
    print("HA", const.__version__, flush=True)
    hass = core.HomeAssistant(path)
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    if hasattr(bootstrap, "async_load_base_functionality"):
        await bootstrap.async_load_base_functionality(hass)
    else:
        await hass.config_entries.async_initialize()
        await bootstrap.load_registries(hass)
    await loader.async_get_custom_components(hass)
    from custom_components import thinkhome_p9s as pkg
    from custom_components.thinkhome_p9s import config_flow as cf
    from custom_components.thinkhome_p9s import socket_repair as sr
    from custom_components.thinkhome_p9s.discovery import (
        GatewayDiscovery,
        GatewaySearch,
    )

    cid = "001AC10499998888"
    probe = AsyncMock(return_value=cid)
    service = GatewayDiscovery(probe=probe, listener=AsyncMock(return_value=(Mock(), None)))
    hass.data[pkg._DISCOVERY_KEY] = service

    announce = False
    empty_scan = False
    wider_scope = False

    async def search(hass):
        scope = GatewaySearch(service, [IPv4Network("192.168.1.0/29" if wider_scope else "192.168.1.0/30")],
                              local=["192.168.1.1"])
        if announce or empty_scan:
            async def scan_once():
                await service.subscribe(scope)
                if announce:
                    service.observe(cid, "192.168.1.2")
                scope.complete = True
            scope.scan = scan_once
        return scope

    flow = hass.config_entries.flow

    async def start():
        result = await flow.async_init(pkg.DOMAIN, context={"source": "user"})
        assert result["type"] == "progress", result
        return result["flow_id"]

    async def result(fid):
        async with asyncio.timeout(5):
            while flow.async_get(fid)["step_id"] == "user":
                await asyncio.sleep(0.02)
            return await flow.async_configure(fid)

    with (
        patch.object(cf, "new_search", search),
        patch.object(pkg, "async_setup_entry", AsyncMock(return_value=True)),
    ):
        fid = await start()
        flow.async_abort(fid)
        await asyncio.sleep(0.05)
        assert not service._subscriptions
        print("cancel OK")
        empty_scan = True
        probe.side_effect = ConnectionRefusedError
        fid = await start()
        r = await result(fid)
        assert r["step_id"] == "address" and service._subscriptions
        r = await flow.async_configure(fid, {"host": "192.168.1.2"})
        assert r["step_id"] == "assist" and not service._subscriptions
        fields = r["data_schema"]({})
        assert fields == {"host": "192.168.1.2", "port": 3030, "module_repair": False}
        probe.side_effect = TimeoutError
        r = await flow.async_configure(fid, fields)
        assert r["step_id"] == "connection" and "module_repair" not in r["data_schema"]({})
        flow.async_abort(fid)
        empty_scan = False
        print("early address and timeout OK")
        announce = True
        probe.side_effect = ConnectionRefusedError
        fid = await start()
        r = await result(fid)
        assert r["step_id"] == "announced" and not service._subscriptions, r
        assert r["description_placeholders"] == {"host": "192.168.1.2", "suffix": cid[-6:]}
        r = await flow.async_configure(fid, {"next_step_id": "recheck"})
        assert r["step_id"] == "announced", r
        probe.side_effect = None
        probe.return_value = "001AC10499998889"
        r = await flow.async_configure(fid, {"next_step_id": "recheck"})
        assert r["step_id"] == "conflict" and not hass.config_entries.async_entries(pkg.DOMAIN), r
        flow.async_abort(fid)
        probe.side_effect = ConnectionRefusedError
        test_host = "192.168.1.2"
        auth = {"confirm_host": test_host, "username": "owner", "password": "simulated-password"}
        before = dict(net_mode="client", net_protocol="TCP", net_port="4196",
                      net_ip="p-series.thinkhome.com.cn", tcp_ms="24", tcp_to="90", tcp_pass="0",
                      netb_mode="1", netb_ip="10.10.100.100", netb_protocol="TCP",
                      netb_port="18899", tcpb_to="300")
        submissions = []

        async def simulated_request(*args, challenge=False):
            if challenge:
                return
            if args:
                submissions.append(args[0])
                return
            return sr.target(before) if submissions else before

        with patch.object(sr.Module, "_request", AsyncMock(side_effect=simulated_request)):
            fid = await start()
            assert (await result(fid))["step_id"] == "announced"
            r = await flow.async_configure(fid, {"next_step_id": "module"})
            assert r["step_id"] == "module"
            r = await flow.async_configure(fid, auth)
            assert r["step_id"] == "module_confirm" and "simulated-password" not in repr(r)
            assert not submissions
            r = await flow.async_configure(fid, {"apply": True})
            assert r["step_id"] == "module_result", r
            assert submissions == [sr.changes(before)]
            backup_path = Path(path) / ".storage" / f"{pkg.DOMAIN}.socket_backup.{test_host}"
            assert json.loads(backup_path.read_bytes())["data"] == before
            print("module preview, isolated save, backup and readback OK")
            r = await flow.async_configure(fid, {})
            assert r["step_id"] == "module_result" and len(submissions) == 1
            flow.async_abort(fid)
        announce = False
        probe.side_effect = None
        probe.return_value = cid
        print("guided recheck and mismatch OK")
        fid = await start()
        r = await result(fid)
        print("initial", r["type"])
        assert r["type"] == "create_entry", r
        assert r["data"]["coord_id"] == cid
        assert len(hass.config_entries.async_entries(pkg.DOMAIN)) == 1
        assert not service._subscriptions
        service._listener = AsyncMock(side_effect=OSError())
        fid = await start()
        r = await result(fid)
        print("configured", r["type"], r["step_id"])
        assert r["type"] == "menu"
        r = await flow.async_configure(fid, {"next_step_id": "manual"})
        assert r["type"] == "form", r
        r = await flow.async_configure(fid, {"host": "192.168.1.2", "port": 3031})
        assert r["type"] == "abort" and r["reason"] == "already_configured", r
        assert hass.config_entries.async_entries(pkg.DOMAIN)[0].data["port"] == 3030
        print("duplicate protected")
        fields = {"host": "192.168.1.2", "port": 3030}
        fid = await start()
        await result(fid)
        await flow.async_configure(fid, {"next_step_id": "manual"})
        probe.side_effect = ConnectionRefusedError
        r = await flow.async_configure(fid, fields)
        assert r["step_id"] == "connection" and r["data_schema"]({}) == fields, r
        assert r["description_placeholders"] == {"host": fields["host"]}
        probe.side_effect = None
        r = await flow.async_configure(fid, fields)
        assert r["reason"] == "already_configured", r
        print("manual assistance OK")
        e = hass.config_entries.async_entries(pkg.DOMAIN)[0]
        # A known gateway announces its new IP while the user types the old one.
        service._listener = AsyncMock(return_value=(Mock(), None))
        wider_scope = empty_scan = True
        probe.side_effect = ConnectionRefusedError
        fid = await start()
        assert (await result(fid))["step_id"] == "address"
        moved = {**fields, "host": "192.168.1.3"}
        service.observe(cid, moved["host"])
        with patch.object(sr.Module, "_request", AsyncMock(side_effect=AssertionError)) as http:
            for target in (fields, moved):
                r = await flow.async_configure(fid, target)
                assert r["step_id"] == "connection" and r["data_schema"]({}) == target, r
            http.assert_not_awaited()
        flow.async_abort(fid)
        empty_scan = False
        print("known announcement retained across IP edits OK")
        options = hass.config_entries.options
        r = await options.async_init(e.entry_id)
        assert r["step_id"] == "init"
        r = await options.async_configure(r["flow_id"], {"repair": True})
        assert r["step_id"] == "repair", r
        probe.side_effect = ConnectionRefusedError
        with patch.object(sr.Module, "_request", AsyncMock(side_effect=AssertionError)) as http:
            for target in (fields, moved):
                r = await options.async_configure(r["flow_id"], target)
                assert r["step_id"] == "connection" and r["data_schema"]({}) == target, r
            probe.side_effect = None
            probe.return_value = "001AC10499998889"
            r = await options.async_configure(r["flow_id"], target)
            assert r["errors"]["base"] == "wrong_gateway" and e.data["host"] == test_host
            http.assert_not_awaited()
            probe.return_value = cid
            options.async_abort(r["flow_id"])
            print("offline identity mismatch, no HTTP OK")
        r = await options.async_init(e.entry_id)
        r = await options.async_configure(r["flow_id"], {"repair": True})
        probe.side_effect = None
        r = await options.async_configure(r["flow_id"], {"host": "192.168.1.2", "port": 3031})
        assert r["type"] == "create_entry" and e.data["port"] == 3031 and not e.options.get("repair"), r
        print("offline port repair OK")
        wider_scope = False
        service._listener = AsyncMock(return_value=(Mock(), None))
        fid = await start()
        r = await result(fid)
        assert r["step_id"] == "address", r
        r = await flow.async_configure(fid, {})
        assert r["type"] == "progress", r
        async with asyncio.timeout(4):
            while flow._progress[fid].cur_step.get("progress_action") != "waiting_known":
                await asyncio.sleep(0.02)
        probe.return_value = "001AC10499998889"
        flow._progress[fid]._search.close()
        r = await result(fid)
        assert r["step_id"] == "configured", r
        r = await flow.async_configure(fid, {"next_step_id": "retry"})
        assert r["type"] == "progress", r
        r = await result(fid)
        assert r["type"] == "create_entry", r
        print("retry OK")

    await hass.async_stop(force=True)
    print("PASS", const.__version__, flush=True)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory() as path:
        asyncio.run(test(path))
