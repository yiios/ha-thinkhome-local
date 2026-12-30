"""Single-owner, write-ahead transactions for wired panel keys."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from math import isfinite
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from uuid import uuid4

from . import panel_keys, panel_recovery, protocol
from .const import (
    CONTROL_HEARTBEAT_LIMIT,
    HW_TYPE_K8PRO,
    HW_TYPE_P8C,
    HW_TYPE_P9S,
    HW_TYPE_PANEL_16,
    HW_TYPE_SWITCH_3CH,
    PANEL_BIND_OP_BIND,
    PANEL_BIND_OP_CANCEL_LEARN,
    PANEL_BIND_OP_UNBIND,
    PANEL_GESTURE_MAP,
    PANEL_TARGET_HA_EVENT,
    PANEL_TARGET_LOCAL_SCENE,
    PANEL_TARGET_SWITCH,
)

if TYPE_CHECKING:
    from .client import P9SClient

Authorize = Callable[[], Awaitable[bool]]
_LOGGER = logging.getLogger(__name__)
_BUSY: set[str] = set()
_MAINTENANCE: dict[str, asyncio.Task] = {}
_VERSIONS = ("generation", "capability_revision", "revision")
_UNKNOWN = "网关操作结果未知，请现场核对，禁止重发"
_PASSIVE_CONFLICT = "按键回报与现有记录冲突，待核对"
_STALE = "连接、登记或记录已变化，请刷新后重新核对"
_REJECT = "面板按键或目标未核实，请先在面板按键中登记与校准"


class _Rejected(ValueError):
    """Safe, actionable reason for the caller. No addresses or supplied labels."""


def _require(ok, message: str = _REJECT) -> None:
    if not ok:
        raise _Rejected(message)


async def _authorize(check: Authorize | None) -> None:
    _require(check is not None and await check() is True, "需要当前条目的管理员权限")


def _identity(term) -> dict:
    return dict(hw_type=term.hw_type, model=term.model, fw_version=term.fw_version,
                physical_num=term.physical_num)


def _same_key(slot: dict, other: dict) -> bool:
    return all(slot.get(k) == other.get(k) for k in ("panel_tid", "key_num", "gesture"))


def same_json(first: Any, second: Any) -> bool:
    """Compare JSON values exactly, including true vs 1 and false vs 0."""
    if first is second:
        return True
    if type(first) is not type(second):
        return False
    if isinstance(first, dict):
        return first.keys() == second.keys() and all(same_json(v, second[k]) for k, v in first.items())
    if isinstance(first, (list, tuple)):
        return len(first) == len(second) and all(same_json(a, b) for a, b in zip(first, second))
    return first == second


def _light_dependencies(item: dict, channel: int) -> tuple:
    light = item.copy()
    registered = channel in light.pop("channels", [])
    verified_at = light.pop("channel_verified_at", {}).get(str(channel))
    return light, registered, verified_at


def calibration_dependencies(row: dict, evidence: dict) -> tuple:
    """The source pages and the one output on which this slot's value relies."""
    slot, binding = row["slot"], row["binding"]
    panel = evidence["panels"].get(slot["panel_tid"], {}).copy()
    # Keep page identity and membership, but ignore additions to other gestures.
    code = str(slot["gesture"])
    pages = []
    for source in panel.pop("keys", []):
        if source["key_num"] != slot["key_num"]:
            continue
        page = dict(source, gestures=slot["gesture"] in source["gestures"])
        proofs = page.pop("gesture_evidence", {})
        if code in proofs:
            page["gesture_evidence"] = {code: proofs[code]}
        pages.append(page)
    if not binding or binding["target_type"] != PANEL_TARGET_SWITCH:
        return panel, pages
    light = evidence["lights"].get(binding["target_tid"], {})
    return panel, pages, *_light_dependencies(light, binding["target_channel"])


def calibration_comparison(before: dict, after: dict, terminals: dict) -> Callable[[dict], bool]:
    """Compare each value against the same, complete old -> new evidence edit."""
    first_layout = None
    for tid, panel in after["panels"].items():
        old = before["panels"].get(tid, {})
        if panel["hw_type"] != HW_TYPE_K8PRO or panel_keys.has_physical_keys(old):
            continue
        if not panel_keys.has_physical_keys(panel):
            if not old or old["layout"] == panel["layout"]:
                continue
        elif old and not panel_keys.logical_placeholder(old):
            # Re-register under the exact retained layout, even a legacy partial
            # placeholder. Compare all dependencies normally, without promotion.
            _require(same_json(old["layout"], panel["layout"]))
            continue
        _require(panel_keys.physical_layout(panel["layout"]))
        if not panel_keys.logical_placeholder(old):
            continue
        # A first physical registration can only append one different key.
        # Compare the whole draft, including other panels, lights and originals.
        term = terminals[tid]
        rows = panel["keys"]
        _require(panel_keys.valid_calibration(term, old) and panel_keys.valid_calibration(term, panel)
                 and rows[-1]["basis"] != "logical" and "gesture_evidence" not in rows[-1])
        expected = dict(old, layout=panel["layout"], keys=[*old["keys"], rows[-1]])
        _require(same_json(after, dict(before, panels={**before["panels"], tid: expected})))
        first_layout = tid

    def same(row):
        prior = calibration_dependencies(row, before)
        current = calibration_dependencies(row, after)
        if row["slot"]["panel_tid"] == first_layout:
            # Only align the detached header of an already verified logical slot.
            if not prior[1] or not since_calibration(row, before):
                return False
            prior[0]["layout"] = current[0]["layout"]
        return same_json(prior, current)

    return same


def since_calibration(row: dict, evidence: dict) -> bool:
    """Dated HA evidence requires a newer value, independently for each version."""
    if row.get("state") == "history":
        return False
    slot, binding = row["slot"], row["binding"]
    panel = evidence["panels"].get(slot["panel_tid"], {})
    dates = []
    dated = False
    for page in panel.get("keys", []):
        if page["key_num"] != slot["key_num"]:
            continue
        proof = panel_keys.gesture_calibration(page, slot["gesture"])
        if proof is None:
            return False
        dates.append(proof.get("updated_at"))
        dated |= "updated_at" in proof
    if binding and binding["target_type"] == PANEL_TARGET_SWITCH:
        light = evidence["lights"].get(binding["target_tid"], {})
        dated |= "channel_verified_at" in light
        dates.append(light.get("channel_verified_at", {}).get(str(binding["target_channel"])))
    try:
        checked = datetime.fromisoformat(row["updated_at"])
        # The original v2 contract did not require per-page or channel dates.
        # Such evidence still undergoes atomic dependency invalidation on edit.
        return not dated or (checked.tzinfo is not None and
                             all(datetime.fromisoformat(date) < checked for date in dates))
    except (TypeError, ValueError):
        return False


def _result(status, reason="", slot=None, binding=None):
    return dict(status=status, reason=reason, slot=slot, binding=binding)


@dataclass(frozen=True)
class _Direct:
    """The validated baseline is available even before journal preparation."""

    slot: dict
    expected: dict
    old: dict | None
    gateway: tuple


@dataclass
class _Flight:
    pending: dict
    writer: object
    done: asyncio.Future
    direct: _Direct | None
    preparing: asyncio.Task | None = None
    armed: bool = False
    cancelling: bool = False
    cancel_deferred: bool = False
    learning_echo: dict | None = None
    deadline: float = 0
    timer: asyncio.TimerHandle | None = None
    settlement: asyncio.Task | None = None
    claimed: dict | None = None
    awaiting_return: bool = False


