"""Offline tests for the standalone Mac script. No radio or device required."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import re
import runpy
import socket
import unittest
from unittest.mock import MagicMock, patch

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/thinkhome_p9s"
HELPER = COMPONENT / "smartap"
LINK = ("10.10.100.17", "02:00:00:00:00:01")
MODULE = b"10.10.100.254,02000000ABCD,example"
SCAN = b"TH-A11ASSISTHREAD"
ACK = b"+ok\r\n"


class SmartAPTests(unittest.TestCase):
    def setUp(self):
        self.api = runpy.run_path(str(HELPER / "SmartAP.command"))["main"].__globals__
        self.sock = MagicMock()
        self.sock.__enter__.return_value = self.sock
        self.out = io.StringIO()
        self.getpass = MagicMock(return_value="test-1234")
        self.connection = MagicMock(return_value=LINK)

    def simulate(self, replies, confirm="abcd"):
        self.sock.recv.side_effect = replies
        with (patch.dict(self.api, wifi_interface=lambda: "en2", connection=self.connection),
              patch("sys.platform", "darwin"), patch("sys.stdin", MagicMock()),
              patch("builtins.input", side_effect=["Test AP", "", confirm]),
              patch("getpass.getpass", self.getpass),
              patch("socket.socket", return_value=self.sock),
              redirect_stdout(self.out)):
            self.api["main"]()

    def sent(self):
        return [c.args[0] for c in self.sock.send.call_args_list]

    def test_success(self):
        self.simulate([MODULE, MODULE, socket.timeout(), ACK, ACK, ACK, ACK])
        self.sock.bind.assert_called_once_with((LINK[0], 48899))
        self.sock.connect.assert_called_once_with(("10.10.100.254", 48899))
        self.assertEqual(self.sent(), [
            SCAN, SCAN, b"+ok", b"AT+\r", b"AT+WSSSID=Test AP\r\n",
            b"AT+WSKEY=WPA2PSK,AES,test-1234\r\n", b"AT+WMODE=STA\r\n", b"AT+Z\r"
        ])
        self.assertNotIn("test-1234", self.out.getvalue())
        self.assertIn("入网尚未验证", self.out.getvalue())

    def test_fallback_and_cancel(self):
        self.simulate([socket.timeout(), b"bad", MODULE], confirm="")
        self.assertEqual(self.sent(), [SCAN, SCAN, b"HF-A11ASSISTHREAD"])
        self.getpass.assert_not_called()

    def test_wrong_module(self):
        with self.assertRaisesRegex(RuntimeError, "模块已变化"):
            self.simulate([MODULE, MODULE.replace(b"ABCD", b"1234")])
        self.assertEqual(self.sent(), [SCAN, SCAN])

    def test_malformed_identity(self):
        with self.assertRaises(RuntimeError):
            self.simulate([b"10.10.100.1,02000000ABCD", b"10.10.100.254,000000000000",
                           b"10.10.100.254,FFFFFFFFFFFF", b"10.10.100.254,bad"])
        self.getpass.assert_not_called()
        self.assertFalse(any(cmd.startswith(b"AT") for cmd in self.sent()))

    def test_link_change_before_password(self):
        self.connection.side_effect = [LINK] * 5 + [None]
        with self.assertRaisesRegex(RuntimeError, "无线连接已变化"):
            self.simulate([MODULE, MODULE, ACK, ACK, ACK])
        self.assertEqual(self.sent()[-1], b"AT+WSSSID=Test AP\r\n")

    def test_no_retries_after_failed_ack(self):
        for index in range(4):
            with self.subTest(index=index):
                self.sock.reset_mock()
                with self.assertRaisesRegex(RuntimeError, "未获确认"):
                    self.simulate([MODULE, MODULE, ACK] + [ACK] * index + [socket.timeout()])
                self.assertEqual(len(self.sent()), 4 + index)
                self.assertNotIn(b"AT+Z\r", self.sent())

    def test_unsafe_input(self):
        validate = self.api["validate"]
        for name in ["", "SmartAP", " x\n", "a,b", "x" * 33, "中文"]:
            with self.assertRaises(ValueError):
                validate(name)
        for value in ["1234567", "12345678,", "abcdefgh\r", "x" * 64]:
            with self.assertRaises(ValueError):
                validate(value, True)
        self.assertEqual(validate(" example ", True), b" example ")

    def test_route_and_interface(self):
        summary = "SSID : SmartAP\n Router : 10.10.100.254\n BSSID : " + LINK[1]
        read = MagicMock(side_effect=["Hardware Port: Wi-Fi\nDevice: en2\n",
                                     summary, LINK[0], "  interface: en2",
                                     summary, LINK[0], "  interface: en20",
                                     summary.replace("SmartAP", "other")])
        with patch.dict(self.api, read=read):
            self.assertEqual(self.api["wifi_interface"](), "en2")
            self.assertEqual(self.api["connection"]("en2"), LINK)
            self.assertIsNone(self.api["connection"]("en2"))
            self.assertIsNone(self.api["connection"]("en2"))

    def test_guide_and_download_links(self):
        images = re.findall(r'<img src="([^"]+)"', (HELPER / "guide.html").read_text())
        self.assertEqual(len(set(images)), 6)
        for src in images:
            self.assertTrue((HELPER / src).is_file())
        for path in [COMPONENT / "strings.json", *COMPONENT.glob("translations/*.json")]:
            data = json.loads(path.read_text())
            for group, step in [("config", "user"), ("options", "init")]:
                desc = data[group]["step"][step]["description"]
                self.assertIn("README.md#smartap", desc)
                version = json.loads((COMPONENT / "manifest.json").read_text())["version"]
                for system in ("Windows", "macOS"):
                    self.assertIn(f"releases/download/v{version}/ThinkHome-SmartAP-{system}-{version}.zip", desc)
