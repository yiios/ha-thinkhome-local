"""Panel key identity, evidence and ACK comparison. No HA or transport state."""

from __future__ import annotations

import re
from datetime import datetime
from unicodedata import normalize

from .const import (
    HW_TYPE_BREAKER_A,
    HW_TYPE_DIMMER_4CH,
    HW_TYPE_DIMMER_8CH,
    HW_TYPE_K8PRO,
    HW_TYPE_P8C,
    HW_TYPE_P9C,
    HW_TYPE_RELAY_8CH_A,
    HW_TYPE_RGBW_2CH,
    HW_TYPE_P9S,
    HW_TYPE_PANEL_16,
    HW_TYPE_SWITCH_3CH,
    PANEL_BIND_OP_BIND,
    PANEL_BIND_OP_CANCEL_LEARN,
    PANEL_BIND_OP_UNBIND,
    PANEL_GESTURE_SEMANTIC,
    PANEL_TARGET_CURTAIN,
    PANEL_TARGET_HA_EVENT,
    PANEL_TARGET_LOCAL_SCENE,
    PANEL_TARGET_SWITCH,
    DiscoveredTerminal,
)

RULE_VERSION = 1
_KEY_LIMITS = {HW_TYPE_K8PRO: 10, HW_TYPE_SWITCH_3CH: 8, HW_TYPE_PANEL_16: 192}
# 0016 is one bridge (slot 8B), not 24 independent terminals.
_PHYSICAL_LIMITS = {HW_TYPE_K8PRO: 8, HW_TYPE_SWITCH_3CH: 24, HW_TYPE_PANEL_16: 1}
LOGICAL_LAYOUT = {"name": "K8pro logical keys", "orientation": "N/A"}
_CALIBRATION_BASES = ("installation", "record", "passive", "logical")
_ALLOWED_TARGETS = frozenset((PANEL_TARGET_SWITCH, PANEL_TARGET_HA_EVENT, PANEL_TARGET_LOCAL_SCENE))
# Hardware aliases share the same P9S output bank. 3P breakers are excluded:
# on 1.29.1 a key targeting 131..134 actually operates 1P addresses 1..4.
RELAY_BANK = (HW_TYPE_P8C, HW_TYPE_RELAY_8CH_A)
SINGLE_POLE = (HW_TYPE_P9C, HW_TYPE_BREAKER_A)
LIGHT_OUTPUTS = {
    **dict.fromkeys(RELAY_BANK, 8), **dict.fromkeys(SINGLE_POLE, 1),
    HW_TYPE_DIMMER_4CH: 4, HW_TYPE_DIMMER_8CH: 8,
    HW_TYPE_RGBW_2CH: 4,  # RGB 1, white 1, RGB 2, white 2
    HW_TYPE_SWITCH_3CH: 3,
}
LOCAL_SCENES = range(1, 64)


def light_bank(hw):
    if hw in SINGLE_POLE:
        return SINGLE_POLE
    return RELAY_BANK if hw in RELAY_BANK else (hw,)


def logical_labels(number: int) -> dict:
    """Protocol labels only. No claim about a physical page or position."""
    return {"page": "Protocol", "position": f"Logical #{number}"}


def has_physical_keys(panel: dict) -> bool:
    return any(row["basis"] != "logical" for row in panel.get("keys", ()))


def logical_placeholder(panel: dict) -> bool:
    """A legacy physical page under the placeholder still owns its layout."""
    return (panel.get("hw_type") == HW_TYPE_K8PRO and panel.get("layout") == LOGICAL_LAYOUT
            and bool(panel.get("keys")) and not has_physical_keys(panel))


def physical_layout(layout: dict) -> bool:
    """Neither part of the protocol placeholder identifies physical hardware."""
    reserved = {"", *(_label(v).replace(" ", "") for v in LOGICAL_LAYOUT.values())}
    return isinstance(layout, dict) and all(
        _label(layout.get(k)).replace(" ", "") not in reserved for k in LOGICAL_LAYOUT
    )


def valid_wired_key(hw_type: int | None, key_num: int) -> bool:
    """Preserve b5-sized observations before identification, never infer write access."""
    if hw_type is not None and type(hw_type) is not int:
        return False
    limit = 10 if hw_type is None else _KEY_LIMITS.get(hw_type, 0)
    return type(key_num) is int and 1 <= key_num <= limit


