"""Pure-Python 5A-A5 wire protocol codec & live state store for ThinkHome P9S.

Zero Home Assistant dependencies — can be imported and tested standalone.
Implements the firmware-verified (0x080137E0 / 0x0800F344 / 0x08007378 / 0x08025F50 / 0x0801B054)
and live-verified (2026-11-21) ThinkHome P9S TCP 3030 & UDP 1011 protocols.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import socket
from typing import Any

from .const import (
    CURTAIN_VAL_CLOSE,
    CURTAIN_VAL_OPEN,
    CURTAIN_VAL_STOP,
    DiscoveredTerminal,
    HW_TYPE_P9S,
)

H5 = b"\x5a\xa5"
T5 = b"\x5b\xb5"

# P9X-KT (central AC, family 0x15) CMD 0x10 wire ops (firmware adds +0x10 -> 0x20..0x60)
AC_OP_POWER = 0x10
AC_OP_MODE = 0x20
AC_OP_FAN = 0x30
AC_OP_TARGET_TEMP = 0x40
AC_OP_WIND_DIR = 0x50

# P9X-DN (floor heating, family 0x16) CMD 0x10 wire ops (firmware adds -0x70 -> 0x94..0xA0)
FLOOR_OP_POWER = 0x04
FLOOR_OP_MODE = 0x05
FLOOR_OP_TARGET_TEMP = 0x06
FLOOR_OP_AUX = 0x07
FLOOR_OP_ROOM_TEMP = 0x08
FLOOR_OP_VALVE = 0x09
FLOOR_OP_PANEL_LOCK = 0x10

# P9X-CL (Dooya curtain, family 0x21) CMD 0x10 wire ops (firmware adds +0x05 -> 0x15/0x25/0x95)
CURTAIN_OP_POSITION = 0x10
CURTAIN_OP_TILT = 0x20
CURTAIN_OP_QUERY = 0x90


def checksum_5a(cmd: int, data: bytes = b"") -> int:
    """Compute P9S 5A-A5 checksum: (0xFF - sum(CMD + DATA)) & 0xFF."""
    return (0xFF - ((cmd & 0xFF) + sum(data))) & 0xFF


def build_5a(seq: int, cmd: int, data: bytes = b"") -> bytes:
    """Build a complete 5A-A5 frame."""
    data = bytes(data)
    length = 1 + len(data)
    if length > 0xFF:
        raise ValueError(f"5A-A5 frame too long: {length}")
    return (
        H5
        + bytes((seq & 0xFF, length, cmd & 0xFF))
        + data
        + bytes((checksum_5a(cmd, data),))
        + T5
    )


def build_cmd02_challenge(
    seq: int = 1,
    challenge: bytes = b"\x01\x02\x03\x04\x05\x06",
) -> bytes:
    """CMD 0x02: 6-byte auth challenge (LEN=7)."""
    if len(challenge) != 6:
        raise ValueError("CMD 0x02 challenge must be exactly 6 bytes")
    return build_5a(seq, 0x02, challenge)


def build_cmd05_login_ok(seq: int = 2) -> bytes:
    """CMD 0x05: Login ACK (DATA=0x01). Zeroes RAM present flags & starts ~30s RS-485 F0 sweep."""
    return build_5a(seq, 0x05, b"\x01")


def build_cmd0a_bind(tid_hex: str, seq: int = 3, *, online: bool = True) -> bytes:
    """CMD 0x0A: Bind/activate terminal in RAM table 0x200076AD (present=1)."""
    tid = bytes.fromhex(tid_hex.replace(" ", ""))
    if len(tid) != 8:
        raise ValueError(f"terminal ID must be 8 bytes, got {len(tid)}")
    return build_5a(seq, 0x0A, tid + b"\x00\x00" + (b"\x01" if online else b"\x00"))


def build_cmd16_heartbeat_ack(seq: int) -> bytes:
    """CMD 0x16: Heartbeat ACK (DATA=0xE9) in response to P9S CMD 0x04."""
    return build_5a(seq, 0x16, b"\xe9")


def build_cmdfe_discovery(
    coord_id_hex: str,
    *,
    enable: bool = True,
    seq: int = 4,
) -> bytes:
    """CMD 0xFE with host coord_id: toggles RAM *0x200001C6 (0x11=open, 0x10=close).

    Live-verified 2026-11-21: when enabled before/around CMD 0x05(0x01), P9S emits
    CMD 0x09 containing every online RS-485 sub-device's 8-byte terminal ID.
    """
    cid = bytes.fromhex(coord_id_hex.replace(" ", ""))
    if len(cid) != 8:
        raise ValueError(f"coord_id must be 8 bytes, got {len(cid)}")
    code = b"\x11" if enable else b"\x10"
    return build_5a(seq, 0xFE, cid + b"\x00\x00\x00" + code)


def build_cmd10_single_power(
    seq: int,
    tid_hex: str,
    channel: int,
    on: bool,
) -> bytes:
    """CMD 0x10: Single-power ON/OFF for P8C (CH1..8) and P9C (CH1).

    Firmware single_power_rs485_builder (0x08025F50) strictly requires
    DATA[21] == 0xFF (ON) or 0x00 (OFF); 0x01 is rejected!
    """
    tid = bytes.fromhex(tid_hex.replace(" ", ""))
    if len(tid) != 8:
        raise ValueError(f"terminal ID must be 8 bytes, got {len(tid)}")
    if not (1 <= channel <= 8):
        raise ValueError(f"channel must be 1..8, got {channel}")
    state_byte = 0xFF if on else 0x00
    data = (
        b"\x00"
        + tid
        + b"\x00\x00\x00\x00\x10\x11\x00\x00"
        + bytes((channel, 0x00, 0x00, 0xF0, state_byte))
    )
    return build_5a(seq, 0x10, data)


def build_cmd10_ac(
    seq: int,
    tid_hex: str,
    route: int,
    op: int,
    value: int,
) -> bytes:
    """CMD 0x10: P9X-KT Daikin central AC control (family 0x15).

    Firmware frame_5a_parser case 0x15 (0x08013FDA) -> multi_channel_rs485_builder
    (0x08019864, param_2=0x65) adds +0x10 to DATA[20] (`op`) and builds RS-485
    `28 06 00 80 00 01 <route> ...`:
      - op=0x10 (power):       value=0 (OFF) / 1 (ON)
      - op=0x20 (mode):        value=1 (heat) / 2 (cool) / 3 (fan_only) / 4 (auto) / 6 (dry)
      - op=0x30 (fan_speed):   value=0 (auto) / 1..5 (low..high)
      - op=0x40 (target_temp): value=16..32 (integer °C; firmware multiplies by 10)
    """
    tid = bytes.fromhex(tid_hex.replace(" ", ""))
    if len(tid) != 8:
        raise ValueError(f"terminal ID must be 8 bytes, got {len(tid)}")
    if not (1 <= route <= 64):
        raise ValueError(f"AC route must be 1..64, got {route}")
    data = (
        b"\x00"
        + tid
        + b"\x00\x00\x00\x00\x10\x15\x00\x00"
        + bytes((route, 0x00, 0x00, op & 0xFF, value & 0xFF))
    )
    return build_5a(seq, 0x10, data)


def build_cmd10_floor_heat(
    seq: int,
    tid_hex: str,
    route: int,
    op: int,
    value: int,
) -> bytes:
    """CMD 0x10: P9X-DN HaiLin central floor heating control (family 0x16).

    Firmware frame_5a_parser case 0x16 (0x08013FF2) -> multi_channel_rs485_builder
    (0x08019AC4, param_2=0x66) adds -0x70 to DATA[19] (`op`) and passes 2-byte
    big-endian DATA[20..21] (`value`) to RS-485 `29 06 00 81 00 01 <route> ...`:
      - op=0x04 (power, inverted on P9S wire!):
          value=0 (ON  -> RS-485 01 02 02 01) / value=1 (OFF -> RS-485 01 02 02 00)
          Verified via firmware 0x08019864 (L26561), K8pro linkage 0x08019618 (L26283),
          and RX parser 0x0801B054 (L31930) + live HaiLin wall thermostat confirmation.
      - op=0x05 (mode):        value=0..3
      - op=0x06 (target_temp): value=int(round(temp_c * 10)), e.g. 22.5°C -> 225 (0x00E1)
      - op=0x10 (panel_lock):  value=0..2
    """
    tid = bytes.fromhex(tid_hex.replace(" ", ""))
    if len(tid) != 8:
        raise ValueError(f"terminal ID must be 8 bytes, got {len(tid)}")
    if not (1 <= route <= 64):
        raise ValueError(f"floor heat route must be 1..64, got {route}")
    if not (0 <= value <= 0xFFFF):
        raise ValueError(f"floor heat value must be 0..65535, got {value}")
    data = (
        b"\x00"
        + tid
        + b"\x00\x00\x00\x00\x10\x16\x00\x00"
        + bytes((route, 0x00, op & 0xFF, (value >> 8) & 0xFF, value & 0xFF))
    )
    return build_5a(seq, 0x10, data)


def build_cmd10_curtain(
    seq: int,
    tid_hex: str,
    route: int,
    value: int,
    *,
    op: int = CURTAIN_OP_POSITION,
) -> bytes:
    """CMD 0x10: P9X-CL Dooya motorized curtain control (family 0x21).

    Firmware frame_5a_parser bVar1==0x21 (0x08013DE4) -> FUN_08027214 (0x08027214)
    & 0x08009480 (L7310-7320) adds +0x05 to DATA[20] (`op`) and builds RS-485
    `65 06 00 84 00 01 <route> ...`:
      - op=0x10 (position/action, RS-485 03 02 01 <val>):
          value=0..100 (target open %), 0xF2 (open), 0xF1 (stop), 0xF0 (close)
      - op=0x20 (tilt/angle, RS-485 03 02 02 <val>): value=0..100
      - op=0x90 (7-byte route probe, RS-485 65 06 00 84 00 01 <route>): value=0
    """
    tid = bytes.fromhex(tid_hex.replace(" ", ""))
    if len(tid) != 8:
        raise ValueError(f"terminal ID must be 8 bytes, got {len(tid)}")
    if not (1 <= route <= 64):
        raise ValueError(f"curtain route must be 1..64, got {route}")
    data = (
        b"\x00"
        + tid
        + b"\x00\x00\x00\x00\x10\x21\x00\x00"
        + bytes((route, 0x00, 0x00, op & 0xFF, value & 0xFF))
    )
    return build_5a(seq, 0x10, data)


def parse_udp1011_beacon(payload: bytes) -> dict[str, str] | None:
    """Parse P9S 20-byte UDP 1011 discovery broadcast.

    Live-verified capture format:
      61 16 00 0d 01 <ip[4]> <coord_id[8]> <ck> 71 17
    Also accepts ASCII-hex encoded variant if emitted by newer firmware.
    """
    raw = payload
    if len(raw) >= 40 and raw.startswith(b"6116000d01"):
        try:
            raw = bytes.fromhex(raw.decode("ascii").strip())
        except Exception:  # noqa: BLE001
            return None
    if len(raw) == 20 and raw[:5] == b"\x61\x16\x00\x0d\x01" and raw[-2:] == b"\x71\x17":
        ip_str = socket.inet_ntoa(raw[5:9])
        coord_id = raw[9:17].hex().upper()
        return {"ip": ip_str, "coord_id": coord_id}
    return None


@dataclass(frozen=True)
class Frame5A:
    seq: int
    length: int
    cmd: int
    data: bytes
    checksum: int
    raw: bytes


class StreamParser5A:
    """Incremental 5A-A5 stream framer resilient to noise/partial TCP chunks."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def clear(self) -> None:
        self._buf.clear()

    def feed(self, chunk: bytes) -> list[Frame5A]:
        if chunk:
            self._buf.extend(chunk)
        frames: list[Frame5A] = []
        while self._buf:
            idx = self._buf.find(H5)
            if idx < 0:
                if self._buf and self._buf[-1] == 0x5A:
                    del self._buf[:-1]
                else:
                    self._buf.clear()
                break
            if idx > 0:
                del self._buf[:idx]
            if len(self._buf) < 7:
                break
            length = self._buf[3]
            if length == 0 or length >= 0x37:
                del self._buf[:1]
                continue
            total = length + 7
            if len(self._buf) < total:
                break
            raw = bytes(self._buf[:total])
            cmd = raw[4]
            data = raw[5 : 4 + length]
            ck = raw[4 + length]
            if raw[-2:] == T5 and ck == checksum_5a(cmd, data):
                frames.append(Frame5A(raw[2], length, cmd, data, ck, raw))
                del self._buf[:total]
                continue
            del self._buf[:1]
        return frames


