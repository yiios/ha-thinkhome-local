"""Eligibility and archived wire signatures for local, single-slot verification."""
from __future__ import annotations

from . import panel_keys
from .const import (
    HW_TYPE_K8PRO, PANEL_BIND_OP_BIND, PANEL_BIND_OP_UNBIND, PANEL_TARGET_HA_EVENT, PANEL_TARGET_LOCAL_SCENE, PANEL_TARGET_SWITCH,
)

PROOFS = ("installation", "readback")


def _slot_echo(expected: dict, slot: dict) -> bool:
    return (
        panel_keys.match(expected, expected) == "match"
        and expected["type"] == "panel_key_bind" and expected["tid"] == slot["panel_tid"]
        and all(type(slot[k]) is type(expected[k]) and slot[k] == expected[k] for k in (
            "hw_type", "retain", "subpanel", "panel_id", "panel_num", "key_num", "gesture"))
    )


def valid_block(block: dict, slot: dict) -> bool:
    """An optional conflicting observation is evidence, not a second request."""
    if (not slot or not isinstance(block, dict) or block.get("slot") != slot
            or not isinstance(block.get("reason"), str) or "expected" not in block
            or not block["reason"].strip() or not _slot_echo(block["expected"], slot)):
        return False
    if "observed" not in block:
        return block.keys() == {"slot", "expected", "reason"}
    return (block.keys() == {"slot", "expected", "reason", "observed"}
            and _slot_echo(block["observed"], slot)
            and panel_keys.match(block["expected"], block["observed"]) != "match")


def retired_action(records: list[dict], slot: dict, target: dict | None) -> bool:
    """Match the archived wire action, ignoring labels and unrelated history.

    Only expected is retired. For a paired block this is the sent command,
    never the conflicting observation. Legacy and passive blocks retain
    their original single-signature protection.
    """
    op = PANEL_BIND_OP_UNBIND if target is None else PANEL_BIND_OP_BIND
    for row in records:
        if "recovery" not in row:
            continue
        block = row["recovery"]["block"]
        prior = block["expected"]
        if block["slot"] != slot or prior["op"] != op:
            continue
        if target is None or (prior["target_type"] == target["target_type"]
                              and prior["target_arg1"] == target["target_arg1"]):
            return True
    return False


def recovery_options(snapshot: dict, slot: dict) -> tuple[int, ...]:
    """Offer a narrow exception to isolation, never to calibration or ownership."""
    try:
        if (snapshot["pending"] or snapshot.get("storage_error") or snapshot.get("storage_retry")
                or snapshot.get("learning_active") or slot["entry_id"] != snapshot["entry_id"]
                or slot["coord_id"] != snapshot["coord_id"] or len(slot) != 10):
            return ()
        tid, key, gesture = slot["panel_tid"], slot["key_num"], slot["gesture"]
        device = snapshot["terminals"][tid]
        if not device["online"] or device["hw_type"] != HW_TYPE_K8PRO:
            return ()
        blocks = []
        for block in snapshot["blocks"]:
            address = block["slot"]
            if address is None:
                return ()
            if (address["panel_tid"], address["key_num"], address["gesture"]) == (tid, key, gesture):
                blocks.append(block)
        if len(blocks) != 1 or not valid_block(blocks[0], slot):
            return ()
        for row in snapshot["records"] + snapshot["evidence"]["originals"]:
            if row.get("state") == "history":
                continue
            other = row["slot"]
            if (other != slot and
                    (other["panel_tid"], other["key_num"], other["gesture"]) == (tid, key, gesture)):
                return ()
        allowed = device["capabilities"]["writable"].get((key, gesture), ())
        return tuple(k for k in (PANEL_TARGET_SWITCH, PANEL_TARGET_HA_EVENT, PANEL_TARGET_LOCAL_SCENE) if k in allowed)
    except (AttributeError, KeyError, TypeError):
        return ()


def retired_signature(records: list[dict], expected: dict) -> bool:
    """A wire echo has no transaction ID. Learning can hit any matching slot."""
    for row in records:
        if "recovery" not in row:
            continue
        prior = row["recovery"]["block"]["expected"]
        if "tid" in expected:
            if panel_keys.match(prior, expected) == "match":
                return True
        elif prior["op"] == PANEL_BIND_OP_BIND and all(prior[k] == v for k, v in expected.items()):
            return True
    return False