def subpanel_key(key_num: int) -> tuple[int, int]:
    """Decode a 0016 logical address, without assuming a panel is installed."""
    if type(key_num) is not int or not 1 <= key_num <= 192:
        raise ValueError("invalid 0016 logical key")
    panel, key = divmod(key_num - 1, 8)
    return panel + 1, key + 1


def logical_key(subpanel: int, local_key: int) -> int:
    """Validate both components before flattening, including at group boundaries."""
    if (
        type(subpanel) is not int
        or not 1 <= subpanel <= 24
        or type(local_key) is not int
        or not 1 <= local_key <= 8
    ):
        raise ValueError("invalid 0016 panel or local key")
    return (subpanel - 1) * 8 + local_key


def _label(value: object) -> str:
    """Use the editor's display equivalence for both directions of the map."""
    if not isinstance(value, str):
        return ""
    clean = " ".join(normalize("NFKC", value).split())
    return clean.casefold() if len(clean) <= 48 and clean.isprintable() else ""


def _version(value: object) -> bool:
    # Both discovery reports format three unsigned bytes as decimal components.
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){2}", value):
        return False
    return all(int(n) <= 255 and str(int(n)) == n for n in value.split("."))


def valid_panel_terminal(terminal: DiscoveredTerminal) -> bool:
    """Check a discovered source. Ownership, duplicate addresses and liveness are session state."""
    return (
        type(terminal.hw_type) is int
        and type(terminal.physical_num) is int
        and 1 <= terminal.physical_num <= _PHYSICAL_LIMITS.get(terminal.hw_type, 0)
        and _version(terminal.fw_version)
    )


def _current(terminal: DiscoveredTerminal, evidence: dict) -> bool:
    layout = evidence.get("layout")
    return (
        valid_panel_terminal(terminal)
        and evidence.keys()
        <= {
            "hw_type",
            "model",
            "fw_version",
            "physical_num",
            "gateway_fw_version",
            "rule_version",
            "layout",
            "keys",
            "revoked",
        }
        and evidence.get("revoked", False) is False
        and type(evidence.get("rule_version")) is int
        and evidence["rule_version"] == RULE_VERSION
        and _version(evidence.get("gateway_fw_version"))
        and all(
            type(evidence.get(k)) is type(getattr(terminal, k)) and evidence[k] == getattr(terminal, k)
            for k in ("hw_type", "model", "fw_version", "physical_num")
        )
        and isinstance(layout, dict)
        and layout.keys() == {"name", "orientation"}
        and _label(layout["name"])
        and _label(layout["orientation"])
        and isinstance(evidence.get("keys"), list)
    )


# Labels can contradict "ordinary", but never establish it. The administrator
# still has to exclude built-in actions on every page, including long presses.
_SPECIAL_USE = re.compile(
    r"温控|空调|地暖|新风|风速|导航|翻页|模式|组合键|保留|未核实|不确定|未知"
    r"|(?<![a-z])(?:climate|hvac|thermostat|fan|navigation|navigate|mode|reserved|unknown|"
    r"unverified|special|page[ _-]?(?:up|down|switch)|(?:next|previous)[ _-]?page)(?![a-z])"
)
_ROW_FIELDS = frozenset(
    (
        "key_num",
        "subpanel",
        "local_key",
        "page",
        "position",
        "kind",
        "reserved_reason",
        "basis",
        "gestures",
        "gesture_evidence",
        "updated_at",
        "revoked",
    )
)


def valid_gesture_evidence(row: dict) -> bool:
    """Only additions have a separate proof. Legacy pages may be undated."""
    if row.get("basis") == "logical":
        # One explicit gesture per confirmation, including the first.
        gestures = row.get("gestures")
        proofs = row.get("gesture_evidence", {})
        if (not isinstance(gestures, list) or not gestures or not isinstance(proofs, dict)
                or proofs.keys() != {str(g) for g in gestures[1:]}):
            return False
        try:
            if datetime.fromisoformat(row.get("updated_at")).tzinfo is None:
                return False
        except (TypeError, ValueError):
            return False
    if "gesture_evidence" not in row:
        return True
    proofs = row["gesture_evidence"]
    if (not isinstance(proofs, dict) or row.get("kind") != "ordinary"
            or not isinstance(row.get("gestures"), list)):
        return False
    codes = {str(g) for g in row["gestures"] if type(g) is int and g in PANEL_GESTURE_SEMANTIC}
    for code, proof in proofs.items():
        if (code not in codes or not isinstance(proof, dict)
                or proof.keys() != {"updated_at", "basis"}
                or proof["basis"] not in _CALIBRATION_BASES or proof["basis"] != row.get("basis")):
            return False
        try:
            added = datetime.fromisoformat(proof["updated_at"])
            if added.tzinfo is None or (
                "updated_at" in row and added < datetime.fromisoformat(row["updated_at"])
            ):
                return False
        except (TypeError, ValueError):
            return False
    return True


