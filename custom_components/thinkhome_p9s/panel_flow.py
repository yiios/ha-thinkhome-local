"""Administrator-only editor in the existing options flow. Never starts discovery."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from time import monotonic
from uuid import uuid4

import voluptuous as vol

from . import _TRANSITIONS, ThinkHomeRuntime, panel_authorizer, panel_keys, panel_recovery, protocol
from .const import (
    CONF_COORD_ID,
    DOMAIN,
    HW_TYPE_DIMMER_4CH,
    HW_TYPE_DIMMER_8CH,
    HW_TYPE_K8PRO,
    HW_TYPE_RGBW_2CH,
    HW_TYPE_PANEL_16,
    HW_TYPE_SWITCH_3CH,
    PANEL_BIND_OP_BIND,
    PANEL_BIND_OP_UNBIND,
    PANEL_GESTURE_SEMANTIC,
    PANEL_TARGET_HA_EVENT,
    PANEL_TARGET_LOCAL_SCENE,
    PANEL_TARGET_SWITCH,
)
from .panel_automation import trigger_template
from .panel_editor import EVENT, DirectRefusal, PanelChoices, route, target_for, text, timestamp
from .panel_transactions import same_json

_GESTURES = {1: ("单击", "Single"), 2: ("双击", "Double"), 3: ("三击", "Triple"),
             4: ("四击", "Quad"), 240: ("长按", "Long press")}
_EXPIRY = 300


def _current_request():
    # Core moved the ContextVar from components.http to helpers.http.
    try:
        from homeassistant.helpers.http import current_request
    except ImportError:
        from homeassistant.components.http.request_context import current_request

    return current_request.get()


def _request_user():
    from homeassistant.components.http.const import KEY_AUTHENTICATED, KEY_HASS_USER

    request = _current_request()
    if request is None or not request.get(KEY_AUTHENTICATED):
        return None
    user = request.get(KEY_HASS_USER)
    return user.id if user and user.is_active and user.is_admin else None


def _language_tag(value):
    """Resolve a valid preference to the same two languages as the static forms."""
    if isinstance(value, str):
        tag = value.strip().lower().replace("_", "-")
        if re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{1,8})*", tag):
            # HA maps bare zh to zh-Hant. Only Simplified Chinese has a translation.
            if tag in ("zh-hans", "zh-cn", "zh-sg", "zh-my") or tag.startswith("zh-hans-"):
                return "zh"
            # A valid unsupported preference wins over a lower-priority browser hint.
            return "en"
    return None


def _browser_language(header):
    """Prefer the highest quality language. Keep request order on ties."""
    best, weight = None, 0
    for item in header.split(","):
        value, separator, quality = item.partition(";")
        tag = _language_tag(value)
        if not tag:
            continue
        score = 1.0
        if separator:
            match = re.fullmatch(r"q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)", quality.strip(), re.IGNORECASE)
            if not match:
                continue
            score = float(match[1])
        if score > weight:
            best, weight = tag, score
    return best


async def _panel_language(hass, user_id):
    """Use the frontend's saved locale, then the browser, then the installation."""
    request = _current_request()
    if request is not None:
        if user_id:
            try:
                from homeassistant.components.frontend.storage import async_user_store

                store = await async_user_store(hass, user_id)
                # 2024 returns (Store, data). Newer Core returns UserStore.
                data = store[1] if isinstance(store, tuple) else store.data
                locale = data.get("language")
            except Exception:  # noqa: BLE001 - optional preference, never log account or store data.
                locale = None
            if tag := _language_tag(locale.get("language") if isinstance(locale, dict) else locale):
                return tag
        if tag := _browser_language(request.headers.get("Accept-Language", "")):
            return tag
    return _language_tag(hass.config.language) or "en"


def _safe(value):
    """Keep names on one line and out of Markdown/translation syntax."""
    value = " ".join(str(value or "").split())[:90]
    return re.sub(r"[<>{}\[\]()*_~`\\|#!]", " ", value).strip()


def _name(hass, entry, tid, channel=0, hw=None):
    from homeassistant.helpers import area_registry as ar

    from .entity import resolve_device, terminal_row, terminal_unique_id

    entity = None
    if channel:
        domain = "switch" if hw in panel_keys.SINGLE_POLE else "light"
        suffix = f"ch{channel}"
        if hw in (HW_TYPE_DIMMER_4CH, HW_TYPE_DIMMER_8CH):
            suffix = f"dim_{channel}"
        elif hw == HW_TYPE_RGBW_2CH:
            suffix = f"rgbw_{(channel + 1) // 2}"
        uid = terminal_unique_id(hass, entry.entry_id, domain, tid, suffix)
        entity = terminal_row(hass, domain, uid)
    _, device = resolve_device(hass, entry.entry_id, tid, row=entity)
    if not device:
        return ""
    area_id = device.area_id
    name = device.name_by_user
    if entity and entity.device_id == device.id:
        area_id = entity.area_id or area_id
        name = entity.name or name
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    return " · ".join(_safe(v) for v in (area.name if area else None, name) if v)


class _SpareGrant:
    """Single-use approval, held only across the call into the client."""

    def __init__(self, editor, intent):
        self._editor = editor
        self._intent = deepcopy(intent)
        self._user = editor.user_id
        self._expires = editor.deadline

    def consume(self, intent):
        expected, self._intent = self._intent, None
        editor = self._editor
        return bool(
            expected and expected == intent and intent["action"] == "bind"
            and editor.flow._editor is editor and not editor.flow._removed
            and self._user and self._user == editor.user_id == _request_user()
            and self._expires and monotonic() < self._expires
        )


class PanelFlow:
    """Only options steps, never create_entry. Each submitted choice expires before the first await."""

    _editor = None

    async def async_step_panel(self, user_input=None, *, device_id=None):
        if self._removed:
            return self.async_abort(reason="expired")
        if user_input is None and self._editor is None:
            runtime = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
            if not runtime:
                return self.async_abort(reason="panel_offline")
            self._editor = _Editor(self, runtime, device_id)
            return await self._editor.start()
        return await self._panel_submit(user_input)

    async def _panel_submit(self, user_input=None):
        editor = self._editor
        if not editor or self._removed:
            return self.async_abort(reason="expired")
        # HA's resource GET calls async_configure(flow_id) with no input.
        # Preserve the exact choices and expiry. A GET is never a submission.
        if user_input is None:
            if not editor.choices or not await editor.valid(form=True):
                return self.async_abort(reason="panel_changed")
            return self.async_show_form(**editor.form)
        choice = user_input.get("choice") if isinstance(user_input, dict) else None
        action = editor.choices.pop(choice, None) if isinstance(choice, str) else None
        editor.choices.clear()
        if not action or _request_user() != editor.user_id:
            self._editor = None
            return self.async_abort(reason="expired")
        name, *args = action
        if name == "done":
            self._editor = None
            return self.async_abort(reason="panel_done")
        if name == "refresh":
            self._editor = None
            return await self.async_step_panel()
        # A new press can replace an existing preview between POSTs. Validate
        # the next one from the live report, never reuse the previous filter.
        editor.visible_filter = None
        if not await editor.valid(form=True):
            return self.async_abort(reason="panel_changed")
        if name == "retry":
            return await editor.retry()
        if name == "submit":
            return await editor.submit(user_input, *args)
        if name in ("position", "direct_preview", "scene_preview"):
            return getattr(editor, name)(user_input, *args)
        return getattr(editor, name)(*args)

    async_step_panel_event = _panel_submit
    async_step_panel_keys = _panel_submit
    async_step_panel_direct = _panel_submit
    async_step_panel_gestures = _panel_submit
    async_step_panel_action = _panel_submit
    async_step_panel_calibrate = _panel_submit
    async_step_panel_position = _panel_submit
    async_step_panel_target = _panel_submit
    async_step_panel_scene = _panel_submit
    async_step_panel_review = _panel_submit
    async_step_panel_result = _panel_submit


