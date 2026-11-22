# ThinkHome P9S Local for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)
[![IoT Class: Local Push](https://img.shields.io/badge/IoT%20Class-Local%20Push-green.svg)](https://www.home-assistant.io/blog/2016/02/12/classifying-the-internet-of-things/#local-push)
[![Version](https://img.shields.io/badge/version-0.4.3-blue.svg)](custom_components/thinkhome_p9s/manifest.json)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> **拯救已倒闭的智轩（ThinkHome）精装房智能家居！**
> 100% 局域网纯本地直连 ThinkHome P9S 网关，彻底脱离厂商云端与官方 App，不再担心停服变砖。

**一句话总结**：装好插件、点一下扫描，**不用抓包、不用导 App 数据、不用查设备 ID、不用去路由器绑静态 IP**，3 分钟把全屋的灯光、智能空开、温湿度面板、中央空调、地暖和电动窗帘全部接进 Home Assistant，还能顺手接入 **Apple HomeKit / Siri** 与米家生态联动。

---

## 为什么要做这个集成？

由于 **智轩（ThinkHome）已经倒闭**，官方云端随时可能停服、官方 App 无人维护，但精装房墙里和配电箱里埋着的那套有线硬件本身依然非常稳定。

为了不让全屋硬件沦为“变砖摆设”，本集成从一开始就坚持彻底本地化、全户型通用：

- **彻底脱离云端与官方 App**：局域网直连家里的 P9S 网关，拔掉外网网线照样秒控，永不怕厂商停服。
- **不用抓包、不用导 App 数据**：即使官方 App 已经登不上去，也不影响使用——连上 P9S 网关后，插件会自动把家里接在总线上的所有在线硬件全部扫出来。
- **全户型通用**：不管你家有几路灯、几个空开、装没装地暖和窗帘、中央空调有几台内机，都是实时按家里实际硬件动态生成的，有什么出什么，不会多出一堆假设备。
- **不怕路由器换 IP**：不需要去路由器绑定静态 IP。以后重启路由器或换路由器导致 P9S 换了 IP，插件会按网关唯一编号自动在局域网里把它重新找回来并续连。
- **重启稳固 & HomeKit 友好**：重启 Home Assistant 后，已发现的设备状态与 Apple HomeKit 房间绑定均能正常保持（已在 HA `2026.11.2` + HomeKit Bridge 实机验证通过）。

---

## 已实测支持的设备

只要家里接在 ThinkHome P9S 网关下，以下设备会自动识别并生成对应实体：

| 设备类型 | 常见型号 | 接入 HA 后的功能 |
|---|---|---|
| **智能灯控** | P8C（8 路灯控模块） | 每台自动生成 8 路灯光开关，实时同步开关状态 |
| **智能断路器 / 空开** | P9C | 远程通断电 + 实时监测电压、电流、功率、用电量 |
| **墙面环境面板** | K8pro | 实时温度、湿度、光照度传感器 |
| **中央空调** | P9X-KT（大金等） | 开关机、制冷/制热/除湿/送风/自动、低中高风速、调温（自动过滤空槽位） |
| **中央地暖** | P9X-DN（海林等） | 开关机、调温（`0.5°C` 步进）、当前室温与水阀状态回显 |
| **电动窗帘** | P9X-CL（杜亚等） | 开、关、暂停、按百分比（`0–100%`）调开合度 |
| **P9S 主网关** | P9S | 网关在线状态、当前 IP、已发现设备数量等诊断信息 |

> 💡 **安全提示**：智能断路器（P9C）默认允许开关，建议第一时间把**冰箱、弱电箱、路由器**等常开回路改好名字，防止误触断电。如果刚接入时只想先看状态不想误操作，可以随时在集成的 **「配置」** 里打开 **「全局只读观测模式」**。

---

## 3 分钟安装与配网

### 第一步：安装插件

#### 方式一：通过 HACS 安装（推荐）

1. 在 Home Assistant 中打开 **HACS**。
2. 点击右上角 **⋮ → 自定义存储库（Custom repositories）**。
3. 存储库地址填入：
   ```text
   https://github.com/yiios/ha-thinkhome-local
   ```
   类别选择 **集成（Integration）**，点击 **添加**。
4. 在 HACS 中搜索 **ThinkHome P9S Local** 并点击 **下载**。
5. **重启 Home Assistant**。

#### 方式二：手动安装

1. 下载本仓库（或在右侧 [Releases](https://github.com/yiios/ha-thinkhome-local/releases) 下载压缩包）。
2. 把 `custom_components/thinkhome_p9s` 整个文件夹复制到你的 Home Assistant 配置目录下的 `custom_components/` 中：
   ```text
   <HA配置目录>/custom_components/thinkhome_p9s/
   ```
3. **重启 Home Assistant**。

---

### 第二步：扫描并添加全屋设备

1. 打开 Home Assistant：**设置 → 设备与服务 → 添加集成**。
2. 搜索并选择 **ThinkHome P9S Local**。
3. 选择 **「自动扫描局域网 P9S 网关（推荐）」**（如果已经在路由器后台查到网关 IP，也可以直接选手动输入），大约 2 秒就会添加完成。
4. **稍等 15–45 秒**：后台会自动把你家 P9S 下挂的所有设备陆续扫描出来，刷新页面即可看到全屋灯光、空开、温湿度、空调、地暖和窗帘。
5. 按自己家的房间给每个实体改个名字、分好区域，就可以正常使用了！

---

### 第三步：接入苹果「家庭」App 与 Siri（可选）

1. 在 Home Assistant 里添加官方内置集成 **HomeKit Bridge**。
2. 按需勾选要同步到苹果家庭的设备类型（如 `light`、`switch`、`climate`、`cover`、`sensor`）。
3. 打开 iPhone **「家庭」** App，扫描 HA 左下角通知栏里弹出的二维码（或输入 8 位配对码），就能用 iPhone、Apple Watch、HomePod 和 Siri 语音控制全屋了。

---

## 常见问题（FAQ）

<details>
<summary><b>1. 为什么刚添加完只看到一个网关，没有看到灯和空调？</b></summary>

正常现象，别着急。为了让配网在 2 秒内完成，本集成会在连接 P9S 之后于后台自动扫描全屋总线，通常需要 **15–45 秒**，所有在线设备就会自动逐个冒出来。如果家里后来新接了模块，也可以在集成的 **「配置」** 里勾选 **「立即触发一次 P9S 全总线实时重扫」**。

</details>

<details>
<summary><b>2. 自动扫描没扫到家里的 P9S 网关怎么办？</b></summary>

- 请确认 Home Assistant 和 P9S 网关在**同一个局域网网段**内（如果你是用 Docker 跑 HA，务必使用 `network_mode: host`，否则容器扫不到局域网设备）。
- P9S 的无线/串口模块在空闲时偶尔会有约 15–30 秒的短暂重启窗口，可以等十几秒重新扫描一次；或者直接在路由器管理后台找到 P9S 的 IP，改选「手动输入 IP」添加。

</details>

<details>
<summary><b>3. 还能和原来的 ThinkHome 官方 App 一起用吗？</b></summary>

不建议同时使用。P9S 本地端口同一时间只适合由一个主控端保持长连接，同时开官方 App 可能会互相挤掉线。既然智轩已经倒闭，接进 Home Assistant 之后就可以彻底告别官方 App 了。

</details>

<details>
<summary><b>4. 我家没有地暖或电动窗帘，或者空调房间数量不一样，能用吗？</b></summary>

完全可以。所有实体都根据你家 P9S 实际扫描到的硬件实时生成，家里没装的设备不会乱生成，中央空调也会自动过滤没接室内机的空槽位。

</details>

<details>
<summary><b>5. 家里有新风、背景音乐或其他未列出的 ThinkHome 设备怎么办？</b></summary>

欢迎在 [Issues](https://github.com/yiios/ha-thinkhome-local/issues) 里反馈你的设备型号和现场表现，大家一起把更多智轩硬件补齐！

</details>

---

## 开发者说明 & 协议细节（普通用户可忽略）

<details>
<summary><b>展开查看：局域网通信原理与离线自动化测试</b></summary>

- **通信方式**：纯 Python `asyncio` 直连 P9S 本地 `TCP 3030`（`local_push`，零外部 pip 依赖）。
- **局域网与子设备发现流程**：
  - 网关发现：并发结合 `UDP 1011` 被动信标监听 + 多轮 `TCP 3030`（`CMD 0x02 → CMD 0x03`）握手，兼容 USR-WIFI232 约 15–30 秒空闲重启窗口。
  - 零沙盒全屋子设备发现：每次建连时下发 `CMD 0xFE 0x11` 开启发现标志 + `CMD 0x05(0x01)` 触发 RS-485 总线巡检，收到 `CMD 0x09` 后立即 `CMD 0x0A` 绑定并读取 `CMD 0x07 sub5`（硬件型号/固件版本/物理号），窗口结束后自动 `CMD 0xFE 0x10` 关闭发现标志。
  - 心跳保活：响应每 ~20 秒的 `CMD 0x04` 心跳（回发 `CMD 0x16 0xE9`），不发送会打断轮询的 `CMD 0x08`。
  - DHCP IP 自愈：建连失败或目标 IP 返回的 8 字节 `coord_id` 不匹配时，自动在 `/24` 网段按 `coord_id` 重新定位新 IP 并更新 `ConfigEntry`。
  - 协议能力降级：遇到未收录的新硬件型号时，仍可按 `CMD 0x90` 协议簇（`0x11` 开关 / `0x32` 环境 / `0x39` 电参 / `0x15` 空调 / `0x16` 地暖 / `0x21` 窗帘）自动适配。
- **本地离线测试（无需安装 Home Assistant）**：
  ```bash
  python3 -m unittest discover -s tests -v
  ```

</details>

---

## 免责声明

- 本项目为业主社区自发维护的开源本地集成，与原厂商无任何关联。
- 操作智能断路器（空开）等强电回路前请先确认负载用途，谨慎操作；本软件按 [MIT License](LICENSE) 开源提供，使用风险由使用者自行承担。
