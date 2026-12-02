"""Constants, universal hardware catalog, and dynamic terminal models for ThinkHome P9S Local (v0.5.0)."""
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
    "fan",
    "media_player",
    "lock",
    "button",
    "select",
)

# Wire family codes (P9S firmware frame_5a_parser 0x080137E0 & frame_5a_builder_dispatch 0x0800F344)
FAM_SWITCH = 0x11
FAM_DIMMER = 0x12
FAM_THERMOSTAT = 0x13
FAM_AC = 0x15
FAM_FLOOR_HEAT = 0x16
FAM_FRESH_AIR = 0x17
FAM_MUSIC = 0x18
FAM_RGBW = 0x19        # FUN_080258d4: RGBW color light (NOT generic door lock!)
FAM_CURTAIN = 0x21
FAM_CURTAIN_GRP = 0x22
FAM_SECURITY = 0x31
FAM_ENV_SENSOR = 0x32
FAM_METER = 0x39
FAM_KEYPAD_10 = 0x41
FAM_KEYPAD_15 = 0x51
FAM_PANEL_SYNC = 0x62
FAM_IR = 0x71
FAM_F1F2 = 0x91        # sel=0x0F, d18=0xD1 (smart lock / F1) or 0xD2 (power limit)
FAM_SCENE_PROG = 0x92  # sel=0x0F, 18B scene table upload (FUN_0800a83c)

# Hardware type codes returned by P9S CMD 0x07 subtype 5 (firmware + live-verified)
HW_TYPE_RELAY_8CH_A = 0x0005
HW_TYPE_DIMMER_4CH = 0x0009
HW_TYPE_BREAKER_A = 0x000A
HW_TYPE_P8C = 0x000B
HW_TYPE_BREAKER_C = 0x000C
HW_TYPE_RGBW_2CH = 0x000D
HW_TYPE_DIMMER_8CH = 0x000E
HW_TYPE_DIMMER_DALI = 0x000F
HW_TYPE_K8PRO = 0x0013
HW_TYPE_SECURITY = 0x0015
HW_TYPE_PANEL_16 = 0x0016
HW_TYPE_DIMMER_CCT = 0x0017
HW_TYPE_P9C = 0x001A
HW_TYPE_P9S = 0x0038
HW_TYPE_PANEL_TOUCH = 0x0057
HW_TYPE_P9X_KT = 0x0080
HW_TYPE_P9X_DN = 0x0081
HW_TYPE_P9X_XF = 0x0082
HW_TYPE_P9X_YY = 0x0083
HW_TYPE_P9X_CL = 0x0084

BREAKER_HW_TYPES: frozenset[int] = frozenset({HW_TYPE_P9C, HW_TYPE_BREAKER_A, HW_TYPE_BREAKER_C})
DIMMER_HW_TYPES: frozenset[int] = frozenset(
    {HW_TYPE_DIMMER_4CH, HW_TYPE_DIMMER_8CH, HW_TYPE_DIMMER_DALI, HW_TYPE_DIMMER_CCT}
)
PANEL_HW_TYPES: frozenset[int] = frozenset({HW_TYPE_K8PRO, HW_TYPE_PANEL_16})

# K8pro / Wall panel display rules (family 0x62, sel=0x0F TX / sub=0x1F RX; firmware FUN_0800adf4 + live-verified)
PANEL_OP_SHOW_ITEM = 0xA1    # Per-K8pro screen display toggle (payload: [0x01=ON|0x02=OFF, item_id])
PANEL_OP_NIGHT_MODE = 0xA3   # Global night/indicator display rule (target=coord_id/slot0, payload: [0x00, mode])
PANEL_OP_BG_COLOR = 0xA4     # Global panel backlight RGB color (7-bit 0..127, payload: [0x00, R7, G7, B7])
PANEL_OP_IND_COLOR = 0xA5    # Global panel button indicator RGB color (7-bit 0..127, payload: [0x00, R7, G7, B7])

PANEL_ITEM_POWER = 0x01      # 显示电量 (RS-485 reg 0x11)
PANEL_ITEM_TEMP = 0x03       # 显示温度 (RS-485 reg 0x12)
PANEL_ITEM_TIME = 0x04       # 显示时间 (RS-485 reg 0x13)

PANEL_NIGHT_OFF = 0x00             # 关闭指示灯
PANEL_NIGHT_ALWAYS_ON = 0x01       # 始终显示
PANEL_NIGHT_DIM_AT_NIGHT = 0x02    # 夜间不显示 (18:00-06:00)
PANEL_NIGHT_WHEN_DEVICE_ON = 0x04  # 设备开时显示

