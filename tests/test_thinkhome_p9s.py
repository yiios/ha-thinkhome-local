"""Automated unit & offline E2E test suite for ThinkHome P9S Local (v0.4.3).

Runs with pure Python standard library (unittest) — no Home Assistant installation
and no TCP port binding required (uses socket.socketpair for sandbox-friendly E2E).
All gateway IDs, terminal IDs, MACs, and IPs in this test suite are synthetic fixtures.
"""
from __future__ import annotations

import ast
import asyncio
from enum import Enum
import importlib
from pathlib import Path
import socket
import struct
import sys
import types
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMP_DIR = REPO_ROOT / "custom_components" / "thinkhome_p9s"

sys.path.insert(0, str(REPO_ROOT))


def _install_ha_stubs() -> None:
    """Install minimal Home Assistant stub modules for offline test execution."""
    if "homeassistant" in sys.modules:
        return

    def mkmod(name: str) -> types.ModuleType:
        m = types.ModuleType(name)
        sys.modules[name] = m
        return m

    mkmod("homeassistant")
    ha_const = mkmod("homeassistant.const")
    ha_const.ATTR_TEMPERATURE = "temperature"
    ha_const.CONF_HOST = "host"
    ha_const.CONF_PORT = "port"
    ha_const.EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
    ha_const.LIGHT_LUX = "lx"
    ha_const.PERCENTAGE = "%"

    class _Unit(str, Enum):
        CELSIUS = "°C"
        VOLT = "V"
        AMPERE = "A"
        WATT = "W"

    ha_const.UnitOfTemperature = _Unit
    ha_const.UnitOfElectricPotential = _Unit
    ha_const.UnitOfElectricCurrent = _Unit
    ha_const.UnitOfPower = _Unit

    ha_exc = mkmod("homeassistant.exceptions")

    class HomeAssistantError(Exception):
        pass

    ha_exc.HomeAssistantError = HomeAssistantError

    ha_core = mkmod("homeassistant.core")
    ha_core.HomeAssistant = object
    ha_core.Event = object
    ha_core.callback = lambda fn: fn

    ha_ce = mkmod("homeassistant.config_entries")
    ha_ce.ConfigEntry = object
    ha_ce.ConfigFlowResult = dict

    class ConfigFlow:
        def __init_subclass__(cls, **kwargs):
            pass

        async def async_set_unique_id(self, unique_id: str) -> None:
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(self, updates=None) -> None:
            self._updates = updates

        def async_show_menu(self, *, step_id: str, menu_options: list[str]) -> dict:
            return {"type": "menu", "step_id": step_id, "menu_options": menu_options}

        def async_show_form(self, *, step_id: str, data_schema=None, errors=None) -> dict:
            return {"type": "form", "step_id": step_id, "errors": errors or {}}

        def async_create_entry(
            self, *, title: str, data: dict, options: dict | None = None
        ) -> dict:
            return {"type": "create_entry", "title": title, "data": data, "options": options or {}}

        def async_abort(self, *, reason: str) -> dict:
            return {"type": "abort", "reason": reason}

    class OptionsFlow:
        def async_show_form(self, *, step_id: str, data_schema=None, errors=None) -> dict:
            return {"type": "form", "step_id": step_id, "errors": errors or {}}

        def async_create_entry(self, *, title: str, data: dict) -> dict:
            return {"type": "create_entry", "title": title, "data": data}

    ha_ce.ConfigFlow = ConfigFlow
    ha_ce.OptionsFlow = OptionsFlow

    mkmod("homeassistant.helpers")
    ha_dr = mkmod("homeassistant.helpers.device_registry")
    ha_dr.DeviceInfo = dict

    ha_er = mkmod("homeassistant.helpers.entity_registry")
    ha_er.async_get = lambda hass: None
    ha_er.async_entries_for_config_entry = lambda reg, entry_id: []

    ha_ent = mkmod("homeassistant.helpers.entity")

    class EntityCategory(str, Enum):
        DIAGNOSTIC = "diagnostic"

    class Entity:
        async def async_added_to_hass(self) -> None:
            pass

        def async_write_ha_state(self) -> None:
            pass

    ha_ent.EntityCategory = EntityCategory
    ha_ent.Entity = Entity

    ha_ep = mkmod("homeassistant.helpers.entity_platform")
    ha_ep.AddEntitiesCallback = object

    ha_rs = mkmod("homeassistant.helpers.restore_state")

    class RestoreEntity(Entity):
        async def async_get_last_state(self):
            return None

    ha_rs.RestoreEntity = RestoreEntity

    mkmod("homeassistant.components")
    ha_light = mkmod("homeassistant.components.light")

    class ColorMode(str, Enum):
        ONOFF = "onoff"

    class LightEntity(Entity):
        pass

    ha_light.ColorMode = ColorMode
    ha_light.LightEntity = LightEntity

    ha_sw = mkmod("homeassistant.components.switch")

    class SwitchEntity(Entity):
        pass

    ha_sw.SwitchEntity = SwitchEntity

    ha_bs = mkmod("homeassistant.components.binary_sensor")

    class BinarySensorDeviceClass(str, Enum):
        CONNECTIVITY = "connectivity"

    class BinarySensorEntity(Entity):
        pass

    ha_bs.BinarySensorDeviceClass = BinarySensorDeviceClass
    ha_bs.BinarySensorEntity = BinarySensorEntity

    ha_sens = mkmod("homeassistant.components.sensor")

    class SensorDeviceClass(str, Enum):
        TEMPERATURE = "temperature"
        HUMIDITY = "humidity"
        ILLUMINANCE = "illuminance"
        VOLTAGE = "voltage"
        CURRENT = "current"
        POWER = "power"

    class SensorStateClass(str, Enum):
        MEASUREMENT = "measurement"
        TOTAL_INCREASING = "total_increasing"

    class SensorEntity(Entity):
        pass

    ha_sens.SensorDeviceClass = SensorDeviceClass
    ha_sens.SensorStateClass = SensorStateClass
    ha_sens.SensorEntity = SensorEntity

    ha_clim = mkmod("homeassistant.components.climate")

    class ClimateEntityFeature(int):
        TARGET_TEMPERATURE = 1
        FAN_MODE = 8
        TURN_OFF = 128
        TURN_ON = 256

    class HVACMode(str, Enum):
        OFF = "off"
        HEAT = "heat"
        COOL = "cool"
        FAN_ONLY = "fan_only"
        AUTO = "auto"
        DRY = "dry"

    class ClimateEntity(Entity):
        pass

    ha_clim.ClimateEntityFeature = ClimateEntityFeature
    ha_clim.HVACMode = HVACMode
    ha_clim.ClimateEntity = ClimateEntity

    ha_cov = mkmod("homeassistant.components.cover")
    ha_cov.ATTR_POSITION = "position"

    class CoverDeviceClass(str, Enum):
        CURTAIN = "curtain"

    class CoverEntityFeature(int):
        OPEN = 1
        CLOSE = 2
        SET_POSITION = 4
        STOP = 8

    class CoverEntity(Entity):
        pass

    ha_cov.CoverDeviceClass = CoverDeviceClass
    ha_cov.CoverEntityFeature = CoverEntityFeature
    ha_cov.CoverEntity = CoverEntity

    if "voluptuous" not in sys.modules:
        vol = mkmod("voluptuous")
        vol.Schema = lambda d: d
        vol.Required = lambda k, default=None: k
        vol.Optional = lambda k, default=None: k
        vol.In = lambda choices: choices
        vol.All = lambda *a: a
        vol.Coerce = lambda t: t
        vol.Range = lambda **kw: kw


