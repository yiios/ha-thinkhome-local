"""Render a Home Assistant event filter for one unambiguous wired slot."""

from __future__ import annotations

import json
import re

from .const import EVENT_PANEL_BUTTON_PRESS, HW_TYPE_PANEL_16, PANEL_GESTURE_SEMANTIC
from .panel_keys import subpanel_key, valid_wired_key
from .protocol import valid_coord_id


def trigger_template(slot: dict) -> dict[str, str]:
    """Format a slot after the caller has verified ownership and provenance.

    This is presentation only. Neither a filter nor a press proves a binding.
    """
    if not isinstance(slot, dict):
        raise ValueError("Invalid panel slot")
    entry, coord, tid = slot.get("entry_id"), slot.get("coord_id"), slot.get("panel_tid")
    if (
        not isinstance(entry, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", entry)
        or not all(isinstance(v, str) and valid_coord_id(v) and v == v.upper() for v in (coord, tid))
        or coord == tid
    ):
        raise ValueError("Invalid panel source")

    hw, key, gesture = slot.get("hw_type"), slot.get("key_num"), slot.get("gesture")
    # The bus has no extended panel ID. Never flatten two such sources into
    # one filter. For 0016 the logical key already includes the subpanel.
    if (
        any(type(slot.get(k)) is not int for k in (
            "hw_type", "retain", "subpanel", "panel_num", "key_num", "gesture"
        ))
        or not valid_wired_key(hw, key)
        or gesture not in PANEL_GESTURE_SEMANTIC
        or (slot["retain"], slot.get("panel_id"), slot["panel_num"]) != (0, "", 0)
        or slot["subpanel"] != (subpanel_key(key)[0] if hw == HW_TYPE_PANEL_16 else 0)
    ):
        raise ValueError("Ambiguous or unsupported panel gesture")

    data = json.dumps({
        "entry_id": entry,
        "coord_id": coord,
        "terminal_id": tid,
        "key_num": key,
        "gesture_semantic": PANEL_GESTURE_SEMANTIC[gesture],
    })
    return {
        "event_type": EVENT_PANEL_BUTTON_PRESS,
        "event_data": data,
        "trigger_yaml": f"platform: event\nevent_type: {EVENT_PANEL_BUTTON_PRESS}\nevent_data: {data}",
    }
