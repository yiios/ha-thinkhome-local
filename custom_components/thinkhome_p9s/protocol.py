"""Pure-Python 5A-A5 universal wire protocol codec & live state store for ThinkHome P9S (v0.5.0).

Zero Home Assistant dependencies — can be imported and tested standalone.
Implements the firmware-verified (0x080137E0 / 0x0800F344 / 0x08007378 / 0x08025F50 /
0x080258D4 / 0x08026D48 / 0x08026B38 / 0x0801B054) and live-verified ThinkHome P9S
TCP 3030 & UDP 1011 protocols across all 12+ device families plus universal raw passthrough.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import socket
from typing import Any

from .const import (
    CURTAIN_VAL_CLOSE,
    CURTAIN_VAL_OPEN,
    CURTAIN_VAL_STOP,
    DiscoveredTerminal,
    FAM_AC,
    FAM_CURTAIN,
    FAM_CURTAIN_GRP,
    FAM_DIMMER,
    FAM_ENV_SENSOR,
    FAM_F1F2,
    FAM_FLOOR_HEAT,
    FAM_FRESH_AIR,
    FAM_KEYPAD_10,
    FAM_KEYPAD_15,
    FAM_METER,
    FAM_MUSIC,
    FAM_PANEL_SYNC,
    FAM_RGBW,
    FAM_SECURITY,
    FAM_SWITCH,
    HW_TYPE_P9S,
    PANEL_ITEM_POWER,
    PANEL_ITEM_TEMP,
    PANEL_ITEM_TIME,
    PANEL_NIGHT_MODE_MAP,
    PANEL_OP_BG_COLOR,
    PANEL_OP_IND_COLOR,
    PANEL_OP_NIGHT_MODE,
    PANEL_OP_SHOW_ITEM,
)

H5 = b"\x5a\xa5"
T5 = b"\x5b\xb5"

# Family 0x12 (Dimmer / CCT / DALI) CMD 0x10 ops
DIM_OP_BRIGHTNESS = 0x00
DIM_OP_CCT = 0xA4
DIM_OP_MODE = 0xA8
DIM_OP_AUX_BRI = 0xAD
DIM_OP_AUX_CCT = 0xAC

# Family 0x15 (P9X-KT central AC) CMD 0x10 wire ops (firmware adds +0x10 -> 0x20..0x60)
AC_OP_POWER = 0x10
AC_OP_MODE = 0x20
AC_OP_FAN = 0x30
AC_OP_TARGET_TEMP = 0x40
AC_OP_WIND_DIR = 0x50
AC_OP_ROOM_TEMP = 0x60

# Family 0x16 (P9X-DN floor heating) CMD 0x10 wire ops (firmware adds -0x70 -> 0x94..0xA0)
FLOOR_OP_POWER = 0x04  # wire inverted: 0=ON, 1=OFF
FLOOR_OP_MODE = 0x05
FLOOR_OP_TARGET_TEMP = 0x06
FLOOR_OP_AUX = 0x07
FLOOR_OP_ROOM_TEMP = 0x08
FLOOR_OP_VALVE = 0x09
FLOOR_OP_PANEL_LOCK = 0x10

# Family 0x17 (P9X-XF central fresh air / ERV) CMD 0x10 wire ops (DATA[19])
FA_OP_POWER = 0x10
FA_OP_MODE = 0x20
FA_OP_FAN = 0x30
FA_OP_BYPASS = 0x31
FA_OP_AUX_HEAT = 0x32
FA_OP_TARGET_HUM = 0x46
FA_OP_PM25 = 0x50
FA_OP_CO2 = 0x58
FA_OP_ROOM_TEMP = 0x60
FA_OP_TARGET_TEMP = 0x66
FA_OP_HUMIDITY = 0x70
FA_OP_FILTER_RESET = 0x74
FA_OP_PANEL_LOCK = 0x90

# Family 0x18 (P9X-YY background music) CMD 0x10 wire ops (DATA[20])
MUS_OP_POWER = 0x10
MUS_OP_SOURCE = 0x20
MUS_OP_VOLUME = 0x30
MUS_OP_TRANSPORT = 0x31  # 1=play, 2=pause, 3=stop, 4=prev, 5=next
MUS_OP_PLAY_MODE = 0x36
MUS_OP_MUTE = 0x38
MUS_OP_PLAY_STATE = 0x50

# Family 0x19 (RGBW color light, FUN_080258d4) CMD 0x10 wire ops (DATA[18])
RGBW_OP_RGB = 0x00         # 3B RGB at DATA[19..21]
RGBW_OP_TWO_BYTE = 0x02    # 2B CCT/value at DATA[20..21] (sel=0x10 verified!)
RGBW_OP_BRIGHTNESS = 0x03  # 1B white/brightness at DATA[21]
RGBW_OP_MODE = 0x20        # 1B mode at DATA[21]
RGBW_OP_CCT = 0xA0         # RX compat

# Family 0x21 / 0x22 (P9X-CL motorized curtains / groups) CMD 0x10 wire ops
CURTAIN_OP_POSITION = 0x10
CURTAIN_OP_TILT = 0x20
CURTAIN_OP_QUERY = 0x90    # 7B RS-485 route status probe (FUN_08027214)
CURTAIN_GRP_OP_POS = 0x10
CURTAIN_GRP_OP_MODE = 0x40
CURTAIN_GRP_OP_CALIB = 0xA0

# Family 0x31 (Security / binary sensors)
SEC_OP_STATE = 0x00
SEC_OP_BATTERY = 0x10
SEC_OP_ARM = 0x20
# Firmware verified (cmd10_e1_handler L12565 + FUN_08026d48):
# Security writes MUST use sel=0x0F (24B DATA, op+0x10 -> 0xB2); sel=0x10 is no-op!
SEC_CFG_OP_B2 = 0xA2

_STATE_SUBCMDS = frozenset({0x11, 0x20, 0x21, 0x81})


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


def _parse_tid(tid_hex: str) -> bytes:
    tid = bytes.fromhex(tid_hex.replace(" ", "").replace(":", "").replace("-", ""))
    if len(tid) != 8:
        raise ValueError(f"terminal ID must be 8 bytes, got {len(tid)}")
    return tid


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
    tid = _parse_tid(tid_hex)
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
    """CMD 0xFE with host coord_id: toggles RAM *0x200001C6 (0x11=open, 0x10=close)."""
    cid = _parse_tid(coord_id_hex)
    code = b"\x11" if enable else b"\x10"
    return build_5a(seq, 0xFE, cid + b"\x00\x00\x00" + code)


def build_cmd08_time_sync(
    seq: int,
    coord_id_hex: str,
    dt: datetime | None = None,
) -> bytes:
    """CMD 0x08 sub 3: Sync wall clock to P9S gateway & broadcast on RS-485 (K8pro clock).

    Firmware verified (frame_5a_parser 0x08013962..0x08013a36 & FUN_08011dec):
      DATA = coord_id[8] + 00 03 08 + year_lo year_hi month day weekday(1..7) hour min sec
      LEN  = 0x14 (19B DATA, 27B total). Safe in active sessions (unlike sub=2).
    """
    cid = _parse_tid(coord_id_hex)
    now = dt if dt is not None else datetime.now()
    if not (1970 <= now.year <= 2099):
        raise ValueError(f"P9S year must be 1970..2099, got {now.year}")
    payload = bytes(
        (
            now.year & 0xFF,
            (now.year >> 8) & 0xFF,
            now.month,
            now.day,
            now.isoweekday(),
            now.hour,
            now.minute,
            now.second,
        )
    )
    return build_5a(seq, 0x08, cid + b"\x00\x03\x08" + payload)


def decode_p9s_datetime(payload: bytes) -> dict[str, int] | None:
    """Decode P9S 8-byte datetime payload from CMD 0x07 sub 3."""
    if len(payload) < 8:
        return None
    year = payload[0] | (payload[1] << 8)
    return {
        "year": year,
        "month": payload[2],
        "day": payload[3],
        "weekday": payload[4],
        "hour": payload[5],
        "minute": payload[6],
        "second": payload[7],
    }


def panel_rgb_8to7(r: int, g: int, b: int) -> tuple[int, int, int]:
    """Scale UI 8-bit RGB (0..255) to K8pro hardware 7-bit PWM (0..127)."""
    return (
        max(0, min(127, int(round(max(0, min(255, int(r))) * 127 / 255)))),
        max(0, min(127, int(round(max(0, min(255, int(g))) * 127 / 255)))),
        max(0, min(127, int(round(max(0, min(255, int(b))) * 127 / 255)))),
    )


def panel_rgb_7to8(r7: int, g7: int, b7: int) -> tuple[int, int, int]:
    """Scale K8pro hardware 7-bit PWM (0..127) to UI 8-bit RGB (0..255)."""
    return (
        max(0, min(255, int(round(max(0, min(127, int(r7))) * 255 / 127)))),
        max(0, min(255, int(round(max(0, min(127, int(g7))) * 255 / 127)))),
        max(0, min(255, int(round(max(0, min(127, int(b7))) * 255 / 127)))),
    )


def build_cmd10_panel_cfg(
    seq: int,
    target_tid_hex: str,
    wire_op: int,
    payload12: bytes,
) -> bytes:
    """CMD 0x10 sel=0x0F fam=0x62 (31-byte DATA, LEN=0x20): K8pro panel display rule write.

    Firmware & live-verified (frame_5a_parser L20222 + FUN_0800adf4):
      DATA = 00 + target_tid[8] + 00 00 00 00 + 0F 62 00 00 01 + wire_op + payload12[12]
    """
    if len(payload12) != 12:
        raise ValueError(f"panel cfg payload must be 12 bytes, got {len(payload12)}")
    tid = _parse_tid(target_tid_hex)
    data = (
        b"\x00"
        + tid
        + b"\x00\x00\x00\x00\x0f\x62\x00\x00\x01"
        + bytes((wire_op & 0xFF,))
        + bytes(payload12)
    )
    return build_5a(seq, 0x10, data)


def build_cmd10_panel_show_item(
    seq: int,
    tid_hex: str,
    item: int,
    enabled: bool,
) -> bytes:
    """CMD 0x10 sel=0x0F fam=0x62 op=0xA1: Toggle per-K8pro screen item (1=Power, 3=Temp, 4=Time)."""
    if item not in (PANEL_ITEM_POWER, PANEL_ITEM_TEMP, PANEL_ITEM_TIME):
        raise ValueError(f"unsupported K8pro show item: {item} (expected 1, 3, or 4)")
    payload = bytes((0x01 if enabled else 0x02, item)) + b"\x00" * 10
    return build_cmd10_panel_cfg(seq, tid_hex, PANEL_OP_SHOW_ITEM, payload)


def build_cmd10_panel_night_mode(
    seq: int,
    coord_id_hex: str,
    mode: int,
) -> bytes:
    """CMD 0x10 sel=0x0F fam=0x62 op=0xA3: Global panel night/indicator display rule (0/1/2/4)."""
    if mode not in PANEL_NIGHT_MODE_MAP:
        raise ValueError(f"unsupported K8pro night mode: {mode} (expected 0, 1, 2, or 4)")
    payload = bytes((0x00, mode)) + b"\x00" * 10
    return build_cmd10_panel_cfg(seq, coord_id_hex, PANEL_OP_NIGHT_MODE, payload)


def build_cmd10_panel_color(
    seq: int,
    coord_id_hex: str,
    wire_op: int,
    r: int,
    g: int,
    b: int,
    *,
    is_7bit: bool = False,
) -> bytes:
    """CMD 0x10 sel=0x0F fam=0x62 op=0xA4 (backlight) / 0xA5 (indicator): Global panel RGB color."""
    if wire_op not in (PANEL_OP_BG_COLOR, PANEL_OP_IND_COLOR):
        raise ValueError(f"panel color wire_op must be 0xA4 or 0xA5, got 0x{wire_op:02X}")
    if is_7bit:
        r7 = max(0, min(127, int(r)))
        g7 = max(0, min(127, int(g)))
        b7 = max(0, min(127, int(b)))
    else:
        r7, g7, b7 = panel_rgb_8to7(r, g, b)
    payload = bytes((0x00, r7, g7, b7)) + b"\x00" * 8
    return build_cmd10_panel_cfg(seq, coord_id_hex, wire_op, payload)


def build_cmd10_raw(
    seq: int,
    tid_hex: str,
    sel: int,
    family: int,
    route: int,
    d18: int = 0,
    d19: int = 0,
    d20: int = 0,
    d21: int = 0,
) -> bytes:
    """Universal 22-byte DATA CMD 0x10 builder for any P9S family/selector."""
    tid = _parse_tid(tid_hex)
    data = (
        b"\x00"
        + tid
        + b"\x00\x00\x00\x00"
        + bytes((sel & 0xFF, family & 0xFF, 0x00, 0x00, route & 0xFF, d18 & 0xFF, d19 & 0xFF, d20 & 0xFF, d21 & 0xFF))
    )
    return build_5a(seq, 0x10, data)


def build_cmd10_single_power(
    seq: int,
    tid_hex: str,
    channel: int,
    on: bool,
) -> bytes:
    """CMD 0x10: Single-power ON/OFF for P8C/P9C/relay modules (family 0x11, CH 1..64)."""
    if not (1 <= channel <= 64):
        raise ValueError(f"channel must be 1..64, got {channel}")
    return build_cmd10_raw(seq, tid_hex, 0x10, FAM_SWITCH, channel, 0, 0, 0xF0, 0xFF if on else 0x00)


def build_cmd10_dimmer(
    seq: int,
    tid_hex: str,
    channel: int,
    op: int,
    value: int,
) -> bytes:
    """CMD 0x10: Dimmer / CCT / DALI control (family 0x12, CH 1..64)."""
    if not (1 <= channel <= 64):
        raise ValueError(f"dimmer channel must be 1..64, got {channel}")
    if op in (DIM_OP_CCT, DIM_OP_AUX_CCT):
        tid = _parse_tid(tid_hex)
        data = (
            b"\x00"
            + tid
            + b"\x00\x00\x00\x00\x10\x12\x00\x00"
            + bytes((channel, 0x00, 0x00, op & 0xFF, (value >> 8) & 0xFF, value & 0xFF))
        )
        return build_5a(seq, 0x10, data)
    return build_cmd10_raw(seq, tid_hex, 0x10, FAM_DIMMER, channel, 0, 0, op, value)


def build_cmd10_ac(
    seq: int,
    tid_hex: str,
    route: int,
    op: int,
    value: int,
) -> bytes:
    """CMD 0x10: P9X-KT central AC / VRF control (family 0x15)."""
    if not (1 <= route <= 64):
        raise ValueError(f"AC route must be 1..64, got {route}")
    return build_cmd10_raw(seq, tid_hex, 0x10, FAM_AC, route, 0, 0, op, value)


def build_cmd10_floor_heat(
    seq: int,
    tid_hex: str,
    route: int,
    op: int,
    value: int,
) -> bytes:
    """CMD 0x10: P9X-DN central floor heating control (family 0x16, op=0x04 wire-inverted)."""
    if not (1 <= route <= 64):
        raise ValueError(f"floor heat route must be 1..64, got {route}")
    if not (0 <= value <= 0xFFFF):
        raise ValueError(f"floor heat value must be 0..65535, got {value}")
    return build_cmd10_raw(
        seq, tid_hex, 0x10, FAM_FLOOR_HEAT, route, 0, op, (value >> 8) & 0xFF, value & 0xFF
    )


def build_cmd10_fresh_air(
    seq: int,
    tid_hex: str,
    route: int,
    op: int,
    value: int,
) -> bytes:
    """CMD 0x10: P9X-XF central fresh air / ERV control (family 0x17)."""
    if not (1 <= route <= 64):
        raise ValueError(f"fresh air route must be 1..64, got {route}")
    return build_cmd10_raw(seq, tid_hex, 0x10, FAM_FRESH_AIR, route, 0, op, 0, value)


def build_cmd10_music(
    seq: int,
    tid_hex: str,
    route: int,
    op: int,
    value: int,
) -> bytes:
    """CMD 0x10: P9X-YY multi-zone background music control (family 0x18)."""
    if not (1 <= route <= 64):
        raise ValueError(f"music route must be 1..64, got {route}")
    return build_cmd10_raw(seq, tid_hex, 0x10, FAM_MUSIC, route, 0, 0, op, value)


def build_cmd10_rgbw(
    seq: int,
    tid_hex: str,
    route: int,
    op: int,
    b0: int = 0,
    b1: int = 0,
    b2: int = 0,
) -> bytes:
    """CMD 0x10: RGBW color light control (family 0x19, FUN_080258d4).

    - op=0x00: 3B RGB at DATA[19..21] = (r, g, b)
    - op=0x02: 2B CCT/value at DATA[20..21] = (0, hi, lo)
    - op=0x03: 1B brightness at DATA[21] = (0, 0, bri)
    - op=0x20: 1B mode at DATA[21] = (0, 0, mode)
    """
    if not (1 <= route <= 64):
        raise ValueError(f"RGBW route must be 1..64, got {route}")
    return build_cmd10_raw(seq, tid_hex, 0x10, FAM_RGBW, route, op, b0, b1, b2)


def build_cmd10_f1_lock(seq: int, tid_hex: str, *, unlock: bool) -> bytes:
    """CMD 0x10: Smart door lock control via sel=0x0F, family=0x91, d18=0xD1."""
    return build_cmd10_raw(seq, tid_hex, 0x0F, FAM_F1F2, 1, 0xD1, 0, 0, 1 if unlock else 0)


def build_cmd10_curtain(
    seq: int,
    tid_hex: str,
    route: int,
    value: int,
    *,
    op: int = CURTAIN_OP_POSITION,
) -> bytes:
    """CMD 0x10: P9X-CL motorized curtain / blind control (family 0x21)."""
    if not (1 <= route <= 64):
        raise ValueError(f"curtain route must be 1..64, got {route}")
    return build_cmd10_raw(seq, tid_hex, 0x10, FAM_CURTAIN, route, 0, 0, op, value)


def build_cmd10_curtain_group(
    seq: int,
    tid_hex: str,
    route: int,
    op: int,
    value: int,
) -> bytes:
    """CMD 0x10: Curtain/window group variant (family 0x22, FUN_080187d0)."""
    if not (1 <= route <= 64):
        raise ValueError(f"curtain group route must be 1..64, got {route}")
    return build_cmd10_raw(seq, tid_hex, 0x10, FAM_CURTAIN_GRP, route, 0, 0, op, value)


def build_cmd10_security_cfg(
    seq: int,
    tid_hex: str,
    zone: int,
    op: int = SEC_CFG_OP_B2,
    val16: int = 1,
) -> bytes:
    """CMD 0x10: Security config/arm write (family 0x31, sel=0x0F, 24-byte DATA, FUN_08026d48).

    Firmware verified: sel=0x10 is a no-op in cmd10_generic_handler (L12258);
    real writes MUST use sel=0x0F with 24-byte DATA (DATA[21]=op, DATA[22..23]=u16BE).
    """
    if not (1 <= zone <= 64):
        raise ValueError(f"security zone must be 1..64, got {zone}")
    tid = _parse_tid(tid_hex)
    data = (
        b"\x00"
        + tid
        + b"\x00\x00\x00\x00\x0f\x31\x00\x00"
        + bytes((zone, 0x00, 0x00, 0x00, op & 0xFF, (val16 >> 8) & 0xFF, val16 & 0xFF))
    )
    return build_5a(seq, 0x10, data)


def build_cmd10_keypad_scene(
    seq: int,
    tid_hex: str,
    family: int,
    channel: int,
    op: int = 0x01,
    param: int = 0x00,
) -> bytes:
    """CMD 0x10: 10ch/15ch keypad/scene trigger (family 0x41/0x51, FUN_08026b38).

    Firmware verified (frame_5a_parser L20356 & L20386): DATA[20]=param, DATA[21]=op (0x01|0x02).
    """
    if family not in (FAM_KEYPAD_10, FAM_KEYPAD_15):
        raise ValueError(f"keypad scene family must be 0x41 or 0x51, got 0x{family:02X}")
    if not (1 <= channel <= 64):
        raise ValueError(f"keypad channel must be 1..64, got {channel}")
    return build_cmd10_raw(seq, tid_hex, 0x10, family, channel, 0, 0, param, op)


def build_cmd10_query(
    seq: int,
    tid_hex: str,
    family: int,
    route: int = 1,
    op: int = 0,
) -> bytes:
    """CMD 0x10: Active read-only status query for silent slaves.

    - 0x21 curtain: sel=0x10, op=0x90 (7-byte RS-485 probe)
    - 0x22 curtain group: sel=0x20, d20=op
    - 0x39 meter / 0x62 panel sync: sel=0x20, d18=op
    """
    if not (1 <= route <= 64):
        raise ValueError(f"query route must be 1..64, got {route}")
    if family == FAM_CURTAIN:
        return build_cmd10_curtain(seq, tid_hex, route, 0, op=CURTAIN_OP_QUERY)
    if family == FAM_CURTAIN_GRP:
        return build_cmd10_raw(seq, tid_hex, 0x20, family, route, 0, 0, op, 0)
    if family in (FAM_METER, FAM_PANEL_SYNC):
        return build_cmd10_raw(seq, tid_hex, 0x20, family, route, op, 0, 0, 0)
    raise ValueError(f"active query not supported for family 0x{family:02X}")


def decode_music_track_title(attr: bytes) -> str | None:
    """Decode variable-length 0x18 song title frame (frame_5a_builder_dispatch L14494)."""
    if len(attr) < 5 or attr[1] == 0x00 or attr[2] == 0x35:
        return None
    tlen = min(attr[3], len(attr) - 4)
    if tlen <= 0:
        return None
    raw = attr[4 : 4 + tlen].rstrip(b"\x00")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def parse_udp1011_beacon(payload: bytes) -> dict[str, str] | None:
    """Parse P9S 20-byte UDP 1011 discovery broadcast."""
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
    power_factor: float | None = None
    temp_c: float | None = None
    freq_hz: float | None = None
    overcurrent_limit_a: int | None = None
    undervoltage_limit_v: int | None = None
    overvoltage_limit_v: int | None = None
    power_limit_w: int | None = None


@dataclass
class EnvSensorState:
    temp_c: float | None = None
    humidity_pct: float | None = None
    illuminance_lux: int | None = None
    pm25: int | None = None
    co2: int | None = None
    voc: int | None = None
    hcho: int | None = None
    pm10: int | None = None


@dataclass
class DimmerState:
    on: bool | None = None
    brightness: int | None = None  # 0..100
    cct_kelvin: int | None = None  # 2700..6500
    mode: int | None = None


@dataclass
class RGBWState:
    on: bool | None = None
    r: int = 255
    g: int = 255
    b: int = 255
    brightness: int | None = None  # 0..100
    cct_kelvin: int | None = None
    mode: int | None = None


@dataclass
class ClimateZoneState:
    online: bool | None = None
    power_on: bool | None = None
    mode: int | None = None
    fan_speed: int | None = None
    wind_dir: int | None = None
    target_temp_c: float | None = None
    room_temp_c: float | None = None
    valve_on: bool | None = None
    panel_lock: int | None = None


@dataclass
class FreshAirState:
    online: bool | None = None
    power_on: bool | None = None
    mode: int | None = None
    fan_speed: int | None = None
    bypass: int | None = None
    aux_heat: bool | None = None
    target_temp_c: float | None = None
    target_hum: int | None = None
    pm25: int | None = None
    co2: int | None = None
    room_temp_c: float | None = None
    humidity_pct: int | None = None
    panel_lock: int | None = None


@dataclass
class MusicZoneState:
    power_on: bool | None = None
    playing: bool | None = None
    muted: bool | None = None
    volume: int | None = None  # 0..100
    source: int | None = None
    play_mode: int | None = None
    track_title: str | None = None


@dataclass
class CurtainState:
    online: bool | None = None
    position: int | None = None
    tilt: int | None = None
    moving: bool | None = None
    raw_action: int | None = None


@dataclass
class SecurityZoneState:
    triggered: bool | None = None
    armed: bool | None = None
    battery_pct: int | None = None


@dataclass
class F1LockState:
    locked: bool = True


@dataclass
class PanelDisplayState:
    """Per-K8pro screen alternating display flags (CMD 0x90 sub=0x1F fam=0x62 op=0xA1)."""

    show_power: bool | None = None
    show_temp: bool | None = None
    show_time: bool | None = None


@dataclass
class PanelGlobalConfig:
    """Global K8pro wall-panel display & lighting rules (ops 0xA3 / 0xA4 / 0xA5)."""

    night_mode: int | None = None
    bg_rgb: tuple[int, int, int] | None = None
    bg_rgb7: tuple[int, int, int] | None = None
    ind_rgb: tuple[int, int, int] | None = None
    ind_rgb7: tuple[int, int, int] | None = None


@dataclass
class RawDeviceState:
    family: int
    route: int
    last_attr: bytes = b""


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
    gateway_time: dict[str, int] | None = None
    last_time_sync_iso: str | None = None
    time_sync_count: int = 0
    bound_terminals: dict[str, dict[str, Any]] = field(default_factory=dict)
    discovered_terminals: dict[str, DiscoveredTerminal] = field(default_factory=dict)
    switches: dict[tuple[str, int], bool] = field(default_factory=dict)
    dimmers: dict[tuple[str, int], DimmerState] = field(default_factory=dict)
    rgbws: dict[tuple[str, int], RGBWState] = field(default_factory=dict)
    power_meters: dict[str, PowerMeterState] = field(default_factory=dict)
    env_sensors: dict[str, EnvSensorState] = field(default_factory=dict)
    panel_displays: dict[str, PanelDisplayState] = field(default_factory=dict)
    panel_global: PanelGlobalConfig = field(default_factory=PanelGlobalConfig)
    ac_zones: dict[tuple[str, int], ClimateZoneState] = field(default_factory=dict)
    floor_zones: dict[tuple[str, int], ClimateZoneState] = field(default_factory=dict)
    fresh_airs: dict[tuple[str, int], FreshAirState] = field(default_factory=dict)
    music_zones: dict[tuple[str, int], MusicZoneState] = field(default_factory=dict)
    curtains: dict[tuple[str, int], CurtainState] = field(default_factory=dict)
    security_zones: dict[tuple[str, int], SecurityZoneState] = field(default_factory=dict)
    f1_locks: dict[tuple[str, int], F1LockState] = field(default_factory=dict)
    raw_devices: dict[tuple[str, int, int], RawDeviceState] = field(default_factory=dict)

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
            elif subtype == 3 and len(payload) >= 8:
                dt_info = decode_p9s_datetime(payload)
                self.gateway_time = dt_info
                events.append({"type": "time_request", "tid": tid, "time": dt_info})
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

        # 1. Switch / relay status: family 0x11
        if sub_cmd in _STATE_SUBCMDS and family == FAM_SWITCH and len(attr) >= 4:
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

        # 2. Dimmer / CCT / DALI light: family 0x12
        if sub_cmd in _STATE_SUBCMDS and family == FAM_DIMMER and len(attr) >= 4:
            is_new = (tid, route) not in self.dimmers
            dm = self.dimmers.setdefault((tid, route), DimmerState())
            if route not in term.dimmer_channels:
                term.dimmer_channels.append(route)
            op = attr[2]
            val = attr[3]
            if op in (DIM_OP_BRIGHTNESS, 0x01, 0x10, DIM_OP_AUX_BRI):
                if val == 0xFF:
                    dm.on = True
                    if not dm.brightness:
                        dm.brightness = 100
                else:
                    lv = min(100, val)
                    dm.brightness = lv
                    dm.on = lv > 0
            elif op in (DIM_OP_CCT, DIM_OP_AUX_CCT, 0xA0) and len(attr) >= 5:
                val = (attr[3] << 8) | attr[4]
                dm.cct_kelvin = val
            elif op == DIM_OP_MODE:
                dm.mode = val
            else:
                dm.on = val != 0
            events.append({"type": "dimmer", "tid": tid, "route": route, "op": op, "val": val, "is_new": is_new})
            return events

        # 3. Electrical telemetry & thresholds: family 0x39 + 0x1F 0x91 D2
        if sub_cmd in _STATE_SUBCMDS and family == FAM_METER and len(attr) >= 5:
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
            elif metric == 0x05:
                meter.power_factor = round(val16 / 100.0, 2)
                events.append({"type": "power_meter", "tid": tid, "metric": "power_factor", "value": meter.power_factor})
            elif metric == 0x06:
                t = round(val16 / 100.0, 2)
                if attr[1] == 0x01:
                    t = -t
                meter.temp_c = t
                events.append({"type": "power_meter", "tid": tid, "metric": "temp_c", "value": meter.temp_c})
            elif metric == 0x08:
                meter.freq_hz = round(val16 / 100.0, 2)
                events.append({"type": "power_meter", "tid": tid, "metric": "freq_hz", "value": meter.freq_hz})
            return events

        if sub_cmd == 0x1F and family == FAM_METER and len(attr) >= 5:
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

        if sub_cmd == 0x1F and family == FAM_F1F2 and len(attr) >= 5 and attr[0] == 0xD2:
            meter = self.power_meters.setdefault(tid, PowerMeterState())
            meter.power_limit_w = (attr[3] << 8) | attr[4]
            events.append({"type": "power_meter_cfg", "tid": tid})
            return events

        # 4. Multi-metric environmental sensors (K8pro / Air Quality): family 0x32
        if sub_cmd in _STATE_SUBCMDS and family == FAM_ENV_SENSOR and len(attr) >= 4:
            env = self.env_sensors.setdefault(tid, EnvSensorState())
            dec = round(attr[1] + attr[2] / 100.0, 2)
            dec100 = attr[1] * 100 + attr[2]
            if route == 2:
                if attr[0] & 0x01:
                    dec = -dec
                env.temp_c = dec
                events.append({"type": "env_sensor", "tid": tid, "metric": "temp_c", "value": env.temp_c})
            elif route == 3:
                env.humidity_pct = dec
                events.append({"type": "env_sensor", "tid": tid, "metric": "humidity_pct", "value": env.humidity_pct})
            elif route == 4:
                # Firmware frame_5a_builder_dispatch L14441-14459 (LAB_0800f86a):
                # route 4 (lux) packs attr[1] = val // 100, attr[2] = val % 100.
                env.illuminance_lux = dec100
                events.append({"type": "env_sensor", "tid": tid, "metric": "illuminance_lux", "value": env.illuminance_lux})
            elif route == 5:
                env.pm25 = dec100
                events.append({"type": "env_sensor", "tid": tid, "metric": "pm25", "value": env.pm25})
            elif route == 6:
                env.co2 = dec100
                events.append({"type": "env_sensor", "tid": tid, "metric": "co2", "value": env.co2})
            elif route == 7:
                env.voc = attr[1] if (attr[2] == 0 and attr[1] > 0) else dec100
                events.append({"type": "env_sensor", "tid": tid, "metric": "voc", "value": env.voc})
            elif route == 8:
                env.hcho = dec100
                events.append({"type": "env_sensor", "tid": tid, "metric": "hcho", "value": env.hcho})
            elif route == 9:
                env.pm10 = dec100
                events.append({"type": "env_sensor", "tid": tid, "metric": "pm10", "value": env.pm10})
            return events

        # 5. Central AC / VRF: family 0x15
        if sub_cmd in _STATE_SUBCMDS and family == FAM_AC and len(attr) >= 4:
            is_new_route = (tid, route) not in self.ac_zones
            zone = self.ac_zones.setdefault((tid, route), ClimateZoneState())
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
            elif op == AC_OP_WIND_DIR:
                zone.wind_dir = val
            elif op == AC_OP_ROOM_TEMP:
                zone.room_temp_c = float(val)
            else:
                return events
            events.append({"type": "ac_zone", "tid": tid, "route": route, "op": op, "val": val, "is_new": is_new_route})
            return events

        # 6. Central floor heating: family 0x16 (op=0x04 wire polarity inverted: 0=ON, 1=OFF)
        if sub_cmd in _STATE_SUBCMDS and family == FAM_FLOOR_HEAT and len(attr) >= 4:
            is_new_route = (tid, route) not in self.floor_zones
            zone = self.floor_zones.setdefault((tid, route), ClimateZoneState())
            if route not in term.floor_routes:
                term.floor_routes.append(route)
            op = attr[1]
            val16 = (attr[2] << 8) | attr[3]
            if op == FLOOR_OP_POWER:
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
                {"type": "floor_zone", "tid": tid, "route": route, "op": op, "val": val16, "is_new": is_new_route}
            )
            return events

        # 7. Central fresh air / ERV: family 0x17
        if sub_cmd in _STATE_SUBCMDS and family == FAM_FRESH_AIR and len(attr) >= 4:
            is_new = (tid, route) not in self.fresh_airs
            fa = self.fresh_airs.setdefault((tid, route), FreshAirState())
            if route not in term.fresh_air_routes:
                term.fresh_air_routes.append(route)
            op = attr[1]
            val16 = (attr[2] << 8) | attr[3]
            val8 = val16 & 0xFF
            if op == 0x01:
                fa.online = val8 != 0
            elif op == FA_OP_POWER:
                fa.power_on = val8 != 0
            elif op == FA_OP_MODE:
                fa.mode = val8
            elif op == FA_OP_FAN:
                fa.fan_speed = val8
            elif op == FA_OP_BYPASS:
                fa.bypass = val8
            elif op == FA_OP_AUX_HEAT:
                fa.aux_heat = val8 != 0
            elif op == FA_OP_TARGET_HUM:
                fa.target_hum = val8
            elif op == FA_OP_TARGET_TEMP:
                fa.target_temp_c = round(val16 / 10.0, 1) if val16 > 50 else float(val16)
            elif op == FA_OP_PM25:
                fa.pm25 = val16
            elif op == FA_OP_CO2:
                fa.co2 = val16
            elif op == FA_OP_ROOM_TEMP:
                fa.room_temp_c = round(val16 / 10.0, 1) if val16 > 50 else float(val16)
            elif op == FA_OP_HUMIDITY:
                fa.humidity_pct = val8
            elif op == FA_OP_PANEL_LOCK:
                fa.panel_lock = val8
            else:
                return events
            events.append({"type": "fresh_air", "tid": tid, "route": route, "op": op, "val": val16, "is_new": is_new})
            return events

        # 8. Background music: family 0x18 (scalar + variable-length track title L14494)
        if sub_cmd in _STATE_SUBCMDS and family == FAM_MUSIC and len(attr) >= 4:
            is_new = (tid, route) not in self.music_zones
            mu = self.music_zones.setdefault((tid, route), MusicZoneState())
            if route not in term.music_routes:
                term.music_routes.append(route)
            title = decode_music_track_title(attr)
            if title is not None:
                mu.track_title = title
                op, val = attr[2], len(title)
            else:
                op, val = attr[2], attr[3]
                if op == MUS_OP_POWER:
                    mu.power_on = val != 0
                elif op == MUS_OP_SOURCE:
                    mu.source = val
                elif op == MUS_OP_VOLUME:
                    mu.volume = min(100, val)
                elif op == MUS_OP_PLAY_MODE:
                    mu.play_mode = val
                elif op == MUS_OP_MUTE:
                    mu.muted = val != 0
                elif op in (MUS_OP_PLAY_STATE, MUS_OP_TRANSPORT):
                    mu.playing = val == 1
            events.append({"type": "music", "tid": tid, "route": route, "op": op, "val": val, "is_new": is_new})
            return events

        # 9. RGBW color light: family 0x19 (FUN_080258d4 + frame_5a_builder_dispatch L14558)
        if sub_cmd in _STATE_SUBCMDS and family == FAM_RGBW and len(attr) >= 4:
            is_new = (tid, route) not in self.rgbws
            rg = self.rgbws.setdefault((tid, route), RGBWState())
            if route not in term.rgbw_routes:
                term.rgbw_routes.append(route)
            op = attr[0]
            val = attr[3]
            if op == RGBW_OP_RGB:
                rg.r, rg.g, rg.b = attr[1], attr[2], attr[3]
                rg.on = (rg.r > 0 or rg.g > 0 or rg.b > 0 or bool(rg.brightness))
            elif op in (RGBW_OP_TWO_BYTE, RGBW_OP_CCT):
                val = (attr[2] << 8) | attr[3]
                rg.cct_kelvin = val
            elif op == RGBW_OP_BRIGHTNESS:
                rg.brightness = 100 if val == 0xFF else min(100, val)
                rg.on = rg.brightness > 0
            elif op == RGBW_OP_MODE:
                rg.mode = val
            events.append({"type": "rgbw", "tid": tid, "route": route, "op": op, "val": val, "is_new": is_new})
            return events

        # 10. Motorized curtains / blinds: family 0x21 & 0x22
        if sub_cmd in _STATE_SUBCMDS and family in (FAM_CURTAIN, FAM_CURTAIN_GRP) and len(attr) >= 4:
            is_new_route = (tid, route) not in self.curtains
            curtain = self.curtains.setdefault((tid, route), CurtainState())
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
            events.append({"type": "curtain", "tid": tid, "route": route, "op": op, "val": val, "is_new": is_new_route})
            return events

        # 11. Security / binary sensor zones: family 0x31
        if sub_cmd in _STATE_SUBCMDS and family == FAM_SECURITY and len(attr) >= 4:
            is_new = (tid, route) not in self.security_zones
            sec = self.security_zones.setdefault((tid, route), SecurityZoneState())
            if route not in term.security_zones:
                term.security_zones.append(route)
            op, val = attr[2], attr[3]
            if op == SEC_OP_ARM:
                sec.armed = val != 0
            elif op == SEC_OP_BATTERY:
                sec.battery_pct = min(100, val)
            else:
                sec.triggered = val != 0
            events.append({"type": "security", "tid": tid, "route": route, "op": op, "val": val, "is_new": is_new})
            return events

        # 11b. K8pro panel display & lighting configuration echo: sub_cmd=0x1F, family=0x62
        if sub_cmd == 0x1F and family == FAM_PANEL_SYNC and len(attr) >= 5:
            op = attr[0]
            if op == PANEL_OP_SHOW_ITEM:
                enabled = attr[1] != 0x02
                item = attr[2]
                pd = self.panel_displays.setdefault(tid, PanelDisplayState())
                if item == PANEL_ITEM_POWER:
                    pd.show_power = enabled
                elif item == PANEL_ITEM_TEMP:
                    pd.show_temp = enabled
                elif item == PANEL_ITEM_TIME:
                    pd.show_time = enabled
                else:
                    return events
                events.append(
                    {
                        "type": "panel_display",
                        "tid": tid,
                        "route": item,
                        "op": op,
                        "item": item,
                        "enabled": enabled,
                        "val": 1 if enabled else 0,
                    }
                )
                return events
            if op == PANEL_OP_NIGHT_MODE:
                mode = attr[2]
                if mode in PANEL_NIGHT_MODE_MAP:
                    self.panel_global.night_mode = mode
                    events.append(
                        {
                            "type": "panel_global",
                            "tid": tid,
                            "route": 1,
                            "op": op,
                            "night_mode": mode,
                            "val": mode,
                        }
                    )
                return events
            if op in (PANEL_OP_BG_COLOR, PANEL_OP_IND_COLOR):
                r7, g7, b7 = attr[2], attr[3], attr[4]
                rgb8 = panel_rgb_7to8(r7, g7, b7)
                if op == PANEL_OP_BG_COLOR:
                    self.panel_global.bg_rgb7 = (r7, g7, b7)
                    self.panel_global.bg_rgb = rgb8
                else:
                    self.panel_global.ind_rgb7 = (r7, g7, b7)
                    self.panel_global.ind_rgb = rgb8
                events.append(
                    {
                        "type": "panel_global",
                        "tid": tid,
                        "route": 1,
                        "op": op,
                        "rgb": rgb8,
                        "rgb7": (r7, g7, b7),
                        "val": (r7 << 16) | (g7 << 8) | b7,
                    }
                )
                return events
            return events

        # 12. Universal raw fallback for any other family (0x41/0x51/0x62/0x71/future)
        if sub_cmd in _STATE_SUBCMDS:
            raw_dev = self.raw_devices.setdefault((tid, family, route), RawDeviceState(family=family, route=route))
            raw_dev.last_attr = bytes(attr)
            events.append(
                {"type": "raw", "tid": tid, "family": family, "route": route, "attr_hex": attr.hex().upper()}
            )
            return events

        return events
