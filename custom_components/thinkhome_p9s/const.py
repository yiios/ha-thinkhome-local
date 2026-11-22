"""Constants, hardware catalog, and dynamic terminal models for ThinkHome P9S Local."""
from __future__ import annotations

from dataclasses import dataclass, field

DOMAIN = "thinkhome_p9s"

DEFAULT_PORT = 3030
DEFAULT_DISCOVERY_WINDOW_SECONDS = 45.0
DEFAULT_DISCOVERY_SCAN_SECONDS = 30.0
DEFAULT_DISCOVERY_POST_SECONDS = 10.0

# ConfigEntry data keys (minimal gateway identity only — devices are discovered live from P9S)
CONF_COORD_ID = "coord_id"
CONF_SUBNET = "subnet"

# ConfigEntry options keys
CONF_READ_ONLY = "read_only"
CONF_RESCAN_NOW = "rescan_now"

PLATFORMS: tuple[str, ...] = (
    "binary_sensor",
    "light",
    "switch",
    "sensor",
    "climate",
    "cover",
)

# Hardware type codes returned by P9S CMD 0x07 subtype 5 (live-verified 2026-11-21)
HW_TYPE_P9S = 0x0038
HW_TYPE_P8C = 0x000B
HW_TYPE_P9C = 0x001A
HW_TYPE_K8PRO = 0x0013
HW_TYPE_P9X_KT = 0x0080
HW_TYPE_P9X_DN = 0x0081
HW_TYPE_P9X_CL = 0x0084


@dataclass(frozen=True)
class HardwareProfile:
    hw_type: int
    product: str
    model: str
    display_name: str
    channels: int = 0


HW_TYPE_CATALOG: dict[int, HardwareProfile] = {
    HW_TYPE_P9S: HardwareProfile(
        HW_TYPE_P9S, "P9S", "P9S (THP-H9SGD)", "ThinkHome P9S 主机", channels=0
    ),
    HW_TYPE_P8C: HardwareProfile(
        HW_TYPE_P8C, "P8C", "P8C (THP-S8)", "ThinkHome P8C 8路灯控", channels=8
    ),
    HW_TYPE_P9C: HardwareProfile(
        HW_TYPE_P9C, "P9C", "P9C (THP-H9C2)", "ThinkHome P9C 智能断路器", channels=1
    ),
    HW_TYPE_K8PRO: HardwareProfile(
        HW_TYPE_K8PRO, "K8pro", "K8pro (THB-S10-2)", "ThinkHome K8pro 环境面板", channels=0
    ),
    HW_TYPE_P9X_KT: HardwareProfile(
        HW_TYPE_P9X_KT, "P9X-KT", "P9X-KT (THK-162K)", "ThinkHome 中央空调", channels=0
    ),
    HW_TYPE_P9X_DN: HardwareProfile(
        HW_TYPE_P9X_DN, "P9X-DN", "P9X-DN", "ThinkHome 中央地暖", channels=0
    ),
    HW_TYPE_P9X_CL: HardwareProfile(
        HW_TYPE_P9X_CL, "P9X-CL", "P9X-CL", "ThinkHome 电动窗帘", channels=0
    ),
}

# P9X-KT mode value -> HA HVACMode string (firmware 0x08019864 & 0x0801B054 verified symmetric)
AC_MODE_MAP: dict[int, str] = {
    1: "heat",
    2: "cool",
    3: "fan_only",
    4: "auto",
    6: "dry",
}
HVAC_TO_AC_MODE: dict[str, int] = {v: k for k, v in AC_MODE_MAP.items()}

AC_FAN_MAP: dict[int, str] = {
    0: "auto",
    1: "low",
    2: "medium_low",
    3: "medium",
    4: "medium_high",
    5: "high",
}
FAN_TO_AC_SPEED: dict[str, int] = {v: k for k, v in AC_FAN_MAP.items()}

# P9X-CL curtain action values (firmware 0x08009480 L7310-7320 & sandbox actionSchema verified):
#   action 1 (打开/open)  -> 0xF2
#   action 2 (暂停/stop)  -> 0xF1
#   action 3 (关闭/close) -> 0xF0
CURTAIN_VAL_CLOSE = 0xF0
CURTAIN_VAL_STOP = 0xF1
CURTAIN_VAL_OPEN = 0xF2


@dataclass
class DiscoveredTerminal:
    """Live physical terminal discovered dynamically from ThinkHome P9S."""

    tid: str
    hw_type: int | None = None
    fw_version: str | None = None
    physical_num: int = 0
    initial_on: bool = False
    switch_channels: list[int] = field(default_factory=list)
    ac_routes: list[int] = field(default_factory=list)
    floor_routes: list[int] = field(default_factory=list)
    curtain_routes: list[int] = field(default_factory=list)
    families_seen: set[int] = field(default_factory=set)

    @property
    def profile(self) -> HardwareProfile | None:
        return HW_TYPE_CATALOG.get(self.hw_type) if self.hw_type is not None else None

    @property
    def product(self) -> str:
        prof = self.profile
        if prof is not None:
            return prof.product
        if self.hw_type is not None:
            return f"HW_0x{self.hw_type:04X}"
        return "UNKNOWN"

    @property
    def model(self) -> str:
        prof = self.profile
        if prof is not None:
            return prof.model
        if self.hw_type is not None:
            return f"ThinkHome 0x{self.hw_type:04X}"
        return "ThinkHome Device"

    @property
    def default_device_name(self) -> str:
        suffix = self.tid[-4:].upper()
        if self.hw_type == HW_TYPE_P9S:
            return f"ThinkHome P9S 主机 ({suffix})"
        if self.hw_type == HW_TYPE_P8C:
            return f"ThinkHome P8C 灯控 #{self.physical_num or 1} ({suffix})"
        if self.hw_type == HW_TYPE_P9C:
            tag = f"#{self.physical_num:02d}" if self.physical_num else f"({suffix})"
            return f"ThinkHome P9C 断路器 {tag} ({suffix})"
        if self.hw_type == HW_TYPE_K8PRO:
            return f"ThinkHome K8pro 环境面板 #{self.physical_num or 1} ({suffix})"
        if self.hw_type == HW_TYPE_P9X_KT:
            return f"ThinkHome 中央空调 ({suffix})"
        if self.hw_type == HW_TYPE_P9X_DN:
            return f"ThinkHome 中央地暖 ({suffix})"
        if self.hw_type == HW_TYPE_P9X_CL:
            return f"ThinkHome 电动窗帘 ({suffix})"
        return f"ThinkHome {self.product} ({suffix})"
