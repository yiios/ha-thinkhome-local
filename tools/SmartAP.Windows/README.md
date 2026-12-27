# SmartAP for Windows

Windows 10（含 LTSC）和 Windows 11 使用同一个离线包。电脑需要可用的 Wi-Fi 网卡和 .NET Framework 4.7.2 或更高版本。从预发布页下载 Windows 离线包，完整解压后先看 guide.html。Windows 版本未签名，尚待真机验收。

在仓库根目录使用 .NET 8 SDK 构建，首次还原需从 NuGet 获取微软的 .NET Framework 4.7.2 引用程序集。

~~~sh
dotnet build tools/SmartAP.Windows -c Release
dotnet run --project tests/SmartAP.Windows -c Release
~~~

将 tools/SmartAP.Windows/bin/Release/net472 下的 SmartAP.exe、SmartAP.exe.config 与 custom_components/thinkhome_p9s/smartap 下的 guide.html、images 一起分发。测试使用模拟通道，不查询无线网卡，不连接真实设备。

助手仅通过当前 SmartAP 网卡向固定热点网关发起单播。识别阶段不发送家庭网络设置，写入前检查网卡、路由、BSSID 和模块 MAC。Wi-Fi 密码由现场用户在遮罩框中输入，不写文件或传给 HA。热点通信为明文，MAC 核对不能替代安全认证，务必在可信现场操作。收到模块确认和发送重启请求后，仍需验证家庭路由器上的实际入网状态。