_install_ha_stubs()

from custom_components.thinkhome_p9s.client import P9SClient  # noqa: E402
from custom_components.thinkhome_p9s.const import (  # noqa: E402
    CONF_COORD_ID,
    CONF_READ_ONLY,
    CURTAIN_VAL_CLOSE,
    CURTAIN_VAL_OPEN,
    CURTAIN_VAL_STOP,
    HW_TYPE_K8PRO,
    HW_TYPE_P8C,
    HW_TYPE_P9C,
    HW_TYPE_P9S,
    HW_TYPE_P9X_CL,
    HW_TYPE_P9X_DN,
    HW_TYPE_P9X_KT,
)
from custom_components.thinkhome_p9s.discovery import (  # noqa: E402
    async_find_gateway_by_coord_id,
)
from custom_components.thinkhome_p9s.protocol import (  # noqa: E402
    AC_OP_POWER,
    AC_OP_TARGET_TEMP,
    CURTAIN_OP_POSITION,
    FLOOR_OP_POWER,
    FLOOR_OP_TARGET_TEMP,
    P9SStateStore,
    StreamParser5A,
    build_5a,
    build_cmd02_challenge,
    build_cmd05_login_ok,
    build_cmd0a_bind,
    build_cmd10_ac,
    build_cmd10_curtain,
    build_cmd10_floor_heat,
    build_cmd10_single_power,
    build_cmd16_heartbeat_ack,
    build_cmdfe_discovery,
    parse_udp1011_beacon,
)