def gesture_calibration(row: dict, gesture: int) -> dict | None:
    """Use the page for original gestures only. Never fall back on corrupt proof."""
    if not valid_gesture_evidence(row):
        return None
    if row.get("basis") == "logical" and gesture not in row["gestures"]:
        return None
    return row.get("gesture_evidence", {}).get(str(gesture), row)


def _valid_row(row: dict, panel: int, local: int, page: str, position: str) -> bool:
    codes = row.get("gestures")
    if (
        not row.keys() <= _ROW_FIELDS
        or type(row.get("subpanel")) is not int
        or row["subpanel"] != panel
        or (
            "local_key" in row
            and (not panel or type(row["local_key"]) is not int or row["local_key"] != local)
        )
        or not page
        or not position
        or row.get("basis") not in _CALIBRATION_BASES
        or row.get("revoked", False) is not False
        or not isinstance(codes, list)
        or any(type(g) is not int or g not in PANEL_GESTURE_SEMANTIC for g in codes)
        or len(set(codes)) != len(codes)
        or not valid_gesture_evidence(row)
    ):
        return False
    if row.get("kind") == "reserved":
        return bool(_label(row.get("reserved_reason")))
    return (
        row.get("kind") == "ordinary"
        and bool(codes)
        and row.get("reserved_reason") == ""
        and not _SPECIAL_USE.search(page)
        and not _SPECIAL_USE.search(position)
    )


def _layout(hw: int, rows: list) -> tuple[dict[int, set[int]], set[int]]:
    """Map (subpanel, position) bijectively to a key, intersecting all its pages."""
    positions: dict[tuple[int, str], int] = {}
    pages: set[tuple[int, str]] = set()
    key_positions: dict[int, str] = {}
    gestures: dict[int, set[int]] = {}
    invalid: set[int] = set()
    logical: set[int] = set()
    for row in rows:
        if not isinstance(row, dict) or type(row.get("key_num")) is not int:
            # No reliable slot to quarantine.
            return {}, set()
        key = row["key_num"]
        in_range = valid_wired_key(hw, key)
        panel, local = 0, key
        if hw == HW_TYPE_PANEL_16:
            if in_range:
                panel, local = subpanel_key(key)
            else:
                # Only the declared group can locate an out-of-range claim.
                panel = row.get("subpanel")
        page, position = _label(row.get("page")), _label(row.get("position"))
        # A logical key cannot supplement or override a physical page for
        # the same number, in either insertion order.
        if key in logical:
            invalid.add(key)
        if row.get("basis") == "logical":
            logical.add(key)
            if (hw != HW_TYPE_K8PRO or key in gestures or row.get("kind") != "ordinary"
                    or any(row.get(k) != v for k, v in logical_labels(key).items())):
                invalid.add(key)
        # A corrupt stored row can still reserve a physical position on another page.
        if position and type(panel) is int:
            prior = positions.setdefault((panel, position), key)
            if prior != key:
                invalid.update((prior, key))
            if key_positions.setdefault(key, position) != position:
                invalid.add(key)
        if not in_range or (key, page) in pages or not _valid_row(row, panel, local, page, position):
            invalid.add(key)
            continue
        pages.add((key, page))
        codes = row["gestures"] if row["kind"] == "ordinary" else []
        gestures.setdefault(key, set(codes)).intersection_update(codes)
    return gestures, invalid


def valid_calibration(terminal: DiscoveredTerminal, evidence: dict) -> bool:
    """Reject a whole proposed save if any row is invalid, including read-only rows."""
    if not isinstance(evidence, dict) or not _current(terminal, evidence):
        return False
    gestures, invalid = _layout(terminal.hw_type, evidence["keys"])
    return bool(gestures) and not invalid


