using System;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using SmartAP;

class Tests : IChannel
{
    const string Id = "10.10.100.254,02:00:00:00:AB:CD,unused";
    const string Mac = "02000000ABCD";
    const string Scan = "TH-A11ASSISTHREAD";
    readonly Queue<string> replies = new Queue<string>();
    readonly List<string> sent = new List<string>();
    static int checks;
    static void Assert(bool ok)
    {
        if (!ok) throw new Exception("Assertion failed");
        checks++;
    }
    static void Refuses(Action test)
    {
        try { test(); }
        catch (InvalidOperationException) { checks++; return; }
        throw new Exception("Unexpected acceptance");
    }
    public string Exchange(string text, int wait)
    {
        sent.Add(text);
        return wait == 0 ? "" : replies.Dequeue();
    }
    Tests(params string[] responses) { foreach (var response in responses) replies.Enqueue(response); }
    void Write(Action check, string suffix = "abcd") =>
        Setup.Write(this, check, Mac, suffix, "Test AP", "demo-1234", s => Assert(!s.Contains("demo-1234")));

    static void Main()
    {
        var ok = new Tests(Id, "", "+OK", "+ok", "+ok", "+ok");
        ok.Write(() => {});
        Assert(ok.sent.SequenceEqual(new[] { Scan, "+ok", "AT+\r", "AT+WSSSID=Test AP\r\n",
            "AT+WSKEY=WPA2PSK,AES,demo-1234\r\n", "AT+WMODE=STA\r\n", "AT+Z\r" }));
        var fallback = new Tests("", "bad", Id);
        Assert(Setup.Identify(fallback) == Mac && fallback.sent.Last() == "HF-A11ASSISTHREAD");
        var malformed = new Tests("10.10.100.1," + Mac, "10.10.100.254,000000000000", "10.10.100.254,FFFFFFFFFFFF", "");
        Refuses(() => Setup.Identify(malformed));
        var swap = new Tests(Id.Replace("AB", "EE"));
        Refuses(() => swap.Write(() => {}));
        Assert(swap.sent.SequenceEqual(new[] { Scan }));
        var cancel = new Tests();
        Refuses(() => cancel.Write(() => {}, "0000"));
        Assert(!cancel.sent.Any());
        for (int i = 0; i < 4; i++)
        {
            var failed = new Tests(new[] { Id, "" }.Concat(Enumerable.Repeat("+ok", i)).Append(i%2 == 0 ? "" : "+ERR").ToArray());
            Refuses(() => failed.Write(() => {}));
            Assert(failed.sent.Count == 3 + i && !failed.sent.Contains("AT+Z\r"));
        }
        for (int i = 0; i < 7; i++)
        {
            var moved = new Tests(Id, "", "+ok", "+ok", "+ok", "+ok");
            int n = 0;
            Refuses(() => moved.Write(() => { if (n++ == i) throw new InvalidOperationException(); }));
            Assert(moved.sent.Count == i);
        }
        foreach (var s in new[] { "", " SmartAP ", "x,y", "中文", "abc\r\n", new string('a',33) })
            Refuses(() => Setup.Validate(s));
        foreach (var s in new[] { "1234567", "        ", "12345678,", "abcde中文22", new string('x',64) })
            Refuses(() => Setup.Validate(s, true));
        Setup.Validate(" example ", true);
        Assert(Marshal.OffsetOf<Wifi.Association>("Bssid").ToInt32() == 560);
        var wifi = new Wifi.Association { State = 1, Length = 7, Ssid = Encoding.ASCII.GetBytes("SmartAP"),
                                          Bssid = new byte[] { 2, 3, 4, 5, 6, 7 } };
        Assert(Wifi.ReadBssid(wifi) == "02-03-04-05-06-07");
        wifi.Length++;
        Refuses(() => Wifi.ReadBssid(wifi));
        wifi.Length--;
        wifi.Bssid = new byte[6];
        Refuses(() => Wifi.ReadBssid(wifi));
        var ip = IPAddress.Parse("10.10.100.21");
        Assert(Wifi.IsLocal(ip) && !Wifi.IsLocal(Link.Gateway) && !Wifi.IsLocal(IPAddress.Loopback));
        var link = new Link("a", "WiFi", 2, ip, "a");
        link.Check(link);
        Refuses(() => link.Check(new Link("a", "WiFi", 2, ip, "b")));
        Refuses(() => link.Check(new Link("b", "WiFi", 2, ip, "a")));
        Refuses(() => link.Check(new Link("a", "WiFi", 3, ip, "a")));
        Refuses(() => link.Check(new Link("a", "WiFi", 2, IPAddress.Loopback, "a")));
        Console.WriteLine("SmartAP offline checks passed: " + checks);
    }
}
