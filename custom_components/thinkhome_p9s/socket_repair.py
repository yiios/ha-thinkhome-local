"""Owner-authorized repair of the USR network form only. No background login."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Network
import re

from .const import DEFAULT_PORT, DOMAIN

PAGE = "/CN/app_config.html"
SAVE = "/CN/do_cmd.html"
# Match the USR form's live addCfg values, never static HTML defaults.
_FIELDS = {
    "net_mode": 0x110C0200, "net_protocol": 0x110B0200,
    "net_port": 0x110D0100, "net_ip": 0x110E0200,
    "tcp_ms": 0x11100100, "tcp_to": 0x110F0100, "tcp_pass": 0x12030100,
    "netb_mode": 0x11110100, "netb_protocol": 0x112E0200,
    "netb_port": 0x11120100, "netb_ip": 0x11130200, "tcpb_to": 0x11140100,
}
_LAN = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_CLOUD = {"p-series.thinkhome.com.cn", "ykx.thinkhome.com.cn"}
_LIMIT = 128 * 1024


class RepairError(Exception):
    """Only constant error keys may reach the UI."""


def parse_network(raw: bytes) -> dict[str, str]:
    """Accept the observed network form only. Never evaluate device scripts."""
    text = raw.decode("latin1")
    form = "<form method=post name=form_net_setting "
    if (len(raw) > _LIMIT or text.count(form) != 1
            or "</form>" not in text.partition(form)[2]
            or text.count("function Apply_3()") != 1
            or not re.search(
                r"function Apply_3\(\)\s*\{\s*var\s+f=document\.form_net_setting;"
                r"[^<]*?form2Cfg\(f\);\s*subForm\(f,'do_cmd\.html',' Application Setting',cPage\);\s*\}",
                text,
            )):
        raise RepairError("unsupported")
    values = {}
    for key, number, value in re.findall(
        r"(?m)^\s*addCfg\('([a-z0-9_]+)',(0x[0-9a-fA-F]{8}),'([^'\r\n]*)'\);", text
    ):
        if key in _FIELDS:
            if key in values or int(number, 16) != _FIELDS[key]:
                raise RepairError("unsupported")
            values[key] = value
    if values.keys() != _FIELDS.keys() or list(values).index("net_mode") > list(values).index("net_port"):
        raise RepairError("unsupported")
    for key in ("net_ip", "netb_ip"):
        if not re.fullmatch(r"[a-zA-Z0-9.-]{1,63}", values[key]):
            raise RepairError("unsupported")
    for key, low, high in (("net_port", 1, 65535), ("netb_port", 1, 65535),
                           ("tcp_ms", 1, 32), ("tcp_to", 0, 600), ("tcpb_to", 0, 600)):
        if not re.fullmatch("[0-9]{1,5}", values[key]) or not low <= int(values[key]) <= high:
            raise RepairError("unsupported")
    if (values["net_mode"] not in ("client", "server") or values["net_protocol"] != "TCP"
            or values["netb_mode"] not in ("0", "1") or values["netb_protocol"] not in ("TCP", "UDP")
            or values["tcp_pass"] != "0"):
        raise RepairError("unsupported")
    return values


def target(before):
    """Never repurpose an edge connection, custom listener or UDP channel."""
    if before["net_mode"] == "server" and before["net_port"] == str(DEFAULT_PORT):
        raise RepairError("already_server")
    if (before["net_mode"] != "client" or before["net_protocol"] != "TCP"
            or before["net_port"] != "4196" or before["net_ip"].lower() not in _CLOUD
            or before["tcp_pass"] != "0"):
        raise RepairError("unsupported")
    return {**before, "net_mode": "server", "net_port": str(DEFAULT_PORT)}


def changes(before):
    """Mirror genForm's changed fields, in the module's order, using fixed IDs."""
    after = target(before)
    return {"CMD": "Application", "GO": "app_config.html",
            "SET0": f"{_FIELDS['net_mode']}={after['net_mode']}", "SET1": f"{_FIELDS['net_port']}={after['net_port']}"}


@dataclass(frozen=True, repr=False)
class Module:
    host: str
    username: str = field(repr=False)
    password: str = field(repr=False)

    def __post_init__(self):
        ip = IPv4Address(self.host)
        if str(ip) != self.host or not any(ip in lan for lan in _LAN):
            raise RepairError("unsupported")
        if (not self.username or not self.password or ":" in self.username
                or any(not v.isascii() or not v.isprintable() or len(v) > 128
                       for v in (self.username, self.password))):
            raise RepairError("credentials")

    async def _request(self, data=None, *, challenge=False):
        import aiohttp

        url = f"http://{self.host}{SAVE if data else PAGE}"
        headers = {"Connection": "close", "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
        if not challenge:
            if hasattr(aiohttp, "encode_basic_auth"):
                headers["Authorization"] = aiohttp.encode_basic_auth(self.username, self.password)
            else:
                headers["Authorization"] = aiohttp.BasicAuth(self.username, self.password).encode()
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=8, connect=3),
                cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False,
            ) as session:
                async with session.request(
                    "POST" if data else "GET", url, data=data, headers=headers, allow_redirects=False,
                ) as resp:
                    if challenge:
                        if (resp.status != 401 or resp.headers.get("WWW-Authenticate") != 'Basic realm="USR_module"'):
                            raise RepairError("unsupported")
                        return
                    if resp.status in (401, 403):
                        raise RepairError("credentials")
                    if data:
                        # A redirect may point to the result page. Never follow it.
                        if resp.status not in (200, 204, 302, 303):
                            raise RepairError("uncertain")
                        return
                    if resp.status != 200:
                        raise RepairError("unsupported")
                    raw = bytearray()
                    async for part in resp.content.iter_chunked(4096):
                        raw.extend(part)
                        if len(raw) > _LIMIT:
                            raise RepairError("unsupported")
                    return parse_network(bytes(raw))
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
            raise RepairError("unreachable") from None

    async def read(self):
        await self._request(challenge=True)
        return await self._request()

    async def apply(self, before):
        # Exactly one submission. A transport failure cannot prove it failed.
        data = changes(before)
        try:
            await self._request(data)
            await asyncio.sleep(0.5)
            if await self._request() != target(before):
                raise RepairError("uncertain")
        except RepairError:
            raise RepairError("uncertain") from None


async def backup(hass, host, before):
    """Save only the network settings, never the page or credentials."""
    from homeassistant.helpers.storage import Store

    key = f"{DOMAIN}.socket_backup.{host}"
    record = {name: before[name] for name in _FIELDS}
    try:
        await Store(hass, 1, key, private=True, atomic_writes=True).async_save(record)
        if await Store(hass, 1, key, private=True).async_load() != record:
            raise RepairError("backup_failed")
    except Exception:
        raise RepairError("backup_failed") from None