def capabilities(terminal: DiscoveredTerminal, evidence: dict | None = None) -> dict:
    """A bad stored mapping must not authorize its key or disable unrelated positions."""
    hw = terminal.hw_type
    limit = _KEY_LIMITS.get(hw, 0) if type(hw) is int else 0
    caps = {"max_key": limit, "verified_keys": [], "writable": {}, "reason": "unsupported_model"}
    if not limit:
        return caps
    caps["reason"] = "unverified"
    if not isinstance(evidence, dict) or not _current(terminal, evidence):
        return caps

    gestures, invalid = _layout(hw, evidence["keys"])
    verified = sorted(gestures.keys() - invalid)
    caps["verified_keys"] = verified
    if hw == HW_TYPE_K8PRO:
        caps["writable"] = {(key, g): _ALLOWED_TARGETS for key in verified for g in gestures[key]}
    if invalid:
        caps["reason"] = "invalid_layout"
    elif hw == HW_TYPE_SWITCH_3CH and 4 <= terminal.physical_num <= 11:
        # Slots 65..6C overlap the 0x99 path for all 8 inputs (indices 560..59F).
        caps["reason"] = "overlapping_slots"
    elif verified:
        caps["reason"] = "" if caps["writable"] else "read_only"
    return caps


_ACK_FIELDS = (
    "type",
    "tid",
    "hw_type",
    "retain",
    "subpanel",
    "panel_id",
    "panel_num",
    "key_num",
    "route",
    "gesture",
    "op",
    "target_type",
    "target_arg1",
    "target_arg2",
)


def match(expected: dict, report: dict) -> str:
    """Compare the actual echo, not a packed subset or a guessed target."""
    if not isinstance(expected, dict) or not isinstance(report, dict):
        return "ignore"
    if not all(k in expected and k in report for k in _ACK_FIELDS):
        return "ignore"
    for field in _ACK_FIELDS:
        field_type = str if field in ("type", "tid", "panel_id") else int
        if type(report[field]) is not field_type or type(expected[field]) is not field_type:
            return "ignore"
        if field != "target_arg1" and expected[field] != report[field]:
            return "ignore"
    op, kind, key = report["op"], report["target_type"], report["key_num"]
    if report["route"] != key or not re.fullmatch(r"[0-9A-F]{16}", report["tid"]):
        return "ignore"
    if op == PANEL_BIND_OP_CANCEL_LEARN:
        if (
            report["type"] != "panel_key_learn"
            or report["hw_type"] != HW_TYPE_P9S
            or key != 0
            or report["gesture"] != 0
            or report["retain"] != 0
        ):
            return "ignore"
    elif (
        report["type"] != "panel_key_bind"
        or op not in (PANEL_BIND_OP_BIND, PANEL_BIND_OP_UNBIND)
        or report["gesture"] not in PANEL_GESTURE_SEMANTIC
        or report["hw_type"] != HW_TYPE_K8PRO
        or not 1 <= key <= _KEY_LIMITS.get(report["hw_type"], 0)
    ):
        return "ignore"
    # Extended reports are observations only until their write path is verified.
    if (report["retain"], report["subpanel"], report["panel_id"], report["panel_num"]) != (0, 0, "", 0):
        return "ignore"
    if op != PANEL_BIND_OP_BIND and (kind, report["target_arg1"], report["target_arg2"]) != (
        PANEL_TARGET_HA_EVENT,
        0,
        0,
    ):
        return "ignore"
    if kind == PANEL_TARGET_CURTAIN:
        return "ambiguous"
    if expected["target_arg1"] != report["target_arg1"] or report["target_arg2"] != 0:
        return "ignore"
    if kind == PANEL_TARGET_HA_EVENT and report["target_arg1"] == 0:
        return "match"
    number = report["target_arg1"]
    if kind == PANEL_TARGET_LOCAL_SCENE and number in LOCAL_SCENES:
        return "match"
    # The transaction separately enforces unique terminal, output and wiring.
    if kind == PANEL_TARGET_SWITCH and (9 <= number <= 40 or 83 <= number <= 130 or 135 <= number <= 254):
        return "match"
    return "ignore"
