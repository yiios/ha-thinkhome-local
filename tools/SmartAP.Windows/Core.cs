using System;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.RegularExpressions;

namespace SmartAP
{
    internal interface IChannel
    {
        string Exchange(string request, int waitMs);
    }

    internal sealed class Channel : IChannel, IDisposable
    {
        readonly Socket socket = new Socket(AddressFamily.InterNetwork, SocketType.Dgram, ProtocolType.Udp);
        const int Port = 48899;

        public Channel(Link link)
        {
            try
            {
                socket.ExclusiveAddressUse = true;
                socket.SendTimeout = 3000;
                socket.Bind(new IPEndPoint(link.IP, Port));
                socket.Connect(Link.Gateway, Port);
            }
            catch { Dispose(); throw; }
        }

        public string Exchange(string request, int waitMs)
        {
            byte[] bytes = Encoding.ASCII.GetBytes(request);
            try { socket.Send(bytes); }
            finally { Array.Clear(bytes, 0, bytes.Length); }
            if (waitMs == 0) return "";
            socket.ReceiveTimeout = waitMs;
            var buffer = new byte[2048];
            try
            {
                int n = socket.Receive(buffer);
                return Encoding.ASCII.GetString(buffer, 0, n).Trim('\r','\n',' ','\0');
            }
            catch (SocketException e) when (e.SocketErrorCode == SocketError.TimedOut) { return ""; }
        }

        public void Dispose() => socket.Dispose();
    }

    internal static class Setup
    {
        internal static void Validate(string value, bool password = false)
        {
            if (string.IsNullOrWhiteSpace(value) || value.Length < (password ? 8 : 1)
                || value.Length > (password ? 63 : 32) || value.Any(c => c < ' ' || c > '~' || c == ','))
                throw new InvalidOperationException((password ? "密码须为 8–63" : "家庭 Wi-Fi 名称须为 1–32")
                    + " 个英文、数字、空格或半角符号，不能含逗号或全为空格。");
            if (!password && value.Trim().Equals("SmartAP", StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("请填写家庭网络名称，不能填写 SmartAP。");
        }

        internal static string Identify(IChannel channel)
        {
            foreach (var code in new[] { "TH-A11ASSISTHREAD", "HF-A11ASSISTHREAD" })
            for (int i = 0; i < 2; i++)
            {
                var fields = channel.Exchange(code, 1500).Split(',');
                if (fields.Length < 2 || fields[0] != Link.Gateway.ToString()) continue;
                var mac = fields[1].Replace(":", "").Replace("-", "").ToUpperInvariant();
                if (Regex.IsMatch(mac, @"\A[0-9A-F]{12}\z") && mac != "000000000000" && mac != "FFFFFFFFFFFF")
                    return mac;
            }
            throw new InvalidOperationException("未识别到模块。请核对设备型号、热点及连接状态。");
        }

        internal static void Confirm(string mac, string suffix)
        {
            if (!mac.Substring(8).Equals(suffix.Trim(), StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("模块 MAC 末四位不一致，未写入。请核对设备标签。");
        }

        internal static void Write(IChannel channel, Action check, string mac, string suffix,
                                   string ssid, string password, Action<string> progress)
        {
            Validate(ssid);
            Validate(password, true);
            Confirm(mac, suffix);
            check();
            if (Identify(channel) != mac) throw new InvalidOperationException("模块已变化，未写入。");
            check();
            channel.Exchange("+ok", 500);

            void Step(string phase, string command)
            {
                check();
                if (!channel.Exchange(command, 3000).Equals("+ok", StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException(phase + "未获确认，已停止。");
                progress(phase + "已确认");
            }

            Step("配网连接", "AT+\r");
            Step("网络名称", "AT+WSSSID=" + ssid + "\r\n");
            Step("无线密码", "AT+WSKEY=WPA2PSK,AES," + password + "\r\n");
            Step("无线模式", "AT+WMODE=STA\r\n");
            check();
            channel.Exchange("AT+Z\r", 0);
        }
    }
}
