"""ThinkHome Local Home Assistant integration (universal + K8pro binding edition)."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
import logging
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

try:
    from homeassistant.helpers.storage import Store
except ImportError:  # pragma: no cover - lightweight offline unit test stubs
    Store = None  # type: ignore[assignment,misc]

from .client import P9SClient
from .discovery import GatewayDiscovery, GatewaySearch, subnet_prefix_from_ip
from .const import (
    CONF_AC_SCAN_ONCE,
    CONF_SHORT_ACK_COORD,
    CONF_CMD06_PREFERENCE,
    CONF_COORD_ID,
    CONF_EARLY_ACK,
    CONF_READ_ONLY,
    CONF_RESCAN_NOW,
    DEFAULT_PORT,
    DOMAIN,
    DiscoveredTerminal,
    EVENT_ENERGY_QUERY,
    EVENT_PANEL_BUTTON_PRESS,
    EVENT_SECURITY,
    EVENT_WORK_REMINDER,
    FAM_CURTAIN,
    FAM_KEYPAD_10,
    FAM_PANEL_BIND,
    FAM_PANEL_BIND_EXT,
    FAM_PANEL_SYNC,
    NAME_TO_PANEL_CLIMATE_TYPE,
    NAME_TO_PANEL_CURTAIN_ACTION,
    NAME_TO_PANEL_GESTURE,
    NAME_TO_PANEL_NIGHT_MODE,
    NAME_TO_PANEL_TARGET_TYPE,
    PANEL_CLIMATE_TYPE_MAP,
    PANEL_CURTAIN_ACTION_MAP,
    PANEL_CURTAIN_ACTION_OPEN,
    PANEL_GESTURE_MAP,
    PANEL_GESTURE_SINGLE,
    PANEL_ITEM_POWER,
    PANEL_ITEM_TEMP,
    PANEL_ITEM_TIME,
    PANEL_NIGHT_MODE_MAP,
    PANEL_OP_BG_COLOR,
    PANEL_OP_CLIMATE_BIND,
    PANEL_OP_IND_COLOR,
    PANEL_TARGET_TYPE_MAP,
    PLATFORMS,
    STORAGE_KEY_BINDINGS,
    STORAGE_VERSION_BINDINGS,
)
from .panel_store import PanelStore
from .protocol import (
    FA_OP_AREFACTION,
    FA_OP_ASSIST_WARM,
    FA_OP_BYPASS,
    FA_OP_EXHAUST_FAN,
    FA_OP_MODE,
    FA_OP_PANEL_LOCK,
    FA_OP_POWER,
    FA_OP_SUPPLY_FAN,
    FA_OP_TARGET_HUM,
    normalize_tid,
)

_LOGGER = logging.getLogger(__name__)

_SERVICES_REGISTERED_KEY = "_services_registered"


@dataclass
class ThinkHomeRuntime:
    client: P9SClient
    coord_id: str
    read_only: bool = False
    bindings_store: Any = None
    unloading: bool = False

    @property
    def terminals(self) -> dict[str, DiscoveredTerminal]:
        """Live terminals discovered dynamically from P9S (never statically locked)."""
        return self.client.state.discovered_terminals

    @property
    def write_allowed(self) -> bool:
        return not self.read_only and not self.unloading


def panel_authorizer(hass: HomeAssistant, entry: ConfigEntry, runtime: ThinkHomeRuntime, user_id: str):
    """Bind a trusted HA request identity to this live instance, never to form data."""
    async def authorize() -> bool:
        if not isinstance(user_id, str) or not user_id.strip() or entry is None:
            return False
        try:
            user = await hass.auth.async_get_user(user_id)
            return bool(
                user and user.is_admin is True and user.is_active is True
                and getattr(user, "id", user_id) == user_id
                and entry.entry_id not in hass.data.get(_TRANSITIONS, ())
                and hass.config_entries.async_get_entry(entry.entry_id) is entry
                and hass.data.get(DOMAIN, {}).get(entry.entry_id) is runtime
                and runtime.write_allowed and not entry.options.get(CONF_READ_ONLY, False)
                and entry.data.get(CONF_COORD_ID, "").upper() == runtime.coord_id
                and runtime.client.state.coord_id == runtime.coord_id
                and sum(isinstance(rt, ThinkHomeRuntime) and rt.coord_id == runtime.coord_id
                        for rt in hass.data[DOMAIN].values()) == 1
            )
        except Exception:  # An unavailable auth provider cannot authorize a write.
            return False

    return authorize


async def _panel_service_auth(hass: HomeAssistant, call: Any, rt: ThinkHomeRuntime):
    user_id = getattr(getattr(call, "context", None), "user_id", None)
    if not user_id or {"authorize", "register_spare", "spare_grant", "evidence", "originals"} & call.data.keys():
        raise HomeAssistantError("仅限管理员，备用手势请通过面板按键流程单独登记。")
    entry_id = next((k for k, value in hass.data[DOMAIN].items() if value is rt), None)
    get_entry = getattr(getattr(hass, "config_entries", None), "async_get_entry", None)
    entry = get_entry(entry_id) if entry_id and get_entry else None
    authorize = panel_authorizer(hass, entry, rt, user_id)
    if not await authorize():
        raise HomeAssistantError("请核对管理员权限、网关归属及只读设置。")
    return authorize


def _service_tid(raw: Any) -> str:
    if not isinstance(raw, str):
        raise HomeAssistantError("终端 TID 必须是字符串。")
    try:
        return normalize_tid(raw)
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err


def _resolve_runtime_for_tid(hass: HomeAssistant, tid: str, *, strict: bool = False) -> ThinkHomeRuntime:
    entries: dict[str, Any] = hass.data.get(DOMAIN, {})
    runtimes = [v for v in entries.values() if isinstance(v, ThinkHomeRuntime)]
    if not runtimes:
        raise HomeAssistantError("未找到运行中的 ThinkHome P9S 网关实例。")
    tid_up = _service_tid(tid)
    matches = [rt for rt in runtimes if tid_up in rt.terminals or tid_up == rt.coord_id.upper()]
    if len(matches) == 1:
        return matches[0]
    if not strict and len(runtimes) == 1:
        return runtimes[0]
    raise HomeAssistantError("无法唯一确定终端所属的网关，未发送指令。")


def _owns_terminal(hass: HomeAssistant, client: P9SClient, tid: str) -> bool:
    try:
        return _resolve_runtime_for_tid(hass, tid).client is client
    except HomeAssistantError:
        return False


def _boolean(raw: Any) -> bool:
    """Service calls from automations may bypass UI selectors."""
    if isinstance(raw, (bool, int)) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in ("true", "on", "yes", "1"):
            return True
        if value in ("false", "off", "no", "0"):
            return False
    raise HomeAssistantError(f"无效的布尔值 {raw!r}")


def _hex_code(raw: Any) -> int:
    """Protocol opcodes use hexadecimal text. Numeric inputs are already decoded."""
    if type(raw) is int and 0 <= raw <= 255:
        return raw
    if isinstance(raw, str):
        digits = raw.strip().lower().removeprefix("0x")
        if 1 <= len(digits) <= 2 and all(c in "0123456789abcdef" for c in digits):
            return int(digits, 16)
    raise HomeAssistantError(f"无效的十六进制操作码 {raw!r}")


def _check_ack(result: bool) -> None:
    if result is False:
        raise HomeAssistantError("未收到匹配的设备回报，请核对实际状态。")


def _ensure_services_registered(hass: HomeAssistant) -> None:
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(_SERVICES_REGISTERED_KEY) or not hasattr(hass, "services"):
        return

    async def _handle_send_raw(call: Any) -> None:
        d = call.data
        tid = str(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止下发原始写指令。")
        family = _byte(d["family"])
        if family in (FAM_PANEL_BIND, FAM_PANEL_BIND_EXT):
            raise HomeAssistantError("禁止透传面板绑定，请使用面板按键服务。")
        sel, d18 = _byte(d.get("sel", 0x10)), _byte(d.get("d18", 0))
        if (family, sel, d18) == (FAM_PANEL_SYNC, 0x0F, PANEL_OP_CLIMATE_BIND):
            raise HomeAssistantError("温控映射必须通过绑定服务修改。")
        await rt.client.async_send_raw(
            tid, family, _byte(d.get("route", 1)), sel=sel,
            d18=d18, d19=_byte(d.get("d19", 0)),
            d20=_byte(d.get("d20", 0)), d21=_byte(d.get("d21", 0)),
        )

    async def _handle_trigger_scene(call: Any) -> None:
        d = call.data
        tid = str(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止触发面板场景。")
        await rt.client.async_trigger_keypad_scene(
            tid,
            int(d.get("family", FAM_KEYPAD_10)),
            int(d.get("channel", 1)),
            int(d.get("op", 1)),
            int(d.get("param", 0)),
        )

    async def _handle_query_device(call: Any) -> None:
        d = call.data
        tid = str(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        try:
            await rt.client.async_query_device(
                tid, int(d.get("family", FAM_CURTAIN)), int(d.get("route", 1)), int(d.get("op", 0))
            )
        except (OSError, ValueError) as err:
            raise HomeAssistantError(f"查询设备失败：{err}") from err

    async def _handle_sync_time(call: Any) -> None:
        d = call.data
        entries: dict[str, Any] = hass.data.get(DOMAIN, {})
        runtimes = [v for v in entries.values() if isinstance(v, ThinkHomeRuntime)]
        if not runtimes:
            raise HomeAssistantError("未找到运行中的 ThinkHome P9S 网关实例。")
        target = str(d.get("coord_id") or "").strip()
        target_cid = target.replace(" ", "").replace(":", "").replace("-", "").upper()
        dt_val: datetime | None = None
        if d.get("datetime"):
            try:
                dt_val = datetime.fromisoformat(str(d["datetime"]))
            except ValueError as err:
                raise HomeAssistantError("请提供 ISO 格式的校时时间") from err
        matched = [
            rt for rt in runtimes if not target or rt.coord_id.upper() == target_cid
        ]
        if not matched:
            raise HomeAssistantError("未找到指定的 ThinkHome 网关，未发送校时指令。")
        if any(not rt.write_allowed for rt in matched):
            raise HomeAssistantError("目标网关中有只读设备，未发送校时指令。请指定可写的网关。")
        for rt in matched:
            try:
                await rt.client.async_sync_time(dt_val, source="service")
            except (OSError, ValueError) as err:
                raise HomeAssistantError(f"发送网关校时指令失败：{err}") from err

    async def _handle_set_panel_display(call: Any) -> None:
        d = call.data
        tid = str(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止修改面板显示规则。")
        for key, item in (
            ("show_time", PANEL_ITEM_TIME),
            ("show_temp", PANEL_ITEM_TEMP),
            ("show_power", PANEL_ITEM_POWER),
        ):
            if key in d and d[key] is not None:
                try:
                    _check_ack(await rt.client.async_set_panel_show_item(tid, item, _boolean(d[key]), wait_ack=True))
                except (OSError, ValueError) as err:
                    raise HomeAssistantError(f"设置面板显示失败：{err}") from err

    async def _handle_set_panel_light(call: Any) -> None:
        d = call.data
        rt = _resolve_runtime_for_coord(d.get("coord_id"))
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止修改面板灯光与夜间显示规则。")
        if "night_mode" in d and d["night_mode"] is not None:
            raw_mode = d["night_mode"]
            if isinstance(raw_mode, int):
                mode = raw_mode
            elif str(raw_mode).isdigit():
                mode = int(str(raw_mode))
            else:
                mode = NAME_TO_PANEL_NIGHT_MODE.get(str(raw_mode), -1)
            if mode not in PANEL_NIGHT_MODE_MAP:
                raise HomeAssistantError(f"不支持的夜间显示模式：{raw_mode}")
            await rt.client.async_set_panel_night_mode(mode, wait_ack=False)
        for key, op in (("bg_rgb", PANEL_OP_BG_COLOR), ("ind_rgb", PANEL_OP_IND_COLOR)):
            rgb = d.get(key)
            if rgb is not None:
                if not isinstance(rgb, (list, tuple)) or len(rgb) != 3:
                    raise HomeAssistantError(f"{key} 必须是包含 3 个 0..255 整数的 RGB 列表")
                await rt.client.async_set_panel_color(
                    op, int(rgb[0]), int(rgb[1]), int(rgb[2]), wait_ack=False
                )

    def _parse_enum(raw: Any, name_map: dict[str, int], valid_map: dict[int, Any], label: str) -> int:
        if type(raw) is int:
            val = raw
        elif isinstance(raw, str):
            s = raw.strip()
            if s.lower().startswith("0x") or s.isdecimal():
                val = _byte(s)
            else:
                val = name_map.get(s.lower(), name_map.get(s, -1))
        else:
            val = -1
        if val not in valid_map:
            raise HomeAssistantError(f"不支持的 {label}：{raw}")
        return val

    def _resolve_runtime_for_coord(coord_id_opt: Any, tid_opt: Any = None) -> ThinkHomeRuntime:
        if tid_opt and coord_id_opt is None:
            return _resolve_runtime_for_tid(hass, tid_opt)
        entries: dict[str, Any] = hass.data.get(DOMAIN, {})
        runtimes = [v for v in entries.values() if isinstance(v, ThinkHomeRuntime)]
        if not runtimes:
            raise HomeAssistantError("未找到运行中的 ThinkHome P9S 网关实例。")
        target_cid = str(coord_id_opt or "").replace(" ", "").replace(":", "").replace("-", "").upper()
        if coord_id_opt is not None:
            runtimes = [rt for rt in runtimes if target_cid and rt.coord_id.upper() == target_cid]
        if len(runtimes) != 1:
            raise HomeAssistantError("请指定唯一且正在运行的网关 Coord ID。")
        if tid_opt:
            _target_tid(runtimes[0], tid_opt)
        return runtimes[0]

    def _target_tid(rt: ThinkHomeRuntime, raw: Any) -> str:
        tid = _service_tid(raw)
        if _resolve_runtime_for_tid(hass, tid) is not rt:
            raise HomeAssistantError("目标终端属于其他网关，未发送指令。")
        return tid

    async def _handle_bind_panel_key(call: Any) -> None:
        d = call.data
        panel_tid = _service_tid(d["panel_tid"])
        rt = _resolve_runtime_for_tid(hass, panel_tid, strict=True)
        authorize = await _panel_service_auth(hass, call, rt)
        key_num = _byte(d["key_num"])
        target_type = _parse_enum(
            d.get("target_type", "switch"),
            NAME_TO_PANEL_TARGET_TYPE,
            PANEL_TARGET_TYPE_MAP,
            "target_type",
        )
        gesture = _parse_enum(
            d.get("gesture", PANEL_GESTURE_SINGLE),
            NAME_TO_PANEL_GESTURE,
            PANEL_GESTURE_MAP,
            "gesture",
        )
        curtain_action = _parse_enum(
            d.get("curtain_action", PANEL_CURTAIN_ACTION_OPEN),
            NAME_TO_PANEL_CURTAIN_ACTION,
            PANEL_CURTAIN_ACTION_MAP,
            "curtain_action",
        )
        target_tid = _service_tid(d["target_tid"]) if d.get("target_tid") not in (None, "") else ""
        if target_tid and _resolve_runtime_for_tid(hass, target_tid, strict=True) is not rt:
            raise HomeAssistantError("目标终端不属于本条目。")
        raw_gch = d.get("global_ch")
        try:
            _check_ack(await rt.client.async_bind_panel_key(
                panel_tid,
                key_num,
                target_type,
                target_tid=target_tid,
                channel=_byte(d.get("channel", 1)),
                global_ch=_byte(raw_gch) if raw_gch is not None and str(raw_gch) != "" else None,
                route=_byte(d.get("route", 1)),
                curtain_action=curtain_action,
                scene_id=_byte(d.get("scene_id", 1)),
                gesture=gesture,
                label=str(d.get("label") or ""), authorize=authorize,
                wait_ack=_boolean(d.get("wait_ack", True)),
            ))
        except (ValueError, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    async def _handle_unbind_panel_key(call: Any) -> None:
        d = call.data
        panel_tid = _service_tid(d["panel_tid"])
        rt = _resolve_runtime_for_tid(hass, panel_tid, strict=True)
        authorize = await _panel_service_auth(hass, call, rt)
        gesture = _parse_enum(
            d.get("gesture", PANEL_GESTURE_SINGLE),
            NAME_TO_PANEL_GESTURE,
            PANEL_GESTURE_MAP,
            "gesture",
        )
        try:
            _check_ack(await rt.client.async_unbind_panel_key(
                panel_tid, _byte(d["key_num"]), gesture=gesture,
                wait_ack=_boolean(d.get("wait_ack", True)), authorize=authorize,
            ))
        except (ValueError, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    async def _handle_start_panel_key_learning(call: Any) -> None:
        d = call.data
        target_tid = _service_tid(d["target_tid"]) if d.get("target_tid") not in (None, "") else ""
        rt = _resolve_runtime_for_coord(d.get("coord_id"), target_tid or None)
        if target_tid and _resolve_runtime_for_tid(hass, target_tid, strict=True) is not rt:
            raise HomeAssistantError("目标终端不属于本条目。")
        authorize = await _panel_service_auth(hass, call, rt)
        target_type = _parse_enum(
            d.get("target_type", "switch"),
            NAME_TO_PANEL_TARGET_TYPE,
            PANEL_TARGET_TYPE_MAP,
            "target_type",
        )
        curtain_action = _parse_enum(
            d.get("curtain_action", PANEL_CURTAIN_ACTION_OPEN),
            NAME_TO_PANEL_CURTAIN_ACTION,
            PANEL_CURTAIN_ACTION_MAP,
            "curtain_action",
        )
        try:
            await rt.client.async_start_panel_key_learning(
                target_type,
                target_tid=target_tid,
                channel=_byte(d.get("channel", 1)),
                route=_byte(d.get("route", 1)),
                curtain_action=curtain_action,
                scene_id=_byte(d.get("scene_id", 1)),
                label=str(d.get("label") or ""), authorize=authorize,
            )
        except (ValueError, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    async def _handle_cancel_panel_key_learning(call: Any) -> None:
        d = call.data
        rt = _resolve_runtime_for_coord(d.get("coord_id"))
        authorize = await _panel_service_auth(hass, call, rt)
        try:
            _check_ack(await rt.client.async_cancel_panel_key_learning(
                wait_ack=_boolean(d.get("wait_ack", True)), authorize=authorize,
            ))
        except (ValueError, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    async def _handle_set_panel_key_led(call: Any) -> None:
        d = call.data
        panel_tid = _service_tid(d["panel_tid"])
        rt = _resolve_runtime_for_tid(hass, panel_tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止控制面板按键指示灯。")
        _check_ack(await rt.client.async_set_panel_key_led(
            panel_tid,
            int(d["key_num"]),
            _boolean(d.get("on", True)),
            wait_ack=_boolean(d.get("wait_ack", True)),
        ))

    async def _handle_bind_panel_climate(call: Any) -> None:
        d = call.data
        panel_tid = _service_tid(d["panel_tid"])
        rt = _resolve_runtime_for_tid(hass, panel_tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止修改面板温控绑定。")
        climate_type = _parse_enum(
            d.get("climate_type", "ac"),
            NAME_TO_PANEL_CLIMATE_TYPE,
            PANEL_CLIMATE_TYPE_MAP,
            "climate_type",
        )
        target_tid = _target_tid(rt, d["target_tid"])
        try:
            _check_ack(await rt.client.async_bind_panel_climate(
                panel_tid,
                climate_type,
                target_tid,
                route=_parse_code(d.get("route", 1)),
                bind=_boolean(d.get("bind", True)),
                wait_ack=_boolean(d.get("wait_ack", True)),
            ))
        except (OSError, ValueError) as err:
            raise HomeAssistantError(str(err)) from err

    def _parse_code(raw: Any, default: int = 0) -> int:
        if raw is None or raw == "":
            return default
        if type(raw) is int or isinstance(raw, float) and raw.is_integer():
            return int(raw)
        text = str(raw).strip().upper()
        try:
            return int(text, 16 if text.startswith("0X") else 10)
        except ValueError as err:
            raise HomeAssistantError(f"需要整数或 0x 前缀的十六进制值：{raw!r}") from err

    def _byte(raw: Any) -> int:
        if raw is None or raw == "" or isinstance(raw, bool):
            raise HomeAssistantError("需要 0..255 之间的整数。")
        value = _parse_code(raw)
        if not 0 <= value <= 255:
            raise HomeAssistantError("需要 0..255 之间的整数。")
        return value

    def _required_value(d: dict[str, Any]) -> int:
        if d.get("value") in (None, ""):
            raise HomeAssistantError("请显式指定 value，不能省略或留空。")
        return _parse_code(d["value"])

    def _write_rt(d: dict[str, Any], *, action: str) -> tuple[str, ThinkHomeRuntime]:
        tid = _service_tid(d["tid"])
        rt = _resolve_runtime_for_tid(hass, tid)
        if not rt.write_allowed:
            raise HomeAssistantError(f"当前处于全局只读模式，禁止{action}。")
        return tid, rt

    async def _handle_set_dimmer_period(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置调光渐变周期")
        try:
            await rt.client.async_set_dimmer_period(
                tid, _parse_code(d["channel"]), float(d["seconds"]), wait_ack=_boolean(d.get("wait_ack", False))
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置调光周期失败：{err}") from err

    async def _handle_set_dimmer_group(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="控制调光灯组")
        try:
            _check_ack(await rt.client.async_set_dimmer_group(
                tid,
                _parse_code(d["group"]),
                str(d.get("kind", "brightness")),
                _required_value(d),
                wait_ack=_boolean(d.get("wait_ack", True)),
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"控制调光灯组失败：{err}") from err

    async def _handle_set_dimmer_config(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置调光参数")
        try:
            await rt.client.async_set_dimmer_config(
                tid,
                _parse_code(d["channel"]),
                _hex_code(d["setting"]),
                _parse_code(d.get("value")),
                action=_parse_code(d.get("action")),
                wait_ack=_boolean(d.get("wait_ack", False)),
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置调光参数失败：{err}") from err

    async def _handle_set_rgbw_mode(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置彩光场景")
        try:
            _check_ack(await rt.client.async_set_rgbw_mode(
                tid, _parse_code(d.get("route", 1)), _parse_code(d["mode"]), wait_ack=_boolean(d.get("wait_ack", True))
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置彩光场景失败：{err}") from err

    async def _handle_set_rgbw_period(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置彩光渐变周期")
        try:
            await rt.client.async_set_rgbw_period(
                tid, _parse_code(d.get("route", 1)), float(d["seconds"]), wait_ack=_boolean(d.get("wait_ack", False))
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置彩光渐变周期失败：{err}") from err

    async def _handle_set_curtain_legacy(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="控制旧协议窗帘")
        names = {"stop": 0, "open": 1, "close": 2, "停": 0, "开": 1, "关": 2}
        raw = d.get("action", "stop")
        key = str(raw).strip().lower()
        action = names[key] if key in names else _parse_code(raw)
        try:
            _check_ack(await rt.client.async_set_curtain_legacy(
                tid, _parse_code(d.get("route", 1)), action, wait_ack=_boolean(d.get("wait_ack", False))
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"控制旧协议窗帘失败：{err}") from err

    async def _handle_set_curtain_function(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="控制窗帘辅助功能")
        try:
            _check_ack(await rt.client.async_set_curtain_function(
                tid,
                _parse_code(d.get("route", 1)),
                _hex_code(d["function"]),
                _required_value(d),
                wait_ack=_boolean(d.get("wait_ack", False)),
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"控制窗帘辅助功能失败：{err}") from err

    async def _handle_set_curtain_config(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="配置窗帘电机")
        try:
            await rt.client.async_set_curtain_config(
                tid,
                _parse_code(d.get("route", 1)),
                _hex_code(d["setting"]),
                _parse_code(d.get("value")),
                wait_ack=_boolean(d.get("wait_ack", False)),
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"配置窗帘电机失败：{err}") from err

    async def _handle_set_legacy_lock(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="控制传统电锁")
        names = {
            "close": 0, "lock": 0, "关锁": 0,
            "open": 1, "unlock": 1, "开锁": 1,
            "emergency_open": 2, "应急开锁": 2,
            "cancel_alarm": 3, "消警": 3,
            "setting_code": 4, "对码": 4,
            "clear_code": 5, "清码": 5,
        }
        raw = d.get("action")
        if raw in (None, ""):
            raise HomeAssistantError("请明确选择电锁操作。")
        key = str(raw).strip().lower()
        action = names[key] if key in names else _parse_code(raw)
        try:
            _check_ack(await rt.client.async_set_legacy_lock(
                tid, action, route=_parse_code(d.get("route", 1)), wait_ack=_boolean(d.get("wait_ack", False))
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"控制传统电锁失败：{err}") from err

    async def _handle_set_trigger_sensor_cfg(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="配置安防/触发传感器")
        try:
            _check_ack(await rt.client.async_set_trigger_sensor_cfg(
                tid, _parse_code(d.get("route", 1)), _hex_code(d["setting"]), _required_value(d),
                wait_ack=_boolean(d.get("wait_ack", False)),
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"配置安防/触发传感器失败：{err}") from err

    async def _handle_set_quantify_sensor_cfg(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="配置量化传感器")
        try:
            setting = _hex_code(d["setting"])
            if d.get("value") in (None, ""):
                raise HomeAssistantError("请指定量化传感器参数值。")
            value = d["value"] if setting == 0x33 else _parse_code(d["value"])
            await rt.client.async_set_quantify_sensor_cfg(tid, _parse_code(d.get("route", 1)), setting, value)
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"配置量化传感器失败：{err}") from err

    async def _handle_set_power_detection_power(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="控制功率检测开关")
        try:
            await rt.client.async_set_power_detection_power(
                tid, _parse_code(d.get("route", 1)), _boolean(d["on"])
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"控制功率检测开关失败：{err}") from err

    async def _handle_set_power_detection_cfg(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="配置功率检测阈值")
        try:
            await rt.client.async_set_power_detection_cfg(
                tid, _parse_code(d.get("route", 1)), _hex_code(d["setting"]), _required_value(d)
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"配置功率检测阈值失败：{err}") from err

    async def _handle_set_music_tcon(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="控制影音时序器")
        try:
            await rt.client.async_set_music_tcon(
                tid, _parse_code(d.get("route", 1)), _parse_code(d["action"]), _required_value(d)
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"控制影音时序器失败：{err}") from err

    async def _handle_set_fresh_air(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="控制新风")
        op_map = {
            "power": FA_OP_POWER, "mode": FA_OP_MODE,
            "supply_fan": FA_OP_SUPPLY_FAN, "fan": FA_OP_SUPPLY_FAN,
            "exhaust_fan": FA_OP_EXHAUST_FAN, "bypass": FA_OP_BYPASS,
            "target_humidity": FA_OP_TARGET_HUM, "assist_warm": FA_OP_ASSIST_WARM,
            "arefaction": FA_OP_AREFACTION, "panel_lock": FA_OP_PANEL_LOCK,
        }
        raw_op = d["function"]
        key = str(raw_op).strip().lower()
        op = op_map[key] if key in op_map else _hex_code(raw_op)
        if op not in op_map.values():
            raise HomeAssistantError("不支持的新风控制功能")
        value = _required_value(d)
        if op == FA_OP_PANEL_LOCK and value not in (0, 1, 2):
            raise HomeAssistantError("面板锁状态只能为 0、1 或 2")
        try:
            _check_ack(await rt.client.async_set_fresh_air(
                tid, _parse_code(d.get("route", 1)), op, value,
                wait_ack=_boolean(d.get("wait_ack", False)),
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"控制新风失败：{err}") from err

    async def _handle_set_floor_mode(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置地暖模式")
        try:
            _check_ack(await rt.client.async_set_floor_mode(
                tid, _parse_code(d.get("route", 1)), _parse_code(d["mode"]), wait_ack=_boolean(d.get("wait_ack", False))
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置地暖模式失败：{err}") from err

    async def _handle_set_music_option(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置影音参数")
        option = str(d["option"]).strip().lower()
        value = _required_value(d)
        route = _parse_code(d.get("route", 1))
        try:
            if option in ("relative_volume", "relative"):
                await rt.client.async_set_music_relative_volume(tid, route, value)
            elif option == "treble":
                await rt.client.async_set_music_tone(tid, route, treble=value)
            elif option == "bass":
                await rt.client.async_set_music_tone(tid, route, bass=value)
            elif option == "effect":
                await rt.client.async_set_music_tone(tid, route, effect=value)
            elif option in ("play_mode", "mode"):
                await rt.client.async_set_music_tone(tid, route, play_mode=value)
            else:
                raise ValueError(f"unsupported music option: {option}")
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置影音参数失败：{err}") from err

    async def _handle_set_panel_lock(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置面板锁")
        target = str(d.get("target", "ac")).strip().lower()
        route = _parse_code(d.get("route", 1))
        if d.get("lock") in (None, ""):
            raise HomeAssistantError("请显式指定面板锁状态。")
        lock = _parse_code(d["lock"])
        if lock not in (0, 1, 2):
            raise HomeAssistantError("面板锁状态只能为 0、1 或 2")
        try:
            if target == "ac":
                _check_ack(await rt.client.async_set_ac_panel_lock(tid, route, lock))
            elif target == "floor_heat":
                _check_ack(await rt.client.async_set_floor_panel_lock(tid, route, lock))
            elif target == "fresh_air":
                _check_ack(await rt.client.async_set_fresh_air(tid, route, FA_OP_PANEL_LOCK, lock))
            else:
                raise ValueError(f"unsupported panel lock target: {target}")
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置面板锁失败：{err}") from err

    async def _handle_set_system_base_setting(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置终端基座参数")
        try:
            _check_ack(await rt.client.async_set_system_base_setting(
                tid,
                _hex_code(d["setting"]),
                _parse_code(d.get("value")),
                route=_parse_code(d.get("route", 1)),
                view_type=_parse_code(d.get("view_type")),
                brand=_parse_code(d.get("brand")),
                protocol=_parse_code(d.get("protocol")),
                model=_parse_code(d.get("model")),
                wait_ack=_boolean(d.get("wait_ack", False)),
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置终端基座参数失败：{err}") from err

    async def _handle_set_kswitch_state(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="同步 KSwitch 面板状态")
        try:
            await rt.client.async_set_kswitch_state(
                tid,
                _parse_code(d.get("route", 1)),
                _parse_code(d["key_num"]),
                _required_value(d),
                selector=_hex_code(d.get("selector", 0x10)),
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"同步 KSwitch 面板状态失败：{err}") from err

    async def _handle_set_ac_mode(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置空调原始模式")
        try:
            _check_ack(await rt.client.async_set_ac_mode(
                tid, _parse_code(d.get("route", 1)), _parse_code(d["mode"]),
                wait_ack=_boolean(d.get("wait_ack", True)),
            ))
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置空调模式失败：{err}") from err

    async def _handle_set_kswitch_energy(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="同步 KSwitch 能耗")
        try:
            await rt.client.async_set_kswitch_energy(
                tid, _parse_code(d.get("route", 1)), _parse_code(d.get("key_num", 64)), d.get("kwh")
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"同步 KSwitch 能耗失败：{err}") from err

    async def _handle_set_kswitch_setting(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置 KSwitch 参数")
        try:
            setting = _hex_code(d["setting"])
            mapping_sequence = _target_tid(rt, d.get("mapping_sequence")) if setting == 0xA0 else ""
            rgb = (255, 255, 255)
            if setting in (0xA4, 0xA5):
                raw = d.get("rgb")
                if isinstance(raw, str):
                    raw = raw.replace(":", ",").split(",")
                if not isinstance(raw, (list, tuple)) or len(raw) != 3 or any(x in (None, "") for x in raw):
                    raise ValueError("A4/A5 需要三个 0..255 的 RGB 分量")
                rgb = (_parse_code(raw[0]), _parse_code(raw[1]), _parse_code(raw[2]))
            await rt.client.async_set_kswitch_setting(
                tid,
                _parse_code(d.get("route", 1)),
                setting,
                set_cmd=_parse_code(d.get("set_cmd")),
                mapping_type=_parse_code(d.get("mapping_type")),
                mapping_sequence=mapping_sequence,
                mapping_route=_parse_code(d.get("mapping_route")),
                param_type=_parse_code(d.get("param_type")),
                param_key=_parse_code(d.get("param_key")),
                param_value=str(d.get("param_value") or ""),
                mode=_parse_code(d.get("mode")),
                rgb=rgb,
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置 KSwitch 参数失败：{err}") from err

    async def _handle_set_wall_switch(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="设置墙壁开关")
        layout = str(d.get("layout", "write")).strip().lower()
        authorize = None
        if layout != "status":
            _resolve_runtime_for_tid(hass, tid, strict=True)
            authorize = await _panel_service_auth(hass, call, rt)
        try:
            await rt.client.async_set_wall_switch(
                tid,
                _parse_code(d["set_cmd"]),
                _hex_code(d.get("category", 0)),
                device_num=_parse_code(d.get("device_num")),
                device_key=_parse_code(d.get("device_key")),
                switch_num=_parse_code(d.get("switch_num")),
                switch_act=_parse_code(d.get("switch_act")),
                layout=layout, authorize=authorize,
                panel_id=str(d.get("panel_id") or ""),
                panel_num=_parse_code(d.get("panel_num")),
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"设置墙壁开关失败：{err}") from err

    async def _handle_send_ir_key(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="发送红外/无线按键")
        try:
            await rt.client.async_send_ir_key(
                tid,
                _hex_code(d["family"]),
                _parse_code(d.get("route", 1)),
                _parse_code(d["key_num"]),
                _parse_code(d.get("action"), 1),
            )
        except (OSError, ValueError, TimeoutError) as err:
            raise HomeAssistantError(f"发送红外/无线按键失败：{err}") from err

    async def _handle_bind_kswitch_target(call: Any) -> None:
        d = call.data
        panel_tid = _service_tid(d["panel_tid"])
        rt = _resolve_runtime_for_tid(hass, panel_tid)
        target_tid = _target_tid(rt, d["target_tid"])
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止绑定 KSwitch 面板。")
        write_panel = _boolean(d.get("write_panel", True))
        try:
            _check_ack(await rt.client.async_bind_kswitch_target(
                panel_tid,
                _parse_code(d.get("panel_route", 1)),
                str(d.get("bound_type", "ac")),
                target_tid,
                _parse_code(d.get("target_route", 1)),
                direct_connection=_boolean(d.get("direct_connection", False)),
                write_panel=write_panel,
                wait_ack=_boolean(d.get("wait_ack", False)),
            ))
        except (OSError, ValueError, ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"绑定 KSwitch 面板失败：{err}") from err

    async def _handle_unbind_kswitch_target(call: Any) -> None:
        d = call.data
        panel_tid = _service_tid(d["panel_tid"])
        rt = _resolve_runtime_for_tid(hass, panel_tid)
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止解绑 KSwitch 面板。")
        write_panel = _boolean(d.get("write_panel", True))
        try:
            _check_ack(await rt.client.async_unbind_kswitch_target(
                panel_tid,
                _parse_code(d.get("panel_route", 1)),
                str(d.get("bound_type", "ac")),
                write_panel=write_panel,
                wait_ack=_boolean(d.get("wait_ack", False)),
            ))
        except (OSError, ValueError, ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"解绑 KSwitch 面板失败：{err}") from err

    async def _handle_upload_local_pattern(call: Any) -> None:
        d = call.data
        rt = _resolve_runtime_for_coord(d.get("coord_id"))
        if not rt.write_allowed:
            raise HomeAssistantError("当前处于全局只读模式，禁止上传 P9S 本地场景表。")
        items = d.get("items")
        if not isinstance(items, list) or not items:
            raise HomeAssistantError("items 必须是非空的动作列表。")
        # Check the entire table before the client can stage its first item.
        checked_items = []
        for item in items:
            if not isinstance(item, dict):
                raise HomeAssistantError("场景动作必须是字典。")
            checked_items.append({**item, "target_tid": _target_tid(rt, item.get("target_tid"))})
        try:
            await rt.client.async_upload_local_pattern(_parse_code(d.get("pattern_num")), checked_items)
        except (OSError, ValueError, ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"上传 P9S 本地场景表失败：{err}") from err

    async def _handle_send_panasonic_ir_key(call: Any) -> None:
        d = call.data
        tid, rt = _write_rt(d, action="发送松下红外按键")
        try:
            await rt.client.async_send_panasonic_ir_key(
                tid, _parse_code(d["key_index"]), _parse_code(d.get("action"), 1)
            )
        except (OSError, ValueError, ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"发送松下红外按键失败：{err}") from err

    hass.services.async_register(DOMAIN, "send_raw_command", _handle_send_raw)
    hass.services.async_register(DOMAIN, "bind_kswitch_target", _handle_bind_kswitch_target)
    hass.services.async_register(DOMAIN, "unbind_kswitch_target", _handle_unbind_kswitch_target)
    hass.services.async_register(DOMAIN, "upload_local_pattern", _handle_upload_local_pattern)
    hass.services.async_register(DOMAIN, "send_panasonic_ir_key", _handle_send_panasonic_ir_key)
    hass.services.async_register(DOMAIN, "set_dimmer_group", _handle_set_dimmer_group)
    hass.services.async_register(DOMAIN, "set_dimmer_period", _handle_set_dimmer_period)
    hass.services.async_register(DOMAIN, "set_dimmer_config", _handle_set_dimmer_config)
    hass.services.async_register(DOMAIN, "set_rgbw_mode", _handle_set_rgbw_mode)
    hass.services.async_register(DOMAIN, "set_rgbw_period", _handle_set_rgbw_period)
    hass.services.async_register(DOMAIN, "set_floor_mode", _handle_set_floor_mode)
    hass.services.async_register(DOMAIN, "set_curtain_legacy", _handle_set_curtain_legacy)
    hass.services.async_register(DOMAIN, "set_curtain_function", _handle_set_curtain_function)
    hass.services.async_register(DOMAIN, "set_curtain_config", _handle_set_curtain_config)
    hass.services.async_register(DOMAIN, "set_legacy_lock", _handle_set_legacy_lock)
    hass.services.async_register(DOMAIN, "set_trigger_sensor_cfg", _handle_set_trigger_sensor_cfg)
    hass.services.async_register(DOMAIN, "set_quantify_sensor_cfg", _handle_set_quantify_sensor_cfg)
    hass.services.async_register(DOMAIN, "set_power_detection_power", _handle_set_power_detection_power)
    hass.services.async_register(DOMAIN, "set_power_detection_cfg", _handle_set_power_detection_cfg)
    hass.services.async_register(DOMAIN, "set_music_tcon", _handle_set_music_tcon)
    hass.services.async_register(DOMAIN, "set_music_option", _handle_set_music_option)
    hass.services.async_register(DOMAIN, "set_fresh_air", _handle_set_fresh_air)
    hass.services.async_register(DOMAIN, "set_panel_lock", _handle_set_panel_lock)
    hass.services.async_register(DOMAIN, "set_ac_mode", _handle_set_ac_mode)
    hass.services.async_register(DOMAIN, "set_system_base_setting", _handle_set_system_base_setting)
    hass.services.async_register(DOMAIN, "set_kswitch_state", _handle_set_kswitch_state)
    hass.services.async_register(DOMAIN, "set_kswitch_energy", _handle_set_kswitch_energy)
    hass.services.async_register(DOMAIN, "set_kswitch_setting", _handle_set_kswitch_setting)
    hass.services.async_register(DOMAIN, "set_wall_switch", _handle_set_wall_switch)
    hass.services.async_register(DOMAIN, "send_ir_key", _handle_send_ir_key)
    hass.services.async_register(DOMAIN, "trigger_keypad_scene", _handle_trigger_scene)
    hass.services.async_register(DOMAIN, "query_device", _handle_query_device)
    hass.services.async_register(DOMAIN, "sync_time", _handle_sync_time)
    hass.services.async_register(DOMAIN, "set_panel_display", _handle_set_panel_display)
    hass.services.async_register(DOMAIN, "set_panel_light", _handle_set_panel_light)
    hass.services.async_register(DOMAIN, "bind_panel_key", _handle_bind_panel_key)
    hass.services.async_register(DOMAIN, "unbind_panel_key", _handle_unbind_panel_key)
    hass.services.async_register(DOMAIN, "start_panel_key_learning", _handle_start_panel_key_learning)
    hass.services.async_register(DOMAIN, "cancel_panel_key_learning", _handle_cancel_panel_key_learning)
    hass.services.async_register(DOMAIN, "set_panel_key_led", _handle_set_panel_key_led)
    hass.services.async_register(DOMAIN, "bind_panel_climate", _handle_bind_panel_climate)
    domain_data[_SERVICES_REGISTERED_KEY] = True


def gateway_entry_title(host: str, coord_id: str, *, legacy: bool = False) -> str:
    """Default entry title; the legacy format is only for exact upgrade matches."""
    name = "ThinkHome P9S" if legacy else "ThinkHome Local"
    suffix = f" · {coord_id[-4:]}" if coord_id else ""
    return f"{name} ({host}{suffix})"


_DISCOVERY_KEY = f"{DOMAIN}_discovery"
_TRANSITIONS = f"{DOMAIN}_transitioning"
_PANEL_FRONTEND = f"{DOMAIN}_panel_frontend"


async def _async_register_panel_frontend(hass: HomeAssistant, _component: str) -> None:
    """Expose only the shortcut module, never the integration directory."""
    path = Path(__file__).with_name("panel_settings.js")
    url = f"/{DOMAIN}/{path.name}"
    try:
        from homeassistant.components.frontend import add_extra_js_url

        data = await hass.async_add_executor_job(path.read_bytes)
        if hasattr(hass.http, "async_register_static_paths"):
            from homeassistant.components.http import StaticPathConfig

            await hass.http.async_register_static_paths([StaticPathConfig(url, str(path), False)])
        else:  # Core 2024.1
            hass.http.register_static_path(url, str(path), cache_headers=False)
        add_extra_js_url(hass, f"{url}?v={sha256(data).hexdigest()[:16]}")
    except Exception:
        _LOGGER.warning("Panel shortcut unavailable. Use Configure → Panel keys", exc_info=True)


def _setup_panel_frontend(hass: HomeAssistant) -> None:
    """The route and frontend URL live for the lifetime of this HA instance."""
    if _PANEL_FRONTEND in hass.data:
        return
    try:
        from homeassistant.setup import async_when_setup
    except ImportError:  # Lightweight offline environments without the setup module
        return
    try:
        async_when_setup(hass, "frontend", _async_register_panel_frontend)
    except Exception:
        _LOGGER.warning("Could not schedule the optional panel shortcut", exc_info=True)
    else:
        hass.data[_PANEL_FRONTEND] = True


def _occupied(hass, host, port):
    return any(isinstance(rt, ThinkHomeRuntime) and rt.client.state.connected
               and (rt.client.host, rt.client.port) == (host, port)
               for rt in hass.data.get(DOMAIN, {}).values())


def gateway_discovery(hass: HomeAssistant) -> GatewayDiscovery:
    if (service := hass.data.get(_DISCOVERY_KEY)) is None:
        service = GatewayDiscovery(busy=lambda host, port: _occupied(hass, host, port))
        hass.data[_DISCOVERY_KEY] = service

        @callback
        def stop(_event):
            service.stop()

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)
    return service


async def new_search(hass: HomeAssistant, port: int = DEFAULT_PORT, prefix=None) -> GatewaySearch:
    """Keep automatic discovery on enabled home LANs, even on multihomed HA hosts."""
    from homeassistant.components.network import async_get_adapters

    local, networks = set(), set()
    lans = (IPv4Network("10.0.0.0/8"), IPv4Network("172.16.0.0/12"), IPv4Network("192.168.0.0/16"))
    for adapter in await async_get_adapters(hass):
        for address in adapter["ipv4"]:
            ip = IPv4Address(address["address"])
            local.add(str(ip))
            if not adapter["enabled"] or not any(ip in lan for lan in lans):
                continue
            if prefix and subnet_prefix_from_ip(str(ip)) != prefix:
                continue
            length = max(24, int(address["network_prefix"]))
            if length < 31:
                networks.add(IPv4Network((ip, length), strict=False))
    return GatewaySearch(gateway_discovery(hass), networks, port, local=local)


def commit_endpoint(hass, entry, runtime, old, gw, *, repair=False) -> bool:
    """One synchronous compare-and-update for DHCP and explicit offline repair."""
    coord = str(entry.data.get(CONF_COORD_ID, "")).upper()
    service = hass.data.get(_DISCOVERY_KEY)
    if (entry.entry_id in hass.data.get(_TRANSITIONS, ())
            or hass.config_entries.async_get_entry(entry.entry_id) is not entry
            or hass.data.get(DOMAIN, {}).get(entry.entry_id) is not runtime
            or (entry.data[CONF_HOST], entry.data.get(CONF_PORT, DEFAULT_PORT)) != old
            or not coord or not gw.matches(coord, gw.port if repair else old[1])
            or (service and service.stopped) or _occupied(hass, gw.host, gw.port)):
        return False
    if runtime is None:
        if not repair:
            return False
    elif (runtime.client.state.connected or runtime.coord_id != coord
          or (runtime.client.host, runtime.client.port) != old):
        return False
    if old == (gw.host, gw.port):
        return True
    title = entry.title
    if title == gateway_entry_title(old[0], coord):
        title = gateway_entry_title(gw.host, coord)
    data = {**entry.data, CONF_HOST: gw.host, CONF_PORT: gw.port}
    try:
        if not hass.config_entries.async_update_entry(entry, data=data, title=title):
            return False
    except Exception:
        _LOGGER.warning("Gateway address update failed")
        return False
    if runtime:
        runtime.client.accept_endpoint(gw.host, gw.port)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    pending = hass.data.setdefault(_TRANSITIONS, set())
    pending.add(entry.entry_id)
    try:
        return await _setup_entry(hass, entry)
    finally:
        pending.discard(entry.entry_id)


async def _setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ThinkHome Local with live dynamic device discovery from P9S."""
    host: str = entry.data[CONF_HOST]
    port: int = int(entry.data.get(CONF_PORT, DEFAULT_PORT))
    coord_id: str = str(entry.data.get(CONF_COORD_ID) or "").upper()
    read_only: bool = bool(entry.options.get(CONF_READ_ONLY, False))

    if entry.title == gateway_entry_title(host, coord_id, legacy=True):
        hass.config_entries.async_update_entry(entry, title=gateway_entry_title(host, coord_id))

    def _on_host_changed(old, gw):
        return commit_endpoint(hass, entry, runtime, old, gw)

    async def _rediscover(expected, prefix, port):
        search = await new_search(hass, port, prefix)
        try:
            await search.scan(interval=8)
            if not search.complete:
                return None
            return next((g for g in search.results() if g.coord_id == expected), None)
        finally:
            search.close()

    def _current_panel_entry() -> bool:
        # A late press must not be attributed to a replaced entry or gateway.
        return bool(
            entry.entry_id not in hass.data.get(_TRANSITIONS, ())
            and hass.config_entries.async_get_entry(entry.entry_id) is entry
            and hass.data.get(DOMAIN, {}).get(entry.entry_id) is runtime
            and runtime.client is client and client.state.connected and client.state.ready
            and coord_id and str(entry.data.get(CONF_COORD_ID) or "").upper() == coord_id
            and runtime.coord_id == client.state.coord_id == coord_id
            and client.expected_coord_id in (None, coord_id)
        )

    client = P9SClient(
        host=host,
        port=port,
        expected_coord_id=coord_id or None,
        on_host_changed=_on_host_changed,
        rediscover_fn=_rediscover,
        endpoint_busy=lambda host, port: _occupied(hass, host, port),
        learned_short_heartbeat=bool(coord_id and entry.data.get(CONF_SHORT_ACK_COORD) == coord_id),
        learned_cmd06=entry.data.get(CONF_CMD06_PREFERENCE),
        early_ack_enabled=lambda: entry.options.get(CONF_EARLY_ACK, True) is True,
        control_allowed=lambda: not runtime.unloading and not entry.options.get(CONF_READ_ONLY, False),
        owns_terminal=lambda tid: _owns_terminal(hass, client, tid),
        owns_gateway=lambda: _current_panel_entry() and not runtime.unloading and sum(
            isinstance(rt, ThinkHomeRuntime) and rt.coord_id == coord_id
            for rt in hass.data[DOMAIN].values()
        ) == 1,
        local_now=dt_util.now,
    )
    if coord_id:
        client.state.coord_id = coord_id

    bindings_store = None
    if Store is not None and coord_id:
        backend = Store(
            hass, STORAGE_VERSION_BINDINGS, f"{STORAGE_KEY_BINDINGS}.{entry.entry_id}",
            private=True, atomic_writes=True,
        )
        bindings_store = PanelStore(backend, client.state, entry_id=entry.entry_id, coord_id=coord_id)
        try:
            await client.async_attach_panel_store(
                bindings_store, entry_id=entry.entry_id, coord_id=coord_id,
            )
        except OSError:
            _LOGGER.warning("ThinkHome panel storage unavailable. Binding writes disabled")

    runtime = ThinkHomeRuntime(
        client=client,
        coord_id=coord_id or host,
        read_only=read_only,
        bindings_store=bindings_store,
    )

    def _on_p9s_event(ev: dict[str, Any]) -> None:
        ev_type = ev.get("type")
        if ev_type == "heartbeat_preference" and coord_id:
            # Store only a proven preference, bound to gateway identity, never its IP.
            if (hass.data.get(DOMAIN, {}).get(entry.entry_id) is not runtime
                    or runtime.unloading or str(entry.data.get(CONF_COORD_ID) or "").upper() != coord_id):
                return
            data = dict(entry.data)
            data.pop(CONF_CMD06_PREFERENCE, None)
            if ev.get("cmd06"):
                data[CONF_CMD06_PREFERENCE] = ev["cmd06"]
            if ev["short"]:
                data[CONF_SHORT_ACK_COORD] = coord_id
            else:
                data.pop(CONF_SHORT_ACK_COORD, None)
            if data != entry.data:
                hass.config_entries.async_update_entry(entry, data=data)
        elif ev_type in ("security_event", "work_time", "kswitch_query"):
            payload = {
                "entry_id": entry.entry_id,
                "coord_id": runtime.coord_id,
                "terminal_id": ev["tid"],
                "route": ev["route"],
            }
            if ev_type == "work_time" and ev["remind"]:
                hass.bus.async_fire(EVENT_WORK_REMINDER, {**payload, "minutes": ev["val"]})
            elif ev_type == "security_event":
                hass.bus.async_fire(EVENT_SECURITY, {**payload, "event": ev["event"], "family": ev["family"]})
            elif (ev_type == "kswitch_query" and ev["key"] == 0x40
                  and runtime.write_allowed and client.state.ready):
                # Let an explicit HA automation choose the meter and statistical period.
                hass.bus.async_fire(EVENT_ENERGY_QUERY, {**payload, "key_num": ev["key"]})
        elif ev_type == "panel_button_press":
            if not _current_panel_entry():
                return
            hass.bus.async_fire(
                EVENT_PANEL_BUTTON_PRESS,
                {
                    "entry_id": entry.entry_id,
                    "coord_id": runtime.coord_id,
                    "terminal_id": ev.get("tid"),
                    "key_num": ev.get("key_num"),
                    "gesture": ev.get("gesture"),
                    "gesture_name": ev.get("gesture_name"),
                    "gesture_semantic": ev.get("gesture_semantic"),
                },
            )

    async def _on_hass_stop(_event: Event) -> None:
        await client.stop()

    _ensure_services_registered(hass)
    entries = hass.data[DOMAIN]
    entries[entry.entry_id] = runtime
    listeners = ExitStack()
    try:
        # Platforms need the runtime, but no panel should relay during setup.
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        listeners.callback(client.add_event_listener(_on_p9s_event))
        listeners.callback(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_hass_stop))
        listeners.callback(entry.add_update_listener(_async_update_listener))
        await client.start()
        entry.async_on_unload(listeners.close)
    except (Exception, asyncio.CancelledError):
        _remove_runtime(entries, entry.entry_id, runtime)
        try:
            listeners.close()
        except Exception:
            _LOGGER.exception("Failed removing ThinkHome setup listeners")
        try:
            await client.stop()
        except Exception:
            _LOGGER.exception("Failed stopping ThinkHome client after setup failure")
        if entry.entry_id not in entries:
            try:
                if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
                    _LOGGER.warning("Some ThinkHome platforms failed to unload during rollback")
            except Exception:
                _LOGGER.exception("Failed rolling back ThinkHome platforms")
        raise
    _setup_panel_frontend(hass)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply runtime options live, or trigger an immediate fresh P9S RS-485 sweep."""
    runtime: ThinkHomeRuntime | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        return

    runtime.read_only = bool(entry.options.get(CONF_READ_ONLY, False))
    if entry.options.get(CONF_EARLY_ACK, True) is not True:
        preference = entry.data.get(CONF_CMD06_PREFERENCE)
        if isinstance(preference, dict) and preference.get("early"):
            data = dict(entry.data)
            del data[CONF_CMD06_PREFERENCE]
            hass.config_entries.async_update_entry(entry, data=data)
    ac_scan = bool(entry.options.get(CONF_AC_SCAN_ONCE, False))
    if ac_scan or entry.options.get(CONF_RESCAN_NOW, False):
        _LOGGER.info("Triggering immediate live P9S RS-485 re-scan for %s", runtime.client.host)
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_RESCAN_NOW: False, CONF_AC_SCAN_ONCE: False},
        )
        await runtime.client.async_trigger_rescan(ac_scan=ac_scan)
    runtime.client._notify()  # noqa: SLF001


def _remove_runtime(entries: dict[str, Any], entry_id: str, runtime: ThinkHomeRuntime) -> None:
    if entries.get(entry_id) is not runtime:
        return
    # Check silent peers while the departing gateway and all its terminals are still visible.
    for peer in entries.values():
        if isinstance(peer, ThinkHomeRuntime) and peer is not runtime:
            peer.client._keys.revalidate_gateway_key_reports()  # noqa: SLF001
    del entries[entry_id]


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a ThinkHome P9S config entry."""
    pending = hass.data.setdefault(_TRANSITIONS, set())
    pending.add(entry.entry_id)
    entries = hass.data.get(DOMAIN, {})
    runtime = entries.get(entry.entry_id)
    platforms_unloaded = False
    if runtime is not None:
        runtime.unloading = True
    try:
        platforms_unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        if not platforms_unloaded:
            return False
        if runtime is not None:
            # Claimed confirmations still need the original owner during readback.
            await runtime.client.stop()
            _remove_runtime(entries, entry.entry_id, runtime)
        return True
    finally:
        if not platforms_unloaded and runtime is not None:
            runtime.unloading = False
        pending.discard(entry.entry_id)


def get_runtime(hass: HomeAssistant, entry: ConfigEntry) -> ThinkHomeRuntime:
    """Helper to fetch runtime container for a config entry."""
    return hass.data[DOMAIN][entry.entry_id]