@dataclass
class PowerMeterState:
    voltage_v: float | None = None
    current_a: float | None = None
    power_w: float | None = None
    energy_raw: int | None = None
    overcurrent_limit_a: int | None = None
    undervoltage_limit_v: int | None = None
    overvoltage_limit_v: int | None = None
    power_limit_w: int | None = None


@dataclass
class EnvSensorState:
    temp_c: float | None = None
    humidity_pct: float | None = None
    illuminance_lux: int | None = None


@dataclass
class ClimateZoneState:
    online: bool | None = None
    power_on: bool | None = None
    mode: int | None = None
    fan_speed: int | None = None
    target_temp_c: float | None = None
    room_temp_c: float | None = None
    valve_on: bool | None = None
    panel_lock: int | None = None


@dataclass
class CurtainState:
    online: bool | None = None
    position: int | None = None
    tilt: int | None = None
    moving: bool | None = None
    raw_action: int | None = None


@dataclass
class P9SStateStore:
    """In-memory snapshot of all live states decoded from P9S frames."""

    coord_id: str | None = None
    host_tid: str | None = None
    mac: str | None = None
    fw_version: str | None = None
    connected: bool = False
    ready: bool = False
    rx_frame_count: int = 0
    rx_cmd90_count: int = 0
    heartbeat_count: int = 0
    # tid -> {"hw_type": "0x000B", "hw_type_int": 11, "version": "1.7.8", "physical_num": 1}
    bound_terminals: dict[str, dict[str, Any]] = field(default_factory=dict)
    # tid -> DiscoveredTerminal (populated from CMD 0x09 + CMD 0x07 sub5 + CMD 0x90)
    discovered_terminals: dict[str, DiscoveredTerminal] = field(default_factory=dict)
    # (tid, channel) -> bool
    switches: dict[tuple[str, int], bool] = field(default_factory=dict)
    # tid -> PowerMeterState
    power_meters: dict[str, PowerMeterState] = field(default_factory=dict)
    # tid -> EnvSensorState
    env_sensors: dict[str, EnvSensorState] = field(default_factory=dict)
    # (tid, route) -> ClimateZoneState
    ac_zones: dict[tuple[str, int], ClimateZoneState] = field(default_factory=dict)
    floor_zones: dict[tuple[str, int], ClimateZoneState] = field(default_factory=dict)
    # (tid, route) -> CurtainState
    curtains: dict[tuple[str, int], CurtainState] = field(default_factory=dict)

    def _ensure_discovered(self, tid: str) -> DiscoveredTerminal:
        tid_up = tid.upper()
        term = self.discovered_terminals.get(tid_up)
        if term is None:
            term = DiscoveredTerminal(tid=tid_up)
            self.discovered_terminals[tid_up] = term
        return term

    def apply_frame(self, frame: Frame5A) -> list[dict[str, Any]]:
        """Update store from a Frame5A and return structured change events."""
        self.rx_frame_count += 1
        d = frame.data
        events: list[dict[str, Any]] = []

        if frame.cmd == 0x03 and len(d) >= 10:
            self.coord_id = d[:8].hex().upper()
            events.append({"type": "auth", "coord_id": self.coord_id})
            return events

        if frame.cmd == 0x04 and len(d) >= 8:
            self.heartbeat_count += 1
            if not self.coord_id:
                self.coord_id = d[:8].hex().upper()
            events.append({"type": "heartbeat"})
            return events

        if frame.cmd == 0x09 and len(d) >= 18:
            cid = d[:8].hex().upper()
            tid = d[10:18].hex().upper()
            if not self.coord_id:
                self.coord_id = cid
            is_new = tid not in self.discovered_terminals
            self._ensure_discovered(tid)
            events.append({"type": "discovered", "tid": tid, "coord_id": cid, "is_new": is_new})
            return events

        if frame.cmd == 0x07 and len(d) >= 11:
            tid = d[:8].hex().upper()
            subtype = d[9]
            plen = d[10]
            payload = d[11 : 11 + plen]
            if subtype == 1 and len(payload) == 6:
                self.mac = ":".join(f"{b:02X}" for b in payload)
                events.append({"type": "gateway_mac", "mac": self.mac})
            elif subtype == 2 and len(payload) >= 5:
                self.fw_version = f"{payload[2]}.{payload[3]}.{payload[4]}"
                events.append({"type": "gateway_fw", "fw_version": self.fw_version})
            elif subtype == 5 and len(payload) >= 5:
                hw_type = (payload[0] << 8) | payload[1]
                version = f"{payload[2]}.{payload[3]}.{payload[4]}"
                phy = payload[5] if len(payload) >= 6 else 0
                info = {
                    "hw_type": f"0x{hw_type:04X}",
                    "hw_type_int": hw_type,
                    "version": version,
                    "physical_num": phy,
                }
                self.bound_terminals[tid] = info
                term = self._ensure_discovered(tid)
                term.hw_type = hw_type
                term.fw_version = version
                term.physical_num = phy
                if hw_type == HW_TYPE_P9S:
                    self.host_tid = tid
                events.append({"type": "terminal_info", "tid": tid, **info})
            return events

        if frame.cmd != 0x90 or len(d) < 16:
            return events

        self.rx_cmd90_count += 1
        tid = d[:8].hex().upper()
        sub_cmd = d[11]
        family = d[12]
        body = d[13:]
        term = self._ensure_discovered(tid)
        term.families_seen.add(family)
        if len(body) < 3 or body[:2] != b"\x00\x00":
            return events

        route = body[2]
        attr = body[3:]

        # 1. Switch / relay status: family 0x11, sub_cmd 0x11 (immediate ack) or 0x81 (RS-485 poll)
        if sub_cmd in (0x11, 0x81) and family == 0x11 and len(attr) >= 4:
            is_on = attr[3] != 0
            self.switches[(tid, route)] = is_on
            if route not in term.switch_channels:
                term.switch_channels.append(route)
            if route == 1 and is_on:
                term.initial_on = True
            events.append(
                {
                    "type": "switch",
                    "tid": tid,
                    "channel": route,
                    "on": is_on,
                    "source": "immediate_ack" if sub_cmd == 0x11 else "rs485_poll",
                }
            )
            return events

        # 2. P9C electrical telemetry: family 0x39
        if sub_cmd == 0x81 and family == 0x39 and len(attr) >= 5:
            meter = self.power_meters.setdefault(tid, PowerMeterState())
            metric = attr[0]
            val16 = (attr[3] << 8) | attr[4]
            if metric == 0x03:
                meter.voltage_v = round(val16 / 100.0, 2)
                events.append({"type": "power_meter", "tid": tid, "metric": "voltage_v", "value": meter.voltage_v})
            elif metric == 0x04:
                meter.current_a = round(val16 / 100.0, 2)
                events.append({"type": "power_meter", "tid": tid, "metric": "current_a", "value": meter.current_a})
            elif metric == 0x01:
                meter.power_w = round(val16 / 100.0, 2)
                events.append({"type": "power_meter", "tid": tid, "metric": "power_w", "value": meter.power_w})
            elif metric == 0x02:
                meter.energy_raw = (attr[1] << 24) | (attr[2] << 16) | (attr[3] << 8) | attr[4]
                events.append({"type": "power_meter", "tid": tid, "metric": "energy_raw", "value": meter.energy_raw})
            return events

        if sub_cmd == 0x1F and family == 0x39 and len(attr) >= 5:
            meter = self.power_meters.setdefault(tid, PowerMeterState())
            metric = attr[0]
            val16 = (attr[3] << 8) | attr[4]
            if metric == 0xA0:
                meter.overcurrent_limit_a = val16
            elif metric == 0xA1:
                meter.undervoltage_limit_v = val16
            elif metric == 0xA2:
                meter.overvoltage_limit_v = val16
            events.append({"type": "power_meter_cfg", "tid": tid})
            return events

        if sub_cmd == 0x1F and family == 0x91 and len(attr) >= 5 and attr[0] == 0xD2:
            meter = self.power_meters.setdefault(tid, PowerMeterState())
            meter.power_limit_w = (attr[3] << 8) | attr[4]
            events.append({"type": "power_meter_cfg", "tid": tid})
            return events

        # 3. K8pro environmental sensors: family 0x32
        if sub_cmd == 0x81 and family == 0x32 and len(attr) >= 4:
            env = self.env_sensors.setdefault(tid, EnvSensorState())
            if route == 2:
                env.temp_c = round(attr[1] + attr[2] / 100.0, 2)
                events.append({"type": "env_sensor", "tid": tid, "metric": "temp_c", "value": env.temp_c})
            elif route == 3:
                env.humidity_pct = round(attr[1] + attr[2] / 100.0, 2)
                events.append({"type": "env_sensor", "tid": tid, "metric": "humidity_pct", "value": env.humidity_pct})
            elif route == 4:
                env.illuminance_lux = (attr[1] << 8) | attr[2]
                events.append(
                    {"type": "env_sensor", "tid": tid, "metric": "illuminance_lux", "value": env.illuminance_lux}
                )
            return events

        # 4. P9X-KT Daikin AC multi-zone telemetry: family 0x15 (sub_cmd 0x11 ack or 0x81 poll)
        if sub_cmd in (0x11, 0x81) and family == 0x15 and len(attr) >= 4:
            is_new_route = (tid, route) not in self.ac_zones
            zone = self.ac_zones.setdefault((tid, route), ClimateZoneState())
            term = self._ensure_discovered(tid)
            if route not in term.ac_routes:
                term.ac_routes.append(route)
            op, val = attr[2], attr[3]
            if op == 0x01:
                zone.online = val != 0
            elif op == AC_OP_POWER:
                zone.power_on = val != 0
            elif op == AC_OP_MODE:
                zone.mode = val
            elif op == AC_OP_FAN:
                zone.fan_speed = val
            elif op == AC_OP_TARGET_TEMP:
                zone.target_temp_c = float(val)
            elif op == 0x60:
                zone.room_temp_c = float(val)
            else:
                return events
            events.append(
                {"type": "ac_zone", "tid": tid, "route": route, "op": op, "val": val, "is_new": is_new_route}
            )
            return events

        # 5. P9X-DN floor heating telemetry (firmware FUN_0801B054 case 0x81 +
        #    class_key_to_model 0x66 + frame_5a_builder_dispatch 0x0800F344):
        #    family=0x16, attr = [0x00, op, val_hi, val_lo]
        if sub_cmd in (0x11, 0x81) and family == 0x16 and len(attr) >= 4:
            is_new_route = (tid, route) not in self.floor_zones
            zone = self.floor_zones.setdefault((tid, route), ClimateZoneState())
            term = self._ensure_discovered(tid)
            if route not in term.floor_routes:
                term.floor_routes.append(route)
            op = attr[1]
            val16 = (attr[2] << 8) | attr[3]
            if op == FLOOR_OP_POWER:
                # Firmware verified (0x08019864 L26561, 0x08019618 L26283, 0x0801B054 L31930):
                # P9X-DN op=0x04 wire polarity is inverted: 0 <-> RS-485 01 (ON), 1 <-> RS-485 00 (OFF).
                zone.power_on = (val16 & 0xFF) == 0
            elif op == FLOOR_OP_MODE:
                zone.mode = val16 & 0xFF
            elif op == FLOOR_OP_TARGET_TEMP:
                zone.target_temp_c = round(val16 / 10.0, 1) if val16 > 50 else float(val16)
            elif op == FLOOR_OP_ROOM_TEMP:
                zone.room_temp_c = round(val16 / 10.0, 1) if val16 > 50 else float(val16)
            elif op == FLOOR_OP_VALVE:
                zone.valve_on = (val16 & 0xFF) != 0
            elif op == FLOOR_OP_PANEL_LOCK:
                zone.panel_lock = val16 & 0xFF
            else:
                return events
            events.append(
                {
                    "type": "floor_zone",
                    "tid": tid,
                    "route": route,
                    "op": op,
                    "val": val16,
                    "is_new": is_new_route,
                }
            )
            return events

        # 6. P9X-CL Dooya curtain telemetry (firmware func_0x08016790 +
        #    class_key_to_model 0x71 + frame_5a_builder_dispatch 0x0800F344):
        #    family=0x21, attr = [0x00, 0x00, op, val]
        #    Verified 2026-11-22: 0xF2=open, 0xF1=stop/idle, 0xF0=close, 0..100=exact %.
        if sub_cmd in (0x11, 0x81) and family == 0x21 and len(attr) >= 4:
            is_new_route = (tid, route) not in self.curtains
            curtain = self.curtains.setdefault((tid, route), CurtainState())
            term = self._ensure_discovered(tid)
            if route not in term.curtain_routes:
                term.curtain_routes.append(route)
            op, val = attr[2], attr[3]
            if op == CURTAIN_OP_POSITION:
                curtain.raw_action = val
                if val <= 100:
                    curtain.position = val
                    curtain.moving = False
                elif val == CURTAIN_VAL_STOP:
                    curtain.moving = False
                elif val == CURTAIN_VAL_OPEN:
                    if sub_cmd == 0x81:
                        curtain.position = 100
                        curtain.moving = False
                    else:
                        curtain.moving = True
                elif val == CURTAIN_VAL_CLOSE:
                    if sub_cmd == 0x81:
                        curtain.position = 0
                        curtain.moving = False
                    else:
                        curtain.moving = True
            elif op == CURTAIN_OP_TILT:
                curtain.tilt = val
            elif op == 0x01:
                curtain.online = val != 0
            else:
                return events
            events.append(
                {
                    "type": "curtain",
                    "tid": tid,
                    "route": route,
                    "op": op,
                    "val": val,
                    "is_new": is_new_route,
                }
            )
            return events

        return events
