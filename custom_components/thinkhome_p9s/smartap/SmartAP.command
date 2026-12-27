#!/usr/bin/env python3
"""Interactive macOS helper. Run on the Mac, never inside Home Assistant."""
import getpass
import re
import socket
import subprocess
import sys
import time
import warnings

AP = "10.10.100.254"
PORT = 48899


def read(*args):
    return subprocess.check_output(
        args, text=True, stderr=subprocess.DEVNULL, timeout=5
    ).strip()


def wifi_interface():
    ports = read("/usr/sbin/networksetup", "-listallhardwareports")
    matches = re.findall(r"^Hardware Port: (?:Wi-Fi|AirPort)\nDevice: (en\d+)$", ports, re.M)
    if len(matches) != 1:
        raise RuntimeError("无法确定唯一的 Mac 无线网卡，已停止。")
    return matches[0]


def connection(interface):
    try:
        summary = read("/usr/sbin/ipconfig", "getsummary", interface)
        info = dict(line.strip().split(" : ", 1) for line in summary.splitlines()
                    if " : " in line.strip())
        if info.get("SSID") != "SmartAP" or info.get("Router") != AP:
            return None
        bssid = info.get("BSSID", "")
        if not re.fullmatch(r"(?:[0-9a-fA-F]{1,2}:){5}[0-9a-fA-F]{1,2}", bssid):
            return None
        ip = read("/usr/sbin/ipconfig", "getifaddr", interface)
        route = read("/sbin/route", "-n", "get", AP)
        if ip.startswith("10.10.100.") and any(
            line.strip() == "interface: " + interface for line in route.splitlines()
        ):
            return ip, bssid
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def validate(text, password=False):
    low, high = (8, 63) if password else (1, 32)
    if not (low <= len(text) <= high and text.isascii() and text.isprintable()
            and "," not in text and text.strip()):
        label = "密码" if password else "网络名称"
        raise ValueError(f"{label}须为 {low}–{high} 个可打印 ASCII 字符，不能含逗号或全为空格。")
    if not password and text.strip().casefold() == "smartap":
        raise ValueError("请输入家庭 Wi-Fi 名称，不能填写 SmartAP。")
    return text.encode("ascii")


def receive(sock, timeout):
    sock.settimeout(timeout)
    try:
        return sock.recv(2048).strip(b"\r\n \x00")
    except socket.timeout:
        return b""


def identify(sock):
    for code in (b"TH-A11ASSISTHREAD", b"HF-A11ASSISTHREAD"):
        for _ in range(2):
            sock.send(code)
            fields = receive(sock, 1.5).split(b",")
            if len(fields) < 2 or fields[0] != AP.encode():
                continue
            mac = fields[1].replace(b":", b"").replace(b"-", b"").upper()
            if re.fullmatch(rb"[0-9A-F]{12}", mac) and mac not in (b"0"*12, b"F"*12):
                return mac.decode()
    raise RuntimeError("模块未返回可识别的信息，未写入。请核对型号及热点。")


def provision(sock, interface, link, mac, ssid, password):
    def check():
        if connection(interface) != link:
            raise RuntimeError("无线连接已变化，已停止。")

    check()
    if identify(sock) != mac:
        raise RuntimeError("模块已变化，未写入。")
    check()
    sock.send(b"+ok")
    receive(sock, 0.5)
    for phase, command in (
        ("检查配网连接", b"AT+\r"),
        ("写入网络名称", b"AT+WSSSID=" + ssid + b"\r\n"),
        ("写入无线密码", b"AT+WSKEY=WPA2PSK,AES," + password + b"\r\n"),
        ("切换到无线客户端模式", b"AT+WMODE=STA\r\n"),
    ):
        check()
        sock.send(command)
        if receive(sock, 3).lower() != b"+ok":
            raise RuntimeError(phase + "未获确认，已停止。")
        print("✓", phase, flush=True)
    check()
    sock.send(b"AT+Z\r")


def main():
    if sys.platform != "darwin" or not sys.stdin.isatty():
        raise RuntimeError("请在 Mac 终端中运行本脚本。")
    print("ThinkHome Local · SmartAP 无线配网测试版（P8S / P9S，未完成真机验收）")
    print("先看同目录的 guide.html。只支持 WPA2-Personal / AES，设置会经热点明文传输。")
    print("请在可信现场操作，只开启目标设备的热点。不要在 HA 主机上运行。")
    interface = wifi_interface()
    ssid = validate(input("家庭 Wi-Fi 名称 › "))
    print("请在 Mac 上连接 SmartAP，连接后按回车。")
    input()
    for _ in range(15):
        link = connection(interface)
        if link:
            break
        time.sleep(1)
    else:
        raise RuntimeError("未确认 SmartAP、BSSID 和无线网卡路由，未写入。请检查 Wi-Fi 和 VPN。")

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((link[0], PORT))
        sock.connect((AP, PORT))
        mac = identify(sock)
        print(f"家庭 Wi-Fi「{ssid.decode()}」 · 网卡 {interface} · 热点 BSSID {link[1]}")
        print(f"模块 MAC {mac}。请与设备标签或现场记录核对，无法确认请直接回车取消。")
        if input("将覆盖网关 Wi-Fi 并请求重启。确认请输入模块 MAC 后 4 位 › ").strip().upper() != mac[-4:]:
            print("已取消，未写入。")
            return
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = validate(getpass.getpass("家庭 Wi-Fi 密码（隐藏输入） › "), password=True)
        provision(sock, interface, link, mac, ssid, password)
    print("模块已确认设置，已请求重启。入网尚未验证。")
    print("请切回家庭 Wi-Fi，在路由器无线客户端中核对网关，再回 HA 查找或确认原条目恢复。")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\n已取消。已发送的设置可能仍然生效。")
    except getpass.GetPassWarning:
        sys.exit("终端无法隐藏输入，未写入。")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"未完成。{error} 若已开始写入，请先检查网关状态再重试。")