PANEL_NIGHT_MODE_MAP: dict[int, str] = {
    PANEL_NIGHT_OFF: "关闭指示灯",
    PANEL_NIGHT_ALWAYS_ON: "始终显示",
    PANEL_NIGHT_WHEN_DEVICE_ON: "设备开时显示",
    PANEL_NIGHT_DIM_AT_NIGHT: "夜间不显示 (18:00-06:00)",
}
PANEL_NIGHT_MODE_KEY_MAP: dict[int, str] = {
    PANEL_NIGHT_OFF: "off",
    PANEL_NIGHT_ALWAYS_ON: "always_on",
    PANEL_NIGHT_WHEN_DEVICE_ON: "when_device_on",
    PANEL_NIGHT_DIM_AT_NIGHT: "night_off",
}
NAME_TO_PANEL_NIGHT_MODE: dict[str, int] = {
    **{v: k for k, v in PANEL_NIGHT_MODE_MAP.items()},
    **{v: k for k, v in PANEL_NIGHT_MODE_KEY_MAP.items()},
}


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
    HW_TYPE_RELAY_8CH_A: HardwareProfile(
        HW_TYPE_RELAY_8CH_A, "P8C", "P8C (0x0005)", "ThinkHome 8路灯控", channels=8
    ),
    HW_TYPE_P8C: HardwareProfile(
        HW_TYPE_P8C, "P8C", "P8C (THP-S8)", "ThinkHome P8C 8路灯控", channels=8
    ),
    HW_TYPE_BREAKER_A: HardwareProfile(
        HW_TYPE_BREAKER_A, "P9C", "P9C (0x000A)", "ThinkHome 智能断路器", channels=1
    ),
    HW_TYPE_BREAKER_C: HardwareProfile(
        HW_TYPE_BREAKER_C, "P9C", "P9C (0x000C)", "ThinkHome 智能断路器", channels=1
    ),
    HW_TYPE_P9C: HardwareProfile(
        HW_TYPE_P9C, "P9C", "P9C (THP-H9C2)", "ThinkHome P9C 智能断路器", channels=1
    ),
    HW_TYPE_DIMMER_4CH: HardwareProfile(
        HW_TYPE_DIMMER_4CH, "DIMMER", "DIMMER-4CH (0x0009)", "ThinkHome 4路调光控制器", channels=4
    ),
    HW_TYPE_RGBW_2CH: HardwareProfile(
        HW_TYPE_RGBW_2CH, "RGBW", "RGBW-2CH (0x000D)", "ThinkHome RGBW 彩光控制器", channels=2
    ),
    HW_TYPE_DIMMER_8CH: HardwareProfile(
        HW_TYPE_DIMMER_8CH, "DIMMER", "DIMMER-8CH (0x000E)", "ThinkHome 8路调光控制器", channels=8
    ),
    HW_TYPE_DIMMER_DALI: HardwareProfile(
        HW_TYPE_DIMMER_DALI, "DIMMER", "DIMMER-DALI (0x000F)", "ThinkHome DALI 调光控制器", channels=0
    ),
    HW_TYPE_DIMMER_CCT: HardwareProfile(
        HW_TYPE_DIMMER_CCT, "DIMMER-CCT", "DIMMER-CCT (0x0017)", "ThinkHome 双色温调光控制器", channels=2
    ),
    HW_TYPE_K8PRO: HardwareProfile(
        HW_TYPE_K8PRO, "K8pro", "K8pro (THB-S10-2)", "ThinkHome K8pro 环境面板", channels=0
    ),
    HW_TYPE_SECURITY: HardwareProfile(
        HW_TYPE_SECURITY, "SECURITY", "SECURITY (0x0015)", "ThinkHome 安防模块", channels=0
    ),
    HW_TYPE_PANEL_16: HardwareProfile(
        HW_TYPE_PANEL_16, "K8pro", "Panel (0x0016)", "ThinkHome 墙壁环境面板", channels=0
    ),
    HW_TYPE_PANEL_TOUCH: HardwareProfile(
        HW_TYPE_PANEL_TOUCH, "PANEL-X", "PANEL-X (0x0057)", "ThinkHome 多功能触控面板", channels=0
    ),
    HW_TYPE_P9X_KT: HardwareProfile(
        HW_TYPE_P9X_KT, "P9X-KT", "P9X-KT (THK-162K)", "ThinkHome 中央空调", channels=0
    ),
    HW_TYPE_P9X_DN: HardwareProfile(
        HW_TYPE_P9X_DN, "P9X-DN", "P9X-DN", "ThinkHome 中央地暖", channels=0
    ),
    HW_TYPE_P9X_XF: HardwareProfile(
        HW_TYPE_P9X_XF, "P9X-XF", "P9X-XF", "ThinkHome 中央新风", channels=0
    ),
    HW_TYPE_P9X_YY: HardwareProfile(
        HW_TYPE_P9X_YY, "P9X-YY", "P9X-YY", "ThinkHome 背景音乐", channels=0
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

AC_SWING_MAP: dict[int, str] = {
    0: "auto",
    1: "pos_1",
    2: "pos_2",
    3: "pos_3",
    4: "pos_4",
    5: "pos_5",
    7: "swing",
}
SWING_TO_AC_WIND: dict[str, int] = {v: k for k, v in AC_SWING_MAP.items()}

# P9X-XF Fresh Air / ERV mode & fan mappings (family 0x17)
FA_MODE_MAP: dict[int, str] = {
    1: "auto",
    2: "ventilation",
    3: "heat_exchange",
    4: "bypass",
    5: "sleep",
    6: "dehumidify",
}
PRESET_TO_FA_MODE: dict[str, int] = {v: k for k, v in FA_MODE_MAP.items()}

FA_FAN_MAP: dict[int, str] = {
    0: "auto",
    1: "low",
    2: "medium",
    3: "high",
    4: "boost",
}
SPEED_TO_FA_FAN: dict[str, int] = {v: k for k, v in FA_FAN_MAP.items()}

# P9X-YY Background Music source labels (family 0x18)
MUSIC_SOURCE_MAP: dict[int, str] = {
    1: "Local",
    2: "Bluetooth",
    3: "AUX",
    4: "Cloud / Network",
    5: "FM Radio",
    6: "USB / TF",
}
NAME_TO_MUSIC_SOURCE: dict[str, int] = {v: k for k, v in MUSIC_SOURCE_MAP.items()}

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
    dimmer_channels: list[int] = field(default_factory=list)
    rgbw_routes: list[int] = field(default_factory=list)
    ac_routes: list[int] = field(default_factory=list)
    floor_routes: list[int] = field(default_factory=list)
    fresh_air_routes: list[int] = field(default_factory=list)
    music_routes: list[int] = field(default_factory=list)
    curtain_routes: list[int] = field(default_factory=list)
    security_zones: list[int] = field(default_factory=list)
    f1_lock_routes: list[int] = field(default_factory=list)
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
        if self.hw_type in (HW_TYPE_P8C, HW_TYPE_RELAY_8CH_A):
            return f"ThinkHome P8C 灯控 #{self.physical_num or 1} ({suffix})"
        if self.hw_type in BREAKER_HW_TYPES:
            tag = f"#{self.physical_num:02d}" if self.physical_num else f"({suffix})"
            return f"ThinkHome P9C 断路器 {tag} ({suffix})"
        if self.hw_type in DIMMER_HW_TYPES:
            return f"ThinkHome 调光控制器 #{self.physical_num or 1} ({suffix})"
        if self.hw_type == HW_TYPE_RGBW_2CH:
            return f"ThinkHome RGBW 彩光控制器 #{self.physical_num or 1} ({suffix})"
        if self.hw_type in (HW_TYPE_K8PRO, HW_TYPE_PANEL_16):
            return f"ThinkHome K8pro 环境面板 #{self.physical_num or 1} ({suffix})"
        if self.hw_type == HW_TYPE_SECURITY:
            return f"ThinkHome 安防模块 #{self.physical_num or 1} ({suffix})"
        if self.hw_type == HW_TYPE_P9X_KT:
            return f"ThinkHome 中央空调 ({suffix})"
        if self.hw_type == HW_TYPE_P9X_DN:
            return f"ThinkHome 中央地暖 ({suffix})"
        if self.hw_type == HW_TYPE_P9X_XF:
            return f"ThinkHome 中央新风 ({suffix})"
        if self.hw_type == HW_TYPE_P9X_YY:
            return f"ThinkHome 背景音乐 ({suffix})"
        if self.hw_type == HW_TYPE_P9X_CL:
            return f"ThinkHome 电动窗帘 ({suffix})"
        return f"ThinkHome {self.product} ({suffix})"