class _Editor:
    def __init__(self, flow, runtime, device_id=None):
        self.flow = flow
        self.runtime = runtime
        self.device_id = device_id
        self.client = runtime.client
        self.user_id = _request_user()
        self.admin = panel_authorizer(flow.hass, flow._entry, runtime, self.user_id)
        self.choices = {}
        self.deadline = None
        self.tid = None
        self.key = None
        self.slot = None
        self.visible_filter = None

    def t(self, zh, en):
        return zh if self.zh else en

    def gesture(self, code):
        return self.t(*_GESTURES[code])

    def device(self, tid, channel=0):
        d = self.model.devices.get(tid)
        if not d:
            return self.t("未发现", "Not discovered")
        name = _name(self.flow.hass, self.flow._entry, tid, channel)
        return " · ".join(filter(None, (
            name, _safe(d["model"]), f'#{d["physical_num"]}', _safe(d["fw_version"]),
        )))

    def target(self, key):
        if key is None:
            return self.t("未绑定", "Unbound")
        if key == EVENT:
            return self.t("发送 HA 事件（自动化）", "Send HA event (automation)")
        kind, tid, ch = key
        if kind == PANEL_TARGET_LOCAL_SCENE:
            return self.t(f"网关本地场景 #{ch}", f"Gateway scene #{ch}")
        d = self.model.devices.get(tid)
        if not d:
            return self.t("未发现设备", "Device not found")
        hw = d["hw_type"]
        name = _name(self.flow.hass, self.flow._entry, tid, ch, hw)
        tag = _safe(d["model"]).split(" ", 1)[0]
        if hw == HW_TYPE_SWITCH_3CH:
            tag = self.t("三路开关", "3-way relay")
        label = f'{tag} #{d["physical_num"]}'
        if hw == HW_TYPE_RGBW_2CH:
            color = "RGB" if ch % 2 else self.t("白光", "White")
            action = f"{color} {(ch + 1) // 2}"
        elif hw in panel_keys.SINGLE_POLE:
            action = self.t("单极断路器", "1P breaker")
        else:
            action = self.t(f"第{ch}路", f"Toggle output {ch}")
        return " · ".join(filter(None, (name, label, action)))

    def heading(self):
        return f'{self.device(self.tid)} · P9S {_safe(self.model.gateway_fw)}'

    def hidden_position(self):
        return self.t("位置无法完整显示，请按安装键位表核对", "Position hidden. Check the installation map")

    def entry_label(self, index):
        return self.t(f"登记项 {index}", f"Entry {index}")

    def position_label(self, row, index=None):
        """An unsafe page suppresses the whole key summary, but keeps its row in per-page views."""
        if row.get("basis") == "logical":
            return self.basis(row)
        position = self.direct_position(row)
        if not position:
            if index is None:
                return None
            position = f"{self.entry_label(index)} · {self.hidden_position()}"
        if row["kind"] == "reserved":
            reason = _safe(row["reserved_reason"])
            detail = self.t("保留", "Reserved") + (f" ({reason})" if reason else "")
        else:
            detail = self.t("普通", "Ordinary")
        return f"{position} · {detail}"

    def key_label(self, key):
        rows = self.model.panels.get(self.tid, {}).get("keys", [])
        pages = [r for r in rows if r["key_num"] == key]
        prefix = f'{self.t("第", "Key ")}{key}{self.t("键", "")}'
        if self.model.devices[self.tid]["hw_type"] == HW_TYPE_PANEL_16:
            group, local = panel_keys.subpanel_key(key)
            prefix += f' ({self.t("子面板", "Panel ")}{group} / {local})'
        positions = [self.position_label(r) for r in pages]
        if None in positions:
            if any(r["kind"] == "reserved" for r in pages):
                prefix += " · " + self.t("保留", "Reserved")
            return f"{prefix} · {self.hidden_position()}"
        return " · ".join([prefix, *positions])

    def context(self):
        label = self.key_label(self.key)
        return f'{self.heading()}\n\n{label} · {self.gesture(self.slot["gesture"])}'

    def device_panel(self):
        """Resolve the shortcut through the same button row and device as registration."""
        from .entity import resolve_device, terminal_row, terminal_unique_id

        hass, entry = self.flow.hass, self.flow._entry
        state = self.client.state
        if (getattr(entry, "disabled_by", None) is not None or not state.connected or not state.ready
                or state.upgrading or self.client._keys._gateway_stale or not panel_keys._version(state.fw_version)):
            return None
        match = None
        for tid, item in self.model.devices.items():
            if item["hw_type"] != HW_TYPE_K8PRO:
                continue
            uid = terminal_unique_id(hass, entry.entry_id, "button", tid, "panel_key_settings")
            row = terminal_row(hass, "button", uid)
            if not row or row.device_id != self.device_id:
                continue
            _, device = resolve_device(hass, entry.entry_id, tid, row=row)
            if (match is not None or row.disabled_by is not None or not device
                    or device.id != self.device_id or device.disabled
                    or (getattr(device, "model", None) and device.model != item["model"])
                    or (getattr(device, "sw_version", None) and device.sw_version != item["fw_version"])):
                return None
            match = tid
        return match

    async def start(self):
        # One locale per editor. A GET must preserve even the rendered labels.
        self.zh = await _panel_language(self.flow.hass, self.user_id) == "zh"
        self.edit = await self.admin()
        self.viewer = self.edit or await self.can_view_filter()
        if self.flow._editor is not self or self.flow._removed:
            return self.flow.async_abort(reason="expired")
        snapshot = self.client.panel_snapshot()
        if (snapshot["entry_id"] != self.flow._entry.entry_id
                or snapshot["coord_id"] != self.runtime.coord_id):
            return self.flow.async_abort(reason="panel_changed")
        state = self.client.state
        # Capture the baseline and generation together after the auth awaits.
        self.initial_report = state.last_panel_button_event
        self.model = PanelChoices(snapshot, state)
        self.warning = ""
        if snapshot.get("storage_retry"):
            self.warning = self.save_warning()
        elif snapshot["storage_error"]:
            self.warning = self.t("本地记录异常，停止编辑。", "Storage error. Editing paused.")
        elif snapshot["pending"] or snapshot.get("learning_active"):
            self.warning = self.t("存在未完成操作，请先核对。", "Pending operation. Verify it first.")
        elif not state.connected or not state.ready or state.upgrading:
            self.warning = self.t("网关尚未就绪，等待连接与发现。", "Waiting for connection and discovery.")
        elif not self.edit:
            self.warning = self.t("仅查看。请核对管理员身份和全局只读设置。", "View only. Check admin access and read-only mode.")
        elif not state.fw_version:
            self.warning = self.t("等待网关固件信息。", "Waiting for gateway firmware.")
        self.can_edit = self.edit and not self.warning
        for block in snapshot["blocks"]:
            if not block["slot"]:
                self.warning = (self.warning + "\n\n" + self.block_message(block)).strip()
                break
        if self.device_id is not None:
            self.tid = self.device_panel()
            if not self.tid or self.user_id != _request_user() or not self.direct():
                return self.flow.async_abort(reason="panel_changed")
            self.sources = [self.tid]
            return self.direct_form()
        self.sources = sorted(
            (tid for tid, d in self.model.devices.items()
             if d["hw_type"] in (HW_TYPE_K8PRO, HW_TYPE_PANEL_16, HW_TYPE_SWITCH_3CH)
             or tid in self.model.panels),
            key=self.device,
        )
        if len(self.sources) == 1:
            return self.keys(self.sources[0])
        return self.home()

    def _observation_current(self, snap, slot):
        if not slot:
            return True
        address = (slot["panel_tid"], slot["key_num"], slot["gesture"])
        return snap.get("untracked", {}).get(address) == self.model.snap.get("untracked", {}).get(address)

    def _versions_current(self, snap, slot):
        versions = self.model.versions
        return (
            snap["revision"] == versions["revision"] and snap["generation"] == versions["generation"]
            and (snap["capability_revision"] == versions["capability_revision"]
                 or (slot is not None and not self.model.block(slot)
                     and snap["ordinary_revision"] == self.model.snap["ordinary_revision"]))
        )

    async def valid(self, *, form=False):
        if self.edit and not await self.admin():
            return False
        if self.viewer and not self.edit and not await self.can_view_filter():
            return False
        snap = self.client.panel_snapshot()
        return (
            not self.flow._removed and self.flow._editor is self
            and self.runtime.client is self.client
            and self.user_id == _request_user()
            and (self.deadline is None or monotonic() < self.deadline)
            and self._versions_current(snap, self.slot)
            and self._observation_current(snap, self.slot)
            # A conflicting echo blocks the slot even before the store advances.
            and snap["blocks"] == self.model.snap["blocks"]
            # The transaction itself creates pending after the final form POST.
            and (not form or not self.can_edit or all(snap.get(k) == self.model.snap.get(k)
                                                      for k in ("pending", "storage_error", "learning_active")))
            and snap["entry_id"] == self.flow._entry.entry_id
            and snap["coord_id"] == self.runtime.coord_id
            and self.client.state.fw_version == self.model.gateway_fw
            and (self.device_id is None or (self.tid and self.device_panel() == self.tid and self.direct()))
            and (not self.visible_filter or self.filter_valid(*self.visible_filter, snap))
        )

    async def can_view_filter(self):
        # Read-only installations may already have event bindings. Never use
        # this check for a write, or expose filters to a manager with no actor.
        hass, entry = self.flow.hass, self.flow._entry
        if not self.user_id or self.user_id != _request_user():
            return False
        try:
            user = await hass.auth.async_get_user(self.user_id)
        except Exception:  # noqa: BLE001 - unavailable auth must hide the filter.
            return False
        return bool(
            user and user.id == self.user_id and user.is_active and user.is_admin
            and not self.flow._removed and self.flow._editor is self
            and hass.config_entries.async_get_entry(entry.entry_id) is entry
            and hass.data.get(DOMAIN, {}).get(entry.entry_id) is self.runtime
            and self.runtime.client is self.client
        )

    def filter_valid(self, slot, report, snap):
        hass, entry = self.flow.hass, self.flow._entry
        tid = slot["panel_tid"]
        coord = self.runtime.coord_id
        state = self.client.state
        device = snap["terminals"].get(tid)
        if not (
            self.viewer and self.user_id == _request_user()
            and entry.entry_id not in hass.data.get(_TRANSITIONS, ())
            and snap["entry_id"] == entry.entry_id == slot["entry_id"]
            and entry.data.get(CONF_COORD_ID, "").upper() == coord == snap["coord_id"]
            and state.coord_id == coord == slot["coord_id"] and state.connected and state.ready
            and sum(isinstance(rt, ThinkHomeRuntime) and rt.coord_id == coord
                    for rt in hass.data[DOMAIN].values()) == 1
            and device and device["online"] and device["hw_type"] == slot["hw_type"]
            and panel_keys.valid_panel_terminal(device["terminal"]) and self.model.identified(tid)
            and self._versions_current(snap, slot)
        ):
            return False
        if report is not None:
            return (report is state.last_panel_button_event and report is not self.initial_report
                    and report.get("type") == "panel_button_press"
                    and report.get("gesture_semantic") == PANEL_GESTURE_SEMANTIC.get(slot["gesture"]))
        row = self.model.current(slot)
        return bool(
            not snap["pending"] and not snap["storage_error"]
            and row and row.get("source") == "gateway" and row.get("state") == "bound"
            and route(row["binding"]) == EVENT and self.model.usable(slot, row)
        )

    def filter_text(self, slot, report=None):
        if not self.filter_valid(slot, report, self.client.panel_snapshot()):
            return ""
        try:
            template = trigger_template(slot)
        except ValueError:
            return ""
        self.visible_filter = (slot, report)
        fence = "```"
        parts = [
            self.t("在 HA 中设置自动化，即可控制窗帘、空调、地暖或执行场景。",
                   "Check for duplicate rules and configure automation in HA. Keep these values local."),
        ]
        for label, key in (
            (self.t("事件类型", "Event type"), "event_type"),
            (self.t("事件数据", "Event data"), "event_data"),
            (self.t("或用单个触发器 YAML", "Or use a single YAML trigger"), "trigger_yaml"),
        ):
            parts.extend((label, f'{fence}\n{template[key]}\n{fence}'))
        return "\n\n".join(parts)

    def observe(self):
        self.visible_filter = None
        report = self.client.state.last_panel_button_event
        detail = self.heading()
        if (report and report is not self.initial_report and report.get("tid") == self.tid
                and report.get("type") == "panel_button_press"):
            slot = {k: report.get(k) for k in (
                "hw_type", "retain", "subpanel", "panel_id", "panel_num", "key_num", "gesture"
            )}
            slot.update(entry_id=self.flow._entry.entry_id, coord_id=self.runtime.coord_id,
                        panel_tid=report["tid"])
            template = self.filter_text(slot, report)
            if template:
                detail += f'\n\n{self.key_label(slot["key_num"])} · {self.gesture(slot["gesture"])}\n\n{template}'
        if not self.visible_filter:
            detail += self.t("\n\n未找到打开面板后可唯一归属的新按下。请核对来源和连接。",
                             "\n\nNo unambiguous new press since opening the editor. Check the source and connection.")
        return self.show("panel_event", detail, [
            (self.t("查看最新上报", "Read latest press"), "observe"),
            (self.t("返回", "Back"), "keys", self.tid),
            (self.t("完成", "Done"), "done"),
        ])

    def show(self, step, detail, options, fields=None, error=None, *, rejected=None, extra=None):
        # The browser receives only disposable handles. Even a duplicate POST
        # for the same step cannot select an action on its replacement form.
        self.choices.clear()
        prefix = uuid4().hex[:12]
        labels = {}
        for index, (label, *action) in enumerate(options):
            code = f"{prefix}-{index}"
            labels[code] = label
            self.choices[code] = action
        schema = {vol.Required("choice"): vol.In(labels)}
        if fields:
            schema = {**fields, **schema} if step == "panel_direct" else {**schema, **fields}
        data_schema = vol.Schema(schema)
        if step == "panel_direct" and rejected and self.device_id is None:
            # Native HA can select the first item when a form is rebuilt. Suggest
            # only the rejected preview, using the new handle and no defaults.
            number, gesture, target = rejected
            fresh = next((code for code, action in self.choices.items()
                          if action == ["direct_preview", target]), None)
            suggest = getattr(self.flow, "add_suggested_values_to_schema", None)
            if fresh and suggest:
                data_schema = suggest(data_schema, dict(number=str(number), gesture=str(gesture), choice=fresh))
        self.form = {
            "step_id": step, "data_schema": data_schema,
            "description_placeholders": {"detail": "\n\n".join(filter(None, (self.warning, detail)))},
            "errors": {"base": error} if error else {},
        }
        if self.device_id is not None:
            meta = self.form["description_placeholders"]
            meta.update(extra or {})
            # Send opaque choices explicitly so the UI never relies on label or order.
            if step == "panel_direct":
                codes = {action[1]: code for code, action in self.choices.items()}
                meta["event_id"] = codes[EVENT]
                if None in codes:
                    meta["manual_scene_id"] = codes[None]
                meta["scenes"] = json.dumps({code: key[2] for key, code in codes.items()
                                            if key and key[0] == PANEL_TARGET_LOCAL_SCENE})
                meta["bindings"] = json.dumps([
                    [n, gesture, codes[key]] for n, gesture, key in meta["bindings"] if key in codes
                ])
            else:
                for code, action in self.choices.items():
                    if action[0] in ("submit", "direct_form", "retry", "scene_preview"):
                        meta[action[0] + "_id"] = code
        return self.flow.async_show_form(**self.form)

    def save_warning(self):
        if self.model.snap["storage_retry"] == "transaction":
            return self.t(
                "本地保存尚未确认，已暂停编辑。重启可能丢失未保存的操作结果或冲突记录，请先修复存储并重试本地保存。",
                "Local save unconfirmed. Editing paused. Unsaved results or conflict records may be lost on restart. "
                "Check storage and retry the local save first.",
            )
        return self.t(
            "按键冲突隔离记录尚未确认保存，已暂停编辑。重启可能丢失未保存的记录，请先修复存储并重试本地保存。",
            "Local save unconfirmed. Editing paused. Unsaved conflict records may be lost on restart. "
            "Check storage and retry the local save first.",
        )

    def nav(self):
        opts = []
        snap = self.model.snap
        if self.edit and snap.get("storage_retry"):
            opts.append((self.t("仅重试本地保存", "Retry local save only"), "retry"))
        if self.device_id is None:
            opts.append((self.t("刷新", "Refresh"), "refresh"))
        opts.append((self.t("完成", "Done"), "done"))
        return opts

    async def retry(self):
        if not self.edit or not await self.valid():
            return self.flow.async_abort(reason="panel_changed")
        try:
            await self.client.async_retry_panel_save()
        except (ValueError, OSError):
            return self.result("retry_failed")
        return self.result("retried")

    def home(self):
        opts = [(self.device(tid), "keys", tid) for tid in self.sources]
        detail = "" if opts else self.t("未发现支持的面板。", "No supported panels discovered.")
        opts.append((self.t("登记与校准", "Registration and calibration"), "calibrate"))
        return self.show("panel", detail, opts + self.nav())

    def direct(self):
        return (self.can_edit and self.model.devices[self.tid]["hw_type"] == HW_TYPE_K8PRO
                and self.model.calibratable(self.tid) and all(b["slot"] for b in self.model.snap["blocks"]))

    def keys(self, tid):
        self.tid = tid
        self.key = self.slot = None
        self.visible_filter = None
        self.deadline = None
        data = self.model.panels.get(tid, {})
        numbers = {r["key_num"] for r in data.get("keys", [])}
        for block in self.model.snap["blocks"]:
            addr = block["slot"]
            if (addr and addr["panel_tid"] == tid
                    and panel_keys.valid_wired_key(self.model.devices[tid]["hw_type"], addr["key_num"])):
                numbers.add(addr["key_num"])
        for row in self.model.snap["records"]:
            addr = row["slot"] or row["binding"]
            hw_type = self.model.devices[tid]["hw_type"]
            if addr["panel_tid"] == tid and panel_keys.valid_wired_key(hw_type, addr["key_num"]):
                numbers.add(addr["key_num"])
        opts = [(self.key_label(k), "gestures", k) for k in sorted(numbers)]
        if self.direct():
            opts.insert(0, (self.t("直接设置绑定", "Set binding directly"), "direct_form"))
        opts.append((self.t("登记与校准", "Registration and calibration"), "calibrate"))
        if self.viewer and self.model.devices[tid]["online"]:
            opts.append((self.t("已有 HA 事件 · 提取触发条件", "Existing HA event · Get filter"), "observe"))
        if len(self.sources) > 1:
            opts.append((self.t("其他面板", "Other panels"), "home"))
        detail = self.heading()
        if not self.model.calibratable(tid):
            detail += self.t(" · 仅观察，型号、版本、在线状态或地址待核实。", " · Observe only. Check model, firmware, connection and address.")
        elif not data and not self.direct():
            detail += self.t(" · 尚未登记，请先核实位置。", " · Register a verified position first.")
        elif data and data["layout"] != panel_keys.LOGICAL_LAYOUT:
            detail += " · " + self.layout_label(data["layout"])
        if self.direct():
            detail += self.t("\n\n可按逻辑键号和手势直接设置。编号不代表实物位置。",
                             "\n\nSet a binding by logical key number and gesture. Numbers do not identify physical positions.")
        if self.model.devices[tid]["hw_type"] in (HW_TYPE_PANEL_16, HW_TYPE_SWITCH_3CH):
            detail += self.t(" · 仅登记输入位置，不写绑定，不改变继电器。", " · Input mapping only. No binding or relay changes.")
        return self.show("panel_keys", detail, opts + self.nav())

    @staticmethod
    def display_pair(first, second, *, short=False):
        """Never present a rewritten or clipped physical label as the registered one."""
        for value in (first, second):
            if (not value or value != _safe(value) or (short and len(value) > 12)
                    or not re.fullmatch(r"[^\W_]+(?:[ -][^\W_]+)*", value)):
                return None
        return f"{first} / {second}"

    @classmethod
    def direct_position(cls, row, *, short=False):
        return cls.display_pair(row["page"], row["position"], short=short)

    def layout_label(self, layout):
        return self.display_pair(layout["name"], layout["orientation"]) or self.t(
            "布局或朝向无法完整显示，请核对原始输入。",
            "Layout or orientation hidden. Check the original input.")

    def direct_positions(self):
        """Summarize verified physical pages without selecting a gesture or a target."""
        rows = self.model.panels.get(self.tid, {}).get("keys", [])
        positions = {}
        for number in self.model.devices[self.tid]["capabilities"]["verified_keys"]:
            pages = [r for r in rows if r["key_num"] == number and r["basis"] != "logical"]
            if not pages:
                continue
            if any(r["kind"] == "reserved" for r in pages):
                label = self.t("保留", "Reserved")
            elif len(pages) > 1:
                label = self.t("多页", "Multiple pages")
            else:
                label = self.direct_position(pages[0], short=True) or self.t(
                    "已登记，位置需核对", "Registered, check position")
            positions[str(number)] = f"{number} · {label}"
        return positions

    def panel_name(self):
        d = self.model.devices[self.tid]
        name = _name(self.flow.hass, self.flow._entry, self.tid) or _safe(d["model"])
        return f'{" ".join(name.split())} #{d["physical_num"]}'

    def direct_form(self, error=None, *, rejected=None):
        if not self.direct():
            return self.flow.async_abort(reason="panel_changed")
        self.key = self.slot = None
        if self.deadline is None:
            self.deadline = monotonic() + _EXPIRY
        limit = self.model.devices[self.tid]["capabilities"]["max_key"]
        numbers = [str(n) for n in range(1, limit + 1)]
        positions = self.direct_positions()
        detail = self.panel_name()
        if rejected:
            number, gesture, _ = rejected
            if str(number) in numbers:
                detail += self.t(
                    f"\n\n上次未能预览第{number}键 · {self.gesture(gesture)}。请重新核对键号、手势和目标。",
                    f"\n\nPrevious preview rejected for key {number} · {self.gesture(gesture)}. "
                    "Recheck the key, gesture and target.")
            else:
                rejected = None
        if not positions:
            detail += self.t(" · 请按面板键号选择，灯路号与键号无关。", " · No positions verified. Use panel key numbers, not light channels.")
        fields = {
            vol.Required("number"): vol.In({n: positions.get(n, n) for n in numbers} if positions else numbers),
            vol.Required("gesture"): vol.In({str(g): self.gesture(g) for g in _GESTURES}),
        }
        bindings = []
        for row in self.model.snap["records"]:
            slot = row.get("slot")
            if (not slot or slot["panel_tid"] != self.tid or row.get("state") != "bound"
                    or self.model.current(slot) != row or not self.model.usable(slot, row)):
                continue
            bindings.append([str(slot["key_num"]), str(slot["gesture"]), route(row["binding"])])
        bindings.sort(key=lambda b: (int(b[0]), int(b[1])))
        if self.device_id is None:
            detail += self.t("\n网关配置 · 图示版请打开面板设备页 → 配置 → 按键功能设置。",
                             "\nGateway settings · For the diagram, open the panel device → Configuration → Panel key settings.")
            if bindings:
                detail += self.t("\n\n已绑定的按键", "\n\nBound keys")
                for n, gesture, dest in bindings:
                    detail += f"\n\n{n} · {self.gesture(int(gesture))} → {self.target(dest)}"
        keys = [*self.visible_routes(), *self.model.candidates]
        options = [(self.target(key), "direct_preview", key) for key in keys]
        if self.scene_available():
            options.append((self.scene_label(), "direct_preview", None))
        return self.show("panel_direct", detail, options, fields, error, rejected=rejected,
                         extra={"bindings": bindings})

    def direct_preview(self, data, key):
        if not self.direct():
            return self.flow.async_abort(reason="panel_changed")
        try:
            if (set(data) != {"choice", "number", "gesture"}
                    or not all(isinstance(v, str) for v in data.values())):
                raise ValueError
            number, gesture = int(data["number"]), int(data["gesture"])
            if data["number"] != str(number) or data["gesture"] != str(gesture) or gesture not in _GESTURES:
                raise ValueError
        except ValueError:
            return self.direct_form("panel_invalid")
        try:
            slot = self.model.slot(self.tid, number, gesture)
            if key is None:
                if not panel_keys.valid_wired_key(slot["hw_type"], number):
                    raise ValueError
                return self.scene_form("direct", data)
            draft = self.model.direct_evidence(slot, key)
        except DirectRefusal as exc:
            return self.direct_form(exc.reason, rejected=(number, gesture, key))
        except (ValueError, TypeError, KeyError):
            return self.direct_form("panel_unavailable", rejected=(number, gesture, key))
        self.key, self.slot = number, slot
        return self.change("direct", key, draft)

    def calibrate(self):
        self.key = self.slot = None
        self.deadline = None
        opts = []
        if self.can_edit:
            for tid in self.sources:
                if self.model.calibratable(tid):
                    opts.append((self.t("核实键位 · ", "Verify key · ") + self.device(tid), "position_form", tid))
            for key in self.model.candidates:
                opts.append((self.t("核实普通照明 · ", "Verify ordinary light · ") + self.target(key),
                             "light", key, False))
            for tid, panel in self.model.panels.items():
                for key in sorted({row["key_num"] for row in panel["keys"]} | {0}):
                    label = self.t("全部键位", "All keys") if not key else f'#{key}'
                    opts.append((self.t("撤销登记 · ", "Revoke · ") + self.device(tid) + " · " + label,
                                 "revoke", tid, key))
            for tid, light in self.model.lights.items():
                for ch in light["channels"]:
                    key = (PANEL_TARGET_SWITCH, tid, ch)
                    opts.append((self.t("撤销灯路 · ", "Revoke light · ") + self.target(key), "light", key, True))
        detail = self.t("换线、布局变化或登记错误时，先撤销相关项再核实。", "Revoke affected entries before correcting wiring or layout changes.")
        if not opts:
            detail += self.t(" 暂无可核实的设备。", " No eligible devices.")
        opts.append((self.t("返回", "Back"), "refresh"))
        return self.show("panel_calibrate", detail, opts)

    def position_form(self, tid, existing=None, error=None):
        self.tid = tid
        self.slot = None
        panel = self.model.panels.get(tid, {})
        layout = {} if panel_keys.logical_placeholder(panel) else panel.get("layout", {})

        def field(name):
            if existing:
                value = existing["key_num" if name == "number" else name]
                return vol.Required(name, default=str(value))
            return vol.Required(name)

        if self.model.devices[tid]["hw_type"] == HW_TYPE_PANEL_16:
            address = {
                vol.Required("subpanel"): vol.In([str(n) for n in range(1, 25)]),
                vol.Required("local_key"): vol.In([str(n) for n in range(1, 9)]),
            }
        else:
            limit = self.model.devices[tid]["capabilities"]["max_key"]
            address = {field("number"): vol.In([str(k) for k in range(1, limit + 1)])}
        fields = {
            vol.Required("layout", default=layout.get("name", "")): str,
            vol.Required("orientation", default=layout.get("orientation", "")): str,
            field("page"): str,
            field("position"): str,
            **address,
            field("basis"): vol.In({
                "installation": self.t("对应型号的安装键位表", "Installation key map for this model"),
                "record": self.t("已核实的位置记录", "Verified position record"),
                "passive": self.t("已有且可唯一对应的被动上报", "Existing unambiguous passive report"),
            }),
            field("kind"): vol.In({
                "ordinary": self.t("普通页上的普通键，所有页已排除特殊用途", "Ordinary key on an ordinary page, no special use on any page"),
                "special_page": self.t("温控、导航、模式等特殊页面", "Climate, navigation, mode or other special page"),
                "reserved": self.t("保留或不确定", "Reserved or uncertain"),
            }),
            vol.Optional("reason"): str,
            **{vol.Optional(f"g{g}", default=False): bool for g in _GESTURES},
            vol.Optional("verified", default=False): bool,
        }
        return self.show("panel_position", self.heading(), [
            (self.t("预览", "Preview"), "position", existing),
        ], fields, error)

    def position(self, data, existing=None):
        try:
            kind = "reserved" if data["kind"] == "special_page" else data["kind"]
            if self.model.devices[self.tid]["hw_type"] == HW_TYPE_PANEL_16:
                if "number" in data:
                    raise ValueError
                group, local = data["subpanel"], data["local_key"]
                if group != str(int(group)) or local != str(int(local)):
                    raise ValueError
                number = panel_keys.logical_key(int(group), int(local))
                address = {"subpanel": int(group), "local_key": int(local)}
            else:
                number = int(data["number"])
                if data["number"] != str(number) or "subpanel" in data or "local_key" in data:
                    raise ValueError
                address = {"subpanel": 0}
            if (data.get("verified") is not True or kind not in ("ordinary", "reserved")
                    or data["basis"] not in ("installation", "record", "passive")):
                raise ValueError
            layout = {"name": text(data["layout"]), "orientation": text(data["orientation"])}
            panel = self.model.panels.get(self.tid, {})
            # Normalization must not turn a different input into an exact legacy match.
            if (panel.get("hw_type") == HW_TYPE_K8PRO and not panel_keys.has_physical_keys(panel)
                    and not panel_keys.physical_layout(layout)
                    and layout != {"name": data["layout"], "orientation": data["orientation"]}):
                raise ValueError
            codes = [g for g in _GESTURES if data.get(f"g{g}") is True]
            reason = data.get("reason", "").strip()
            if kind == "ordinary":
                if reason or not codes:
                    raise ValueError
            elif not reason:
                raise ValueError
            row = dict(key_num=number, **address, page=text(data["page"]),
                       position=text(data["position"]), kind=kind,
                       reserved_reason=text(reason) if reason else "", gestures=codes,
                       basis=data["basis"], updated_at=timestamp())
            if existing and (existing["key_num"], existing["page"]) != (number, row["page"]):
                raise ValueError
            pages = [r for r in panel.get("keys", []) if r["key_num"] == number]
            draft = self.model.with_key(self.tid, layout, row)
            # Use the full per-key draft order for both new pages and gesture additions.
            draft_pages = (r for r in draft["panels"][self.tid]["keys"] if r["key_num"] == number)
            index = next(i for i, r in enumerate(draft_pages, 1) if r["page"] == row["page"])
        except (ValueError, TypeError, KeyError, AttributeError, StopIteration):
            return self.position_form(self.tid, existing, "panel_invalid")
        self.key = number
        previous = next((r["gestures"] for r in pages if r["page"] == row["page"]), [])
        added = [g for g in codes if g not in previous]
        gestures = " / ".join(self.gesture(g) for g in previous + added)
        detail = (f'{self.heading()}\n\n{self.layout_label(layout)} · '
                  f'{self.position_label(row, index)} ↔ #{number} · {gestures}')
        if previous:
            detail += "\n\n" + self.t("保留原手势 · ", "Keep existing · ") + " / ".join(map(self.gesture, previous))
            detail += "\n\n" + self.t("仅补充手势 · ", "Add gestures only · ") + " / ".join(map(self.gesture, added))
            detail += " · " + self.basis(row) + " · " + _safe(row["updated_at"])
        if address["subpanel"]:
            detail += f' · {self.t("子面板", "Panel ")}{group} / {local}'
        if self.model.devices[self.tid]["hw_type"] != HW_TYPE_K8PRO:
            detail += self.t(" · 只读位置记录", " · Read-only mapping")
        elif panel_keys.logical_placeholder(panel):
            detail += self.t(
                "\n\n首次补录实物布局。其他逻辑键的位置仍未核实。请确认面板、布局、接线和其他键的用途均未变。"
                "如有变化或不确定，请返回并先撤销受影响的登记。",
                "\n\nFirst physical layout. Other key positions remain unverified. Confirm that the panel, layout, "
                "wiring and other key actions are unchanged. If unsure or anything changed, go back and revoke "
                "affected entries first.")
        if pages and not previous:
            detail += self.t(
                "\n\n新增页面将使本键所有手势的原值核实、网关确认及恢复资格失效。只允许各普通页共同核实的手势，保留页会禁用整键。",
                "\n\nAdding a page expires all original values, gateway confirmations and undo for this key. "
                "Only gestures verified on every ordinary page remain eligible. A reserved page disables the entire key.")
            for g in _GESTURES:
                slot = self.model.slot(self.tid, number, g)
                current = self.model.current(slot)
                if current or any(g in p["gestures"] for p in pages):
                    detail += "\n\n" + self.gesture(g) + " · " + self.describe(current)
                    if current and self.model.usable(slot, current.get("previous")):
                        detail += self.t(" · 恢复失效", " · Undo expires")
            return self.review(detail, "page", draft)
        resume = None
        if self.direct() and kind == "ordinary":
            resume = ("action", self.model.slot(self.tid, number, added[0])) if len(added) == 1 else ("gestures", number)
        return self.review(detail, "calibration", draft, resume)

    def revoke(self, tid, key):
        self.tid = tid
        self.key = None
        detail = self.heading() + " · " + (self.key_label(key) if key else self.t("全部键位", "All keys"))
        return self.review(detail, "revoke", self.model.without_key(tid, key))

    def light(self, key, revoke, mode=None):
        detail = f'P9S {_safe(self.model.gateway_fw)} · {self.target(key)}'
        if mode:
            detail = self.context() + "\n\n" + detail
        return self.review(detail, "revoke" if revoke else "light", self.model.light_change(key, revoke),
                           ("change", mode, key) if mode else None)

    def describe(self, row):
        if not row:
            return self.t("原设置未知", "Unknown")
        if (row.get("state") == "history" or
                (row.get("slot") and not self.model.since_calibration(row["slot"], row))):
            return self.t("历史未核实", "Unverified history") + " · " + _safe(row["updated_at"])
        if row.get("state") == "conflict":
            return self.t("记录冲突", "Conflicting records")
        source = (self.t("管理员核实", "Operator verified") if row["source"] == "operator"
                  else self.t("网关上次确认", "Last gateway confirmation"))
        key = route(row["binding"])
        value = self.target(key) if key is None or key in self.model.routes else self.t("目标待核实", "Check target")
        return f'{value} · {source} · {_safe(row["updated_at"])}'

    def block_message(self, block):
        """Describe only the operation, never interpolate a stored report or reason."""
        if not block["slot"]:
            action = self.t("网关学习或退出", "Gateway learning or cancellation")
        else:
            expected = block["expected"]
            if expected.get("op") == PANEL_BIND_OP_UNBIND:
                action = self.t("解除绑定", "Unbind")
            elif expected.get("op") == PANEL_BIND_OP_BIND:
                action = {
                    PANEL_TARGET_HA_EVENT: self.t("绑定 HA 事件", "Bind HA event"),
                    PANEL_TARGET_SWITCH: self.t("绑定灯路", "Bind light"),
                    PANEL_TARGET_LOCAL_SCENE: self.t("绑定网关场景", "Bind gateway scene"),
                }.get(expected.get("target_type"), self.t("绑定", "Bind"))
            else:
                action = self.t("按键操作", "Key operation")
        reason = block.get("reason")
        if isinstance(reason, str) and any(word in reason for word in ("冲突", "交叉", "conflict")):
            return action + self.t(" · 回报冲突，请现场核对，禁止重发。",
                                   " · Conflicting report. Verify on site. Do not resend.")
        return action + self.t(" · 结果未知，请现场核对，禁止重发。",
                               " · Unknown outcome. Verify on site. Do not resend.")

    def basis(self, item):
        return {
            "installation": self.t("安装键位表", "Installation map"),
            "record": self.t("位置记录", "Position record"),
            "passive": self.t("被动上报", "Passive report"),
            "logical": self.t("仅逻辑编号，未核实实物位置", "Logical number only, physical position unverified"),
        }.get(item.get("basis"), self.t("依据待核实", "Verify evidence"))

    def gestures(self, key):
        self.key = key
        self.slot = None
        self.deadline = None
        opts = []
        for g in _GESTURES:
            slot = self.model.slot(self.tid, key, g)
            row = self.model.current(slot)
            block = self.model.block(slot)
            if row or self.model.allowed(slot) or (block and block["slot"]):
                label = self.block_message(block) if block else self.describe(row)
                opts.append((f'{self.gesture(g)} · {label}', "action", slot))
        detail = self.heading() + "\n\n" + self.key_label(key)
        pages = [p for p in self.model.panels.get(self.tid, {}).get("keys", []) if p["key_num"] == key]
        for index, item in enumerate(pages, 1):
            page_label = ""
            if item.get("basis") != "logical":
                page_label = (item["page"] if self.direct_position(item) else
                              self.t("已隐藏 · ", "Hidden · ") + self.entry_label(index))
            for g in item["gestures"] or [None]:
                proof = (panel_keys.gesture_calibration(item, g) if g else item) or {}
                detail += "\n\n" + " · ".join(filter(None, (
                    page_label, self.gesture(g) if g in _GESTURES else "",
                    self.basis(proof), _safe(proof.get("updated_at")),
                )))
        if not opts:
            detail += self.t(" · 只读、保留或各页没有共同核实的手势。", " · Read-only, reserved or no verified gesture common to all pages.")
        if self.direct() and all(p["kind"] == "ordinary" and p["basis"] != "logical" for p in pages):
            for index, page in enumerate(pages, 1):
                if set(_GESTURES).difference(page["gestures"]):
                    opts.append((self.t("补充已核实手势 · ", "Add verified gestures · ") + self.position_label(page, index),
                                 "position_form", self.tid, page))
            if not pages:
                opts.append((self.t("核实键位", "Verify key"), "position_form", self.tid))
        opts.append((self.t("返回", "Back"), "keys", self.tid))
        return self.show("panel_gestures", detail, opts)

    def retired(self, binding):
        return panel_recovery.retired_action(self.model.snap["records"], self.slot, binding)

    def retired_message(self):
        return self.t("旧回执无法与本次操作区分，禁止重发。",
                      "An old acknowledgement would be indistinguishable. Do not resend.")

    def action(self, slot):
        self.slot = slot
        self.deadline = None
        row = self.model.current(slot)
        detail = self.context() + "\n\n" + self.describe(row)
        block = self.model.block(slot)
        if block:
            detail += "\n\n" + self.block_message(block)
        stale = (row and row.get("source") == "gateway"
                 and not self.model.since_calibration(slot, row))
        if stale:
            detail += self.t("\n\n校准已变化。须独立复核当前实际设置，原恢复记录已失效。",
                             "\n\nCalibration changed. Verify the current setting independently. Undo expired.")
        if (not block and not stale and row and row.get("state") == "bound"
                and route(row["binding"]) == EVENT and self.viewer):
            detail += "\n\n" + (self.filter_text(slot) or self.t("事件来源待核实。", "Verify the event source."))
        opts = []
        if block and self.direct() and panel_recovery.recovery_options(self.model.snap, slot):
            opts.append((self.t("独立核实当前绑定", "Independently verify current binding"), "targets", "recover"))
        if self.can_edit and self.model.allowed(slot):
            usable = self.model.usable(slot, row)
            if not row or stale or row.get("state") == "history":
                opts.append((self.t("核实原设置", "Verify existing binding"), "targets", "original"))
                if not row:
                    detail += self.t(
                        "\n\n无记录不能证明闲置。已有用途请核实可恢复的原设置。仅确知闲置时可授权本次覆盖。无法确定请停止。",
                        "\n\nNo record does not prove this gesture is idle. Verify its restorable original action, "
                        "or authorize one replacement only if known idle. Stop if unsure.")
                    opts.append((self.t("登记备用手势", "Register spare gesture"), "targets", "spare"))
            elif usable and self.retired(row["binding"]):
                detail += "\n\n" + self.retired_message() + self.t(
                    " 当前状态无法写回，不能改绑、解除或恢复。",
                    " The current state cannot be written back. Changing, unbinding and restoring are disabled.")
                opts.append((self.t("保留当前设置", "Keep current setting"), "change", "bind", route(row["binding"])))
            elif usable:
                opts.append((self.t("选择新用途", "Choose new action"), "targets", "bind"))
                if row["binding"]:
                    if self.retired(None):
                        detail += "\n\n" + self.t("无法解除 · ", "Cannot unbind · ") + self.retired_message()
                    else:
                        opts.append((self.t("解除此手势", "Unbind this gesture"), "change", "unbind", None))
                prior = row.get("previous")
                if self.model.usable(slot, prior) and route(prior["binding"]) != route(row["binding"]):
                    old_key = route(prior["binding"])
                    if self.retired(prior["binding"]):
                        detail += "\n\n" + self.t("无法恢复 · ", "Cannot restore · ") + self.retired_message()
                    else:
                        opts.append((self.t("恢复上次设置 · ", "Restore previous · ") + self.target(old_key),
                                     "change", "restore", old_key))
            if row and row.get("source") == "operator" and row.get("state") != "history":
                opts.append((self.t("撤销原值核实", "Revoke original"), "change", "revoke", None))
        if not opts and not block and self.can_edit:
            if not self.model.allowed(slot):
                detail += self.t(" · 请核对型号、普通键位置及各页共同支持的手势。", " · Verify model, ordinary key and gesture on all pages.")
            elif row.get("state") != "conflict":
                detail += self.t(" · 原目标不可恢复，请先核实设备和灯路。", " · Original target unavailable. Check device and light output.")
        if self.can_edit:
            opts.append((self.t("登记与校准", "Registration and calibration"), "calibrate"))
        opts.append((self.t("返回", "Back"), "gestures", self.key))
        return self.show("panel_action", detail, opts)

    def visible_routes(self):
        """A valid wire address does not establish an installed scene."""
        recorded = set()
        for row in self.model.snap["records"]:
            slot = row.get("slot")
            key = route(row.get("binding"))
            if (slot and key and key[0] == PANEL_TARGET_LOCAL_SCENE
                    and row.get("state") == "bound" and row.get("source") == "gateway"
                    and self.model.current(slot) == row and self.model.usable(slot, row)):
                recorded.add(key)
        return [key for key in self.model.routes if key[0] != PANEL_TARGET_LOCAL_SCENE or key in recorded]

    def scene_available(self):
        return any(k[0] == PANEL_TARGET_LOCAL_SCENE for k in self.model.routes)

    def scene_label(self):
        if self.device_id is not None:
            # Only pre-b10 device scripts render the raw label in their selector.
            return self.t("高级 · 请刷新页面后设置 P9S 场景", "Advanced · Refresh the page to set a P9S scene")
        return self.t("高级 · 手动输入 P9S 场景编号", "Advanced · Enter P9S scene number")

    def scene_form(self, mode, direct=None, error=None):
        if not self.scene_available():
            return self.flow.async_abort(reason="panel_changed")
        back = ("direct_form",) if mode == "direct" else ("targets", mode)
        return self.show("panel_scene", self.t(
            "仅用于已配置在 P9S 上的场景。插件无法读取场景名称和动作。若要用 HA 场景，请返回选择 HA 事件。",
            "For scenes already stored on P9S. Names and actions cannot be read. For HA scenes, go back and choose an HA event."), [
            (self.t("返回", "Back"), *back),
            (self.t("下一步", "Next"), "scene_preview", mode, direct),
        ], {vol.Optional("scene_number"): str}, error)

    def scene_preview(self, data, mode, direct):
        raw = data.get("scene_number")
        if (set(data) != {"choice", "scene_number"} or not isinstance(raw, str)
                or not re.fullmatch(r"[1-9][0-9]?", raw) or int(raw) not in panel_keys.LOCAL_SCENES):
            return self.scene_form(mode, direct, "panel_scene_invalid")
        key = (PANEL_TARGET_LOCAL_SCENE, "", int(raw))
        if key not in self.model.routes or self.client.state.host_identification_pending:
            return self.flow.async_abort(reason="panel_changed")
        if mode == "direct":
            return self.direct_preview(direct, key)
        return self.change(mode, key)

    def targets(self, mode):
        if mode == "bind" and self.retired(self.model.current(self.slot)["binding"]):
            return self.action(self.slot)
        allowed = (panel_recovery.recovery_options(self.model.snap, self.slot)
                   if mode == "recover" else self.model.allowed(self.slot))
        opts = [(self.target(key), "change", mode, key) for key in self.visible_routes() if key[0] in allowed]
        if PANEL_TARGET_LOCAL_SCENE in allowed and self.scene_available():
            opts.append((self.scene_label(), "scene_form", mode))
        detail = self.context()
        if mode == "recover":
            detail += self.t("\n\n仅在本地核实实际在用目标，不执行所选动作。原厂场景、灯状态、空列表、超时或单条回执均不足以核实。",
                             "\n\nVerify the current active target locally without running the action. "
                             "A vendor scene, light state, empty list, timeout "
                             "or single acknowledgement is insufficient.")
        elif PANEL_TARGET_SWITCH in allowed:
            for key in self.model.candidates:
                opts.append((self.t("先核实普通照明 · ", "Verify ordinary light first · ") + self.target(key),
                             "light", key, False, mode))
        if not any(key[0] == PANEL_TARGET_SWITCH for key in self.model.routes) and (
                mode == "recover" or not self.model.candidates):
            detail += self.t("\n\n暂无可用灯路，请检查灯控模块是否在线。",
                             "\n\nNo eligible lights. Check that the lighting module is online.")
        if mode == "original":
            detail += self.t("\n\n仅选有独立依据的原用途，原厂场景不能当作 HA 事件。",
                             "\n\nVerify the original independently. A vendor scene is not an HA event.")
        if mode == "spare":
            self.deadline = monotonic() + _EXPIRY
            detail += self.t("\n\n仅限确知闲置的手势，旧功能无法自动恢复。",
                             "\n\nOnly for a known idle gesture. The old action cannot be recovered automatically.")
        if mode != "recover":
            opts.append((self.t("登记与校准", "Registration and calibration"), "calibrate"))
        opts.append((self.t("返回", "Back"), "action", self.slot))
        return self.show("panel_target", detail, opts)

    def target_number(self, key):
        if key in self.model.routes:
            return self.model.routes[key]
        # A prospective ordinary light is not in the verified routes yet.
        return protocol.resolve_target(self.model.terminals, target_for(key))[2]

    def change(self, mode, key, draft=None):
        row = self.model.current(self.slot)
        detail = self.context() + "\n\n" + self.describe(row)
        if mode == "revoke":
            return self.review(detail, mode, self.model.original(self.slot, None))
        if mode == "original":
            return self.review(detail + " → " + self.target(key), mode, self.model.original(self.slot, key),
                               ("targets", "bind"))
        if mode == "recover":
            detail += "\n\n" + self.t("实际在用 · ", "Currently in use · ") + self.target(key)
            return self.show("panel_target", detail, [
                (self.t("依据 · 当前安装资料", "Evidence · Current installation records"), "recovery", key, "installation"),
                (self.t("依据 · 可靠独立读回", "Evidence · Reliable independent readback"), "recovery", key, "readback"),
                (self.t("返回", "Back"), "targets", mode),
            ])
        if row and route(row["binding"]) == key:
            event = self.slot if key == EVENT and self.viewer and row.get("source") == "gateway" else None
            return self.result("unchanged", event_slot=event)
        if row and self.retired(row["binding"]):
            if self.device_id is not None:
                return self.result("retired")
            return self.action(self.slot)
        target = dict(target_for(key), target_arg1=self.target_number(key)) if key else None
        if self.retired(target):
            return self.result("retired")
        if mode == "direct":
            label = self.key_label(self.key) if str(self.key) in self.direct_positions() else self.t(
                f"第{self.key}键", f"Key {self.key}")
            detail = f'{self.panel_name()}\n{label} · {self.gesture(self.slot["gesture"])}'
            if row:
                source = self.t("上次记录", "Last saved") if row["source"] == "gateway" else self.t("原功能", "Operator verified")
                detail += "\n" + source + " · " + self.target(route(row["binding"]))
            detail += "\n" + self.t("新功能", "New action") + " · " + self.target(key)
            if key[0] == PANEL_TARGET_SWITCH:
                detail += self.t("（切换开关）", " (toggle)")
            if key[0] == PANEL_TARGET_SWITCH and self.model.devices[key[1]]["hw_type"] in panel_keys.SINGLE_POLE:
                detail += self.t("\n此键会通断整条回路。", "\nThis switches the entire circuit.")
        elif mode == "restore":
            detail += " → " + self.describe(row["previous"])
        else:
            detail += " → " + self.target(key)
        if key == EVENT:
            detail += self.t("\n\n请在 HA 中设置自动化，联动需要 HA 在线。",
                             "\n\nCheck existing automations. Rules are not created or removed here.")
        elif row and route(row["binding"]) == EVENT:
            detail += self.t("\n\n改绑后，此手势将不再发送 HA 事件。", "\n\nThis gesture will stop sending HA events.")
        intent = dict(**self.model.versions, slot=self.slot, action="bind" if key else "unbind",
                      target=target_for(key) if key else None)
        intent["capability_revision"] = self.model.snap["ordinary_revision"]
        return self.review(detail, mode, intent, draft=draft)

    def recovery(self, key, proof):
        block = self.model.block(self.slot)
        if not block or key[0] not in panel_recovery.recovery_options(self.model.snap, self.slot) or key not in self.model.routes:
            return self.flow.async_abort(reason="panel_changed")
        basis = (self.t("当前安装资料", "Current installation records") if proof == "installation"
                 else self.t("可靠独立读回", "Reliable independent readback"))
        detail = "\n\n".join((
            self.context(), self.t("旧记录 · ", "Old record · ") + self.describe(self.model.current(self.slot)),
            self.block_message(block), self.t("核实当前绑定 · ", "Verify current binding · ") + self.target(key),
            self.t("独立依据 · ", "Independent evidence · ") + basis,
            self.t("仅更新此手势的本地记录，旧撤销链失效。更改用途须另行预览确认。",
                   "Only this gesture's local record changes. Previous undo history expires. "
                   "Changing the binding requires a separate review and approval."),
        ))
        return self.review(detail, "recover", dict(slot=self.slot, target=target_for(key), proof=proof))

    def review(self, detail, mode, payload, resume=None, *, draft=None):
        if not self.can_edit:
            return self.flow.async_abort(reason="panel_changed")
        if mode == "direct":
            unknown = self.model.current(self.slot) is None
            required = ("logical", "overwrite" if unknown else "current")
            if route(payload["target"]) in self.model.candidates:
                required += ("ordinary_light",)
            if unknown:
                detail += self.t("\n\n原功能未知，覆盖后无法还原。",
                                 "\n\nThe previous action is unknown and cannot be restored.")
        else:
            field = {
                "calibration": "local", "page": "local", "light": "ordinary_light", "original": "original",
                "revoke": "revoke", "spare": "idle", "recover": "recovery",
            }.get(mode, "current")
            required = (field, "confirm")
            extra = {"spare": "loss", "recover": "retire", "page": "page_change"}.get(mode)
            if extra:
                required += (extra,)
            if mode != "spare" and not (resume and resume[:2] == ("change", "spare")):
                self.deadline = monotonic() + _EXPIRY
        if (payload.get("target") or {}).get("target_type") == PANEL_TARGET_LOCAL_SCENE:
            required += ("existing_scene",)
        fields = {vol.Optional(name, default=False): bool for name in required}
        if mode != "direct" and "action" in payload:
            detail += self.t("\n\n只修改此手势，其他手势保持原样。外部改动可能未同步。",
                             "\n\nOnly this gesture changes. External changes may be missing.")
        elif mode != "direct":
            detail += self.t("\n\n仅保存本地证据，不修改网关。", "\n\nLocal evidence only. No gateway change.")
        back = "direct_form" if self.device_id is not None else "refresh"
        return self.show("panel_review", detail, [
            (self.t("返回，不应用", "Back without applying"), back),
            (self.t("确认应用", "Apply"), "submit", mode, payload, required, resume, draft),
        ], fields)

    async def accept_direct_save(self, saved, draft, intent):
        """Only our evidence commit may separate preview from the existing write transaction."""
        before = self.model.snap
        state = self.client.state
        if (not self._observation_current(saved, intent["slot"])
                or not same_json(saved, self.client.panel_snapshot())
                or not same_json(saved["revision"], before["revision"] + 1)
                or saved["ordinary_revision"] == before["ordinary_revision"]
                or saved["capability_revision"] != saved["ordinary_revision"]
                or not same_json(saved["evidence"], draft)
                or any(not same_json(saved[k], before[k]) for k in (
                    "entry_id", "coord_id", "generation", "records", "blocks"))
                or any(saved.get(k) for k in ("storage_error", "storage_retry", "pending", "learning_active"))
                or state.fw_version != self.model.gateway_fw or not state.ready or not state.connected or state.upgrading):
            return False
        fresh = PanelChoices(saved, state)
        key = route(intent["target"])
        slot = intent["slot"]
        row = fresh.current(slot)
        if (self.tid not in fresh.devices or not same_json(slot, fresh.slot(self.tid, self.key, slot["gesture"]))
                or key[0] not in fresh.allowed(slot) or fresh.routes.get(key) != self.target_number(key)
                or not same_json(row, self.model.current(slot)) or (row is not None and not fresh.usable(slot, row))):
            return False
        self.model = fresh
        return await self.valid(form=True)

    async def submit(self, data, mode, payload, required, resume, draft):
        if (not self.can_edit or any(data.get(k) is not True for k in required)
                or (mode == "direct" and set(data) != {"choice", *required})):
            return self.result("cancelled")
        if mode == "recover":
            try:
                saved = await self.client.async_recover_panel_slot(
                    payload["slot"], payload["target"], proof=payload["proof"],
                    **self.model.versions, authorize=self.valid,
                )
            except (ValueError, OSError):
                return self.result("unverified")
            return self.result("recovered", saved=saved)
        registering = mode == "direct" and not same_json(draft, self.model.evidence)
        if registering or "action" not in payload:
            try:
                saved = await self.client.async_save_panel_evidence(
                    deepcopy(draft) if registering else payload, revision=self.model.versions["revision"],
                    generation=self.model.versions["generation"], authorize=self.valid,
                    direct_slot=payload["slot"] if registering else None,
                )
            except (ValueError, OSError):
                if registering and same_json(self.client.panel_snapshot()["evidence"], draft):
                    return self.result("not_sent", registered=True)
                return self.result("failed")
            if not registering:
                return self.result("saved", saved=saved, resume=resume)
            if not await self.accept_direct_save(saved, draft, payload):
                return self.result("not_sent", registered=True)
            payload = dict(payload, revision=saved["revision"], capability_revision=saved["ordinary_revision"])
        kwargs = {}
        if mode == "spare" or (mode == "direct" and "overwrite" in required):
            kwargs["spare_grant"] = _SpareGrant(self, payload)
        try:
            result = await self.client.async_apply_key(payload, authorize=self.valid, **kwargs)
        except ValueError:
            return self.result("not_sent", registered=registering)
        except OSError:
            return self.result("unknown", registered=registering)
        if result["status"] == "confirmed" and route(payload["target"]) == EVENT:
            self.viewer = await self.can_view_filter()
            return self.result("confirmed", event_slot=payload["slot"])
        return self.result(result["status"], registered=registering)

    def result(self, status, event_slot=None, *, saved=None, resume=None, registered=False):
        if not resume or resume[:2] != ("change", "spare"):
            self.deadline = None
        messages = {
            "retried": ("已保存本地记录，未重发，请刷新核对。", "Saved locally without resending. Refresh to check."),
            "retry_failed": ("未能保存，请核对本地存储。未重发。", "Local save failed. Check storage. Nothing resent."),
            "saved": ("登记记录已保存，未修改网关。", "Local evidence saved. Gateway unchanged."),
            "recovered": ("仅本地核实完成，旧撤销链已失效。修改用途请另行预览。",
                          "Verified locally. Previous undo history expired. Review any new action separately."),
            "unverified": ("本地核实未确认。请停止并核查隔离记录及存储，禁止重发。", "Local verification unconfirmed. Stop and check isolation and storage. Do not resend."),
            "failed": ("登记未完成，请核对版本、权限和存储后刷新。", "Registration failed. Check versions, permissions and storage."),
            "cancelled": ("未完成核实，已取消。", "Verification incomplete. Cancelled."),
            "unchanged": ("已是这个功能，无需修改。", "Unchanged. Nothing sent."),
            "not_sent": ("未发送，请核对登记、权限、版本和未决操作。", "Not sent. Check evidence, permissions, versions and pending work."),
            "sent": ("已发出，等待确认，请勿重复提交。", "Sent. Awaiting confirmation. Do not resend."),
            "confirmed": ("已保存，网关已确认。", "Gateway confirmed. Verify on site."),
            "unknown": ("结果未知，请现场核对，禁止重发。", "Unknown outcome. Check on site. Do not resend."),
            "unsaved": ("网关已确认，本地记录未保存。仅重试本地保存。", "Gateway confirmed. Local save failed. Retry local save only."),
        }
        self.warning = ""
        self.model = PanelChoices(saved if saved is not None else self.client.panel_snapshot(), self.client.state)
        if self.model.snap.get("storage_retry"):
            self.warning = self.save_warning()
        detail = self.retired_message() if status == "retired" else self.t(*messages.get(status, messages["unknown"]))
        if registered and status not in ("confirmed", "unsaved"):
            detail += self.t("\n\n核实资料已保存在本地，不代表网关绑定成功。",
                             "\n\nEvidence saved locally. This does not confirm the gateway binding.")
        extra = {}
        if status == "confirmed" and self.slot and (block := self.model.block(self.slot)):
            detail = self.block_message(block)
        elif event_slot:
            detail += "\n\n" + (self.filter_text(event_slot) or self.t(
                "仍需配置自动化，请重新核实来源。", "Automation still required. Recheck the source."))
            if self.device_id is not None and self.visible_filter:
                extra["trigger"] = trigger_template(event_slot)["trigger_yaml"]
        if status in ("confirmed", "unchanged") and self.slot and not self.model.block(self.slot):
            extra["outcome"] = status
        elif status in ("failed", "not_sent", "cancelled", "retry_failed"):
            extra["failure"] = status
        opts = self.nav()
        if (self.device_id is None and status in ("saved", "recovered", "confirmed", "unchanged", "retired")
                and self.tid in self.model.devices
                and any(r["key_num"] == self.key for r in self.model.panels.get(self.tid, {}).get("keys", []))):
            opts.insert(0, (self.t("返回本键", "Return to key"), "gestures", self.key))
            if resume and self.direct() and not (self.model.snap["pending"] or self.model.snap["storage_error"]):
                slot = resume[1] if resume[0] == "action" else self.slot
                if slot and not self.model.allowed(slot):
                    block = self.model.block(slot)
                    detail += "\n\n" + (self.block_message(block) if block else
                                        self.t("此手势尚未在各页共同核实。", "This gesture is not verified on all pages."))
                elif resume[0] == "change" and resume[2] not in self.model.routes:
                    detail += self.t(" · 灯路不可用，请重新核实。", " · Light unavailable. Verify the output again.")
                elif (resume[0] == "targets" or resume[:2] == ("change", "bind")) and not self.model.usable(
                        slot, self.model.current(slot)):
                    detail += self.t(" · 请重新核实原设置。", " · Verify the original action again.")
                else:
                    label = self.key_label(self.key)
                    if slot:
                        label += " · " + self.gesture(slot["gesture"])
                    opts.insert(0, (self.t("继续 · ", "Continue · ") + label, *resume))
        return self.show("panel_result", detail, opts, extra=extra)