class InMemoryMockP9S:
    """In-process socketpair mock emulating a ThinkHome P9S gateway."""

    def __init__(
        self,
        *,
        coord_id: str,
        mac_hex: str = "AABBCCDDEEFF",
        devices: list[tuple[str, int, tuple[int, int, int], int, bool]],
        initial_ac_routes: list[int] | None = None,
    ) -> None:
        self.coord_id = coord_id.upper()
        self.mac_hex = mac_hex
        self.devices = list(devices)
        self.initial_ac_routes = initial_ac_routes or [2]
        self.logged_in = False
        self.discovery_flag = False
        self.discovery_closed_cleanly = False
        self.present: set[str] = set()
        self.hb_acks_received = 0
        self.cmd10_received: list[tuple[str, int, int]] = []
        self.connections_accepted = 0
        self._writers: list[asyncio.StreamWriter] = []
        self._tasks: list[asyncio.Task[None]] = []

    async def connect(
        self, _host: str, _port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        c_sock, s_sock = socket.socketpair()
        c_sock.setblocking(False)
        s_sock.setblocking(False)
        c_reader, c_writer = await asyncio.open_connection(sock=c_sock)
        s_reader, s_writer = await asyncio.open_connection(sock=s_sock)
        self._tasks.append(asyncio.create_task(self._handle(s_reader, s_writer)))
        return c_reader, c_writer

    async def stop(self) -> None:
        for w in list(self._writers):
            w.close()
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._writers.clear()

    async def drop_all_clients(self) -> None:
        for w in list(self._writers):
            w.close()
            try:
                await w.wait_closed()
            except Exception:
                pass
        self._writers.clear()

    async def push_ac_zone_report(self, tid: str, route: int, room_temp: int) -> None:
        payload = (
            bytes.fromhex(tid)
            + bytes.fromhex("FFFE0181150000")
            + bytes((route, 0x00, 0x00, 0x60, room_temp))
        )
        frame = build_5a(0, 0x90, payload)
        for w in list(self._writers):
            if not w.is_closing():
                w.write(frame)
                await w.drain()

    async def push_late_discovered_device(
        self, tid: str, hw_type: int, ver: tuple[int, int, int], phy: int, init_on: bool = False
    ) -> None:
        """Simulate a new RS-485 sub-device appearing dynamically mid-session."""
        self.devices.append((tid, hw_type, ver, phy, init_on))
        frame = build_5a(0, 0x09, bytes.fromhex(self.coord_id + "0000" + tid))
        for w in list(self._writers):
            if not w.is_closing():
                w.write(frame)
                await w.drain()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections_accepted += 1
        self._writers.append(writer)
        parser = StreamParser5A()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                for frame in parser.feed(chunk):
                    if frame.cmd == 0x02:
                        writer.write(build_5a(0, 0x03, bytes.fromhex(self.coord_id + "0275")))
                    elif frame.cmd == 0xFE and len(frame.data) >= 12:
                        if frame.data[:8].hex().upper() == self.coord_id and frame.data[10] == 0x00:
                            if frame.data[11] == 0x11:
                                self.discovery_flag = True
                            elif frame.data[11] == 0x10:
                                self.discovery_flag = False
                                self.discovery_closed_cleanly = True
                    elif frame.cmd == 0x05 and frame.data == b"\x01":
                        self.logged_in = True
                        self.present.clear()
                        writer.write(build_5a(0, 0xFE, bytes.fromhex(self.coord_id + "0000001F")))
                        writer.write(build_5a(0, 0x07, bytes.fromhex(self.coord_id + "000106" + self.mac_hex)))
                        writer.write(build_5a(0, 0x07, bytes.fromhex(self.coord_id + "0002050038011d01")))
                        host_dev = next((d for d in self.devices if d[1] == HW_TYPE_P9S), self.devices[0])
                        writer.write(build_5a(0, 0x09, bytes.fromhex(self.coord_id + "0000" + host_dev[0])))
                        if self.discovery_flag:
                            for dev in self.devices:
                                if dev[0] == host_dev[0]:
                                    continue
                                writer.write(build_5a(0, 0x09, bytes.fromhex(self.coord_id + "0000" + dev[0])))
                    elif frame.cmd == 0x0A and len(frame.data) == 11:
                        tid = frame.data[:8].hex().upper()
                        dev = next((d for d in self.devices if d[0] == tid), None)
                        if dev is not None:
                            if frame.data[10] == 1:
                                self.present.add(tid)
                            _, hw, ver, phy, init_on = dev
                            writer.write(build_5a(0, 0xFE, bytes.fromhex(tid + "0000001F")))
                            sub5 = struct.pack(">HBBBB", hw, ver[0], ver[1], ver[2], phy)
                            writer.write(build_5a(0, 0x07, bytes.fromhex(tid + "000506") + sub5))
                            if hw == HW_TYPE_P9C:
                                st_b = 0xFF if init_on else 0x00
                                writer.write(
                                    build_5a(
                                        0,
                                        0x90,
                                        bytes.fromhex(tid + "FFFE018111000001000000") + bytes((st_b,)),
                                    )
                                )
                                writer.write(
                                    build_5a(0, 0x90, bytes.fromhex(tid + "FFFE0181390000010320005654"))
                                )
                                pwr = "0106" if init_on else "0000"
                                writer.write(
                                    build_5a(0, 0x90, bytes.fromhex(tid + "FFFE018139000001012000" + pwr))
                                )
                            elif hw == HW_TYPE_K8PRO:
                                writer.write(build_5a(0, 0x90, bytes.fromhex(tid + "FFFE01813200000200151E00")))
                                writer.write(build_5a(0, 0x90, bytes.fromhex(tid + "FFFE01813200000300320A00")))
                                writer.write(build_5a(0, 0x90, bytes.fromhex(tid + "FFFE01813200000400002A00")))
                            elif hw == HW_TYPE_P9X_KT:
                                for rt in self.initial_ac_routes:
                                    writer.write(
                                        build_5a(
                                            0,
                                            0x90,
                                            bytes.fromhex(tid + "FFFE0181150000")
                                            + bytes((rt, 0x00, 0x00, 0x60, 20 + rt)),
                                        )
                                    )
                    elif frame.cmd == 0x16 and frame.data == b"\xe9":
                        self.hb_acks_received += 1
                    elif frame.cmd == 0x10 and len(frame.data) == 22:
                        tid = frame.data[1:9].hex().upper()
                        fam = frame.data[14]
                        ch = frame.data[17]
                        st = frame.data[21]
                        if self.logged_in and tid in self.present:
                            if fam == 0x11 and st in (0x00, 0xFF):
                                self.cmd10_received.append((tid, ch, st))
                                payload = (
                                    bytes.fromhex(tid)
                                    + bytes.fromhex("FFFE0111110000")
                                    + bytes((ch, 0, 0, 0, st))
                                )
                                writer.write(build_5a(0, 0x90, payload))
                            elif fam == 0x15:
                                op = frame.data[20]
                                self.cmd10_received.append((tid, ch, (op << 8) | st))
                                payload = (
                                    bytes.fromhex(tid)
                                    + bytes.fromhex("FFFE0181150000")
                                    + bytes((ch, 0, 0, op, st))
                                )
                                writer.write(build_5a(0, 0x90, payload))
                            elif fam == 0x16:
                                op = frame.data[19]
                                hi, lo = frame.data[20], frame.data[21]
                                self.cmd10_received.append((tid, ch, (op << 16) | (hi << 8) | lo))
                                payload = (
                                    bytes.fromhex(tid)
                                    + bytes.fromhex("FFFE0181160000")
                                    + bytes((ch, 0, op, hi, lo))
                                )
                                writer.write(build_5a(0, 0x90, payload))
                            elif fam == 0x21:
                                op = frame.data[20]
                                self.cmd10_received.append((tid, ch, (op << 8) | st))
                                payload = (
                                    bytes.fromhex(tid)
                                    + bytes.fromhex("FFFE0111210000")
                                    + bytes((ch, 0, 0, op, st))
                                )
                                writer.write(build_5a(0, 0x90, payload))
                    await writer.drain()
        except Exception:
            pass
        finally:
            if writer in self._writers:
                self._writers.remove(writer)
            writer.close()


class TestProtocolCodecs(unittest.TestCase):
    """Verify protocol framing, checksums, UDP beacon, and multi-device codecs."""

    def test_core_modules_have_no_ha_dependency(self) -> None:
        for fname in ("const.py", "protocol.py", "discovery.py", "client.py"):
            src = (COMP_DIR / fname).read_text(encoding="utf-8")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("homeassistant"))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith("homeassistant"))

    def test_core_5a_frame_codecs(self) -> None:
        parser = StreamParser5A()
        p8c = "081BE101AAAA0001"
        cid = "001AC10499998888"

        self.assertEqual(build_cmd02_challenge(seq=1).hex(), "5aa5010702010203040506e85bb5")
        self.assertEqual(build_cmd05_login_ok(seq=2).hex(), "5aa502020501f95bb5")
        self.assertEqual(build_cmd16_heartbeat_ack(seq=8).hex(), "5aa5080216e9005bb5")

        f_bind = parser.feed(build_cmd0a_bind(p8c, seq=4))[0]
        self.assertEqual(f_bind.cmd, 0x0A)
        self.assertEqual(f_bind.data[:8].hex().upper(), p8c)
        self.assertEqual(f_bind.data[8:], b"\x00\x00\x01")

        f_fe_on = parser.feed(build_cmdfe_discovery(cid, enable=True, seq=2))[0]
        self.assertEqual(f_fe_on.cmd, 0xFE)
        self.assertEqual(f_fe_on.data, bytes.fromhex(cid + "00000011"))

        f_fe_off = parser.feed(build_cmdfe_discovery(cid, enable=False, seq=15))[0]
        self.assertEqual(f_fe_off.cmd, 0xFE)
        self.assertEqual(f_fe_off.data, bytes.fromhex(cid + "00000010"))

        f_on = parser.feed(build_cmd10_single_power(6, p8c, 3, True))[0]
        self.assertEqual(f_on.cmd, 0x10)
        self.assertEqual(f_on.length, 0x17)
        self.assertEqual(f_on.data[1:9].hex().upper(), p8c)
        self.assertEqual(f_on.data[13:15], b"\x10\x11")
        self.assertEqual(f_on.data[17:22], bytes((3, 0, 0, 0xF0, 0xFF)))

        f_off = parser.feed(build_cmd10_single_power(12, p8c, 3, False))[0]
        self.assertEqual(f_off.data[17:22], bytes((3, 0, 0, 0xF0, 0x00)))

    def test_ac_floor_curtain_codecs(self) -> None:
        parser = StreamParser5A()
        store = P9SStateStore()

        # 1. P9X-KT AC CMD 0x10 (family 0x15, DATA[20]=op, DATA[21]=val)
        ac_tid = "162BE40DDDDD0001"
        f_ac_pwr = parser.feed(build_cmd10_ac(1, ac_tid, 2, AC_OP_POWER, 1))[0]
        self.assertEqual(f_ac_pwr.cmd, 0x10)
        self.assertEqual(f_ac_pwr.length, 0x17)
        self.assertEqual(f_ac_pwr.data[13:15], b"\x10\x15")
        self.assertEqual(f_ac_pwr.data[17:22], bytes((2, 0, 0, 0x10, 1)))

        f_ac_tmp = parser.feed(build_cmd10_ac(2, ac_tid, 2, AC_OP_TARGET_TEMP, 26))[0]
        self.assertEqual(f_ac_tmp.data[17:22], bytes((2, 0, 0, 0x40, 26)))

        # 2. P9X-DN Floor Heat CMD 0x10 (family 0x16, op=0x04 inverted wire polarity: 0=ON, 1=OFF)
        dn_tid = "162BE504EEEE0001"
        f_dn_pwr = parser.feed(build_cmd10_floor_heat(3, dn_tid, 1, FLOOR_OP_POWER, 0))[0]
        self.assertEqual(f_dn_pwr.data[13:15], b"\x10\x16")
        self.assertEqual(f_dn_pwr.data[17:22], bytes((1, 0, 0x04, 0x00, 0x00)))

        f_dn_tmp = parser.feed(build_cmd10_floor_heat(4, dn_tid, 1, FLOOR_OP_TARGET_TEMP, 225))[0]
        self.assertEqual(f_dn_tmp.data[17:22], bytes((1, 0, 0x06, 0x00, 0xE1)))

        for raw_attr in (
            bytes((1, 0x00, 0x04, 0x00, 0x00)),  # power ON (wire 0 -> RS-485 01)
            bytes((1, 0x00, 0x06, 0x00, 0xE1)),  # target 22.5°C
            bytes((1, 0x00, 0x08, 0x00, 0xD2)),  # room 21.0°C
            bytes((1, 0x00, 0x09, 0x00, 0x01)),  # valve ON
            bytes((1, 0x00, 0x10, 0x00, 0x02)),  # panel_lock 2
        ):
            frame = parser.feed(
                build_5a(0, 0x90, bytes.fromhex(dn_tid + "FFFE0181160000") + raw_attr)
            )[0]
            store.apply_frame(frame)
        dn_zone = store.floor_zones[(dn_tid, 1)]
        self.assertIs(dn_zone.power_on, True)
        self.assertAlmostEqual(dn_zone.target_temp_c, 22.5)
        self.assertAlmostEqual(dn_zone.room_temp_c, 21.0)
        self.assertIs(dn_zone.valve_on, True)
        self.assertEqual(dn_zone.panel_lock, 2)

        f_dn_off = parser.feed(
            build_5a(
                0,
                0x90,
                bytes.fromhex(dn_tid + "FFFE0181160000") + bytes((1, 0x00, 0x04, 0x00, 0x01)),
            )
        )[0]
        store.apply_frame(f_dn_off)
        self.assertIs(dn_zone.power_on, False)

        # 3. P9X-CL Curtain CMD 0x10 & CMD 0x90 (family 0x21, 0xF2=open, 0xF1=stop, 0xF0=close)
        cl_tid = "161BEA02FFFF0001"
        f_cl_open = parser.feed(build_cmd10_curtain(5, cl_tid, 1, CURTAIN_VAL_OPEN))[0]
        self.assertEqual(f_cl_open.data[13:15], b"\x10\x21")
        self.assertEqual(f_cl_open.data[17:22], bytes((1, 0, 0, CURTAIN_OP_POSITION, 0xF2)))

        f_cl_pos = parser.feed(build_cmd10_curtain(6, cl_tid, 2, 50))[0]
        self.assertEqual(f_cl_pos.data[17:22], bytes((2, 0, 0, CURTAIN_OP_POSITION, 50)))

        frame_closed = parser.feed(
            build_5a(0, 0x90, bytes.fromhex(cl_tid + "FFFE0181210000") + bytes((1, 0, 0, 0x10, 0xF0)))
        )[0]
        store.apply_frame(frame_closed)
        self.assertEqual(store.curtains[(cl_tid, 1)].position, 0)
        self.assertIs(store.curtains[(cl_tid, 1)].moving, False)

        frame_opening = parser.feed(
            build_5a(0, 0x90, bytes.fromhex(cl_tid + "FFFE0111210000") + bytes((1, 0, 0, 0x10, 0xF2)))
        )[0]
        store.apply_frame(frame_opening)
        self.assertIs(store.curtains[(cl_tid, 1)].moving, True)

        frame_stopped = parser.feed(
            build_5a(0, 0x90, bytes.fromhex(cl_tid + "FFFE0181210000") + bytes((1, 0, 0, 0x10, 0xF1)))
        )[0]
        store.apply_frame(frame_stopped)
        self.assertIs(store.curtains[(cl_tid, 1)].moving, False)

        for raw_attr in (
            bytes((1, 0x00, 0x00, 0x10, 75)),
            bytes((1, 0x00, 0x00, 0x20, 30)),
        ):
            frame = parser.feed(
                build_5a(0, 0x90, bytes.fromhex(cl_tid + "FFFE0181210000") + raw_attr)
            )[0]
            store.apply_frame(frame)
        cur = store.curtains[(cl_tid, 1)]
        self.assertEqual(cur.position, 75)
        self.assertIs(cur.moving, False)
        self.assertEqual(cur.tilt, 30)

    def test_udp1011_beacon_parser(self) -> None:
        raw = bytes.fromhex("6116000d01c0a80132001ac104999988889b7117")
        parsed = parse_udp1011_beacon(raw)
        self.assertEqual(parsed, {"ip": "192.168.1.50", "coord_id": "001AC10499998888"})
        self.assertEqual(parse_udp1011_beacon(raw.hex().encode("ascii")), parsed)
        self.assertIsNone(parse_udp1011_beacon(b"noise"))


