using System;
using System.Drawing;
using System.Net.Sockets;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace SmartAP
{
    internal sealed class Wizard : Form
    {
        [STAThread]
        static void Main()
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new Wizard());
        }

        readonly Color teal = Color.FromArgb(14, 98, 87);
        readonly TextBox ssid = new TextBox(), suffix = new TextBox { MaxLength = 4 },
            password = new TextBox { UseSystemPasswordChar = true };
        readonly Label details = new Label(), status = new Label();
        readonly Button find = new Button(), write = new Button();
        readonly TableLayoutPanel layout = new TableLayoutPanel();
        Link target;
        string mac;
        bool busy;

        Wizard()
        {
            Text = "ThinkHome Local   /   SmartAP  1.0.1b2   ·   测试版";
            Font = new Font("Microsoft YaHei UI", 10);
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Color.White;
            ForeColor = Color.FromArgb(29, 49, 52);
            AutoScaleMode = AutoScaleMode.Dpi;
            AutoScaleDimensions = new SizeF(96,96);
            ClientSize = new Size(600, 630);
            AutoScroll = true;
            layout.AutoSize = true;
            layout.Dock = DockStyle.Top;
            layout.Padding = new Padding(24, 14, 24, 14);
            layout.ColumnCount = 2;
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            Controls.Add(layout);

            Heading("1   填写目标家庭网络");
            Note("先打开同目录的 guide.html。仅支持 WPA2-Personal / AES。\n请先核对 P8S 是否已通过网线联网。已联网请直接回 HA 添加。");
            Field("家庭 Wi-Fi 名称", ssid);
            Heading("2   在 Windows 中连接 SmartAP");
            Note("只开启目标网关热点。切换 Wi-Fi 时远程协助可能中断。\n连接后即使显示无互联网也请保持连接，再点下方按钮。");
            ActionButton(find, "识别网关（只读）", Identify);
            details.Text = "等待连接 SmartAP";
            Full(details);
            Heading("3   核对设备并写入");
            Note("请与设备标签或现场记录核对模块 MAC，无法核对请关闭窗口。\n密码将通过热点明文发送。仅在可信现场使用，写入会覆盖原设置。");
            Field("模块 MAC 末四位", suffix);
            Field("家庭 Wi-Fi 密码", password);
            ActionButton(write, "确认写入并请求重启", Write);
            status.Text = "P8S / P9S 正在测试中。请由现场人员输入密码。";
            Full(status);
            ssid.TextChanged += (s, e) =>
            {
                if (target == null) return;
                ResetFields();
                Enable(false);
                status.Text = "网络名称已更改，请重新识别网关。";
            };
            Enable(false);
            FormClosing += (s, e) => { if (busy && e.CloseReason == CloseReason.UserClosing) e.Cancel = true; };
        }

        void Full(Control item)
        {
            item.AutoSize = true;
            item.Anchor = AnchorStyles.Left | AnchorStyles.Right;
            item.Margin = new Padding(2, 5, 2, 5);
            if (item is Label label) label.UseMnemonic = false;
            layout.Controls.Add(item);
            layout.SetColumnSpan(item, 2);
        }
        void Heading(string text) => Full(new Label { Text = text, ForeColor = teal, Font = new Font(Font, FontStyle.Bold) });
        void Note(string text) => Full(new Label { Text = text });
        void Field(string name, TextBox box)
        {
            layout.Controls.Add(new Label { Text = name, AutoSize = true, Anchor = AnchorStyles.Left });
            box.Anchor = AnchorStyles.Left | AnchorStyles.Right;
            layout.Controls.Add(box);
        }
        void ActionButton(Button button, string name, EventHandler click)
        {
            button.FlatStyle = FlatStyle.Flat;
            button.BackColor = teal;
            button.ForeColor = Color.White;
            button.Text = name;
            button.Padding = new Padding(4);
            button.Click += click;
            Full(button);
        }
        void Enable(bool ready)
        {
            ssid.ReadOnly = busy;
            find.Enabled = !busy;
            suffix.Enabled = password.Enabled = write.Enabled = ready && !busy;
        }
        void ResetFields()
        {
            target = null;
            mac = null;
            password.Clear();
            suffix.Clear();
            details.Text = "等待识别 SmartAP";
        }
        void Fail(Exception e, bool writing)
        {
            string reason = e is InvalidOperationException ? e.Message :
                e is SocketException se ? "网络通信失败，Windows 错误码 " + se.ErrorCode + "。请检查热点和端口占用。" :
                "无法读取网络状态，请检查无线网卡及系统权限。";
            status.ForeColor = Color.Maroon;
            status.Text = reason + (writing ? "\n部分设置可能已生效，请先核对网关状态再重试。" : "");
        }
        async void Identify(object sender, EventArgs e)
        {
            ResetFields();
            busy = true;
            Enable(false);
            status.ForeColor = teal;
            status.Text = "正在读取热点和模块信息…";
            try
            {
                Setup.Validate(ssid.Text);
                var link = await Task.Run(Wifi.Current);
                mac = await Task.Run(() =>
                {
                    using (var channel = new Channel(link))
                    {
                        var result = Setup.Identify(channel);
                        link.Check(Wifi.Current());
                        return result;
                    }
                });
                target = link;
                details.Text = "模块 MAC    " + mac + "\n网卡    " + link.Name + "    ·    热点 BSSID    " + link.Bssid;
                status.Text = "请核对模块 MAC。更改家庭网络名称后需重新识别。";
                find.Text = "重新识别网关（只读）";
            }
            catch (Exception ex) { Fail(ex, false); }
            finally { busy = false; Enable(target != null); }
        }
        async void Write(object sender, EventArgs e)
        {
            bool started = false;
            try
            {
                var name = ssid.Text;
                var code = suffix.Text;
                Setup.Confirm(mac, code);
                Setup.Validate(password.Text, true);
                if (MessageBox.Show(this, "将覆盖模块 " + mac + " 的 Wi-Fi 设置并请求重启。\n家庭网络「" + name +
                    "」\n请确认设备和网络无误，继续写入吗？", "确认配网", MessageBoxButtons.YesNo,
                    MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
                busy = started = true;
                Enable(false);
                status.ForeColor = teal;
                status.Text = "正在复核连接…";
                var secret = password.Text;
                password.Clear();
                try
                {
                    await Task.Run(() =>
                    {
                        target.Check(Wifi.Current());
                        using (var channel = new Channel(target))
                            Setup.Write(channel, () => target.Check(Wifi.Current()), mac, code, name, secret,
                                msg => Invoke(new Action(() => status.Text = msg)));
                    });
                }
                finally { secret = null; }
                status.Text = "已请求重启，入网尚未验证。请切回家庭网络，在路由器确认网关 IP，再回 HA 添加。";
                MessageBox.Show(this, status.Text, "配网设置已接收");
            }
            catch (Exception ex) { Fail(ex, started); }
            finally
            {
                password.Clear();
                if (started)
                {
                    ResetFields();
                    busy = false;
                    Enable(false);
                }
            }
        }
    }
}
