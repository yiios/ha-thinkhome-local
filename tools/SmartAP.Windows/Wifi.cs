using System;
using System.Linq;
using System.Net;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;

namespace SmartAP
{
    internal sealed class Link
    {
        internal static readonly IPAddress Gateway = IPAddress.Parse("10.10.100.254");
        internal readonly IPAddress IP;
        internal readonly string Adapter, Name, Bssid;
        internal readonly int Index;

        internal Link(string adapter, string name, int index, IPAddress ip, string bssid)
        {
            Adapter = adapter; Name = name; Index = index; IP = ip; Bssid = bssid;
        }

        internal void Check(Link current)
        {
            if (current.Adapter != Adapter || current.Index != Index || !current.IP.Equals(IP) || current.Bssid != Bssid)
                throw new InvalidOperationException("无线网卡、地址或热点已变化，已停止。");
        }
    }

    internal static class Wifi
    {
        // WLAN_CONNECTION_ATTRIBUTES through the end of dot11Bssid (Windows SDK wlanapi.h).
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        internal struct Association
        {
            internal uint State, Mode;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] internal string Profile;
            internal uint Length;
            [MarshalAs(UnmanagedType.ByValArray, SizeConst = 32)] internal byte[] Ssid;
            internal uint BssType;
            [MarshalAs(UnmanagedType.ByValArray, SizeConst = 6)] internal byte[] Bssid;
        }

        [DllImport("wlanapi.dll")] static extern uint WlanOpenHandle(uint version, IntPtr reserved, out uint negotiated, out IntPtr client);
        [DllImport("wlanapi.dll")] static extern uint WlanCloseHandle(IntPtr client, IntPtr reserved);
        [DllImport("wlanapi.dll")] static extern uint WlanQueryInterface(IntPtr client, ref Guid id, uint opcode,
            IntPtr reserved, out uint size, out IntPtr data, IntPtr type);
        [DllImport("wlanapi.dll")] static extern void WlanFreeMemory(IntPtr data);
        [DllImport("iphlpapi.dll")] static extern uint GetBestInterface(uint dest, out uint index);

        internal static string ReadBssid(Association info)
        {
            if (info.State != 1 || info.Length != 7 || !info.Ssid.Take(7).SequenceEqual(Encoding.ASCII.GetBytes("SmartAP"))
                || info.Bssid.All(x => x == 0) || info.Bssid.All(x => x == 255))
                throw new InvalidOperationException("请连接名为 SmartAP 的无线热点，再点识别。");
            return BitConverter.ToString(info.Bssid);
        }

        static string Bssid(Guid id)
        {
            if (WlanOpenHandle(2, IntPtr.Zero, out _, out var client) != 0)
                throw new InvalidOperationException("无法读取无线网卡，请检查 Windows WLAN 服务。");
            try
            {
                const uint CurrentConnection = 7;
                var result = WlanQueryInterface(client, ref id, CurrentConnection, IntPtr.Zero, out var size, out var data, IntPtr.Zero);
                if (result == 5) throw new InvalidOperationException("Windows 拒绝读取热点。请检查「设置 → 隐私和安全性 → 位置」中的桌面应用权限。");
                if (result != 0) throw new InvalidOperationException("无法确认当前热点，请重新连接 SmartAP。");
                try
                {
                    if (size < Marshal.SizeOf<Association>()) throw new InvalidOperationException("无法读取无线连接状态。");
                    return ReadBssid(Marshal.PtrToStructure<Association>(data));
                }
                finally { WlanFreeMemory(data); }
            }
            finally { WlanCloseHandle(client, IntPtr.Zero); }
        }

        internal static bool IsLocal(IPAddress ip)
        {
            var b = ip.GetAddressBytes();
            return b.Length == 4 && b[0] == 10 && b[1] == 10 && b[2] == 100 && b[3] > 0 && b[3] < 254;
        }

        internal static Link Current()
        {
            var wifi = NetworkInterface.GetAllNetworkInterfaces()
                .Where(n => n.NetworkInterfaceType == NetworkInterfaceType.Wireless80211).ToArray();
            if (wifi.Length == 0) throw new InvalidOperationException("没找到无线网卡。请启用 Wi-Fi 或换用带无线网卡的电脑。");
            var candidates = (from nic in wifi
                where nic.OperationalStatus == OperationalStatus.Up && nic.Supports(NetworkInterfaceComponent.IPv4)
                let props = nic.GetIPProperties()
                where props.GatewayAddresses.Any(g => g.Address.Equals(Link.Gateway))
                from a in props.UnicastAddresses
                where IsLocal(a.Address)
                select new { nic, a.Address, props.GetIPv4Properties().Index }).ToArray();
            if (candidates.Length != 1)
                throw new InvalidOperationException("未确认唯一 SmartAP 连接。请连接热点，等 10 秒再试，检查是否有多张无线网卡连接热点。");
            var selected = candidates[0];
            var dest = BitConverter.ToUInt32(Link.Gateway.GetAddressBytes(), 0);
            if (GetBestInterface(dest, out var index) != 0 || index != selected.Index)
                throw new InvalidOperationException("网关路由未指向所选无线网卡，请检查 VPN 或其他网络连接。");
            return new Link(selected.nic.Id, selected.nic.Name, selected.Index, selected.Address, Bssid(Guid.Parse(selected.nic.Id)));
        }
    }
}
