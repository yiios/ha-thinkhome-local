"""Run directly with HA Core, in a separate process from the stub suite.

Uses a temporary HA config, real registry/Store/options manager, synthetic HTTP
request context and an in-memory wire. No server, gateway or platform startup.
"""
import asyncio
import json
import sys
from inspect import signature
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch


async def exercise(path):
    from aiohttp.test_utils import make_mocked_request
    from homeassistant import auth, bootstrap, config_entries, const, core, loader
    from homeassistant.auth.const import GROUP_ID_ADMIN
    from homeassistant.components.config.config_entries import (
        OptionManagerFlowResourceView,
    )
    from homeassistant.components.frontend.storage import async_user_store
    from homeassistant.components.http.const import KEY_AUTHENTICATED, KEY_HASS_USER
    try:
        from homeassistant.helpers.http import current_request
    except ImportError:
        from homeassistant.components.http.request_context import current_request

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
    from custom_components.thinkhome_p9s import protocol

    hass.auth = await auth.auth_manager_from_config(hass, [], [])
    request = make_mocked_request("POST", "/")
    request[KEY_HASS_USER] = await hass.auth.async_create_user("Test", group_ids=[GROUP_ID_ADMIN])
    request[KEY_AUTHENTICATED] = True
    coord, panel = "A0" * 8, "B0" * 8
    kwargs = {}
    if "discovery_keys" in signature(config_entries.ConfigEntry).parameters:
        kwargs.update(discovery_keys=MappingProxyType({}), subentries_data=())
    entry = config_entries.ConfigEntry(
        version=1, minor_version=1, domain=pkg.DOMAIN, title="Test", unique_id=coord,
        data={"host": "192.0.2.1", "coord_id": coord}, source="user", options={"keep": True}, **kwargs,
    )
    entries = hass.config_entries
    with patch.object(entries, "async_setup", AsyncMock(return_value=True)):
        await entries.async_add(entry)
    with (
        patch.object(pkg.P9SClient, "start", AsyncMock()),
        patch.object(entries, "async_forward_entry_setups", AsyncMock()),
    ):
        assert await pkg.async_setup_entry(hass, entry)
    client = hass.data[pkg.DOMAIN][entry.entry_id].client
    client.state.connected = client.state.ready = True
    client._session_bound.add(panel)
    frames = asyncio.Queue()
    client._writer = SimpleNamespace(write=frames.put_nowait, is_closing=lambda: False,
                                     drain=AsyncMock(), close=lambda: None)

    async def receive(command, data):
        frame = protocol.StreamParser5A().feed(protocol.build_5a(0, command, bytes.fromhex(data)))[0]
        await client._handle_frame(frame)

    await receive(7, coord + "0002050000010203")
    await receive(7, panel + "000506001301030401")
    manager = entries.options
    page = await manager.async_init(entry.entry_id)
    resource = OptionManagerFlowResourceView(manager)
    headers = {"Content-Type": "application/json"}

    async def resource_call(method, values=None):
        flow_id = page["flow_id"]
        req = make_mocked_request(method, resource.url.format(flow_id=flow_id),
                                  headers=headers)
        req[KEY_HASS_USER] = request[KEY_HASS_USER]
        req[KEY_AUTHENTICATED] = True
        req._read_bytes = json.dumps(values or {}).encode()
        context = current_request.set(req)
        try:
            response = await getattr(resource, method.lower())(req, flow_id)
            assert response.status == 200
            return json.loads(response.body)
        finally:
            current_request.reset(context)

    async def submit(**values):
        nonlocal page
        page = await resource_call("POST", values)
        if page["type"] == "form":
            # Reopen the exact same form twice, then post its original handle.
            # Reopening must not consume approval or roll the preview forward.
            for _ in range(2):
                refreshed = await resource_call("GET")
                for k in ("type", "step_id", "data_schema", "description_placeholders"):
                    assert refreshed.get(k) == page.get(k), (page["step_id"], k)

    def labels():
        return dict(next(v["options"] for v in page["data_schema"] if v["name"] == "choice"))

    async def choose(label, **fields):
        code = next(k for k, v in labels().items() if v.startswith(label))
        await submit(choice=code, **fields)

    def check_filter(semantic):
        detail = page["description_placeholders"]["detail"]
        mapping = json.loads(detail.split("event_data: ")[1].splitlines()[0])
        assert mapping == {
            "entry_id": entry.entry_id, "coord_id": coord, "terminal_id": panel,
            "key_num": 3, "gesture_semantic": semantic,
        }

    # The manager called without an authenticated request is observation only.
    page = await manager.async_configure(page["flow_id"], {"panel": True})
    schema = page["data_schema"].schema
    labels_without_user = next(v.container for k, v in schema.items() if str(k) == "choice")
    code = next(k for k, v in labels_without_user.items() if v.startswith("Registration"))
    page = await manager.async_configure(page["flow_id"], {"choice": code})
    choices = next(v.container for k, v in page["data_schema"].schema.items() if str(k) == "choice")
    assert not any(v.startswith("Verify key") for v in choices.values())
    manager.async_abort(page["flow_id"])
    token = current_request.set(request)
    try:
        async def set_locale(language):
            store = await async_user_store(hass, request[KEY_HASS_USER].id)
            locale = {"language": language}
            if isinstance(store, tuple):
                backend, data = store
                data["language"] = locale
                await backend.async_save(data)
            else:
                await store.async_set_item("language", locale)

        # Frontend settings belong to the actor, not the entry or installation.
        first = request[KEY_HASS_USER]
        headers["Accept-Language"] = "en-US"
        await set_locale("zh-Hans")
        page = await manager.async_init(entry.entry_id)
        await submit(panel=True)
        assert "登记与校准" in labels().values()
        assert "直接设置绑定" in labels().values()
        assert "可按逻辑键号和手势直接设置。编号不代表实物位置。" in page["description_placeholders"]["detail"]
        await choose("已有 HA 事件")
        assert "查看最新上报" in labels().values()
        await choose("完成")
        request[KEY_HASS_USER] = await hass.auth.async_create_user("Second", group_ids=[GROUP_ID_ADMIN])
        headers["Accept-Language"] = "zh-CN"
        page = await manager.async_init(entry.entry_id)
        await submit(panel=True)
        assert "刷新" in labels().values()
        await set_locale("en")
        await choose("刷新")
        assert "Registration and calibration" in labels().values()
        await choose("Done")
        # A saved unsupported locale must beat a Simplified Chinese browser.
        for language in ("zh-Hant", "zh-TW", "zh-HK", "zh-MO", "de"):
            await set_locale(language)
            page = await manager.async_init(entry.entry_id)
            await submit(panel=True)
            assert "Registration and calibration" in labels().values()
            assert "Set binding directly" in labels().values()
            assert ("Set a binding by logical key number and gesture. Numbers do not identify physical positions."
                    in page["description_placeholders"]["detail"])
            await choose("Done")
        request[KEY_HASS_USER] = first
        page = await manager.async_init(entry.entry_id)
        await submit(panel=True)
        await choose("完成")
        assert frames.empty() and entry.options == {"keep": True}
        await set_locale("en")

        # Existing users with no writable evidence can obtain a scoped filter.
        runtime = hass.data[pkg.DOMAIN][entry.entry_id]
        runtime.read_only = True
        page = await manager.async_init(entry.entry_id)
        await submit(panel=True)
        await choose("Existing HA")
        assert "event_data:" not in page["description_placeholders"]["detail"]
        await receive(0x90, panel + "fffe01816100000300000002")
        await choose("Read latest")
        check_filter("double")
        await choose("Done")
        assert page["type"] == "abort" and frames.empty()
        assert not client.panel_snapshot()["records"]
        runtime.read_only = False
        page = await manager.async_init(entry.entry_id)
        await submit(panel=True, read_only=True, rescan_now=True)
        assert page["step_id"] == "panel_keys"
        await choose("Registration")
        await choose("Verify key")
        await choose("Preview", layout="A", orientation="front", page="main", position="left",
                     number="3", kind="ordinary", basis="installation", g1=True, verified=True)
        await choose("Apply", local=True, confirm=True)
        assert page["step_id"] == "panel_result"
        assert client.panel_snapshot()["evidence"]["panels"] and frames.empty()
        await choose("Refresh")
        await choose("Key 3")
        await choose("Single")
        await choose("Register spare")
        await choose("Send HA")
        task = asyncio.create_task(choose("Apply", idle=True, loss=True, confirm=True))
        frame = await asyncio.wait_for(frames.get(), 2)
        assert protocol.StreamParser5A().feed(frame)[0].data[13:].hex() == "0f610000013000000301"
        await receive(0x90, panel + "fffe011f610000013000000301")
        await task
        assert client.panel_snapshot()["records"][0]["state"] == "bound"
        check_filter("single")
        await choose("Refresh")
        await choose("Key 3")
        await choose("Single")
        check_filter("single")
        await choose("Back")
        await choose("Back")
        await choose("Done")
        assert page["type"] == "abort" and page["reason"] == "panel_done"
        assert entry.options == {"keep": True} and frames.empty()
        print("PASS", const.__version__, "user locale, browser fallback, GET/POST, storage, event, options")
    finally:
        current_request.reset(token)
        await hass.async_stop(force=True)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with TemporaryDirectory() as temp:
        asyncio.run(exercise(temp))
