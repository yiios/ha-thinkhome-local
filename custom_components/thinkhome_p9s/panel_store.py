"""Per-entry journal for panel keys, operator evidence and climate mappings."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from . import panel_keys
from .const import (
    PANEL_BIND_OP_BIND, PANEL_BIND_OP_UNBIND, PANEL_TARGET_HA_EVENT, PANEL_TARGET_SWITCH,
    PANEL_TARGET_LOCAL_SCENE, STORAGE_VERSION_BINDINGS,
)
from .panel_recovery import PROOFS, valid_block
from .panel_transactions import calibration_comparison, same_json as _same, since_calibration
from .protocol import KSwitchBinding, PanelKeyBinding, P9SStateStore, normalize_tid

Revalidate = Callable[[], Awaitable[None]]


class MappingRejected(ValueError):
    """The mapping lost authorization before any storage write."""


def _check(valid: Any) -> None:
    if not valid:
        raise OSError("面板记录无效或已变化，未覆盖存储。")


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _empty() -> dict:
    return dict(revision=0, records=[], pending=None, blocks=[],
                evidence=dict(panels={}, lights={}, originals=[]))


def _expire(row: dict) -> None:
    """Keep the original slot, binding, provenance and dates for inspection only."""
    row["state"] = "history"
    if row.get("previous"):
        row["previous"]["state"] = "history"


def _archive_original(data: dict, row: dict) -> None:
    """A withdrawn verification is still evidence that the slot had a use."""
    data["records"].append(dict(slot=row["slot"], binding=row["binding"], source=row["source"],
                                updated_at=row["updated_at"], state="history", previous=None))


def _current_value(data: dict, slot: dict) -> dict | None:
    return next((r for r in data["records"] + data["evidence"]["originals"]
                 if r["slot"] == slot and r.get("state") != "history"), None)


def _unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    _check(len(fields) == len(pairs))
    return fields


def _save_guard(path: Path, block: dict) -> None:
    # Never truncate the sent signature when adding a later observation.
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    staged = Path(temp.name)
    try:
        with temp:
            temp.write(json.dumps(block).encode())
        staged.replace(path)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


def _read_file(path: str, key: str) -> tuple[int, dict] | None:
    # Store.async_load can recover malformed JSON as a missing store. A journal
    # must distinguish these cases, and must not auto-save an unvalidated migration.
    try:
        raw = json.loads(Path(path).read_bytes(), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        return None
    _check(isinstance(raw, dict) and raw.get("key") == key
           and type(raw.get("version")) is int and type(raw.get("minor_version", 1)) is int
           and raw.get("minor_version", 1) == 1
           and isinstance(raw.get("data"), dict))
    return raw["version"], raw["data"]


def _binding(raw: dict, slot: dict | None = None) -> PanelKeyBinding:
    _check(isinstance(raw, dict) and type(raw.get("key_num")) is int
           and type(raw.get("gesture", 1)) is int and type(raw.get("target_type")) is int)
    item = PanelKeyBinding.from_dict(raw)
    _check(isinstance(raw["panel_tid"], str) and normalize_tid(raw["panel_tid"]) == raw["panel_tid"])
    if raw.get("target_tid", "") != "":
        _check(isinstance(raw["target_tid"], str) and normalize_tid(raw["target_tid"]) == raw["target_tid"])
    if slot is not None:
        _check(all(raw.get(k) == slot[k] for k in ("panel_tid", "key_num", "gesture")))
        _check(all(type(raw.get(k)) is int for k in ("target_arg1", "target_arg2", "target_channel")))
        _check(isinstance(raw.get("target_tid"), str) and item.target_arg2 == 0)
        if item.target_type == PANEL_TARGET_LOCAL_SCENE:
            _check(not item.target_tid and item.target_arg1 == item.target_channel
                   and item.target_arg1 in panel_keys.LOCAL_SCENES)
        elif item.target_type == PANEL_TARGET_HA_EVENT:
            _check(not item.target_tid and item.target_channel == item.target_arg1 == 0)
        else:
            _check(item.target_type == PANEL_TARGET_SWITCH and 1 <= item.target_arg1 <= 255
                   and item.target_tid and 1 <= item.target_channel <= 8)
    return item


def _legacy_ids(row: dict) -> dict:
    """Only v1 used the wire parser without canonicalizing the stored text."""
    _check(isinstance(row, dict))
    result = row.copy()
    for name in ("panel_tid", "target_tid"):
        if name == "target_tid" and row.get(name, "") == "":
            continue
        _check(isinstance(row[name], str))
        result[name] = normalize_tid(row[name])
    return result


def _load_climate(raw: dict, *, legacy: bool) -> dict:
    """Validate before the old, deliberately permissive two-table merge."""
    _check(legacy or "climate_bindings" not in raw)
    tables = {}
    seen = {}
    for field in ("climate_bindings", "kswitch_bindings"):
        rows = raw.get(field, [])
        _check(isinstance(rows, list))
        tables[field] = []
        for original in rows:
            row = _legacy_ids(original) if legacy else original
            _check(isinstance(row, dict) and isinstance(row.get("updated_at", ""), str))
            if "relay_suspended" in row:
                _check(not legacy and row["relay_suspended"] is True)
            if field == "kswitch_bindings":
                direct = row.get("direct_connection", False) if legacy else row["direct_connection"]
                if legacy and type(direct) is int and direct in (0, 1):
                    row["direct_connection"] = bool(direct)
                else:
                    _check(type(direct) is bool)
                _check(all(type(row[k]) is int for k in ("panel_route", "bound_type", "target_route")))
                binding = KSwitchBinding.from_dict(row)
            else:
                _check(row.get("bound", True) is True and type(row["climate_type"]) is int
                       and type(row.get("route", 1)) is int)
                binding = KSwitchBinding(row["panel_tid"], 1, row["climate_type"] - 1,
                                         row["target_tid"], row.get("route", 1), True)
            _check((binding.panel_tid, binding.target_tid) == (row["panel_tid"], row["target_tid"]))
            canonical = all(row[k] == original[k] for k in ("panel_tid", "target_tid"))
            # Preserve the established precedence only for canonical cross-table rows.
            if binding.key in seen:
                _check(canonical and seen[binding.key] == ("climate_bindings", True)
                       and field == "kswitch_bindings")
            seen[binding.key] = field, canonical
            tables[field].append(row)
    merged = P9SStateStore()
    merged.load_panel_bindings(tables)
    _check(len(merged.kswitch_bindings) == len(seen))
    return merged.kswitch_bindings


@dataclass
class _Settlement:
    """A single local retry must use the original timestamp and journal image."""

    tx_id: str | None  # None for independent isolation without a pending command.
    result: dict
    data: dict
    attempted: tuple[int, dict] | None = None


class PanelStore:
    """Publish a detached snapshot only after durable save. Never send commands."""

    def __init__(self, backend, state: P9SStateStore, *, entry_id: str, coord_id: str):
        self._backend = backend
        self._state = state
        self._owner = dict(entry_id=entry_id, coord_id=coord_id.upper())
        self._lock = asyncio.Lock()
        self._data: dict | None = None
        self._disk: tuple[int, dict] | None = None
        self._settling: _Settlement | None = None
        self._protected: tuple[Path, dict] | None = None
        self._climate_failed = False
        path = getattr(backend, "path", None)
        self._registration = Path(f"{path}.registering") if isinstance(path, (str, Path)) else None
        self._guarded_registration = False

    def _current(self) -> dict:
        if self._data is None:
            raise OSError("面板记录尚未成功加载。")
        return deepcopy(self._data)

    def _slot(self, slot: dict) -> None:
        _check(isinstance(slot, dict) and slot.keys() == {
            "entry_id", "coord_id", "panel_tid", "hw_type", "retain", "subpanel",
            "panel_id", "panel_num", "key_num", "gesture",
        })
        _check(all(slot.get(k) == v for k, v in self._owner.items())
               and isinstance(slot.get("panel_id"), str)
               and all(type(slot.get(k)) is int for k in (
                   "hw_type", "retain", "subpanel", "panel_num", "key_num", "gesture"))
               and isinstance(slot.get("panel_tid"), str))
        try:
            _check(normalize_tid(slot["panel_tid"]) == slot["panel_tid"])
        except ValueError:
            raise OSError("面板记录的终端标识无效。") from None

    @staticmethod
    def _device(name: str, item: dict) -> None:
        # Validate stored types, including bool vs int. Live identity, layout
        # conflicts and admissible operations are checked by the client.
        _check(type(item["hw_type"]) is int and type(item["physical_num"]) is int
               and _text(item["model"]) and _text(item["fw_version"]))
        if name == "lights":
            _check(isinstance(item["channels"], list) and item["channels"]
                   and all(type(ch) is int and 1 <= ch <= 8 for ch in item["channels"]))
            times = item.get("channel_verified_at", {})
            _check(isinstance(times, dict) and all(_text(v) for v in times.values()))
            return
        _check(type(item["rule_version"]) is int and _text(item["gateway_fw_version"])
               and _text(item["layout"]["name"]) and _text(item["layout"]["orientation"])
               and isinstance(item["keys"], list))
        for key in item["keys"]:
            _check(type(key["key_num"]) is int and type(key["subpanel"]) is int
                   and all(_text(key[k]) for k in ("position", "page", "basis"))
                   and key["kind"] in ("ordinary", "reserved") and isinstance(key["reserved_reason"], str)
                   and isinstance(key["gestures"], list) and all(type(g) is int for g in key["gestures"]))

    def _evidence(self, data: dict) -> None:
        evidence = data["evidence"]
        _check(isinstance(evidence, dict))
        evidence.setdefault("originals", [])
        _check(evidence.keys() == {"panels", "lights", "originals"}
               and isinstance(evidence["originals"], list))
        for name in ("panels", "lights"):
            _check(isinstance(evidence[name], dict))
            for tid, item in evidence[name].items():
                _check(normalize_tid(tid) == tid and isinstance(item, dict))
                self._device(name, item)
        seen = []
        for row in evidence["originals"]:
            slot = row["slot"]
            self._slot(slot)
            _check(row["source"] == "operator" and "state" not in row and "previous" not in row
                   and _text(row["updated_at"]) and slot not in seen
                   and slot["panel_tid"] in evidence["panels"])
            binding = _binding(row["binding"], slot)
            if binding.target_tid:
                _check(binding.target_channel in evidence["lights"][binding.target_tid]["channels"])
            seen.append(slot)

    def _pending(self, data: dict) -> None:
        raw = data["pending"]
        if raw is None:
            return
        intent = raw["intent"]
        _check(isinstance(raw["tx_id"], str) and raw["tx_id"] and isinstance(raw["expected"], dict)
               and "old" in raw and not {"register_spare", "spare_grant", "authorize"} & intent.keys()
               and type(intent["revision"]) is int and intent["revision"] == data["revision"]
               and intent["action"] in {"direct": ("bind", "unbind"), "learning": ("learn",),
                                        "cancelling": ("cancel", "learn")}[raw["phase"]])
        if raw["phase"] == "direct":
            self._slot(intent["slot"])
            previous = _current_value(data, intent["slot"])
            _check(_same(raw["old"], previous))
            if previous is None:
                _check(not any(r["slot"] == intent["slot"] for r in data["records"]))
        else:
            _check(intent["slot"] is None and raw["old"] is None)

    def _decode(self, version: int, raw: dict) -> dict:
        data = _empty()
        if version == 1:
            _check(raw and raw.keys() <= {"key_bindings", "kswitch_bindings", "climate_bindings"})
            _check(isinstance(raw.get("key_bindings", []), list))
            keys = set()
            for original in raw.get("key_bindings", []):
                row = _legacy_ids(original)
                binding = _binding(row)
                key = binding.panel_tid, binding.key_num, binding.gesture
                _check(key not in keys)
                keys.add(key)
                # Keep legacy labels, gesture names and other historical metadata.
                history = binding.to_dict() | row
                data["records"].append(dict(slot=None, state="history", binding=history,
                                            previous=None, updated_at=binding.updated_at, source="v1"))
            return data
        _check(version == STORAGE_VERSION_BINDINGS and all(raw[k] == v for k, v in self._owner.items()))
        data = {k: deepcopy(raw[k]) for k in data}
        _check(type(data["revision"]) is int and data["revision"] >= 0
               and all(isinstance(raw[k], list) for k in ("records", "blocks", "kswitch_bindings")))
        self._evidence(data)
        self._pending(data)
        seen = []
        for row in data["records"]:
            slot = row["slot"]
            _check("previous" in row and "updated_at" in row and "source" in row)
            if row["state"] == "history" and slot is None:
                _check("recovery" not in row)
                _binding(row["binding"])
                continue
            self._slot(slot)
            if "recovery" in row:
                audit = row["recovery"]
                _check(row["state"] == "history" and audit["proof"] in PROOFS
                       and _text(audit["verified_at"]) and type(audit["revision"]) is int
                       and 0 < audit["revision"] <= data["revision"]
                       and valid_block(audit["block"], slot))
                self._slot(audit["block"]["slot"])
                _binding(audit["binding"], slot)
            if row["source"] != "gateway":
                _check(row["state"] == "history" and row["previous"] is None and _text(row["updated_at"]))
                if row["source"] == "operator":
                    _binding(row["binding"], slot)
                else:
                    _check(row["source"] == "isolation" and "recovery" in row and row["binding"] is None)
                continue
            _check(row["source"] == "gateway" and _text(row["updated_at"])
                   and row["state"] in ("bound", "unbound", "history"))
            if row["state"] != "history":
                _check(slot not in seen and not any(original["slot"] == slot
                       for original in data["evidence"]["originals"]))
                seen.append(slot)
            if "calibration_revision" in row:
                _check(type(row["calibration_revision"]) is int
                       and 0 <= row["calibration_revision"] < data["revision"])
            prior = row["previous"]
            if prior is not None:
                _check(prior["slot"] == slot and prior["source"] in ("operator", "gateway")
                       and _text(prior["updated_at"]) and not prior.get("previous"))
                if prior["binding"] is not None:
                    _binding(prior["binding"], slot)
                else:
                    _check(prior["source"] == "gateway" and prior["state"] in ("unbound", "history"))
            if row["state"] == "bound" or (row["state"] == "history" and row["binding"] is not None):
                _binding(row["binding"], slot)
            else:
                _check(row["binding"] is None)
        for block in data["blocks"]:
            _check(isinstance(block["expected"], dict) and "reason" in block)
            if block["slot"] is not None:
                self._slot(block["slot"])
            if "observed" in block:
                _check(valid_block(block, block["slot"]))
        return data

    async def _read(self):
        path = getattr(self._backend, "path", None)
        if isinstance(path, (str, Path)):
            return await asyncio.to_thread(_read_file, path, self._backend.key)
        # A backend without a file path must supply a versioned load result.
        raw = await self._backend.async_load()
        return None if raw is None else (self._backend.version, raw)

    def _recovery_guard(self, revision: int) -> Path | None:
        # Empty crash marker only. The complete quarantine stays in v2 history.
        path = getattr(self._backend, "path", None)
        if isinstance(path, (str, Path)):
            return Path(f"{path}.recovering-{revision}")
        return None

    def _direct_guard(self, revision: int) -> Path | None:
        path = getattr(self._backend, "path", None)
        if isinstance(path, (str, Path)):
            return Path(f"{path}.settling-{revision}")
        return None

    async def protect_direct(self, pending: dict, blocks: list[dict]) -> None:
        """Bridge replacement of pending through the sender's last live check."""
        path = self._direct_guard(pending["intent"]["revision"] + 1)
        if not path:
            return
        slot = pending["intent"]["slot"]
        block = dict(slot=slot, expected=pending["expected"], reason="restart")
        _check(self._data and _same(self._data["pending"], pending) and valid_block(block, slot))
        if self._protected:
            previous, prior = self._protected
            _check(previous == path and _same(prior["expected"], block["expected"]))
        else:
            initial = next((b for b in blocks if b["slot"] == slot), block)
            _check(valid_block(initial, slot) and _same(initial["expected"], block["expected"]))
            await asyncio.to_thread(_save_guard, path, initial)
            self._protected = path, deepcopy(initial)
        # A report can arrive while the initial file is being installed.
        await self._protect_observation(blocks)

    async def _protect_observation(self, blocks: list[dict]) -> None:
        if not self._protected:
            return
        path, prior = self._protected
        block = next((b for b in blocks if b["slot"] == prior["slot"]), None)
        if block and "observed" in block and "observed" not in prior:
            _check(valid_block(block, prior["slot"]) and _same(block["expected"], prior["expected"]))
            await asyncio.to_thread(_save_guard, path, block)
            self._protected = path, deepcopy(block)

    def release_direct(self, conflicts: list[dict]) -> None:
        if self._guarded_registration and not conflicts:
            self._registration.unlink(missing_ok=True)
            self._guarded_registration = False
        if self._protected:
            path, block = self._protected
            if not any(b["slot"] == block["slot"] for b in conflicts):
                path.unlink()
                self._protected = None

    async def _restore_direct(self, data: dict) -> Path | None:
        pending = data["pending"]
        guard = self._direct_guard(data["revision"] + (1 if pending else 0))
        if not guard:
            return None
        try:
            encoded = await asyncio.to_thread(guard.read_bytes)
        except FileNotFoundError:
            # A separate late isolation advances the journal once more.
            # Cleanup can fail after that verified save or during restart.
            if pending or not data["blocks"]:
                return None
            guard = self._direct_guard(data["revision"] - 1)
            try:
                encoded = await asyncio.to_thread(guard.read_bytes)
            except FileNotFoundError:
                return None
        block = json.loads(encoded, object_pairs_hook=_unique_fields)
        slot, sent = block["slot"], block["expected"]
        self._slot(slot)
        _check(valid_block(block, slot))
        prior = next((b for b in data["blocks"] if b["slot"] == slot), None)
        if pending:
            _check(_same(pending["expected"], sent) and _same(pending["intent"]["slot"], slot))
        elif prior:
            _check(_same(prior["expected"], sent))
        else:
            # A clean image can only be the confirmation that replaced pending.
            row = _current_value(data, slot)
            _check(row and row.get("calibration_revision") == data["revision"] - 1)
            binding = row["binding"]
            _check(sent["op"] == (PANEL_BIND_OP_BIND if binding else PANEL_BIND_OP_UNBIND))
            _check(not binding or all(sent[k] == binding[k] for k in (
                "target_type", "target_arg1", "target_arg2")))
        if self._merge_blocks(data, [block]) and not pending:
            data["revision"] += 1
        return guard

    async def load(self) -> dict:
        async with self._lock:
            if self._data is not None:
                return self._current()
            try:
                self._disk = await self._read()
                # Only let HA read a preflighted current schema. The v1
                # migration below must complete before Store auto-migrates.
                if (isinstance(getattr(self._backend, "path", None), (str, Path))
                        and (self._disk is None or self._disk[0] == STORAGE_VERSION_BINDINGS)):
                    loaded = await self._backend.async_load()
                    _check(_same(loaded, self._disk[1] if self._disk else None))
                if self._disk is None:
                    data, climate, version, raw = _empty(), {}, None, {}
                else:
                    version, raw = self._disk
                    data = self._decode(version, raw)
                    climate = _load_climate(raw, legacy=version == 1)
                # A failed registration may have left either the pre-edit or
                # post-edit image on disk. Neither may override live evidence.
                if self._registration:
                    try:
                        encoded = await asyncio.to_thread(self._registration.read_bytes)
                    except FileNotFoundError:
                        pass
                    else:
                        blocks = json.loads(encoded, object_pairs_hook=_unique_fields)["blocks"]
                        _check(blocks and all(valid_block(b, b["slot"]) for b in blocks))
                        if self._merge_blocks(data, blocks):
                            data["revision"] += 1
                        self._guarded_registration = True
                # Pre-fix v2 confirmations cannot prove continuity across a
                # revoke/re-enroll cycle. Never infer it from wall-clock order.
                evidence = data["evidence"]
                for original in evidence["originals"][:]:
                    if not since_calibration(original, evidence):
                        _archive_original(data, original)
                        evidence["originals"].remove(original)
                for row in data["records"]:
                    if row["state"] == "history":
                        continue
                    if "calibration_revision" not in row or not since_calibration(row, evidence):
                        _expire(row)
                    elif row["previous"] and not since_calibration(row["previous"], evidence):
                        _expire(row["previous"])
                # A process stop or persistent readback error can leave a new
                # image on disk without a verified completion. Re-isolate it.
                interrupted = await self._restore_direct(data)
                for row in data["records"]:
                    audit = row.get("recovery")
                    if audit and audit["revision"] == data["revision"]:
                        guard = self._recovery_guard(data["revision"])
                        if guard:
                            try:
                                await asyncio.to_thread(guard.stat)
                            except FileNotFoundError:
                                continue
                            self._merge_blocks(data, [audit["block"]])
                            interrupted = guard
                            data["revision"] += 1
                            break
                if data["pending"]:
                    self._block(data, "restart")
                    data["pending"] = None
                    data["revision"] += 1
                if self._guarded_registration or interrupted or version == 1 or raw.get("pending"):
                    await self._write(data, climate)
                    if interrupted:
                        await asyncio.to_thread(interrupted.unlink)
                    if self._guarded_registration:
                        await asyncio.to_thread(self._registration.unlink)
                        self._guarded_registration = False
                self._state.kswitch_bindings.update(climate)
                self._data = data
                return self._current()
            except Exception:
                self._data = None
                raise OSError("面板存储加载失败，已禁止覆盖。") from None

    async def _write(self, data: dict, climate: dict, settlement: _Settlement | None = None,
                     *, revalidate: Revalidate | None = None) -> dict:
        # Older HA versions log some write errors instead of raising. Verify the
        # actual envelope before allowing the caller to send or publish anything.
        raw = dict(**self._owner, **data, kswitch_bindings=[b.to_dict() for b in climate.values()])
        # Preflight the exact image (including migrated rows) before touching disk.
        data = self._decode(STORAGE_VERSION_BINDINGS, raw)
        _check(_load_climate(raw, legacy=False) == climate)
        desired = (STORAGE_VERSION_BINDINGS, raw)
        disk = await self._read()
        if settlement and settlement.attempted is not None and _same(disk, settlement.attempted):
            # The last save succeeded but its readback failed. If climate has
            # since changed, only this verified image may be merged again.
            self._disk = disk
        _check(_same(disk, self._disk))
        # The lock and the preflight read can both yield to flow deletion,
        # permission changes or a new session. Check again just before saving.
        if revalidate is not None:
            await revalidate()
        if not _same(disk, desired):
            if settlement:
                settlement.attempted = desired
            await self._backend.async_save(deepcopy(raw))
            _check(_same(await self._read(), desired))
        self._disk = desired
        self._data = data
        return self._current()

    async def _commit(self, data: dict, settlement: _Settlement | None = None,
                      *, revalidate: Revalidate | None = None, climate: dict | None = None) -> dict:
        _check(self._settling is None or self._settling is settlement)
        try:
            self._settling = settlement
            if climate is None:
                climate = self._state.kswitch_bindings
            snapshot = await self._write(data, climate, settlement, revalidate=revalidate)
            self._settling = None
            return snapshot
        except MappingRejected:
            raise
        except Exception:
            raise OSError("面板存储写入失败，未发布新记录。") from None

    def require_climate(self) -> None:
        if self._data is None or self._climate_failed:
            raise OSError("温控映射存储不可用，已暂停操作。")

    async def check_climate(self) -> bool:
        """Reject a stale or unreadable journal before preparing a device write."""
        async with self._lock:
            self.require_climate()
            _check(self._settling is None)
            try:
                _check(_same(await self._read(), self._disk))
                return True
            except Exception:
                self._climate_failed = True
                raise OSError("温控映射存储已变化或不可读。") from None

    async def save_climate(self, binding: KSwitchBinding | None = None, *, bind: bool = True,
                           revalidate: Revalidate | None = None) -> None:
        async with self._lock:
            self.require_climate()
            _check(self._settling is None)
            current = self._state.kswitch_bindings
            staged = current.copy()
            if binding is not None:
                if bind:
                    staged[binding.key] = binding
                else:
                    staged.pop(binding.key, None)
            try:
                await self._commit(self._current(), climate=staged, revalidate=revalidate)
            except (OSError, asyncio.CancelledError):
                # A write may have reached disk despite a failed readback. Never
                # relay or overwrite from an uncertain climate image.
                self._climate_failed = True
                raise
            current.clear()
            current.update(staged)

    async def save_evidence(self, evidence: dict, *, revision: int,
                            revalidate: Revalidate | None = None,
                            conflicts: list[dict] | None = None) -> dict:
        async with self._lock:
            data = self._current()
            _check(type(revision) is int and revision == data["revision"] and data["pending"] is None)
            before = data["evidence"]
            data["evidence"] = deepcopy(evidence)
            try:
                self._evidence(data)
                same_calibration = calibration_comparison(before, data["evidence"], self._state.discovered_terminals)

                # Retire on the first break in continuity, in the same commit
                # as the edit. Re-adding identical evidence cannot undo it.
                for row in data["records"]:
                    if row["state"] == "history":
                        continue
                    if not same_calibration(row):
                        _expire(row)
                    elif row["previous"] and not same_calibration(row["previous"]):
                        _expire(row["previous"])
                # The draft may already have dropped every value on a page.
                # Retire from the locked pre-edit image, including replacements.
                removed = {frozenset(r["slot"].items()): r for r in before["originals"]}
                for original in data["evidence"]["originals"]:
                    address = frozenset(original["slot"].items())
                    if _same(removed.get(address), original):
                        _check(same_calibration(original))
                        del removed[address]
                    else:
                        if address in removed:
                            _check(removed[address]["updated_at"] != original["updated_at"])
                        _check(not any(r["source"] == "operator" and r["slot"] == original["slot"]
                                       and r["updated_at"] == original["updated_at"] for r in data["records"]))
                    _check(since_calibration(original, data["evidence"]))
                for old in removed.values():
                    _archive_original(data, old)
            except (KeyError, TypeError, AttributeError, ValueError):
                raise OSError("面板校准无效，未覆盖存储。") from None
            data["revision"] += 1
            if conflicts is None:
                return await self._commit(data, revalidate=revalidate)
            # Keep the exact attempted image for isolate() if readback fails
            # after a contradictory report. Do not accept an unrelated edit.
            attempt = _Settlement(None, {}, data)
            try:
                return await self._commit(data, attempt, revalidate=revalidate)
            finally:
                if not conflicts and self._settling is attempt:
                    self._settling = None

    async def protect_registration(self, conflicts: list[dict]) -> None:
        """Keep live evidence across persistent storage errors and shutdown."""
        if not self._registration:
            return
        count = 0
        while len(conflicts) > count:
            count = len(conflicts)
            await asyncio.to_thread(_save_guard, self._registration, {"blocks": deepcopy(conflicts)})
            self._guarded_registration = True

    async def recover_slot(self, original: dict, block: dict, *, proof: str, revision: int,
                           revalidate: Revalidate, check_current: Callable[[], None]) -> dict:
        """Retire exactly one quarantine. Never publish an unverified replacement."""
        async with self._lock:
            self.require_climate()
            before = self._current()
            data = deepcopy(before)
            original, block = deepcopy(original), deepcopy(block)
            slot = original["slot"]
            self._slot(slot)
            _check(type(revision) is int and revision == data["revision"] and data["pending"] is None
                   and not self._settling and proof in PROOFS and valid_block(block, slot)
                   and since_calibration(original, data["evidence"]))
            fields = ("panel_tid", "key_num", "gesture")
            matches = [b for b in data["blocks"] if b["slot"] is None
                       or all(b["slot"][k] == slot[k] for k in fields)]
            _check(_same(matches, [block]))
            data["blocks"].remove(block)
            originals = data["evidence"]["originals"]
            old = _current_value(data, slot)
            if old is None:
                # The first spare write failed. Preserve absence of knowledge
                # without claiming that the gateway confirmed an unbind.
                old = dict(slot=slot, source="isolation", binding=None, previous=None,
                           updated_at=original["updated_at"])
                data["records"].append(old)
            elif old["source"] == "operator":
                originals.remove(old)
                old["previous"] = None
                data["records"].append(old)
            _expire(old)
            data["revision"] += 1
            old["recovery"] = dict(block=block, proof=proof, revision=data["revision"],
                                   verified_at=original["updated_at"], binding=original["binding"])
            originals.append(original)

            guard = self._recovery_guard(data["revision"])
            attempt = _Settlement(None, {}, data)
            climate = self._state.kswitch_bindings
            if guard:
                await asyncio.to_thread(guard.touch, mode=0o600)
            try:
                result = await self._write(data, climate, attempt, revalidate=revalidate)
                # Commit point: no await between the last live check, removing
                # the guard and publication by the caller. A queued echo then
                # observes the new value. All journal I/O remains off-loop.
                check_current()
                if guard:
                    guard.unlink()
                return result
            except (Exception, asyncio.CancelledError) as exc:
                # Roll back only our exact attempted image. An external change
                # or persistent I/O error must leave the crash guard in place.
                try:
                    if attempt.attempted is not None:
                        await self._write(before, climate, attempt)
                    if guard:
                        await asyncio.to_thread(guard.unlink, missing_ok=True)
                except (Exception, asyncio.CancelledError):
                    self._data = None
                    raise OSError("单槽核实未完成，请重新加载核对。") from None
                if isinstance(exc, (ValueError, asyncio.CancelledError)):
                    raise
                raise OSError("单槽核实未保存。") from None

    async def prepare(self, pending: dict) -> dict:
        async with self._lock:
            data = self._current()
            _check(isinstance(pending, dict))
            active = data["pending"]
            if active:
                _check(active["tx_id"] == pending.get("tx_id") and active["phase"] == "learning"
                       and pending.get("phase") == "cancelling" and pending.get("intent") == active["intent"])
            data["pending"] = deepcopy(pending)
            return await self._commit(data)

    def _merge_blocks(self, data: dict, blocks: list[dict]) -> bool:
        _check(isinstance(blocks, list))
        changed = False
        for block in blocks:
            _check(isinstance(block, dict) and {"slot", "expected", "reason"} <= block.keys()
                   and isinstance(block["expected"], dict) and _text(block["reason"]))
            slot = block["slot"]
            if slot is not None:
                self._slot(slot)
            _check(len(block) == 3 or valid_block(block, slot))
            # A gateway-level cancellation timeout must remain distinguishable
            # from an earlier learning timeout, even though neither has a slot.
            prior = next((row for row in data["blocks"] if row["slot"] == slot
                          and (slot is not None or row["expected"] == block["expected"])), None)
            if prior is None:
                data["blocks"].append(deepcopy(block))
                changed = True
            elif "observed" in block and "observed" not in prior and _same(prior["expected"], block["expected"]):
                # finish(unknown) inserted the journal signature before its
                # same-slot conflict. Keep both without replacing that signature.
                prior["observed"] = deepcopy(block["observed"])
                changed = True
        return changed

    def _block(self, data: dict, reason: str) -> None:
        pending = data["pending"]
        self._merge_blocks(data, [dict(slot=pending["intent"]["slot"], expected=pending["expected"],
                                       reason=reason)])

    async def isolate(self, blocks: list[dict], *, revision: int) -> dict:
        """Persist unsolicited conflicts without accepting a binding report."""
        async with self._lock:
            data = self._current()
            _check(type(revision) is int and revision == data["revision"] and data["pending"] is None)
            changed = self._merge_blocks(data, blocks)
            await self._protect_observation(blocks)
            retry = self._settling
            if retry:
                # An unverified image can only be retried with all its original
                # conflicts intact. Never replace one by a different same-slot echo.
                _check(retry.tx_id is None and all(
                    any(_same(old, block) for block in data["blocks"]) for old in retry.data["blocks"]
                ))
            if not changed:
                return data
            data["revision"] += 1
            if retry is None:
                retry = _Settlement(None, {}, data)
            else:
                retry.data = data
            return await self._commit(data, retry)

    async def finish(self, tx_id: str, result: dict) -> dict:
        async with self._lock:
            data = self._current()
            pending = data["pending"]
            _check(pending and pending["tx_id"] == tx_id and isinstance(result, dict))
            if self._settling:
                retry = self._settling
                _check(retry.tx_id == tx_id and _same(retry.result, result))
                return await self._commit(retry.data, retry)
            status = result.get("status")
            _check(status in ("confirmed", "not_sent", "unknown"))
            if status == "unknown":
                self._block(data, result.get("reason") or "unknown")
            elif status == "confirmed":
                self._confirm(data, pending, deepcopy(result))
            self._merge_blocks(data, result.get("blocks", []))
            data["pending"] = None
            data["revision"] += 1
            return await self._commit(data, _Settlement(tx_id, deepcopy(result), data))

    def _confirm(self, data: dict, pending: dict, result: dict) -> None:
        slot, binding = result["slot"], result["binding"]
        if pending["phase"] == "cancelling":
            _check(slot is None and binding is None)
            return
        self._slot(slot)
        if pending["phase"] == "direct":
            _check(slot == pending["intent"]["slot"])
        _check((binding is None) == (pending["intent"]["action"] == "unbind"))
        records = data["records"]
        originals = data["evidence"]["originals"]
        previous = _current_value(data, slot)
        if pending["phase"] == "direct":
            _check(_same(pending["old"], previous))
        if previous:
            (originals if previous["source"] == "operator" else records).remove(previous)
            previous.pop("previous", None)
        records.append(dict(slot=slot, state="bound" if binding else "unbound", binding=binding,
                            calibration_revision=data["revision"],
                            previous=previous, updated_at=datetime.now(timezone.utc).isoformat(),
                            source="gateway"))