class PanelTransactions:
    """One live session and one durable pending record per coordinator."""

    def __init__(self, client: P9SClient):
        self.client = client
        self.state = client.state
        self.store = None
        self.entry_id = ""
        self.coord_id = ""
        self.generation = uuid4().hex
        self.capability_revision = self._ordinary_revision = uuid4().hex
        self._fingerprint = None
        self._stale: set[str] = set()
        self._gateway_stale = False
        self._gateway_key_counts: dict[tuple[int, int], int] = {}
        self.data = dict(revision=0, records=[], blocks=[], pending=None,
                         evidence={"panels": {}, "lights": {}, "originals": []})
        self.error = ""
        self.flight: _Flight | None = None
        # A confirmed journal can finish while the sender still awaits drain.
        self._returning: _Flight | None = None
        self._invalid: set[str] = set()
        self._conflicts: list[dict] = []
        # Never infer a binding from an unsolicited report. Invalidate only
        # previews of that gesture until a durable record can take over.
        self._untracked: dict[tuple[str, int, int], int] = {}
        self._registering: tuple[dict, dict | None] | None = None
        self._retry: tuple | None = None
        self._isolation_retry: tuple[int, list[dict]] | None = None
        self._retrying: asyncio.Event | None = None
        self._shutdown_retry_attempted = False

    async def attach(self, store, entry_id: str, coord_id: str) -> None:
        _require(self.store is None and entry_id and coord_id)
        self.store, self.entry_id, self.coord_id = store, entry_id, coord_id.upper()
        try:
            # A reload may immediately follow an unsolicited conflicting echo.
            # Wait here, never in the receive loop, for its pending local save.
            await self._flush_maintenance()
            self._publish(await store.load())
        except (ValueError, OSError, KeyError, TypeError):
            self.error = "按键记录加载失败，已禁止写入"
            raise OSError(self.error) from None

    def _publish(self, data: dict) -> None:
        data = deepcopy(data)
        data["evidence"].setdefault("originals", [])
        projected = {}
        seen = set()
        for row in data["records"]:
            s = row.get("slot")
            if not s or row["state"] == "history" or s["retain"] or s["panel_id"] or s["panel_num"]:
                continue
            key = (s["panel_tid"], s["key_num"], s["gesture"])
            if key in seen:
                projected.pop(key, None)
            elif (row["state"] == "bound" and not s["subpanel"]
                  and s["entry_id"] == self.entry_id and s["coord_id"] == self.coord_id):
                projected[key] = protocol.PanelKeyBinding.from_dict(row["binding"])
            seen.add(key)
        self.data = data
        self._conflicts = [b for b in self._conflicts
                           if not any(row["slot"] == b["slot"] for row in data["blocks"])]
        self.state.panel_key_bindings = projected

    def new_session(self) -> None:
        self.disconnect()
        self._shutdown_retry_attempted = False
        self._untracked.clear()
        self.state.last_panel_button_event = None
        self.generation = uuid4().hex
        # Discovery survives TCP reconnects. A cached type is not a live identification.
        self._stale = set(self.state.discovered_terminals)
        self._gateway_stale = True

    def _online(self, tid: str) -> bool:
        term = self.state.discovered_terminals.get(tid)
        return bool(self.state.connected and term and term.tid == tid and tid not in self._stale
                    and term.hw_type is not None and term.fw_version
                    and self.client._owns_terminal and self.client._owns_terminal(tid))

    def _matches(self, tid: str, item: dict, *, light=False) -> bool:
        term = self.state.discovered_terminals.get(tid)
        if not light and term and term.hw_type in (HW_TYPE_K8PRO, HW_TYPE_SWITCH_3CH, HW_TYPE_PANEL_16):
            if (self._gateway_stale or not self.state.fw_version
                    or item.get("gateway_fw_version") != self.state.fw_version
                    or item.get("rule_version") != panel_keys.RULE_VERSION):
                return False
        return bool(term and term.fw_version and type(term.physical_num) is int
                    and 0 < term.physical_num <= 255 and item.get("revoked", False) is False
                    and all(type(item.get(k)) is type(v) and item[k] == v for k, v in _identity(term).items())
                    and not any(t.tid != tid and t.hw_type == term.hw_type
                                and t.physical_num == term.physical_num
                                for t in self.state.discovered_terminals.values()))

    def identified(self, tid: str | None) -> None:
        if tid is None:
            self._gateway_stale = False
        else:
            self._stale.discard(tid)
            # A host can disappear or conflict and recover between two presses.
            self.revalidate_gateway_key_reports()
        self._check_changes(self.data["evidence"])
        self._schedule_maintenance()

    def _check_changes(self, evidence):
        # A replacement can be seen before the old address owner (or instead
        # of it). A missing report alone is not evidence of a replacement.
        for name in ("panels", "lights"):
            for tid, item in evidence[name].items():
                types = (item["hw_type"],) if name == "panels" else panel_keys.light_bank(item["hw_type"])
                if any(t.tid != tid and t.tid not in self._stale and t.hw_type in types
                       and t.physical_num and t.physical_num == item.get("physical_num")
                       for t in self.state.discovered_terminals.values()):
                    self._invalid.add(tid)
                    continue
                if name == "panels":
                    if self._gateway_stale:
                        continue
                    if (item.get("rule_version") != panel_keys.RULE_VERSION or
                            self.state.fw_version and item.get("gateway_fw_version") != self.state.fw_version):
                        self._invalid.add(tid)
                        continue
                if tid in self._stale:
                    continue
                term = self.state.discovered_terminals.get(tid)
                # CMD09 allocates a placeholder. Missing details (including an
                # absent address) deny admission but do not prove replacement.
                if not term or term.hw_type is None or not term.fw_version:
                    continue
                if (not term.physical_num and term.hw_type == item["hw_type"]
                        and term.fw_version == item["fw_version"]):
                    continue
                if not self._matches(tid, item, light=name == "lights"):
                    self._invalid.add(tid)
                elif name == "lights":
                    try:
                        for channel in item["channels"]:
                            protocol.resolve_target(self.state.discovered_terminals, dict(
                                target_type=PANEL_TARGET_SWITCH, target_tid=tid, target_channel=channel))
                    except (KeyError, TypeError, ValueError):
                        self._invalid.add(tid)

    def _schedule_maintenance(self) -> None:
        if self.error or self.coord_id in _BUSY or not (self._invalid or self._conflicts):
            return
        _BUSY.add(self.coord_id)
        _MAINTENANCE[self.coord_id] = asyncio.create_task(self._maintain())

    async def _flush_maintenance(self) -> None:
        task = _MAINTENANCE.get(self.coord_id)
        if task:
            await asyncio.shield(task)

    async def _save_conflicts(self) -> None:
        # Retry exactly the unverified batch first. Later reports remain
        # blocked in memory and are saved against the next verified revision.
        while self._conflicts or self._isolation_retry:
            if self._isolation_retry is None:
                self._isolation_retry = self.data["revision"], deepcopy(self._conflicts)
            revision, blocks = self._isolation_retry
            try:
                # If only guard cleanup failed, the verified batch has already
                # advanced revision. Do not replay it against the new image.
                if blocks:
                    self._publish(await self.store.isolate(deepcopy(blocks), revision=revision))
                    self._isolation_retry = self.data["revision"], []
                self.store.release_direct(self._conflicts)
            except (OSError, ValueError, asyncio.CancelledError):
                self.error = "按键冲突隔离记录未确认保存，已禁止写入，请重试本地保存"
                raise
            self._isolation_retry = None

    async def _maintain(self) -> None:
        try:
            while self._conflicts or self._invalid:
                if self._conflicts:
                    await self._save_conflicts()
                    continue
                invalid = self._invalid.copy()
                evidence = deepcopy(self.data["evidence"])
                for tid in invalid:
                    evidence["panels"].pop(tid, None)
                    evidence["lights"].pop(tid, None)
                evidence["originals"] = [
                    r for r in evidence["originals"] if r["slot"]["panel_tid"] not in invalid
                    and r["binding"]["target_tid"] not in invalid
                ]
                if evidence != self.data["evidence"]:
                    self._publish(await self.store.save_evidence(evidence, revision=self.data["revision"]))
                self._invalid.difference_update(invalid)
        except (OSError, ValueError):
            if not self._isolation_retry:
                self.error = "按键隔离或登记失效状态未保存，已禁止写入"
        finally:
            _MAINTENANCE.pop(self.coord_id, None)
            _BUSY.discard(self.coord_id)
            self.client._notify()

    def _retry_kind(self) -> str | None:
        if self._retry:
            return "transaction"
        if self._isolation_retry:
            return "isolation"
        return None

    def snapshot(self) -> dict:
        evidence = self.data["evidence"]
        terminals = {}
        for tid, term in self.state.discovered_terminals.items():
            online = self._online(tid)
            item = evidence["panels"].get(tid)
            if not online or tid in self._invalid or (item and not self._matches(tid, item)):
                item = None
            terminals[tid] = dict(**_identity(term), online=online, terminal=deepcopy(term),
                                  capabilities=panel_keys.capabilities(term, item))
        fingerprint = ([(tid, _identity(t), terminals[tid]["online"])
                        for tid, t in self.state.discovered_terminals.items()],
                       self.state.host_tid, self.state.fw_version, self._gateway_stale,
                       self.state.offline_relays.copy(), evidence, self._invalid.copy())
        if self._fingerprint != fingerprint:
            self._fingerprint = fingerprint
            self.capability_revision = self._ordinary_revision = uuid4().hex
        data = deepcopy(self.data)
        data["blocks"].extend(deepcopy(self._conflicts))
        retry = self._retry_kind() if self.error else None
        return dict(**data, terminals=terminals, entry_id=self.entry_id, storage_retry=retry,
                    coord_id=self.coord_id, generation=self.generation,
                    capability_revision=self.capability_revision, ordinary_revision=self._ordinary_revision,
                    storage_error=self.error, untracked=self._untracked.copy(),
                    learning_active=self.state.panel_learning_active)

    def _ready(self):
        c = self.client
        _require(self.store and not self.error, self.error or "按键记录不可用")
        _require(not c._stop_event.is_set() and self.state.ready and self.state.connected
                 and not self.state.upgrading and self.coord_id == self.state.coord_id
                 and (not c.expected_coord_id or c.expected_coord_id == self.coord_id)
                 and c._writer and not c._writer.is_closing(), _STALE)
        _require(not c._control_allowed or c._control_allowed(), "当前为只读模式")

    def _validate_devices(self, evidence, previous):
        # The editor submits a complete snapshot. Only changed devices must
        # be present, including entries removed from the proposed snapshot.
        for name in ("panels", "lights"):
            before, after = previous[name], evidence[name]
            _require(isinstance(after, dict))
            for tid in before.keys() | after.keys():
                if tid in before and tid in after and same_json(before[tid], after[tid]):
                    continue
                _require(self._online(tid))
                term = self.state.discovered_terminals[tid]
                if tid in before:
                    _require(self._matches(tid, before[tid], light=name == "lights"))
                if tid in after:
                    item = after[tid]
                    _require(isinstance(item, dict) and self._matches(tid, item, light=name == "lights"))
                    if name == "panels":
                        _require(panel_keys.valid_calibration(term, item))
                if name == "lights":
                    old, new = before.get(tid, {}), after.get(tid, {})
                    channels = new.get("channels", [])
                    _require(isinstance(channels, list) and (channels or tid not in after)
                             and all(type(ch) is int for ch in channels)
                             and len(channels) == len(set(channels)))
                    dates = new.get("channel_verified_at", {})
                    _require(isinstance(dates, dict) and dates.keys() <= {str(ch) for ch in channels})
                    for ch in set(old.get("channels", [])) | set(channels):
                        if same_json(_light_dependencies(old, ch), _light_dependencies(new, ch)):
                            continue
                        self._target(dict(target_type=PANEL_TARGET_SWITCH, target_tid=tid,
                                          target_channel=ch), evidence if ch in channels else previous)

    def _original_source(self, evidence, tid):
        panel = evidence["panels"][tid]
        _require(self._online(tid) and self._matches(tid, panel))
        return panel_keys.capabilities(self.state.discovered_terminals[tid], panel)

    def _validate_evidence(self, evidence: dict) -> None:
        _require(isinstance(evidence, dict))
        evidence.setdefault("originals", [])
        _require(evidence.keys() == {"panels", "lights", "originals"})
        previous = self.data["evidence"]
        self._validate_devices(evidence, previous)
        same_calibration = calibration_comparison(previous, evidence, self.state.discovered_terminals)

        # Carry forward an absent source or target only when both the exact
        # original and its own calibration dependencies have not changed.
        _require(isinstance(evidence["originals"], list))
        originals = []
        removed = {frozenset(r["slot"].items()): r for r in previous["originals"]}
        seen = set()
        for row in evidence["originals"]:
            slot, binding = row["slot"], row["binding"]
            tid, key, gesture = slot["panel_tid"], slot["key_num"], slot["gesture"]
            address = frozenset(slot.items())
            _require(address not in seen)
            seen.add(address)
            if same_json(row, removed.get(address)):
                if same_calibration(row):
                    del removed[address]
                    originals.append(row)
                continue
            _require(row["source"] == "operator" and isinstance(row["updated_at"], str)
                     and since_calibration(row, evidence) and slot == self.slot(tid, key, gesture)
                     and type(key) is int and type(gesture) is int and _same_key(slot, binding))
            caps = self._original_source(evidence, tid)
            _require(binding["target_type"] in caps["writable"].get((key, gesture), ())
                     and self._target(binding, evidence) == binding["target_arg1"]
                     and binding["target_arg2"] == 0)
            _require(not any(r["state"] != "history" and r["slot"] == slot
                             for r in self.data["records"]), "不能覆盖网关确认记录")
            _require(all(b["slot"] and not _same_key(slot, b["slot"]) for b in self.data["blocks"]))
            _require("state" not in row and "previous" not in row, "须重新核实当前原值")
            for record in self.data["records"]:
                prior = record.get("previous")
                if record["slot"] == slot and prior and prior["source"] == "operator":
                    _require(row["updated_at"] != prior["updated_at"], "须重新核实当前原值")
            originals.append(row)

        # A replacement (including a switch to an event) or deletion also
        # touches the old evidence, even if the draft no longer mentions it.
        for old in removed.values():
            self._original_source(previous, old["slot"]["panel_tid"])
            self._target(old["binding"], previous)
        evidence["originals"] = originals

    async def save_evidence(self, evidence, revision, generation, authorize, direct_slot=None):
        self._ready()
        _require(self.coord_id not in _BUSY and not self.data["pending"], "网关按键事务进行中")
        evidence = deepcopy(evidence)
        writer = self.client._writer
        capability = self.snapshot()["ordinary_revision"]

        async def revalidate():
            await _authorize(authorize)
            self._ready()
            _require(generation == self.generation and type(revision) is int
                     and revision == self.data["revision"] and not self._invalid and not self._conflicts
                     and writer is self.client._writer
                     and capability == self.snapshot()["ordinary_revision"], _STALE)
            try:
                self._validate_evidence(evidence)
            except (KeyError, AttributeError, TypeError):
                raise ValueError(_REJECT) from None

        _BUSY.add(self.coord_id)
        try:
            await revalidate()
            # Disk I/O yields to the receive loop. Observe both first-time
            # originals and direct registrations before publishing the draft.
            self._registering = evidence, deepcopy(direct_slot)
            try:
                self._publish(await self.store.save_evidence(
                    evidence, revision=revision, revalidate=revalidate, conflicts=self._conflicts))
            finally:
                # Publish a verified revision before any further I/O. Even if
                # the guard fails, maintenance can still isolate that revision.
                if self._conflicts:
                    await self.store.protect_registration(self._conflicts)
            if self._conflicts:
                await self._save_conflicts()
                raise _Rejected(_STALE)
            self.capability_revision = self._ordinary_revision = uuid4().hex
            self._check_changes(evidence)
            self.client._notify()
            _require(not self._invalid and generation == self.generation, _STALE)
            return self.snapshot()
        finally:
            self._registering = None
            self._release()

    async def recover_slot(self, slot, target, *, revision, generation, capability_revision,
                           proof, authorize):
        """Serialize a local verification with commands, isolation and shutdown."""
        self._ready()
        _require(self.coord_id not in _BUSY and not self.flight and not self._retry_kind()
                 and not self.data["pending"], "网关按键事务进行中")
        slot, target = deepcopy(slot), deepcopy(target)
        _require(callable(authorize) and type(revision) is int
                 and type(proof) is str and proof in panel_recovery.PROOFS
                 and isinstance(target, dict) and target.keys() == {
                     "target_type", "target_tid", "target_channel", "label"}
                 and type(target["target_tid"]) is str and target["label"] == "")
        writer = self.client._writer
        cancelled = False

        def check():
            self._ready()
            snap = self.snapshot()
            _require(not cancelled and not self._invalid and not self._conflicts
                     and writer is self.client._writer and generation == self.generation
                     and revision == snap["revision"] and capability_revision == snap["capability_revision"]
                     and target["target_type"] in panel_recovery.recovery_options(snap, slot), _STALE)
            return self._target(target)

        def check_current():
            _require(check() == arg, _STALE)

        async def revalidate():
            await _authorize(authorize)
            check_current()

        async def save():
            try:
                data = await self.store.recover_slot(
                    original, block, proof=proof, revision=revision,
                    revalidate=revalidate, check_current=check_current,
                )
                self._publish(data)
                return self.snapshot()
            except (OSError, ValueError) as exc:
                # A neighbor may have changed while our save rolled back.
                # Drain it before releasing the coordinator or freezing edits.
                if self._conflicts:
                    try:
                        await self._save_conflicts()
                    except OSError as isolation_error:
                        return isolation_error
                if isinstance(exc, OSError):
                    self.error = "核实记录未确认保存，已禁止写入，请重新加载核对"
                return exc
            finally:
                _MAINTENANCE.pop(self.coord_id, None)
                self._release()
                self.client._notify()

        _BUSY.add(self.coord_id)
        try:
            await _authorize(authorize)
            arg = check()
            block = next(b for b in self.data["blocks"] if b["slot"] == slot)
            now = datetime.now(timezone.utc).isoformat()
            binding = protocol.PanelKeyBinding(
                slot["panel_tid"], slot["key_num"], slot["gesture"], **target,
                target_arg1=arg, target_arg2=0, updated_at=now,
            )
            original = dict(slot=slot, source="operator", binding=binding.to_dict(), updated_at=now)
            _require(since_calibration(original, self.data["evidence"]))
        except (Exception, asyncio.CancelledError):
            self._release()
            raise
        task = _MAINTENANCE[self.coord_id] = asyncio.create_task(save())
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            raise
        if isinstance(result, Exception):
            raise result
        return result

    def _release(self):
        _BUSY.discard(self.coord_id)
        self._schedule_maintenance()

    def slot(self, tid, key, gesture):
        return dict(entry_id=self.entry_id, coord_id=self.coord_id, panel_tid=tid,
                    hw_type=HW_TYPE_K8PRO, retain=0, subpanel=0, panel_id="", panel_num=0,
                    key_num=key, gesture=gesture)

    def _target(self, target: dict, evidence=None) -> int:
        """Resolve a stable target and verify the inverse even for old bindings."""
        kind = target["target_type"]
        _require(type(kind) is int and isinstance(target.get("label", ""), str))
        if kind == PANEL_TARGET_HA_EVENT:
            _require(target.get("target_tid", "") == "" and type(target.get("target_channel", 0)) is int
                     and target.get("target_channel", 0) == 0)
            return 0
        if kind == PANEL_TARGET_LOCAL_SCENE:
            number = target.get("target_channel")
            _require(target.get("target_tid") == "" and type(number) is int
                     and number in panel_keys.LOCAL_SCENES)
            _require(self._host() == self._gateway_key_host())
            return number
        _require(kind == PANEL_TARGET_SWITCH and target.get("target_tid")
                 and type(target.get("target_channel")) is int)
        tid, ch, global_ch = protocol.resolve_target(self.state.discovered_terminals, target)
        item = (evidence or self.data["evidence"])["lights"].get(tid)
        _require(tid == target["target_tid"] and item and self._online(tid) and tid not in self._invalid
                 and self._matches(tid, item, light=True) and 1 <= ch <= panel_keys.LIGHT_OUTPUTS.get(item["hw_type"], 0) and ch in item["channels"]
                 and (tid, ch) not in self.state.offline_relays)
        return global_ch

    def _check_slot(self, snap, slot, kind, spare=False):
        tid, key, gesture = slot["panel_tid"], slot["key_num"], slot["gesture"]
        _require(type(key) is int and type(gesture) is int and gesture in PANEL_GESTURE_MAP
                 and slot == self.slot(tid, key, gesture)
                 and all(type(slot[k]) is int for k in ("hw_type", "retain", "subpanel", "panel_num")))
        terminal = snap["terminals"][tid]
        allowed = terminal["capabilities"]["writable"].get((key, gesture), ())
        _require(terminal["hw_type"] == HW_TYPE_K8PRO and allowed and (kind is None or kind in allowed))
        for block in snap["blocks"]:
            _require(block["slot"] and not _same_key(slot, block["slot"]), "按键结果待核对，禁止重发")
        rows = [r for r in snap["records"] if _same_key(slot, r.get("slot") or r.get("binding") or {})]
        originals = [r for r in snap["evidence"]["originals"] if r["slot"] == slot]
        if spare:
            _require(not rows and not originals and kind is not None, "只能登记未知的备用手势")
            return None
        confirmed = [r for r in rows if r["state"] != "history"]
        if confirmed:
            _require(len(confirmed) == 1 and confirmed[0]["slot"] == slot and not originals
                     and confirmed[0]["source"] == "gateway", "原设置冲突")
            row = confirmed[0]
            _require("calibration_revision" in row and since_calibration(row, snap["evidence"]),
                     "校准已变化，须重新核实当前原值")
            if row["state"] == "unbound":
                _require(kind is not None and row["binding"] is None, "原设置已解除")
                return row
            _require(row["state"] == "bound")
        else:
            _require(len(originals) == 1 and originals[0]["source"] == "operator"
                     and "state" not in originals[0], "原设置未知或未核实")
            row = originals[0]
            _require(since_calibration(row, snap["evidence"]), "原值核实已失效")
        old = row["binding"]
        _require(row["updated_at"] and _same_key(slot, old) and old["target_type"] in allowed
                 and self._target(old) == old["target_arg1"] and old["target_arg2"] == 0, "旧设置无法恢复")
        return row

    def _unique_host(self, *, current_session_only: bool = False) -> str | None:
        tid = self.state.host_tid
        if not self._online(tid):
            return None
        # Writes still consider every cached host. Reports exclude prior sessions.
        hosts = [t.tid for t in self.state.discovered_terminals.values()
                 if t.hw_type == HW_TYPE_P9S and (not current_session_only or t.tid not in self._stale)]
        return tid if hosts == [tid] else None

    def _host(self):
        tid = self._unique_host()
        _require(tid is not None, "主机未唯一确认")
        return tid

    def _has_live_press_session(self) -> bool:
        c, coord = self.client, self.state.coord_id
        return bool(coord and self.state.connected and self.state.ready and not c._stop_event.is_set()
                    and c._writer and not c._writer.is_closing()
                    and (not c.expected_coord_id or coord == c.expected_coord_id)
                    and (not self.coord_id or coord == self.coord_id))

    def press_session_ready(self) -> bool:
        ready = self._has_live_press_session()
        if not ready:
            self._gateway_key_counts.clear()
        return ready

    def revalidate_gateway_key_reports(self) -> None:
        if self._gateway_key_counts:
            self._refresh_gateway_key_host()

    def _gateway_key_host(self) -> str | None:
        tid = self._unique_host(current_session_only=True)
        if tid and not self.state.host_identification_pending and (
            not self.client._owns_gateway or self.client._owns_gateway()
        ):
            return tid
        return None

    def _refresh_gateway_key_host(self) -> str | None:
        tid = self._gateway_key_host()
        if tid is None:
            self._gateway_key_counts.clear()
        return tid

    def observe_gateway_key(self, data: bytes) -> None:
        """Count only unpadded 81 61 reports. Both ranges are logical numbers."""
        if self._refresh_gateway_key_host() != data[:8].hex().upper():
            return
        body = data[13:]
        if len(body) != 7 or body[:2] != bytes(2) or body[3:6] != bytes(3):
            return
        key, gesture = body[2], body[6]
        if 1 <= key <= 240 and gesture in PANEL_GESTURE_MAP:
            counts = self._gateway_key_counts
            counts[key, gesture] = min(65535, counts.get((key, gesture), 0) + 1)

    def gateway_key_observation(self) -> tuple[bool, list[dict[str, int]]]:
        """Evaluate admission once, even before the first report."""
        ready = self._has_live_press_session() and self._gateway_key_host() is not None
        if not ready and self._gateway_key_counts:
            # Preserve the existing invalidation of stale reports on download.
            self._gateway_key_counts.clear()
        return ready, [dict(key_num=k, gesture=g, count=n)
                       for (k, g), n in sorted(self._gateway_key_counts.items())]

    def gateway_key_reports(self) -> list[dict[str, int]]:
        return self.gateway_key_observation()[1] if self._gateway_key_counts else []

    def _gateway_identity(self):
        """Keep coordinator/host continuity independent of ordinary terminal discovery."""
        hosts = {tid: (_identity(term), self._online(tid))
                 for tid, term in self.state.discovered_terminals.items() if term.hw_type == HW_TYPE_P9S}
        return (self.client.expected_coord_id, self.state.host_tid, self.state.fw_version,
                self._gateway_stale, self.state.host_identification_pending, hosts)

    def _check_direct_ack(self, direct: _Direct, intent: dict, snap: dict) -> None:
        # The global capability revision also changes on unrelated discoveries.
        # After TX revalidate this exact source, previous binding and destination.
        self._ready()
        _require(intent["revision"] == snap["revision"] and intent["generation"] == snap["generation"]
                 and same_json(direct.gateway, self._gateway_identity()), _STALE)
        target = intent["target"]
        kind = target["target_type"] if target is not None else None
        old = self._check_slot(snap, direct.slot, kind, spare=direct.old is None)
        _require(same_json(old, direct.old), _STALE)
        if target is not None:
            _require(self._target(target) == direct.expected["target_arg1"], _STALE)

    def _check_restore(self, snap, slot, old):
        if old is not None:
            _require(not panel_recovery.retired_action(snap["records"], slot, old["binding"]),
                     "当前用途的回执与旧指令无法区分，改动后无法恢复，禁止改绑或解除")

    def _learning_scope(self, snap, kind):
        # Learning cannot constrain which physical key will be written. A sparse
        # registration is sufficient for direct editing, never for learning.
        _require(not snap["blocks"] and not self.client._in_discovery_window)
        _require(all(self._online(tid) for tid in snap["evidence"]["panels"]))
        found = False
        for tid, term in snap["terminals"].items():
            if term["hw_type"] in (HW_TYPE_P9S, HW_TYPE_P8C):
                continue
            _require(term["hw_type"] == HW_TYPE_K8PRO)
            found = True
            for key in range(1, 11):
                for gesture in PANEL_GESTURE_MAP:
                    slot = self.slot(tid, key, gesture)
                    self._check_restore(snap, slot, self._check_slot(snap, slot, kind))
        _require(found, "学习范围未全部核实，禁止启动学习")

    def _plan(self, intent, spare):
        """Pure admission and encoding. Repeated synchronously just before write."""
        self._ready()
        snap = self.snapshot()
        action, s, target = intent["action"], intent["slot"], intent["target"]
        _require(type(intent["revision"]) is int and intent["revision"] == snap["revision"]
                 and intent["generation"] == snap["generation"]
                 and (intent["capability_revision"] == snap["capability_revision"]
                      or (action in ("bind", "unbind")
                          and intent["capability_revision"] == snap["ordinary_revision"])), _STALE)
        _require(intent.keys() == {"action", "slot", "target", *_VERSIONS})
        _require(not spare or action == "bind")
        _require(action in ("bind", "unbind", "learn", "cancel"))
        _require((s is None) == (action in ("learn", "cancel")))
        _require((target is None) == (action in ("unbind", "cancel")))
        if target is not None:
            _require(isinstance(target, dict) and target.keys() <= {
                "target_type", "target_tid", "target_channel", "label"})
        kind = target["target_type"] if target is not None else PANEL_TARGET_HA_EVENT
        arg = self._target(target) if target is not None else 0
        expected = dict(type="panel_key_bind", op=PANEL_BIND_OP_BIND,
                        target_type=kind, target_arg1=arg, target_arg2=0)
        old = None
        if action == "learn":
            _require(kind in (PANEL_TARGET_SWITCH, PANEL_TARGET_HA_EVENT))
            self._learning_scope(snap, kind)
            switch = kind == PANEL_TARGET_SWITCH
            tid = target["target_tid"] if switch else self._host()
            frame = protocol.build_cmd10_panel_key_learn_start(
                0, tid, kind, target["target_channel"] if switch else 0, 0)
        elif action == "cancel":
            tid = self._host()
            expected.update(type="panel_key_learn", op=PANEL_BIND_OP_CANCEL_LEARN, tid=tid,
                            hw_type=HW_TYPE_P9S, retain=0, subpanel=0, panel_id="", panel_num=0,
                            key_num=0, route=0, gesture=0)
            frame = protocol.build_cmd10_panel_key_learn_cancel(0, tid)
        else:
            old = self._check_slot(snap, s, kind if target else None, spare)
            tid, key, gesture = s["panel_tid"], s["key_num"], s["gesture"]
            expected.update(tid=tid, hw_type=s["hw_type"], retain=0, subpanel=0,
                            panel_id="", panel_num=0, key_num=key, route=key, gesture=gesture)
            if action == "bind":
                if old and old["binding"]:
                    _require((kind, arg) != (old["binding"]["target_type"], old["binding"]["target_arg1"]),
                             "用途未改变，无需写入")
                frame = protocol.build_cmd10_panel_key_bind(0, tid, kind, arg, 0, key, gesture)
            else:
                expected["op"] = PANEL_BIND_OP_UNBIND
                frame = protocol.build_cmd10_panel_key_unbind(0, tid, key, gesture)
            # A no-op above needs no rollback. Any actual change must leave
            # the current binding (including an unbound slot) reproducible.
            self._check_restore(snap, s, old)
            _require(not panel_recovery.retired_action(snap["records"], s, expected if target else None),
                     "旧回执无法与本次操作区分，禁止重发")
        for block in snap["blocks"]:
            # A learning timeout may still need an explicit exit command.
            # Its quarantine survives even that confirmation. A timed-out
            # cancel itself is indistinguishable and may not be repeated.
            prior = block["expected"]
            if action == "cancel" and prior.get("op") == PANEL_BIND_OP_BIND:
                continue
            _require(block["slot"] is not None and prior != expected, "网关结果待独立核实")
        if action == "learn":
            _require(not panel_recovery.retired_signature(snap["records"], expected),
                     "旧回执无法与本次操作区分，禁止重发")
        return tid, frame, expected, old

    def _claim(self, tx, result):
        """Claim without yielding. A later timeout, stop or drain error cannot win."""
        if self.flight is not tx or tx.settlement:
            return
        if tx.timer:
            tx.timer.cancel()
        self.state.panel_learning_active = False
        self.state.panel_learning_target = None
        tx.claimed = result
        tx.settlement = asyncio.create_task(self._settle(tx, result))

    def _end_direct(self, tx):
        # No yield from the last conflict check through returning to the caller.
        tx.awaiting_return = False
        if not self._retry:
            try:
                self.store.release_direct(self._conflicts)
            except OSError:
                self.error = "按键结算保护未解除，请重新加载核对"
        self._release()

    async def _settle(self, tx, result):
        # A conflicting observation can claim not_sent while prepare still
        # owns the store lock. The sender handles any prepare exception.
        if tx.preparing and not tx.pending:
            await asyncio.gather(tx.preparing, return_exceptions=True)
        try:
            if tx.pending:
                # The first ACK decides who settles. It must not freeze the
                # conflict list before the rest of the same read is processed.
                try:
                    if tx.direct and tx.armed and (result["status"] == "confirmed" or any(
                            b["slot"] == tx.direct.slot for b in self._conflicts)):
                        await self.store.protect_direct(tx.pending, self._conflicts)
                finally:
                    if self._conflicts:
                        result["blocks"] = deepcopy(self._conflicts)
                self._publish(await self.store.finish(tx.pending["tx_id"], deepcopy(result)))
            # Without a journal, _release schedules standalone isolation.
        except (Exception, asyncio.CancelledError):
            # Never signal confirmation if persistence or publication failed.
            self._retry = (tx.pending["tx_id"], deepcopy(result))
            conflict = next((b for b in self._conflicts if tx.direct and b["slot"] == tx.direct.slot), None)
            if conflict and result["status"] == "confirmed":
                self.error = "按键冲突隔离记录未保存，已禁止写入"
                result = _result("unknown", conflict["reason"], tx.direct.slot)
            elif result["status"] == "confirmed":
                self.error = "网关已确认，本地记录未保存"
                result = _result("unsaved", self.error)
            else:
                self.error = "本地记录未保存，已禁止写入"
        finally:
            self.flight = None
            if (self._returning is tx and result["status"] == "confirmed"
                    and not self.client._stop_event.is_set()):
                tx.awaiting_return = True
            else:
                self._end_direct(tx)
            tx.done.set_result(result)
            self.client._notify()

    async def retry_save(self):
        """Retry persistence only. Never recreate a command from a pending record."""
        _require(self._retry_kind() and self.coord_id not in _BUSY,
                 "没有可重试的本地保存")
        _BUSY.add(self.coord_id)
        finished = self._retrying = asyncio.Event()
        try:
            if self._retry:
                pending = self.data["pending"]
                if pending["phase"] == "direct" and self._retry[1]["status"] == "confirmed":
                    await self.store.protect_direct(pending, self._conflicts)
                self._publish(await self.store.finish(*deepcopy(self._retry)))
                self._retry = None
                self.store.release_direct(self._conflicts)
            await self._save_conflicts()
            self.error = ""
        finally:
            self._retrying = None
            self._release()
            finished.set()
            self.client._notify()

    def disconnect(self):
        self._gateway_key_counts.clear()
        tx = self.flight
        if tx and tx.armed:
            self._claim(tx, _result("unknown", _UNKNOWN, tx.pending["intent"]["slot"]))
        elif tx and (tx.pending or self.client._stop_event.is_set()):
            # Stop can overtake authorization or the journal write. Claim now
            # so flush joins prepare/settlement and any queued neighbor isolation.
            self._claim(tx, _result("not_sent", _STALE))

    async def flush(self):
        tx = self.flight
        if tx and tx.settlement:
            await asyncio.shield(tx.settlement)
        if self.client._stop_event.is_set() and self._returning and self._returning.awaiting_return:
            self._end_direct(self._returning)
        await self._flush_maintenance()
        # A manual retry may have started while maintenance was finishing.
        # It can in turn release deferred maintenance after a successful save.
        if self._retrying:
            await self._retrying.wait()
            await self._flush_maintenance()
        if self.client._stop_event.is_set() and self._retry_kind() and not self._shutdown_retry_attempted:
            # One local attempt per shutdown, including concurrent flushes.
            # Finish the exact journal result before persisting later conflicts.
            self._shutdown_retry_attempted = True
            try:
                await self.retry_save()
            except (ValueError, OSError):
                _LOGGER.warning("Panel records could not be verified before shutdown. "
                                "Unsaved conflicts may be lost on restart")
            await self._flush_maintenance()

    def _observe_conflict(self, report, tx):
        """Quarantine a credible contradiction without accepting an unsolicited ACK."""
        c = self.client
        if (report.get("type") != "panel_key_bind" or not self.store or not self.state.ready
                or not self.state.connected or self.state.coord_id != self.coord_id
                or c._stop_event.is_set() or not c._writer or c._writer.is_closing()
                or (c.expected_coord_id and c.expected_coord_id != self.coord_id)):
            return
        expected = dict(type="panel_key_bind", tid=report.get("tid"), hw_type=HW_TYPE_K8PRO,
                        retain=0, subpanel=0, panel_id="", panel_num=0, key_num=report.get("key_num"),
                        route=report.get("key_num"), gesture=report.get("gesture"), op=report.get("op"),
                        target_type=report.get("target_type"), target_arg1=report.get("target_arg1"),
                        target_arg2=0)
        if panel_keys.match(expected, report) != "match":
            return
        tid = report["tid"]
        slot = self.slot(tid, report["key_num"], report["gesture"])
        if (not self._online(tid) or tid in self._invalid
                or self.state.discovered_terminals[tid].hw_type != HW_TYPE_K8PRO):
            return
        draft, registering = self._registering or (None, None)
        item = self.data["evidence"]["panels"].get(tid)
        if draft and not item:
            item = draft["panels"].get(tid)
        if item and not self._matches(tid, item):
            return
        block = next((b for b in self.data["blocks"] if b["slot"] == slot), None)
        if block:
            # Recovery must see every echo. Only a repeat of an actual observation
            # can spare other gestures. A timed-out request is not an observation.
            observed = block.get("observed")
            if observed is None and block["reason"] == _PASSIVE_CONFLICT:
                observed = block["expected"]
            self.capability_revision = uuid4().hex
            if panel_keys.match(observed, report) != "match":
                self._ordinary_revision = self.capability_revision
            return
        if any(b["slot"] == slot for b in self._conflicts):
            return

        # A cancel only confirms exit. Retain the original learning signature
        # across prepare, queuing, failed authorization and the exit ACK.
        crossing = (tx and tx.learning_echo and (tx.cancelling or tx.pending["phase"] == "cancelling")
                    and tx.writer is c._writer and tx.pending["intent"]["generation"] == self.generation
                    and all(report[k] == v for k, v in tx.learning_echo.items()))
        direct = tx.direct if tx and tx.direct and tx.direct.slot == slot else None
        active = direct and not tx.settlement
        if not crossing:
            # The claimed value remains authoritative for conflict detection
            # through a failed finish and its retry, until publication.
            row = tx.claimed if tx else None
            if self._retry:
                row = self._retry[1]
            if active:
                row = direct.old
                # A matching echo outside the ACK window is not a new
                # contradiction. Preserve the stricter pre-send gateway check.
                if ((tx.armed or not row or row["source"] == "operator")
                        and panel_keys.match(direct.expected, report) == "match"):
                    return
            elif not row or row["status"] != "confirmed" or row["slot"] != slot:
                row = next((r for r in self.data["records"] if r["slot"] == slot
                            and r["source"] == "gateway" and r["state"] != "history"), None)
                if not row and not (direct and tx.armed):
                    row = next((r for r in self.data["evidence"]["originals"] if r["slot"] == slot), None)
            if draft:
                proposed = next((r for r in draft["originals"] if r["slot"] == slot), None)
                if proposed and proposed != row:
                    row = proposed
            if not row and not active and registering != slot:
                address = (tid, slot["key_num"], slot["gesture"])
                self._untracked[address] = self._untracked.get(address, 0) + 1
                return
            # A spare grant has no old binding. A distinct live binding
            # contradicts the operator's assurance that the slot is spare.
            binding = row["binding"] if row else None
            if binding is None:
                if report["op"] == PANEL_BIND_OP_UNBIND:
                    return
            elif (report["op"] == PANEL_BIND_OP_BIND and
                  all(report[k] == binding[k] for k in ("target_type", "target_arg1", "target_arg2"))):
                return

        reason = "学习与取消回报交叉，按键待核对" if crossing else _PASSIVE_CONFLICT
        block = dict(slot=slot, expected=expected, reason=reason)
        # Only a sent direct request for this exact slot can supply the
        # signature to retire. A later observation is not another command.
        pending = None
        if direct and tx.armed:
            pending = tx.pending
        elif self._retry and self._retry[1]["status"] == "confirmed":
            pending = self.data["pending"]
        elif self._returning and self._returning.claimed:
            waiting = self._returning
            if (waiting.claimed["status"] == "confirmed" and waiting.writer is c._writer
                    and waiting.pending["intent"]["generation"] == self.generation):
                pending = waiting.pending
        if (pending and pending["phase"] == "direct" and pending["intent"]["slot"] == slot
                and panel_keys.match(pending["expected"], expected) != "match"):
            block.update(expected=pending["expected"], observed=expected)
        self._conflicts.append(block)
        if active:
            # Claim synchronously so even a matching ACK in the same read
            # cannot replace a credible conflict with a restorable success.
            self._claim(tx, _result("unknown", reason, slot) if tx.armed else _result("not_sent", reason))
            return
        self._schedule_maintenance()

    def report(self, report):
        tx = self.flight
        if not tx or tx.settlement or not tx.armed or tx.cancelling or tx.cancel_deferred:
            self._observe_conflict(report, tx)
            return
        intent = tx.pending["intent"]
        if (tx.writer is not self.client._writer or self.generation != intent["generation"]
                or tx.writer.is_closing() or self.client._stop_event.is_set()
                or self.state.coord_id != self.coord_id or not self.state.ready or not self.state.connected):
            self.disconnect()
            return
        if asyncio.get_running_loop().time() >= tx.deadline:
            # A late frame cannot confirm the command, but can contradict a slot.
            self._observe_conflict(report, tx)
            self.disconnect()
            return
        expected = tx.pending["expected"]
        s = intent["slot"]
        if tx.pending["phase"] == "learning":
            if report["type"] != "panel_key_bind":
                return
            s = self.slot(report["tid"], report["key_num"], report["gesture"])
            expected = dict(expected, tid=s["panel_tid"], hw_type=s["hw_type"], retain=0,
                            subpanel=0, panel_id="", panel_num=0, key_num=s["key_num"],
                            route=s["key_num"], gesture=s["gesture"])
        if panel_keys.match(expected, report) != "match":
            self._observe_conflict(report, tx)
            return
        try:
            if tx.direct:
                self._check_direct_ack(tx.direct, intent, self.snapshot())
            elif tx.pending["phase"] == "cancelling":
                _require(self._host() == expected["tid"])
            else:
                snap = self.snapshot()
                _require(all(intent[k] == snap[k] for k in _VERSIONS))
                if tx.pending["phase"] == "learning":
                    self._check_slot(snap, s, expected["target_type"])
        except (KeyError, TypeError, ValueError):
            self.disconnect()
            return
        binding = None
        if s and intent["target"]:
            binding = protocol.PanelKeyBinding(
                panel_tid=s["panel_tid"], key_num=s["key_num"], gesture=s["gesture"],
                target_arg1=expected["target_arg1"], target_arg2=expected["target_arg2"],
                updated_at=datetime.now().isoformat(timespec="seconds"), **intent["target"]
            ).to_dict()
        self._claim(tx, _result("confirmed", slot=s, binding=binding))

    async def apply(self, intent, authorize, wait_ack, timeout, *, spare_grant=None):
        try:
            intent = deepcopy(intent)
            # The flow owns the authenticated user, expiry and one-shot binding
            # to this exact preview. Never put the grant in a pending record.
            spare = spare_grant is not None
            if spare:
                try:
                    consumed = spare_grant.consume(deepcopy(intent))
                except Exception:
                    consumed = False
                _require(consumed is True, "备用手势授权已失效")
            _require(type(wait_ack) is bool and type(timeout) in (int, float)
                     and isfinite(timeout) and timeout > 0)
            plan = self._plan(intent, spare)
            action = intent["action"]
            tx = self.flight
            if tx:
                _require(action == "cancel" and tx.armed and not tx.settlement and not tx.cancelling
                         and (tx.pending["phase"] == "learning" or tx.cancel_deferred),
                         "网关按键事务进行中")
                tx.cancelling = True
            else:
                _require(self.coord_id not in _BUSY and not self.data["pending"], "网关按键事务进行中")
                direct = None
                if intent["slot"]:
                    direct = _Direct(intent["slot"], plan[2], plan[3], self._gateway_identity())
                _BUSY.add(self.coord_id)
                tx = self.flight = _Flight({}, self.client._writer, asyncio.get_running_loop().create_future(),
                                           direct=direct)
        except _Rejected as exc:
            return _result("not_sent", str(exc))
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
            return _result("not_sent", _REJECT)
        try:
            result = await self._send(tx, intent, plan, authorize, wait_ack, timeout, spare)
        finally:
            if self._returning is tx:
                self._returning = None
                if tx.awaiting_return:
                    self._end_direct(tx)
        # Another report can arrive after the ACK was claimed, while finish
        # or drain is still in progress. Keep the journal, but don't tell the
        # waiting caller that a quarantined slot is a successful edit.
        if tx.direct and result["status"] == "confirmed":
            for block in self.data["blocks"] + self._conflicts:
                if block["slot"] is None or _same_key(tx.direct.slot, block["slot"]):
                    return _result("unknown", block["reason"], tx.direct.slot)
            if self.error:
                return _result("unsaved", self.error, tx.direct.slot)
        return result

    async def _prepare(self, tx, pending):
        # On cancellation wait for the outstanding journal write, so the
        # caller can durably clear a pending command it never attempted.
        async def persist():
            data = await self.store.prepare(deepcopy(pending))
            self._publish(data)
            tx.pending = pending

        task = tx.preparing = asyncio.create_task(persist())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except OSError:
                pass
            raise
        finally:
            tx.preparing = None

    async def _send(self, tx, intent, plan, authorize, wait_ack, timeout, spare):
        tid, frame, expected, old = plan
        action = intent["action"]
        learning = action == "learn"
        cancelling = tx.cancelling
        phase = {"learn": "learning", "cancel": "cancelling"}.get(action, "direct")
        pending = dict(tx_id=tx.pending.get("tx_id") or uuid4().hex, phase=phase,
                       intent=tx.pending["intent"] if cancelling else intent, expected=expected, old=old)
        attempted = False

        def verify():
            _require(self.flight is tx and not tx.settlement and self.client._writer is tx.writer, _STALE)
            _require(self._plan(intent, spare) == plan, _STALE)

        def arm():
            nonlocal attempted
            verify()
            age = self.client.silent_seconds
            _require(age is None or age < CONTROL_HEARTBEAT_LIMIT, _STALE)
            if tx.timer:
                tx.timer.cancel()
            tx.armed = attempted = True
            if tx.direct:
                self._returning = tx
            tx.cancelling = tx.cancel_deferred = False
            loop = asyncio.get_running_loop()
            tx.deadline = loop.time() + timeout
            tx.timer = loop.call_at(tx.deadline, self._claim, tx,
                                    _result("unknown", _UNKNOWN, intent["slot"]))
            if learning:
                tx.learning_echo = expected
                self.state.panel_learning_active = True
                self.state.panel_learning_target = deepcopy(intent["target"])

        try:
            await _authorize(authorize)
            verify()
            await self.client._prepare_control(tid)
            verify()
            if tx.cancel_deferred:
                # This exact cancel was journalled, but never attempted. Reuse
                # only that phase on an explicit request, never after a write.
                _require(pending == tx.pending == self.data["pending"], _STALE)
            else:
                await self._prepare(tx, pending)
            verify()
            await self.client._send_raw(frame, authorize=authorize, before_write=arm, drain_timeout=timeout)
            if not attempted:
                raise ConnectionError(_STALE)
            if learning or not wait_ack:
                self.client._notify()
                return _result("sent", "已发出，尚未确认")
            return await asyncio.shield(tx.done)
        except (Exception, asyncio.CancelledError) as exc:
            prepared = tx.pending is pending
            if attempted:
                self._claim(tx, _result("unknown", _UNKNOWN, intent["slot"]))
            elif cancelling:
                # The original learning intent, deadline and tx_id stay alive.
                # An unissued cancel cannot acknowledge an unsolicited echo.
                tx.cancelling = False
                tx.cancel_deferred = tx.pending["phase"] == "cancelling"
            elif prepared:
                self._claim(tx, _result("not_sent", "发送前复核失败，未发送按键指令"))
            elif not tx.settlement and self.flight is tx:
                self.flight = None
                self._release()
            if isinstance(exc, asyncio.CancelledError):
                if not attempted and tx.settlement:
                    await asyncio.shield(tx.settlement)
                raise
            if attempted or (tx.settlement and not cancelling):
                return await asyncio.shield(tx.done)
            reason = str(exc) if isinstance(exc, _Rejected) else "按键预检、授权或待办保存失败，未发送指令"
            return _result("not_sent", reason)

    async def legacy(self, action, authorize, *, slot=None, target=None, wait_ack=True, timeout=3.0):
        snap = self.snapshot()
        intent = {k: snap[k] for k in _VERSIONS}
        intent.update(action=action, slot=slot, target=target)
        result = await self.apply(intent, authorize, wait_ack, timeout)
        if result["status"] == "not_sent":
            raise ValueError(result["reason"])
        if result["status"] in ("unknown", "unsaved"):
            raise OSError(result["reason"])
        return result["status"] == "confirmed" or not wait_ack or action == "learn"

    def legacy_target(self, kind, tid, channel, global_ch, label):
        _require(type(kind) is int and type(channel) is int and 1 <= channel <= 8)
        if kind == PANEL_TARGET_HA_EVENT:
            _require(not tid and global_ch is None)
            return dict(target_type=kind, target_tid="", target_channel=0, label=label)
        _require(kind == PANEL_TARGET_SWITCH)
        target = dict(target_type=kind, label=label)
        if tid:
            target.update(target_tid=protocol.normalize_tid(tid), target_channel=channel)
        if global_ch is not None:
            _require(type(global_ch) is int)
            target["global_ch"] = global_ch
        tid, ch, _ = protocol.resolve_target(self.state.discovered_terminals, target)
        _require(self.state.discovered_terminals[tid].hw_type == HW_TYPE_P8C)
        return dict(target_type=kind, target_tid=tid, target_channel=ch, label=label)

    async def wall(self, tid, op, kind, num, arg, key, gesture, authorize):
        _require(not arg)
        if op == PANEL_BIND_OP_BIND:
            if key:
                return await self.client.async_bind_panel_key(
                    tid, key, kind, global_ch=num if kind == PANEL_TARGET_SWITCH or num else None,
                    gesture=gesture, wait_ack=False, authorize=authorize)
            _require(not gesture)
            if kind == PANEL_TARGET_SWITCH:
                return await self.client.async_start_panel_key_learning(
                    kind, target_tid=tid, channel=num, authorize=authorize)
            _require(not num and tid == self._host())
            return await self.client.async_start_panel_key_learning(kind, authorize=authorize)
        _require(kind == PANEL_TARGET_HA_EVENT and not num)
        if op == PANEL_BIND_OP_UNBIND:
            return await self.client.async_unbind_panel_key(
                tid, key, gesture=gesture, wait_ack=False, authorize=authorize)
        _require(op == PANEL_BIND_OP_CANCEL_LEARN and not key and not gesture and tid == self._host())
        return await self.client.async_cancel_panel_key_learning(wait_ack=False, authorize=authorize)