class TestPureLiveDynamicDiscoveryAndControl(unittest.IsolatedAsyncioTestCase):
    """End-to-end test: zero snapshotted devices, all entities hot-added live from P9S."""

    async def asyncSetUp(self) -> None:
        self.gateway_coord = "001AC10499998888"
        self.tid_p9s = "001AE10499998888"
        self.tid_p8c_a = "081BE101AAAA0001"
        self.tid_p9c_on = "011BE102BBBB0005"
        self.tid_p9c_off = "011BE102BBBB0006"
        self.tid_k8 = "101BE203CCCC0001"
        self.tid_ac = "162BE40DDDDD0001"
        self.tid_dn = "162BE504EEEE0001"
        self.tid_cl = "161BEA02FFFF0001"

        self.mock = InMemoryMockP9S(
            coord_id=self.gateway_coord,
            devices=[
                (self.tid_p9s, HW_TYPE_P9S, (1, 27, 42), 0, False),
                (self.tid_p8c_a, HW_TYPE_P8C, (1, 7, 8), 1, False),
                (self.tid_p9c_on, HW_TYPE_P9C, (1, 9, 48), 5, True),
                (self.tid_p9c_off, HW_TYPE_P9C, (1, 9, 48), 6, False),
                (self.tid_k8, HW_TYPE_K8PRO, (1, 3, 4), 1, False),
                (self.tid_ac, HW_TYPE_P9X_KT, (2, 13, 11), 1, False),
                (self.tid_dn, HW_TYPE_P9X_DN, (1, 0, 13), 1, False),
                (self.tid_cl, HW_TYPE_P9X_CL, (1, 0, 19), 1, False),
            ],
            initial_ac_routes=[2, 3],
        )

    async def asyncTearDown(self) -> None:
        await self.mock.stop()

    async def test_live_hot_add_all_platforms_and_default_writable(self) -> None:
        pkg = importlib.import_module("custom_components.thinkhome_p9s")
        light_mod = importlib.import_module("custom_components.thinkhome_p9s.light")
        switch_mod = importlib.import_module("custom_components.thinkhome_p9s.switch")
        sensor_mod = importlib.import_module("custom_components.thinkhome_p9s.sensor")
        bs_mod = importlib.import_module("custom_components.thinkhome_p9s.binary_sensor")
        clim_mod = importlib.import_module("custom_components.thinkhome_p9s.climate")
        cov_mod = importlib.import_module("custom_components.thinkhome_p9s.cover")
        ha_exc = sys.modules["homeassistant.exceptions"].HomeAssistantError
        hvac_mode_cls = sys.modules["homeassistant.components.climate"].HVACMode

        client = P9SClient(
            "192.168.1.50",
            3030,
            expected_coord_id=self.gateway_coord,
            post_login_wait=0.1,
            bind_interval=0.02,
            discovery_window=0.25,
            reconnect_delays=(0.05, 0.1),
            read_timeout=10.0,
            connection_factory=self.mock.connect,
        )
        runtime = pkg.ThinkHomeRuntime(client=client, coord_id=self.gateway_coord, read_only=False)

        lights_added: list = []
        switches_added: list = []
        sensors_added: list = []
        climates_added: list = []
        covers_added: list = []

        lm = light_mod.DynamicLightManager(runtime, lights_added.extend)
        sm = switch_mod.DynamicSwitchManager(runtime, switches_added.extend)
        sensm = sensor_mod.DynamicSensorManager(runtime, sensors_added.extend)
        cm = clim_mod.DynamicClimateManager(runtime, climates_added.extend)
        covm = cov_mod.DynamicCoverManager(runtime, covers_added.extend)
        sensors_added.extend(sensm.build_gateway_sensors())

        unsubs = [
            client.add_listener(lm.sync_live_entities),
            client.add_listener(sm.sync_live_entities),
            client.add_listener(sensm.sync_live_entities),
            client.add_listener(cm.sync_live_entities),
            client.add_listener(covm.sync_live_entities),
        ]

        await client.start()
        try:
            await client.wait_ready(timeout=5.0)
            await asyncio.sleep(0.35)

            self.assertEqual(len(client.state.discovered_terminals), 8)
            self.assertEqual(len(self.mock.present), 8)
            self.assertTrue(self.mock.discovery_closed_cleanly)

            self.assertEqual(len(lights_added), 8)
            self.assertEqual(len(switches_added), 2)
            self.assertEqual(len(sensors_added), 14)
            self.assertEqual(len(climates_added), 6)
            self.assertEqual(len(covers_added), 2)

            light_ch3 = next(e for e in lights_added if e._tid == self.tid_p8c_a and e._channel == 3)
            await light_ch3.async_turn_on()
            self.assertIs(light_ch3.is_on, True)

            sw_by_tid = {e._tid: e for e in switches_added}
            await sw_by_tid[self.tid_p9c_off].async_turn_on()
            self.assertIs(sw_by_tid[self.tid_p9c_off].is_on, True)
            await sw_by_tid[self.tid_p9c_on].async_turn_off()
            self.assertIs(sw_by_tid[self.tid_p9c_on].is_on, False)
            self.assertAlmostEqual(
                sw_by_tid[self.tid_p9c_on].extra_state_attributes["voltage_v"], 221.0
            )

            ac_z2 = next(e for e in climates_added if e._tid == self.tid_ac and e._route == 2)
            await ac_z2.async_set_hvac_mode(hvac_mode_cls.COOL)
            self.assertEqual(ac_z2.hvac_mode, hvac_mode_cls.COOL)
            await ac_z2.async_set_temperature(temperature=25.0)
            self.assertAlmostEqual(ac_z2.native_target_temperature, 25.0)
            await ac_z2.async_set_fan_mode("high")
            self.assertEqual(ac_z2.fan_mode, "high")
            await ac_z2.async_set_hvac_mode(hvac_mode_cls.OFF)
            self.assertEqual(ac_z2.hvac_mode, hvac_mode_cls.OFF)

            dn_z1 = next(e for e in climates_added if e._tid == self.tid_dn and e._route == 1)
            await dn_z1.async_set_hvac_mode(hvac_mode_cls.HEAT)
            self.assertEqual(dn_z1.hvac_mode, hvac_mode_cls.HEAT)
            await dn_z1.async_set_temperature(temperature=22.5)
            self.assertAlmostEqual(dn_z1.native_target_temperature, 22.5)
            await dn_z1.async_set_hvac_mode(hvac_mode_cls.OFF)
            self.assertEqual(dn_z1.hvac_mode, hvac_mode_cls.OFF)

            cur_1 = next(e for e in covers_added if e._tid == self.tid_cl and e._route == 1)
            await cur_1.async_open_cover()
            await asyncio.sleep(0.05)
            self.assertIs(cur_1.is_opening, True)
            await cur_1.async_set_cover_position(position=60)
            await asyncio.sleep(0.05)
            self.assertEqual(cur_1.current_cover_position, 60)
            self.assertIs(cur_1.is_closed, False)
            await cur_1.async_stop_cover()
            await cur_1.async_close_cover()
            await asyncio.sleep(0.05)
            self.assertIs(cur_1.is_closing, True)

            tid_p8c_new = "081BE101AAAA0002"
            await self.mock.push_late_discovered_device(tid_p8c_new, HW_TYPE_P8C, (1, 7, 8), 2)
            await self.mock.push_ac_zone_report(self.tid_ac, 4, 23)
            await asyncio.sleep(0.1)
            self.assertEqual(len(lights_added), 16)
            self.assertEqual(len(climates_added), 7)
            new_light = next(e for e in lights_added if e._tid == tid_p8c_new and e._channel == 1)
            await new_light.async_turn_on()
            self.assertIs(new_light.is_on, True)

            runtime.read_only = True
            with self.assertRaises(ha_exc):
                await light_ch3.async_turn_off()
            with self.assertRaises(ha_exc):
                await sw_by_tid[self.tid_p9c_off].async_turn_off()
            with self.assertRaises(ha_exc):
                await ac_z2.async_set_temperature(temperature=24.0)
            with self.assertRaises(ha_exc):
                await dn_z1.async_set_hvac_mode(hvac_mode_cls.HEAT)
            with self.assertRaises(ha_exc):
                await cur_1.async_open_cover()

            gw = bs_mod.ThinkHomeGatewayConnectivity(runtime)
            self.assertTrue(gw.is_on)
            self.assertEqual(gw.extra_state_attributes["discovered_terminals"], 9)
        finally:
            for u in unsubs:
                u()
            await client.stop()

    async def test_instant_config_flow_stores_no_locked_device_list(self) -> None:
        cf_mod = importlib.import_module("custom_components.thinkhome_p9s.config_flow")
        flow = cf_mod.ThinkHomeP9SConfigFlow()
        menu = await flow.async_step_user()
        self.assertEqual(menu["type"], "menu")
        self.assertEqual(menu["menu_options"], ["scan_lan", "manual"])

        orig_probe = cf_mod.async_probe_p9s

        async def _fake_probe(host: str, port: int = 3030, timeout: float = 10.0):
            return await orig_probe(host, port, timeout=2.0, connection_factory=self.mock.connect)

        cf_mod.async_probe_p9s = _fake_probe
        try:
            res = await flow.async_step_manual({"host": "192.168.1.50", "port": 3030})
            self.assertEqual(res["type"], "create_entry")
            self.assertEqual(set(res["data"].keys()), {"host", "port", CONF_COORD_ID})
            self.assertEqual(res["data"][CONF_COORD_ID], self.gateway_coord)
            self.assertFalse(res["options"][CONF_READ_ONLY])
        finally:
            cf_mod.async_probe_p9s = orig_probe

    async def test_dhcp_ip_change_and_ip_collision_self_healing(self) -> None:
        """Verify automatic IP migration by coord_id when DHCP changes P9S IP."""
        decoy_mock = InMemoryMockP9S(
            coord_id="001AC104DEADBEEF",
            devices=[("001AE104DEADBEEF", HW_TYPE_P9S, (1, 27, 42), 0, False)],
        )
        lan_table: dict[str, InMemoryMockP9S] = {
            "192.168.1.50": self.mock,
            "192.168.1.120": decoy_mock,
        }

        async def lan_connect(host: str, port: int):
            target = lan_table.get(host)
            if target is None:
                raise ConnectionRefusedError(f"No host at {host}:{port}")
            return await target.connect(host, port)

        async def fast_rediscover(coord_id: str, prefix: str | None, port: int):
            return await async_find_gateway_by_coord_id(
                coord_id,
                subnet_prefix=prefix,
                port=port,
                rounds=1,
                round_interval=0.05,
                connect_timeout=0.3,
                listen_udp1011=False,
                connection_factory=lan_connect,
            )

        migrated_hosts: list[str] = []
        client = P9SClient(
            "192.168.1.50",
            3030,
            expected_coord_id=self.gateway_coord,
            on_host_changed=migrated_hosts.append,
            post_login_wait=0.05,
            bind_interval=0.02,
            discovery_window=0.2,
            reconnect_delays=(0.03, 0.03),
            rediscover_after_failures=2,
            rediscover_cooldown=0.0,
            connection_factory=lan_connect,
            rediscover_fn=fast_rediscover,
        )
        await client.start()
        try:
            await client.wait_ready(timeout=5.0)
            self.assertEqual(client.host, "192.168.1.50")

            # Scenario 1: DHCP moves P9S from .50 -> .188
            del lan_table["192.168.1.50"]
            lan_table["192.168.1.188"] = self.mock
            await self.mock.drop_all_clients()
            await asyncio.sleep(0.05)

            await client.wait_ready(timeout=5.0)
            self.assertEqual(client.host, "192.168.1.188")
            self.assertEqual(migrated_hosts, ["192.168.1.188"])
            self.assertEqual(client.ip_migration_count, 1)
            self.assertTrue(await client.async_set_switch(self.tid_p8c_a, 2, True))

            # Scenario 2: DHCP IP collision — decoy P9S takes .188, real P9S moves to .201
            lan_table["192.168.1.188"] = decoy_mock
            lan_table["192.168.1.201"] = self.mock
            await self.mock.drop_all_clients()
            await asyncio.sleep(0.05)

            await client.wait_ready(timeout=5.0)
            self.assertEqual(client.host, "192.168.1.201")
            self.assertEqual(migrated_hosts, ["192.168.1.188", "192.168.1.201"])
            self.assertEqual(client.ip_migration_count, 2)
            self.assertEqual(decoy_mock.cmd10_received, [])
            self.assertTrue(await client.async_set_switch(self.tid_p8c_a, 2, False))
        finally:
            await client.stop()
            await decoy_mock.stop()


if __name__ == "__main__":
    unittest.main()
