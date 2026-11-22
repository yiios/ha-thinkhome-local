# ThinkHome P9S Local for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)
[![IoT Class: Local Push](https://img.shields.io/badge/IoT%20Class-Local%20Push-green.svg)](https://www.home-assistant.io/blog/2016/02/12/classifying-the-internet-of-things/#local-push)
[![Version](https://img.shields.io/badge/version-0.4.3-blue.svg)](custom_components/thinkhome_p9s/manifest.json)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

纯局域网直连 **ThinkHome P9S**（`TCP 3030`）的 Home Assistant 原生自定义集成（`local_push`）。

**核心特点：零云端依赖 · 零 App 沙盒导出 · 零外部 pip 依赖 · 无需静态 IP · 全屋子设备实时动态发现**。

适用于任意采用 **ThinkHome P9S** 网关的精装智能家居户型：无论您家里安装了多少台 P8C 灯光模块、P9C 智能断路器、K8pro 温湿度面板、大金中央空调（P9X-KT）、海林地暖（P9X-DN）或杜亚电动窗帘（P9X-CL），集成都会在连接 P9S 后自动扫描总线并动态热注册全部实体，同时可无缝配合 Home Assistant 内置 **Apple HomeKit Bridge** 实现 iPhone「家庭」App 与 Siri 语音控制。

---

## 核心功能

1. **自动扫描局域网 P9S + 秒级配网**
   - 配置向导支持一键扫描 `/24` 网段（结合 `UDP 1011` 被动信标监听 + 多轮 `TCP 3030` 握手，兼容 USR-WIFI232 约 15–30 秒空闲重启窗口），也支持手动输入 IP。
   - 配置项仅保存网关的 `host / port / coord_id`，不固化静态设备表。
2. **零沙盒全屋子设备动态发现**
   - 每次连上 P9S 时，后台自动触发 RS-485 总线巡检（`CMD 0xFE 0x11` + `CMD 0x05(0x01)`），自动绑定每个上报终端（`CMD 0x0A`）并读取硬件型号/固件版本/物理号（`CMD 0x07 sub5`），发现窗口结束后自动关闭发现标志位（`CMD 0xFE 0x10`）。
   - 六大平台（`light / switch / sensor / climate / cover / binary_sensor`）全部支持运行时热添加实体；即使遇到未收录的新型号模块，也会按 `CMD 0x90` 协议簇自动降级适配。
3. **动态 DHCP IP 自愈**
   - 无需在路由器中绑定静态 IP。当路由器重新分配 IP（或旧 IP 被另一台 P9S 占用）时，集成会自动按 P9S 的 8 字节唯一 `coord_id` 在局域网内找回新 IP，无感切换连接并自动更新 Home Assistant 配置项。
4. **重启状态恢复 & HomeKit 友好**
   - 空调、地暖、窗帘、传感器均集成 `RestoreEntity`，空调还会从 HA 实体注册表恢复历史已发现的分区路由，确保 HA 重启后实体状态与 HomeKit 绑定不丢失。
   - 兼容 Home Assistant `2024.1` 至 `2026.11+`（已实机验证 HA `2026.11.2` + Apple HomeKit Bridge）。

---

## 支持设备矩阵

| 硬件型号 / 协议簇 | 自动生成的 HA 实体 | 默认权限 | 控制与状态说明 |
|---|---|---|---|
| **P8C** (`0x000B`) / 多路 `fam 0x11` | 每台 8 路 `light`（`灯控 CH1..CH8`） | **可开关** | `CMD 0x10` 下发 + `CMD 0x90` 实时回执确认 |
| **P9C** (`0x001A`) / 单路 `fam 0x11` | 每台 1 路 `switch` + 4 个电参 `sensor`（电压/电流/功率/用电量） | **可开关** | 开关属性同步附带实时电压/电流/功率，方便识别常开回路 |
| **K8pro** (`0x0013`) / `fam 0x32` | 每台 3 个 `sensor`（温度 / 湿度 / 光照） | 只读 | 实时局域网推送 |
| **P9X-KT** (`0x0080`) / `fam 0x15` | 按实际在线室内机路由动态生成 `climate` 分区（自动过滤空槽位） | **全功能控制** | 开关机 / 模式（制冷·制热·除湿·送风·自动）/ 风速（低·中·高）/ 目标温度（`16–32°C`） |
| **P9X-DN** (`0x0081`) / `fam 0x16` | `climate` 地暖分区（默认 1–4 路，支持动态扩展） | **全功能控制** | 开关机（已修正硬件反相极性）/ 目标温度（`5–35°C`，`0.5°C` 步进）/ 室温与水阀状态回显 |
| **P9X-CL** (`0x0084`) / `fam 0x21` | `cover` 电动窗帘（默认轨道 #1/#2，支持动态扩展）+ 在线状态 `binary_sensor` | **全功能控制** | 开 (`0xF2`) / 停 (`0xF1`) / 关 (`0xF0`) / 百分比开合度 (`0–100%`) |
| **P9S** (`0x0038`) | 网关在线 `binary_sensor` + 诊断 `sensor` | 只读诊断 | 展示当前 IP、DHCP 迁移次数、实时发现终端数与收帧计数 |

> 💡 如需纯观测、禁止向 P9S 下发任何控制指令，可随时在集成的 **「配置」** 中勾选 **「全局只读观测模式」**；家中新增或更换子模块后，也可在 **「配置」** 中一键勾选 **「立即触发一次 P9S 全总线实时重扫」**。

---

## 安装指南

### 方式一：通过 HACS 安装（推荐）

1. 在 Home Assistant 中打开 **HACS**。
2. 点击右上角菜单 **⋮ → 自定义存储库（Custom repositories）**。
3. 存储库 URL 填入 `https://github.com/yiios/ha-thinkhome-local`，类别选择 **集成（Integration）**，点击 **添加**。
4. 在 HACS 中搜索 **ThinkHome P9S Local** 并点击 **下载**。
5. **重启 Home Assistant**。

### 方式二：手动安装

1. 下载本仓库（或 Release 压缩包），将 `custom_components/thinkhome_p9s` 整个目录复制到您的 Home Assistant 配置目录下的 `custom_components/` 中：
   ```text
   <HA_CONFIG_DIR>/custom_components/thinkhome_p9s/
   ```
2. **重启 Home Assistant**。

---

## 配置与使用

1. 打开 Home Assistant：**设置 → 设备与服务 → 添加集成**。
2. 搜索并选择 **ThinkHome P9S Local**。
3. 选择 **「自动扫描局域网 P9S 网关（推荐）」**（或已知 IP 时选择 **「手动输入 P9S 局域网 IP」**），确认网关后约 2 秒完成添加。
4. 等待约 **15–45 秒**，后台完成一次全总线发现后，全屋灯光、断路器、温湿度面板、中央空调、地暖与电动窗帘会自动出现。
5. 可在 Home Assistant 中直接为各个实体重命名并分配到对应房间区域。

### 接入 Apple HomeKit / Siri

1. 在 Home Assistant 中添加官方内置集成 **HomeKit Bridge**。
2. 选择包含实体域：`light`、`switch`、`climate`、`cover`、`sensor`（按需勾选）。
3. 打开 iPhone **家庭** App，扫描 HA 左下角通知栏生成的 HomeKit 二维码或输入 8 位配对码即可完成桥接。

---

## 常见问题（FAQ）

<details>
<summary><b>1. 扫描局域网时第一次没扫到 P9S 怎么办？</b></summary>

- 确认 Home Assistant 宿主机与 P9S 处于**同一个局域网网段**（Docker 部署建议使用 `network_mode: host`）。
- P9S 的 Wi-Fi/串口模块（USR-WIFI232）在空闲时存在约 15–30 秒的周期性重启窗口，稍等片刻重试扫描，或在路由器后台查看 P9S IP 后选择手动添加即可。

</details>

<details>
<summary><b>2. 刚添加完成时为什么只看到网关，过一会儿设备才陆续出现？</b></summary>

- 正常现象。为了让配网在 2 秒内完成且不固化静态设备表，本集成会在连接 P9S 后于后台自动执行约 30–45 秒的 RS-485 总线全量发现，所有在线终端会在此期间自动热添加到 Home Assistant 中。

</details>

<details>
<summary><b>3. 可以和官方 ThinkHome App 同时使用吗？</b></summary>

- P9S 的本地 `TCP 3030` 接口同一时间建议仅由一个主控端保持长连接，避免多客户端争抢连接导致掉线。接入 Home Assistant 后，日常控制可完全通过 HA 或 Apple 家庭 / Siri 完成。

</details>

<details>
<summary><b>4. 家里没有地暖/窗帘，或者空调房间数量不同，会有影响吗？</b></summary>

- 不会。所有硬件模块均按 P9S 实际总线发现结果动态创建；没有对应硬件模块就不会生成多余实体。对于中央空调（P9X-KT），仅当对应室内机路由真实在线且有响应时才会创建实体，自动过滤空槽位。

</details>

---

## 本地开发与自动化测试

无需安装 Home Assistant，仅用 Python 标准库即可运行完整离线单元测试与内存态模拟 P9S 端到端测试：

```bash
python3 -m unittest discover -s tests -v
```

---

## 免责声明

- 本项目为社区驱动的开源本地控制集成，与 ThinkHome 厂商无任何官方关联或背书。
- 控制智能断路器（P9C）等强电设备前，请先确认各回路负载（如冰箱、弱电箱、路由器等常开回路），谨慎操作；如有需要可在集成配置中开启只读模式。
- 本软件按 [MIT License](LICENSE) 开源提供，使用风险由使用者自行承担。
