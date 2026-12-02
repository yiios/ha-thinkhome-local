# ThinkHome P9S Local for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)
[![IoT Class: Local Push](https://img.shields.io/badge/IoT%20Class-Local%20Push-green.svg)](https://www.home-assistant.io/blog/2016/02/12/classifying-the-internet-of-things/#local-push)
[![Version](https://img.shields.io/badge/version-0.7.0-blue.svg)](custom_components/thinkhome_p9s/manifest.json)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> **拯救已倒闭的智轩（ThinkHome）智能家居！**
> 100% 纯局域网本地控制的 Home Assistant 集成，彻底脱离已停服的官方云端和 App，让家里埋在墙里的硬件重新活过来。

---

## 项目背景

家里装了 **智轩（ThinkHome）** 智能家居的朋友，应该都知道 **智轩已经倒闭 2 年了**。

这意味着两件很现实的事：
1. 官方云端已经彻底停服，官方 App 登不上去、用不了；
2. 墙里和强电箱里埋着的那一大套有线硬件（网关、灯控、智能空开、温湿度面板、中央空调 / 地暖 / 窗帘模块）其实本身还能用，如果因为厂商倒闭就彻底变砖，实在太可惜了。

为了解决智轩云端和官方 App 倒闭后不可用的问题，本项目基于 **ThinkHome P9S 网关** 逆向分析了 ThinkHome 的本地通信协议，做成了一套 **100% 纯局域网本地控制的 Home Assistant 集成**。目前已在真实家庭环境中稳定接入全屋 40+ 个设备，并通过 HA 桥接至 Apple HomeKit，直接用 iPhone「家庭」App 和 Siri 控制全屋，体验比当年官方 App 还好。

只要硬件还通着电，这套系统就能在本地一直稳稳用下去。

---

## 为什么说它是真正意义上的「救砖方案」？

1. **彻底脱离云端和官方 App，永不怕停服**
   纯局域网直连弱电箱 / 配电箱里的 P9S 网关，拔掉外网网线照样秒控，不经过任何外部服务器。
2. **不用抓包、不用导 App 数据、不用查设备 ID**
   装好插件点一下 **「自动扫描局域网」**，它会自动找到家里的 P9S 网关，连上以后直接从网关里把全屋接在总线上的设备全部自动扫出来。不管你家是什么户型、几路灯、有没有地暖和窗帘，**全户型通用，有什么出什么**，换一套房子装上照样直接跑。
3. **不用去路由器绑静态 IP**
   哪怕以后换路由器、重启导致网关 IP 变了，插件也会按网关自身的唯一编号在局域网里自动把它重新找回来并续连，不会动不动失联。
4. **无缝接入苹果 HomeKit**
   接进 Home Assistant 之后，顺手开一下 HA 自带的 **HomeKit Bridge**，就能直接用 iPhone「家庭」App、Apple Watch、HomePod 和 Siri 控制全屋。

---

## 目前已支持的设备（v0.7.0 全品类 + K8pro 时间、显示规则与物理按键动态绑定）

只要接在 ThinkHome P9S 网关下面，以下设备装上即可自动识别并控制（完全向后兼容 `v0.4.3` 所有实体与 HomeKit 映射）：

| 设备类型 | 型号 / 协议族 | 接入 HA 后的功能 |
|---|---|---|
| **智能灯控 / 继电器** | P8C / 墙壁开关 (`0x11`, 1~64 路) | 多路灯光开关，状态实时同步 |
| **调光 / 双色温 / DALI** | DIMMER / CCT / DALI (`0x12`) | 亮度 `0–100%` + 色温 `2700–6500K` 无极调节（`light`） |
| **RGBW 彩光灯带** | RGBW-2CH (`0x19` / `0x000D`) | RGB 彩光、亮度、双字节色温调节（`light`） |
| **智能断路器 / 空开** | P9C (`0x11` + `0x39`) | 远程通断电 + 电压/电流/功率/电量/功率因数/频率/温度 |
| **墙面环境面板** | K8pro / 空气盒子 (`0x32` + `0x61` + `0x62`) | 温度（含负温）、湿度、光照度、PM2.5/CO₂/VOC/甲醛/PM10；**自动 + 手动同步面板时间**（`CMD 0x08 sub 3`）；屏幕显示时间/温度/电量开关（`op=0xA1`）、全屋夜间显示规则（`op=0xA3`）、背光与指示灯 RGB 配色（`op=0xA4`/`0xA5`）；**物理按键动态绑定/解绑/学习模式/指示灯控制与 HA 虚拟按键事件（`0x61`）** + **屏幕内置空调/地暖/新风绑定（`op=0xA0`）**（配置与诊断实体不污染 HomeKit） |
| **中央空调 / VRF** | P9X-KT (`0x15`) | 开关机、制冷/制热/除湿/送风/自动、风速、摆风风向、调温（自动过滤空槽） |
| **中央地暖** | P9X-DN (`0x16`) | 开关机（自动处理线缆反相）、`0.5°C` 步进调温、室温与水阀状态回显 |
| **中央新风 / 全热交换** | P9X-XF (`0x17`) | 开关、4 档风速、6 种模式（自动/换气/全热/旁通/睡眠/除湿）+ 内置 PM2.5/CO₂（`fan`） |
| **多区背景音乐** | P9X-YY (`0x18`) | 开关、播放/暂停/停止/上下曲、音量、静音、音源切换、曲目名称显示（`media_player`） |
| **电动窗帘 / 百叶帘** | P9X-CL (`0x21` / `0x22`) | 开、关、暂停、开合度 `0–100%` + 百叶角度调节（`cover`） |
| **安防传感器 / 布撤防** | SECURITY (`0x31`) | 触发报警/电量（`binary_sensor`）+ `sel=0x0F` 布撤防服务 |
| **智能门锁 (F1)** | 门锁 (`0x91`, `sel=0x0F`) | 门锁开关控制（`lock`） |
| **面板按键绑定 & 原始透传** | `0x41`/`0x51`/`0x61` + 任意未知族 | HA 服务：`bind_panel_key` / `unbind_panel_key` / `start_panel_key_learning` / `cancel_panel_key_learning` / `set_panel_key_led` / `bind_panel_climate` / `sync_time` / `set_panel_display` / `set_panel_light` / `send_raw_command` / `trigger_keypad_scene` / `set_security_arm` / `query_device`；虚拟按键事件 `thinkhome_p9s_button_press` |
| **主网关诊断** | P9S | 网关在线状态、当前 IP、已发现设备数等诊断信息 |

*(已在 Home Assistant `2026.11.2` + Apple HomeKit Bridge 实机验证通过，重启 HA 后实体和 HomeKit 房间归属均能正常保持。)*

---

## 2 分钟安装教程

### 1. 安装插件

#### 方式一：通过 HACS 安装（推荐）

1. 打开 HA 的 **HACS** → 右上角菜单 → **自定义存储库（Custom repositories）**。
2. 填入仓库地址：
   ```text
   https://github.com/yiios/ha-thinkhome-local
   ```
3. 类别选择 **集成（Integration）** → 添加后搜索 **ThinkHome P9S Local** 并下载。
4. **重启 Home Assistant**。

#### 方式二：手动安装

下载本仓库（或在 [Releases](https://github.com/yiios/ha-thinkhome-local/releases) 下载压缩包），将 `custom_components/thinkhome_p9s` 整个目录复制到 `<HA配置目录>/custom_components/` 下，然后重启 Home Assistant。

### 2. 扫描并接入全屋设备

1. 打开 **设置 → 设备与服务 → 添加集成**，搜索 **ThinkHome P9S Local**。
2. 选择 **「自动扫描局域网 P9S 网关」**（如果你在路由器里已经查到网关 IP，也可以直接手动输入）。
3. 添加成功后稍等 **30 秒左右**，后台扫完总线，全屋的灯、空开、温湿度、空调、地暖、窗帘就会陆续自动浮现。
4. 最后按自己家的房间给各个实体改个名字、分好区域即可。

### 3. 接入苹果「家庭」App / Siri（可选）

在 HA 添加内置的 **HomeKit Bridge** 集成，勾选灯光、开关、空调、窗帘，拿 iPhone 扫一下 HA 通知里的二维码就能直接用 Siri 喊着控全屋了。

---

## Tips

- **网络环境**：Home Assistant 需要和 P9S 网关在同一个局域网网段内（Docker 部署 HA 记得用 `host` 网络模式）。
- **刚添加完别着急**：配网只要 2 秒，但后台把全屋硬件逐个拉出来需要 15–45 秒，稍微等一下刷新页面就能看到全部设备。如果家里后来新增了硬件模块，也可以在集成的 **「配置」** 里勾选 **「立即触发一次 P9S 全总线实时重扫」**。
- **自动扫描没扫到时**：P9S 的无线/串口模块在空闲时偶尔会有约 15–30 秒的短暂重启窗口，稍等片刻重新扫一次，或在路由器后台查到 IP 后改用手动输入即可。
- **智能空开（断路器）注意防误触**：默认所有空开都允许开关，建议第一时间把 **冰箱、弱电箱、路由器** 这几路改名标注好；如果刚装上只想先观察状态、怕误操作，也可以在集成的 **「配置」** 里随时勾选 **「全局只读观测模式」**。

---

## 欢迎一起完善

本项目按 [MIT License](LICENSE) 完全开源免费。如果你家或你们小区也是智轩 ThinkHome 系统，赶紧趁着硬件还能用接进本地 HA 吧。

如果测试时遇到扫不到网关，或者家里还有 **新风、背景音乐、其他型号面板 / 模块** 需要适配，欢迎提 [Issue](https://github.com/yiios/ha-thinkhome-local/issues) 或 PR，大家一起把这套系统彻底盘活！

---

## 开发者说明 & 协议细节（普通用户可忽略）

<details>
<summary><b>展开查看：局域网通信原理与离线自动化测试</b></summary>

- **通信方式**：纯 Python `asyncio` 直连 P9S 本地 `TCP 3030`（`local_push`，零外部 pip 依赖）。
- **局域网与子设备发现流程**：
  - 网关发现：并发结合 `UDP 1011` 被动信标监听 + 多轮 `TCP 3030`（`CMD 0x02 → CMD 0x03`）握手，兼容 USR-WIFI232 约 15–30 秒空闲重启窗口。
  - 零沙盒全屋子设备发现：每次建连时下发 `CMD 0xFE 0x11` 开启发现标志 + `CMD 0x05(0x01)` 触发 RS-485 总线巡检，收到 `CMD 0x09` 后立即 `CMD 0x0A` 绑定并读取 `CMD 0x07 sub5`（硬件型号/固件版本/物理号），窗口结束后自动 `CMD 0xFE 0x10` 关闭发现标志。
  - 心跳保活与自动校时：响应每 ~20 秒的 `CMD 0x04` 心跳（回发 `CMD 0x16 0xE9`）；在发现窗口结束后通过 `CMD 0x08 sub 3` 同步 P9S 系统时间并广播至 RS-485 面板，同时响应 P9S 主动下发的 `CMD 0x07 sub 3` 校时请求（不发送会打断轮询的 `CMD 0x08 sub 0`）。
  - DHCP IP 自愈：建连失败或目标 IP 返回的 8 字节 `coord_id` 不匹配时，自动在 `/24` 网段按 `coord_id` 重新定位新 IP 并更新 `ConfigEntry`。
  - 协议能力降级：遇到未收录的新硬件型号时，仍可按 `CMD 0x90` 协议簇（`0x11` 开关 / `0x12` 调光 / `0x15` 空调 / `0x16` 地暖 / `0x17` 新风 / `0x18` 背景音乐 / `0x19` RGBW / `0x21`/`0x22` 窗帘 / `0x31` 安防 / `0x32` 环境 / `0x39` 电参 / `0x62` K8pro 面板规则 / `0x91` 门锁）自动适配。
- **本地离线测试（无需安装 Home Assistant）**：
  ```bash
  python3 -m unittest discover -s tests -v
  ```

</details>

---

## 免责声明

- 本项目为社区开源本地控制集成，与原厂商无任何关联。
- 操作智能断路器（空开）等强电回路前请先确认负载用途，谨慎操作；本软件按 [MIT License](LICENSE) 开源提供，使用风险由使用者自行承担。
