"""Build editor choices from one detached panel snapshot. No HA or device I/O."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from unicodedata import normalize

from . import panel_keys, protocol
from .const import (
    HW_TYPE_K8PRO,
    HW_TYPE_P9S,
    PANEL_GESTURE_SEMANTIC,
    PANEL_TARGET_HA_EVENT,
    PANEL_TARGET_LOCAL_SCENE,
    PANEL_TARGET_SWITCH,
)

IDENTITY = ("hw_type", "model", "fw_version", "physical_num")
VERSIONS = ("revision", "capability_revision", "generation")
ROUTE = ("target_type", "target_tid", "target_channel")
EVENT = (PANEL_TARGET_HA_EVENT, "", 0)


def timestamp():
    return datetime.now(UTC).isoformat()


def text(value):
    """Bound user labels and compare positions independent of whitespace/case."""
    if not isinstance(value, str):
        raise TypeError
    clean = " ".join(normalize("NFKC", value).split())
    if not clean or len(clean) > 48 or not clean.isprintable():
        raise ValueError
    return clean


def same_key(row, slot):
    other = row.get("slot") or row.get("binding") or {}
    return all(other.get(k) == slot[k] for k in ("panel_tid", "key_num", "gesture"))


def route(target):
    return tuple(target.get(k) for k in ROUTE) if target else None


def target_for(key):
    return {**dict(zip(ROUTE, key, strict=True)), "label": ""}


class DirectRefusal(ValueError):
    """A fixed translation key for a known direct preview refusal."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class PanelChoices:
    """Retain stable addresses server-side. Names are display-only."""

    def __init__(self, snapshot, state):
        self.snap = snapshot
        self.versions = {k: snapshot[k] for k in VERSIONS}
        self.devices = snapshot["terminals"]
        self.terminals = {tid: d["terminal"] for tid, d in self.devices.items()}
        self.gateway_fw = state.fw_version
        self.evidence = snapshot["evidence"]
        self.panels = self.evidence["panels"]
        self.lights = self.evidence["lights"]
        self.routes = {EVENT: 0}
        self.candidates = []
        for tid, device in self.devices.items():
            count = panel_keys.LIGHT_OUTPUTS.get(device["hw_type"], 0)
            if not count or not self.identified(tid):
                continue
            for ch in range(1, count + 1):
                if (tid, ch) in state.offline_relays:
                    continue
                key = (PANEL_TARGET_SWITCH, tid, ch)
                try:
                    found, local, number = protocol.resolve_target(self.terminals, target_for(key))
                except ValueError:
                    continue
                if (found, local) != (tid, ch):
                    continue
                item = self.lights.get(tid, {})
                if item and not self.matches(tid, item):
                    continue
                if ch in item.get("channels", []):
                    self.routes[key] = number
                else:
                    self.candidates.append(key)

        hosts = [tid for tid, d in self.devices.items() if d["hw_type"] == HW_TYPE_P9S]
        if (hosts == [state.host_tid] and self.devices[state.host_tid]["online"]
                and not state.host_identification_pending):
            # These are user-specified slot numbers, not discovered scenes.
            self.routes.update({(PANEL_TARGET_LOCAL_SCENE, "", n): n for n in panel_keys.LOCAL_SCENES})

    def identified(self, tid):
        d = self.devices[tid]
        return (
            d["online"] and self.terminals[tid].tid == tid
            and type(d["physical_num"]) is int and 0 < d["physical_num"] <= 255
            and d["fw_version"] and d["model"]
            and all(d[k] == getattr(self.terminals[tid], k) for k in IDENTITY)
            and sum((other["hw_type"], other["physical_num"]) == (d["hw_type"], d["physical_num"])
                    for other in self.devices.values()) == 1
        )

    def identity(self, tid):
        return {k: self.devices[tid][k] for k in IDENTITY}

    def matches(self, tid, item):
        return not item.get("revoked") and all(item.get(k) == v for k, v in self.identity(tid).items())

    def calibratable(self, tid):
        item = self.panels.get(tid)
        return (panel_keys.valid_panel_terminal(self.terminals[tid]) and self.identified(tid)
                and self.gateway_fw and (not item or (
                    self.matches(tid, item) and item["gateway_fw_version"] == self.gateway_fw
                    and item["rule_version"] == panel_keys.RULE_VERSION)))

    def with_key(self, tid, layout, row):
        """Register a page or add gestures without replacing its calibration."""
        if not self.calibratable(tid) or "gesture_evidence" in row:
            raise ValueError
        draft = deepcopy(self.evidence)
        panel = draft["panels"].setdefault(tid, dict(
            **self.identity(tid), gateway_fw_version=self.gateway_fw,
            rule_version=panel_keys.RULE_VERSION, layout=layout, keys=[],
        ))
        key = row["key_num"]
        if (panel["hw_type"] == HW_TYPE_K8PRO and row.get("basis") != "logical"
                and (tid not in self.panels or panel_keys.logical_placeholder(panel))):
            if not panel_keys.physical_layout(layout):
                raise ValueError
            panel["layout"] = layout
        if panel["layout"] != layout:
            raise ValueError
        pages = [r for r in panel["keys"] if r["key_num"] == key]
        current = next((r for r in pages if r["page"] == row["page"]), None)
        if current is not None:
            if (any(r["kind"] != "ordinary" for r in pages)
                    or not panel_keys.valid_calibration(self.terminals[tid], panel)
                    or not panel_keys.valid_calibration(self.terminals[tid], dict(panel, keys=[row]))):
                raise ValueError
            # Only the gesture set may grow. Moving the page timestamp would
            # invalidate existing originals, gateway confirmations and undo.
            identity = current.copy()
            identity.pop("gesture_evidence", None)
            if dict(identity, gestures=None, updated_at=None) != dict(row, gestures=None, updated_at=None):
                raise ValueError
            added = [g for g in row["gestures"] if g not in current["gestures"]]
            if not added:
                raise ValueError
            current["gestures"].extend(added)
            proofs = current.setdefault("gesture_evidence", {})
            for gesture in added:
                proofs[str(gesture)] = {"updated_at": row.get("updated_at"), "basis": row["basis"]}
            if not panel_keys.valid_gesture_evidence(current):
                raise ValueError
            self._drop_originals(draft, tid, key, gestures=added)
            return draft
        panel["keys"].append(row)
        if not panel_keys.valid_calibration(self.terminals[tid], panel):
            raise ValueError
        self._drop_originals(draft, tid, key)
        return draft

    @staticmethod
    def _drop_originals(draft, tid, number, *, light=False, gestures=None):
        def keep(row):
            if light:
                return route(row["binding"]) != (PANEL_TARGET_SWITCH, tid, number)
            slot = row["slot"]
            return (slot["panel_tid"] != tid or (number and slot["key_num"] != number)
                    or (gestures is not None and slot["gesture"] not in gestures))

        draft["originals"] = [r for r in draft.get("originals", []) if keep(r)]

    def without_key(self, tid, key):
        draft = deepcopy(self.evidence)
        panel = draft["panels"][tid]
        panel["keys"] = [r for r in panel["keys"] if key and r["key_num"] != key]
        if not panel["keys"]:
            del draft["panels"][tid]
        self._drop_originals(draft, tid, key)
        return draft

    def light_change(self, key, revoke):
        _, tid, channel = key
        draft = deepcopy(self.evidence)
        if revoke:
            item = draft["lights"][tid]
            item["channels"].remove(channel)
            item.get("channel_verified_at", {}).pop(str(channel), None)
            if not item["channels"]:
                del draft["lights"][tid]
            self._drop_originals(draft, tid, channel, light=True)
        else:
            self._add_light(draft, key)
        return draft

    def _add_light(self, draft, key):
        if key not in self.candidates:
            raise ValueError
        _, tid, channel = key
        item = draft["lights"].setdefault(tid, dict(**self.identity(tid), channels=[]))
        item["channels"].append(channel)
        item.setdefault("channel_verified_at", {})[str(channel)] = timestamp()

    def direct_evidence(self, slot: dict, key: tuple) -> dict:
        """Draft one K8pro gesture and optional light, never a claim about its old use."""
        tid, number, gesture = slot["panel_tid"], slot["key_num"], slot["gesture"]
        if (tid not in self.devices or self.devices[tid]["hw_type"] != HW_TYPE_K8PRO
                or not self.calibratable(tid)):
            raise ValueError
        if (not panel_keys.valid_wired_key(HW_TYPE_K8PRO, number)
                or type(gesture) is not int or gesture not in PANEL_GESTURE_SEMANTIC):
            raise DirectRefusal("panel_invalid")
        if (slot != self.slot(tid, number, gesture)
                or any(type(slot[k]) is not int for k in ("hw_type", "retain", "subpanel", "panel_num"))
                or not isinstance(key, tuple) or len(key) != 3 or type(key[0]) is not int
                or not isinstance(key[1], str) or type(key[2]) is not int
                or (key not in self.routes and key not in self.candidates)):
            raise ValueError
        if block := self.block(slot):
            raise DirectRefusal("panel_isolated" if block["slot"] else "panel_unavailable")
        if (self.snap.get("pending") or self.snap.get("learning_active")
                or self.snap.get("storage_error") or self.snap.get("storage_retry")):
            raise ValueError

        panel = self.panels.get(tid)
        if panel is not None and (not self.devices[tid]["capabilities"]["verified_keys"]
                                  or not panel_keys.valid_calibration(self.terminals[tid], panel)):
            raise ValueError
        pages = [r for r in panel["keys"] if r["key_num"] == number] if panel else []
        verified = bool(pages) and all(r["kind"] == "ordinary" and gesture in r["gestures"] for r in pages)
        # Inserting a page affects the whole number, adding a gesture only
        # its slot. Neither may retire an original or shadow an address alias.
        for row in self.snap["records"] + self.evidence.get("originals", []):
            if row.get("state") == "history":
                continue
            other = row["slot"]
            if other["panel_tid"] != tid or other["key_num"] != number:
                continue
            if not pages or (other["gesture"] == gesture and (not verified or other != slot)):
                raise ValueError
        current = self.current(slot)
        if current is not None and (not self.usable(slot, current)
                or (current.get("source") == "gateway" and "calibration_revision" not in current)):
            raise ValueError

        if verified:
            if key[0] not in self.allowed(slot):
                raise ValueError
            draft = deepcopy(self.evidence)
        else:
            if pages and (len(pages) != 1 or pages[0]["basis"] != "logical"):
                if any(r["kind"] == "reserved" for r in pages):
                    raise DirectRefusal("panel_reserved")
                raise DirectRefusal("panel_gesture_unverified")
            layout = panel["layout"] if panel else panel_keys.LOGICAL_LAYOUT.copy()
            row = pages[0].copy() if pages else dict(
                key_num=number, subpanel=0, **panel_keys.logical_labels(number),
                kind="ordinary", reserved_reason="", basis="logical",
            )
            row.pop("gesture_evidence", None)
            row.update(gestures=[gesture], updated_at=timestamp())
            draft = self.with_key(tid, layout, row)
        if key in self.candidates:
            self._add_light(draft, key)
        return draft

    def slot(self, tid, key, gesture):
        return {
            "entry_id": self.snap["entry_id"], "coord_id": self.snap["coord_id"], "panel_tid": tid,
            "hw_type": self.devices[tid]["hw_type"], "retain": 0, "panel_id": "", "panel_num": 0,
            "subpanel": next((row["subpanel"] for row in self.panels.get(tid, {}).get("keys", [])
                           if row["key_num"] == key), 0),
            "key_num": key, "gesture": gesture,
        }

    def block(self, slot):
        blocks = self.snap["blocks"]
        return next((b for b in blocks if b["slot"] and same_key(b, slot)), None) or next(
            (b for b in blocks if not b["slot"]), None)

    def allowed(self, slot):
        tid = slot["panel_tid"]
        if tid not in self.devices or tid not in self.panels or not self.calibratable(tid):
            return ()
        if self.block(slot):
            return ()
        pair = (slot["key_num"], slot["gesture"])
        return self.devices[tid]["capabilities"]["writable"].get(pair, ())

    def current(self, slot):
        rows = [r for r in self.snap["records"] if same_key(r, slot)]
        known = [r for r in rows if r["state"] != "history"]
        known.extend(r for r in self.evidence.get("originals", []) if r["slot"] == slot)
        if len(known) > 1 or (known and known[0]["slot"] != slot):
            return {"state": "conflict"}
        return known[0] if known else rows[-1] if rows else None

    def usable(self, slot, row):
        if (not row or row.get("slot") != slot or not self.allowed(slot)
                or not self.since_calibration(slot, row)):
            return False
        state, binding = row.get("state"), row.get("binding")
        if row.get("source") == "gateway":
            if state == "unbound":
                return binding is None
            if state != "bound":
                return False
        elif row.get("source") != "operator" or state not in (None, "bound"):
            return False
        key = route(binding)
        return bool(key in self.routes and key[0] in self.allowed(slot)
                    and same_key(row, binding) and binding.get("target_arg2") == 0
                    and binding.get("target_arg1") == self.routes[key])

    def since_calibration(self, slot, row):
        """Check each value against its own date, including unbound and previous."""
        panel = self.panels.get(slot["panel_tid"])
        if not panel or row.get("slot") != slot or row.get("state") == "history":
            return False
        dates = [(panel_keys.gesture_calibration(r, slot["gesture"]) or {}).get("updated_at")
                 for r in panel["keys"] if r["key_num"] == slot["key_num"]]
        if not dates:
            return False
        key = route(row.get("binding"))
        if key and key[0] == PANEL_TARGET_SWITCH:
            light = self.lights.get(key[1], {})
            times = light.get("channel_verified_at")
            if not isinstance(times, dict) or key[2] not in light.get("channels", []):
                return False
            dates.append(times.get(str(key[2])))
        try:
            checked = datetime.fromisoformat(row.get("updated_at"))
            return checked.tzinfo is not None and all(datetime.fromisoformat(date) < checked for date in dates)
        except (TypeError, ValueError):
            return False

    def original(self, slot, key):
        draft = deepcopy(self.evidence)
        originals = draft.setdefault("originals", [])
        originals[:] = [r for r in originals if r["slot"] != slot]
        if key:
            now = timestamp()
            binding = protocol.PanelKeyBinding(
                slot["panel_tid"], slot["key_num"], slot["gesture"], **target_for(key),
                target_arg1=self.routes[key], target_arg2=0, updated_at=now,
            )
            originals.append({"slot": slot, "binding": binding.to_dict(), "updated_at": now, "source": "operator"})
        return draft
