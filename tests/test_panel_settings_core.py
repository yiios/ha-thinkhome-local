"""Run with HA Core Python -IB tests/test_panel_settings_core.py, outside the stub suite.

Real platforms, registries, Store and options views. Synthetic requests and discovery,
no HTTP listener or gateway. Add --retry to fail the local settlement after the ACK.
"""
import asyncio
from inspect import signature
import json
from pathlib import Path
import shutil
import socket
import sys
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode


DOMAIN = "thinkhome_p9s"
FIRST, SECOND, LAMP, OTHER = ("B1" * 8, "B2" * 8, "C1" * 8, "B3" * 8)
SUFFIX = "panel_key_settings"


async def exercise(path, retry):
    from homeassistant import auth, bootstrap, config_entries, const, core, loader
    from homeassistant.components.http import HomeAssistantHTTP
    from homeassistant.components.network import network, util
    from homeassistant.setup import async_setup_component

    hass = core.HomeAssistant(str(path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    if hasattr(bootstrap, "async_load_base_functionality"):
        await bootstrap.async_load_base_functionality(hass)
    else:
        await hass.config_entries.async_initialize()
        await bootstrap.load_registries(hass)
    await loader.async_get_custom_components(hass)
    hass.auth = await auth.auth_manager_from_config(hass, [], [])
    from custom_components import thinkhome_p9s as pkg

    assert Path(pkg.__file__).parent == path / "custom_components" / DOMAIN
    with (
        patch.object(HomeAssistantHTTP, "async_bind", AsyncMock(), create=True),
        patch.object(HomeAssistantHTTP, "start", AsyncMock()),
        patch.object(HomeAssistantHTTP, "stop", AsyncMock()),
        patch.object(network, "async_load_adapters", AsyncMock(return_value=[])),
        patch.object(util, "async_get_source_ip", return_value="127.0.0.1"),
        patch.object(pkg.P9SClient, "start", AsyncMock()),
    ):
        try:
            assert await async_setup_component(hass, DOMAIN, {})
            await check(hass, retry)
        finally:
            await hass.async_stop(force=True)
    return const.__version__


async def check(hass, retry):
    from aiohttp.test_utils import make_mocked_request
    from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
    from homeassistant.components.config.config_entries import (
        OptionManagerFlowIndexView, OptionManagerFlowResourceView,
    )
    from homeassistant.components.http.const import KEY_AUTHENTICATED, KEY_HASS_USER
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.exceptions import HomeAssistantError, Unauthorized
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    try:
        from homeassistant.helpers.http import current_request
    except ImportError:
        from homeassistant.components.http.request_context import current_request
    from custom_components.thinkhome_p9s import protocol

    entries = hass.config_entries
    entities, devices = er.async_get(hass), dr.async_get(hass)
    admin = await hass.auth.async_create_user("Admin", group_ids=[GROUP_ID_ADMIN])
    colleague = await hass.auth.async_create_user("Another admin", group_ids=[GROUP_ID_ADMIN])
    member = await hass.auth.async_create_user("Member", group_ids=[GROUP_ID_USER])
    assert admin.is_admin and not member.is_admin
    frames, sent = [], asyncio.Event()

    async def receive(client, cmd, tid, body):
        raw = protocol.build_5a(0, cmd, bytes.fromhex(tid + body))
        frame, = protocol.StreamParser5A().feed(raw)
        await client._handle_frame(frame)

    async def setup(index, panels):
        coord = f"A{index}" * 8
        extra = {}
        if "discovery_keys" in signature(ConfigEntry).parameters:
            extra.update(discovery_keys=MappingProxyType({}), subentries_data=())
        entry = ConfigEntry(
            version=3, minor_version=1, domain=DOMAIN, title="Fixture", unique_id=coord,
            data={"host": f"192.0.2.{index}", "coord_id": coord}, source="user",
            options={"keep": True}, **extra,
        )
        await entries.async_add(entry)
        runtime = hass.data[DOMAIN][entry.entry_id]
        client = runtime.client
        def write(raw):
            frames.append((index, raw))
            sent.set()

        client._writer = SimpleNamespace(write=write, is_closing=lambda: False,
                                         drain=AsyncMock(), close=lambda: None)
        client.state.connected = client.state.ready = True
        await receive(client, 7, coord, "0002050000011D01")
        for num, tid in enumerate(panels, 1):
            client._session_bound.add(tid)
            await receive(client, 7, tid, f"0005060013010304{num:02X}")
        if index == 1:
            client._session_bound.add(LAMP)
            await receive(client, 7, LAMP, "000506000B01030401")
        await hass.async_block_till_done()
        return entry, runtime

    entry, runtime = await setup(1, (FIRST, SECOND))
    other, foreign = await setup(2, (OTHER,))
    index = OptionManagerFlowIndexView(entries.options)
    resource = OptionManagerFlowResourceView(entries.options)

    async def request(page=None, data=None, *, method="post", ids=(), actor=admin, owner=entry):
        view = resource if page else index
        args = (page["flow_id"],) if page else ()
        url = resource.url.format(flow_id=args[0]) if page else index.url
        if ids:
            url += "?" + urlencode([("thinkhome_panel", did) for did in ids])
        req = make_mocked_request(method.upper(), url, headers={
            "Content-Type": "application/json", "Accept-Language": "en",
        })
        req[KEY_AUTHENTICATED] = True
        req[KEY_HASS_USER] = actor
        req._read_bytes = json.dumps((data or {}) if page else {"handler": owner.entry_id}).encode()
        token = current_request.set(req)
        try:
            res = await getattr(view, method)(req, *args)
            assert res.status == 200, res.status
            return json.loads(res.body)
        finally:
            current_request.reset(token)

    def row(owner, tid, suffix):
        hit, = [r for r in er.async_entries_for_config_entry(entities, owner.entry_id)
                if r.unique_id.endswith(f"_{tid.lower()}_{suffix}")]
        assert hit.device_id and not hit.disabled_by and hit.platform == DOMAIN
        return hit

    def settings(owner, tid):
        clock = row(owner, tid, "panel_show_time")
        button = row(owner, tid, SUFFIX)
        assert button.domain == "button" and button.device_id == clock.device_id
        assert button.entity_category == clock.entity_category == "config"
        assert hass.states.get(button.entity_id).attributes["thinkhome_panel_entry"] == owner.entry_id
        return button

    def choice(page, text):
        field, = [f for f in page["data_schema"] if f["name"] == "choice"]
        handle, = [k for k, label in field["options"] if text in label]
        return {"choice": handle}

    def direct(page, number):
        assert page.get("step_id") == "panel_direct", (page.get("step_id"), page.get("reason"))
        assert [x["name"] for x in page["data_schema"]] == ["number", "gesture", "choice"]
        assert f"#{number}" in page["description_placeholders"]["detail"]

    def result_actions(page, *expected):
        assert page["step_id"] == "panel_result"
        field, = page["data_schema"]
        assert field["name"] == "choice" and field["type"] == "select"
        assert [label for _, label in field["options"]] == [*expected, "Done"]

    saves = []
    stores = (runtime.bindings_store._backend, foreign.bindings_store._backend)
    save = type(stores[0]).async_save

    async def disk_record():
        # Inspect HA's actual entry file, independent of the client's live snapshot.
        data = json.loads(await asyncio.to_thread(Path(stores[0].path).read_bytes))
        assert data["key"] == f"thinkhome_p9s_panel_bindings.{entry.entry_id}"
        return data["data"]

    async def count_save(obj, data, *args, **kwargs):
        if obj in stores:
            saves.append((stores.index(obj), data["pending"] is not None))
            if retry and len(saves) == 3:
                assert obj is stores[0] and not data["pending"] and data["records"][0]["state"] == "bound"
                raise OSError("Synthetic settlement failure")
        return await save(obj, data, *args, **kwargs)

    async def unchanged():
        await hass.async_block_till_done()
        assert not frames and not saves
        for owner, rt in ((entry, runtime), (other, foreign)):
            assert dict(owner.options) == {"keep": True}
            snap = rt.client.panel_snapshot()
            assert not any(snap["evidence"].values())
            assert not any(snap[k] for k in ("records", "pending", "blocks", "learning_active"))

    with patch.object(type(stores[0]), "async_save", count_save):
        # Normal integration options must still offer both panels and the original editor.
        page = await request()
        assert page["step_id"] == "init"
        assert "thinkhome_panel" not in {x["name"] for x in page["data_schema"]}
        clock_id = row(entry, SECOND, "panel_show_time").device_id
        reopened = await request(page, method="get", ids=(clock_id,))
        assert reopened["step_id"] == "init" and reopened["data_schema"] == page["data_schema"]
        page = await request(page, {"panel": True})
        assert page["step_id"] == "panel"
        choice(page, "#2")
        page = await request(page, choice(page, "#1"))
        assert page["step_id"] == "panel_keys"
        page = await request(page, choice(page, "Set binding directly"))
        direct(page, 1)
        await request(page, method="delete")
        await unchanged()

        one, two = settings(entry, FIRST), settings(entry, SECOND)
        a, b = one.device_id, two.device_id
        c = settings(other, OTHER).device_id
        lamp = row(entry, LAMP, "ch1").device_id
        assert len({a, b, c, lamp}) == 4
        shortcuts = [r.device_id for r in entities.entities.values() if r.unique_id.endswith("_" + SUFFIX)]
        assert len(shortcuts) == 3 and set(shortcuts) == {a, b, c}
        for ids in (("",), (" " + b,), (SECOND,), ("f" * 32,), (lamp,), (c,), (a, b), (b, b)):
            assert (await request(ids=ids))["type"] == "abort", ids
        assert (await request(ids=(b,), owner=other))["type"] == "abort"
        try:
            await request(ids=(b,), actor=member)
        except Unauthorized:
            pass
        else:
            raise AssertionError("Core accepted non-admin options request")
        for obj, key, value in ((runtime, "read_only", True), (runtime.client.state, "connected", False),
                                (runtime.client.state, "ready", False)):
            with patch.object(obj, key, value):
                assert (await request(ids=(b,)))["type"] == "abort", key
        await unchanged()

        # Direct service invocation (no browser intercept) must only explain the fallback.
        try:
            await hass.services.async_call("button", "press", {"entity_id": two.entity_id}, blocking=True)
        except HomeAssistantError as exc:
            assert "配置" in str(exc) or "configure" in str(exc).lower(), str(exc)
        else:
            raise AssertionError("No guidance for a button press without JS")
        await unchanged()

        first, second = await request(ids=(a,)), await request(ids=(b,))
        direct(first, 1)
        direct(second, 2)
        assert first["flow_id"] != second["flow_id"]
        # A later query cannot redirect a live flow or regenerate its handles.
        refreshed = await request(second, method="get", ids=(a,))
        direct(refreshed, 2)
        assert refreshed["data_schema"] == second["data_schema"]
        await request(first, method="delete")

        async def preview(start):
            review = await request(start, dict(choice(start, "Send HA event"), number="7", gesture="2"))
            assert review["step_id"] == "panel_review"
            assert "#2" in review["description_placeholders"]["detail"]
            assert {x["name"] for x in review["data_schema"]} == {"choice", "logical", "overwrite"}
            await unchanged()
            return review

        review = await preview(second)
        back = await request(review, choice(review, "Back without applying"))
        direct(back, 2)
        review = await preview(back)
        await request(review, method="delete")
        review = await preview(await request(ids=(b,)))
        missing = await request(review, dict(choice(review, "Apply"), logical=True))
        result_actions(missing)
        assert missing["description_placeholders"]["detail"] == "Verification incomplete. Cancelled."
        await request(missing, method="delete")
        review = await preview(await request(ids=(b,)))
        result = await request(review, dict(choice(review, "Apply"), logical=True, overwrite=True),
                               actor=colleague)
        assert result["type"] == "abort"
        review = await preview(await request(ids=(b,)))
        with patch.object(runtime, "read_only", True):
            result = await request(review, dict(choice(review, "Apply"), logical=True, overwrite=True))
            assert result["type"] == "abort"
        await unchanged()

        # Only explicit confirmation may create evidence and send one frame to panel two.
        review = await preview(await request(ids=(b,)))
        submit = dict(choice(review, "Apply"), logical=True, overwrite=True)
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(request(review, submit))
            await asyncio.wait_for(sent.wait(), 3)
            expected = bytes.fromhex("00" + SECOND + "000000000F610000013000000702")
            assert frames == [(1, protocol.build_5a(0, 0x10, expected))]
            assert runtime.client.panel_snapshot()["pending"] and not task.done()
            before_ack = await disk_record()
            assert before_ack["pending"] and not before_ack["records"]
            await receive(runtime.client, 0x90, SECOND, "FFFE011F610000013000000702")
        result = task.result()
        assert saves == [(0, False), (0, True), (0, False)]
        if retry:
            result_actions(result, "Retry local save only")
            assert "Local save failed" in result["description_placeholders"]["detail"]
            assert runtime.client.panel_snapshot()["storage_retry"] == "transaction"
            assert await disk_record() == before_ack
            result = await request(result, choice(result, "Retry local save only"))
            assert "Saved locally" in result["description_placeholders"]["detail"]
        else:
            assert "Gateway confirmed" in result["description_placeholders"]["detail"]
        result_actions(result)
        done = await request(result, choice(result, "Done"))
        assert done["type"] == "abort" and done["reason"] == "panel_done"
        await hass.async_block_till_done()
        snap = runtime.client.panel_snapshot()
        record, = snap["records"]
        assert record["state"] == "bound" and record["source"] == "gateway"
        assert record["slot"]["panel_tid"] == SECOND and not snap["pending"]
        stored = await disk_record()
        assert not stored["pending"] and not stored["blocks"]
        assert stored["records"] == [record] and record["previous"] is None
        slot = record["slot"]
        assert (slot["entry_id"], slot["coord_id"]) == (entry.entry_id, entry.data["coord_id"])
        assert (slot["key_num"], slot["gesture"], record["binding"]["target_type"]) == (7, 2, 0x30)
        assert set(snap["evidence"]["panels"]) == {SECOND}
        assert not snap["storage_retry"] and not snap["storage_error"]
        assert saves == [(0, False), (0, True), (0, False)] + [(0, False)] * retry
        assert len(frames) == 1
        assert not foreign.client.panel_snapshot()["records"]
        assert entry.options == other.options == {"keep": True}

        # Disable last because HA may unload entities after registry changes.
        page = await request(ids=(b,))
        review = await request(page, dict(choice(page, "Send HA event"), number="8", gesture="2"))
        assert review["step_id"] == "panel_review"
        entities.async_update_entity(two.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
        await hass.async_block_till_done()
        result = await request(review, dict(choice(review, "Apply"), logical=True, overwrite=True))
        assert result["type"] == "abort"
        assert (await request(ids=(b,)))["type"] == "abort"
        devices.async_update_device(a, disabled_by=dr.DeviceEntryDisabler.USER)
        await hass.async_block_till_done()
        assert (await request(ids=(a,)))["type"] == "abort"
        assert len(frames) == 1 and len(saves) == 3 + retry
        assert runtime.client.panel_snapshot()["records"] == snap["records"]


if __name__ == "__main__":
    if not __debug__ or sys.argv[1:] not in ([], ["--retry"]):
        raise SystemExit("Run with assertions enabled and optional --retry")
    retry = "--retry" in sys.argv
    attempts = []

    def offline(event, args):
        if event in {"socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo"}:
            attempts.append(event)
            raise PermissionError(event)

    sys.addaudithook(offline)
    with TemporaryDirectory() as temp, patch.object(socket, "has_ipv6", False):
        config = Path(temp).resolve()
        package = Path("custom_components") / DOMAIN
        shutil.copytree(Path(__file__).resolve().parents[1] / package, config / package,
                        ignore=shutil.ignore_patterns("__pycache__"))
        sys.path.insert(0, str(config))
        version = asyncio.run(exercise(config, retry))
    assert not attempts, attempts
    print("PASS", version, "scoped options, original entry, 1 simulated TX, ACK,",
          "local retry" if retry else "normal settlement", "network 0")
