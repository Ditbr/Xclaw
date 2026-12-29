"""Compile local proxy pool sources and supervise their dedicated sing-box process."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import os
import re
import secrets
import select
import socket
import struct
from collections.abc import Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
from time import monotonic
from typing import Any, BinaryIO, Literal, TypedDict

import yaml

from xclaw.config import Settings

PoolID = Literal["ldy", "claw"]
RuntimeState = Literal["disabled", "stopped", "starting", "running", "degraded", "error"]
SourceFormat = Literal["sing-box", "clash"]
POOL_IDS: tuple[PoolID, ...] = ("ldy", "claw")
_PROXY_TYPES = frozenset({
    "vless", "vmess", "trojan", "shadowsocks", "hysteria2", "tuic", "anytls", "socks", "http",
})
_INFO_NODES = (
    "剩余流量", "套餐到期", "到期时间", "重置", "官网", "公告", "过期", "expire", "traffic",
)
_PRIVATE_CIDRS = [
    "100.64.0.0/10", "169.254.0.0/16", "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12",
    "192.168.0.0/16", "::1/128", "fc00::/7", "fe80::/10",
]
_DIRECT_SUFFIXES = [
    "feishu.cn", "larksuite.com", "siliconflow.cn", "qq.com", "ustc.edu.cn", "bochaai.com",
    "pushplus.plus", "aliyun.com", "aliyuncs.com", "gitee.com",
]
_LOCAL_HOST = "127.0.0.1"
_DEFAULT_DNS_TAG = "alidns"
_URLTEST_LIMIT = 24
_RESTART_DELAYS = (2, 5, 15, 30)
_STARTUP_GRACE = 1.5
_PROBE_TTL = 1.0
_PROBE_TIMEOUT = 0.2
_DNS_HEADER = struct.Struct("!6H")
_DNS_RR = struct.Struct("!HHIH")
_DNS_REFRESH = 30.0
_DNS_TIMEOUT = 2.0
_DNS_CHAIN_LIMIT = 8


class ProxyRuntimeError(ValueError):
    """An error with a fixed, public-safe message."""


@dataclass(frozen=True)
class ParsedPoolSource:
    pool_id: PoolID
    label: str
    source_format: SourceFormat
    source_updated_at: str
    outbounds: list[dict[str, Any]] = field(repr=False)
    urltest_tags: list[str] = field(repr=False)
    domain_resolver_tags: set[str] = field(repr=False)


class PoolStatus(TypedDict):
    label: str
    configured: bool
    node_count: int
    urltest_count: int
    listening: bool
    source_format: SourceFormat | None
    source_updated_at: str | None


class RuntimeStatus(TypedDict):
    enabled: bool
    managed: bool
    state: RuntimeState
    uptime_seconds: float | None
    restart_count: int
    last_reload_at: str | None
    last_error: str | None
    pools: dict[PoolID, PoolStatus]


def pool_label(settings: Settings, pool_id: PoolID) -> str:
    return getattr(settings, f"proxy_pool_{pool_id}_label").strip() or f"{pool_id} 代理池"


def _pool_source(settings: Settings, pool_id: PoolID) -> Path | None:
    return getattr(settings, f"proxy_pool_{pool_id}_source")


def _timestamp(seconds: float | None = None) -> str:
    value = datetime.now(UTC) if seconds is None else datetime.fromtimestamp(seconds, UTC)
    return value.isoformat()


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _valid_port(port: Any) -> bool:
    return type(port) is int and 1 <= port <= 65535


def _unique_tag(pool_id: PoolID, name: str, used: set[str]) -> str:
    base = tag = f"{pool_id}-{name}"
    ordinal = 2
    while tag in used:
        tag = f"{base}-{ordinal}"
        ordinal += 1
    used.add(tag)
    return tag


def _sample_tags(tags: list[str]) -> list[str]:
    if len(tags) <= _URLTEST_LIMIT:
        return tags
    return [tags[i * (len(tags) - 1) // (_URLTEST_LIMIT - 1)] for i in range(_URLTEST_LIMIT)]


def _resolver_tag(outbound: dict) -> str:
    value = outbound.get("domain_resolver")
    return _text(_mapping(value).get("server")) if isinstance(value, dict) else _text(value)


def _singbox_outbounds(document: dict, pool_id: PoolID) -> tuple[list[dict], list[str]]:
    rows = document.get("outbounds")
    if not isinstance(rows, list):
        raise ProxyRuntimeError("The sing-box source must contain an outbounds list")

    by_tag: dict[str, dict] = {}
    used = {f"{pool_id}-auto"}
    direct_tags = {"direct"}
    for row in map(_mapping, rows):
        kind, name = _text(row.get("type")), _text(row.get("tag"))
        if kind == "direct" and name:
            direct_tags.add(name)
        if kind in _PROXY_TYPES and name and name not in by_tag:
            by_tag[name] = {**row, "tag": _unique_tag(pool_id, name, used)}

    # The imported config may refer to outbounds outside the supported proxy set.
    # Keep working detours, and discard nodes whose required detours cannot be imported.
    while missing := [
        name for name, row in by_tag.items()
        if (detour := _text(row.get("detour")))
        and detour not in by_tag and detour not in direct_tags
    ]:
        for name in missing:
            del by_tag[name]
    for row in by_tag.values():
        if detour := _text(row.get("detour")):
            row["detour"] = by_tag[detour]["tag"] if detour in by_tag else "direct"

    for row in map(_mapping, rows):
        refs = row.get("outbounds")
        if row.get("type") == "urltest" and isinstance(refs, list):
            tags = list(dict.fromkeys(
                by_tag[ref]["tag"] for ref in map(_text, refs) if ref in by_tag
            ))
            if tags:
                return list(by_tag.values()), _sample_tags(tags)
    outbounds = list(by_tag.values())
    return outbounds, _sample_tags([row["tag"] for row in outbounds])


def _clash_tls(proxy: dict, *, reality: bool = False, fingerprint: bool = True) -> dict:
    tls: dict[str, Any] = {
        "enabled": True,
        "server_name": _text(proxy.get("servername")) or _text(proxy.get("sni")) or proxy["server"],
        "insecure": proxy.get("skip-cert-verify") is True,
    }
    reality_opts = _mapping(proxy.get("reality-opts")) if reality else {}
    client = _text(proxy.get("client-fingerprint")) if fingerprint else ""
    if client or reality:
        tls["utls"] = {"enabled": True, "fingerprint": client or "chrome"}
    if public_key := _text(reality_opts.get("public-key")):
        tls["reality"] = {
            "enabled": True, "public_key": public_key,
            "short_id": _text(reality_opts.get("short-id")),
        }
    return tls


def _clash_transport(proxy: dict) -> dict:
    network = proxy.get("network")
    if network == "grpc":
        opts = _mapping(proxy.get("grpc-opts"))
        return {"type": "grpc", "service_name": _text(opts.get("grpc-service-name"))}
    if network == "ws":
        opts = _mapping(proxy.get("ws-opts"))
        transport = {"type": "ws", "path": _text(opts.get("path")) or "/"}
        if headers := _mapping(opts.get("headers")):
            transport["headers"] = headers
        if type(opts.get("max-early-data")) is int and opts["max-early-data"] > 0:
            transport["max_early_data"] = opts["max-early-data"]
        if header := _text(opts.get("early-data-header-name")):
            transport["early_data_header_name"] = header
        return transport
    if network == "http":
        opts = _mapping(proxy.get("http-opts"))
        paths = opts.get("path")
        path = paths[0] if isinstance(paths, list) and paths else paths
        transport = {"type": "http", "path": _text(path) or "/"}
        if method := _text(opts.get("method")):
            transport["method"] = method
        headers = dict(_mapping(opts.get("headers")))
        for key in tuple(headers):
            if _text(key).lower() == "host":
                hosts = headers.pop(key)
                transport["host"] = [_text(hosts)] if isinstance(hosts, str) else hosts
        if headers:
            transport["headers"] = headers
        return transport
    return {}


def _clash_outbound(proxy: dict) -> dict:
    kind = _text(proxy.get("type")).lower()
    server, port = _text(proxy.get("server")), proxy.get("port")
    if not server or not _valid_port(port):
        return {}
    if kind == "ss":
        kind = "shadowsocks"
    outbound = {"type": kind, "server": server, "server_port": port}
    credential = "uuid" if kind in {"vless", "vmess"} else "password"
    value = _text(proxy.get(credential))
    if not value:
        return {}
    outbound[credential] = value

    if kind == "vless":
        if flow := _text(proxy.get("flow")):
            outbound["flow"] = flow
        if proxy.get("packet-encoding") == "xudp" or proxy.get("xudp") is True:
            outbound["packet_encoding"] = "xudp"
        reality = "reality-opts" in proxy
        if reality or proxy.get("tls") is True:
            outbound["tls"] = _clash_tls(proxy, reality=reality)
    elif kind == "vmess":
        try:
            outbound["alter_id"] = int(proxy.get("alterId", 0))
        except (ValueError, TypeError, OverflowError):
            return {}
        outbound["security"] = _text(proxy.get("cipher")) or "auto"
        if proxy.get("tls") is True:
            outbound["tls"] = _clash_tls(proxy)
    elif kind == "trojan":
        outbound["tls"] = _clash_tls(proxy)
    elif kind == "hysteria2":
        outbound["tls"] = _clash_tls(proxy, fingerprint=False)
    elif kind == "shadowsocks" and (method := _text(proxy.get("cipher"))):
        outbound["method"] = method
    else:
        return {}

    if kind in {"vless", "vmess", "trojan"} and (transport := _clash_transport(proxy)):
        outbound["transport"] = transport
    return outbound


def _clash_outbounds(document: dict, pool_id: PoolID) -> tuple[list[dict], list[str]]:
    rows = document.get("proxies")
    if not isinstance(rows, list):
        raise ProxyRuntimeError("The Clash source must contain a proxies list")
    outbounds = []
    used = {f"{pool_id}-auto"}
    for row in map(_mapping, rows):
        name = _text(row.get("name"))
        if not name or any(marker in name.casefold() for marker in _INFO_NODES):
            continue
        if outbound := _clash_outbound(row):
            outbounds.append({"tag": _unique_tag(pool_id, name, used), **outbound})
    return outbounds, _sample_tags([row["tag"] for row in outbounds])


def load_pool_source(source_path: Path, pool_id: PoolID, label: str) -> ParsedPoolSource:
    suffix = source_path.suffix.lower()
    if suffix not in {".json", ".yaml", ".yml"}:
        raise ProxyRuntimeError("Unsupported proxy pool source format")
    source_format: SourceFormat = "sing-box" if suffix == ".json" else "clash"
    try:
        with source_path.open(encoding="utf-8-sig") as stream:
            updated = _timestamp(os.fstat(stream.fileno()).st_mtime)
            document = json.load(stream) if suffix == ".json" else yaml.safe_load(stream)
    except (OSError, ValueError, OverflowError, RecursionError, yaml.YAMLError):
        raise ProxyRuntimeError("Proxy pool source could not be read or parsed") from None

    parse = _singbox_outbounds if suffix == ".json" else _clash_outbounds
    outbounds, tags = parse(_mapping(document), pool_id)
    return ParsedPoolSource(
        pool_id, label, source_format, updated, outbounds, tags,
        {tag for row in outbounds if (tag := _resolver_tag(row))},
    )


def _listen_address(settings: Settings, pool_id: PoolID) -> tuple[str, int]:
    value = getattr(settings, f"proxy_pool_{pool_id}_listen").strip()
    host, _, raw_port = value.rpartition(":")
    try:
        address = ip_address(host.removeprefix("[").removesuffix("]"))
        port = int(raw_port)
        if not _valid_port(port):
            raise ValueError
    except ValueError:
        raise ProxyRuntimeError("Invalid proxy pool listen address") from None
    return str(address), port


def managed_pool_endpoint(settings: Settings, pool_id: PoolID) -> str:
    if not settings.proxy_runtime_enabled or _pool_source(settings, pool_id) is None:
        return ""
    with suppress(ProxyRuntimeError):
        host, port = _listen_address(settings, pool_id)
        if host in {"0.0.0.0", "::"}:
            host = _LOCAL_HOST if host == "0.0.0.0" else "::1"
        return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    return ""


def build_singbox_config(
    settings: Settings, pools: Mapping[PoolID, ParsedPoolSource], lkg_port: int | None = None,
) -> dict[str, Any]:
    dns_servers: list[dict[str, Any]] = [
        {"tag": _DEFAULT_DNS_TAG, "type": "udp", "server": settings.proxy_runtime_dns_server},
    ]
    resolver_tags = {_DEFAULT_DNS_TAG}
    if lkg_port is not None:
        tag = settings.proxy_runtime_lkg_dns_tag.strip()
        if not tag or tag in resolver_tags or not _valid_port(lkg_port):
            raise ProxyRuntimeError("Invalid last-known-good DNS settings")
        dns_servers.append({
            "tag": tag, "type": "tcp", "server": _LOCAL_HOST, "server_port": lkg_port,
        })
        resolver_tags.add(tag)

    inbounds = []
    outbounds: list[dict[str, Any]] = [{"type": "direct", "tag": "direct"}]
    pool_rules = []
    for pool_id in POOL_IDS:
        pool = pools.get(pool_id)
        if pool is None or not pool.outbounds:
            continue
        host, port = _listen_address(settings, pool_id)
        inbounds.append({
            "type": "mixed", "tag": f"{pool_id}-in", "listen": host, "listen_port": port,
        })
        for outbound in deepcopy(pool.outbounds):
            if _resolver_tag(outbound) not in resolver_tags:
                outbound.pop("domain_resolver", None)
            outbounds.append(outbound)
        outbounds.append({
            "type": "urltest", "tag": f"{pool_id}-auto", "outbounds": list(pool.urltest_tags),
            "url": "https://www.gstatic.com/generate_204", "interval": "2m", "tolerance": 80,
        })
        pool_rules.append({"inbound": [f"{pool_id}-in"], "outbound": f"{pool_id}-auto"})

    active_inbounds = [inbound["tag"] for inbound in inbounds]
    rules = []
    if active_inbounds:
        rules = [
            {"inbound": active_inbounds, "domain_suffix": list(_DIRECT_SUFFIXES),
             "network": "tcp", "action": "resolve", "server": _DEFAULT_DNS_TAG},
            {"ip_is_private": True, "action": "reject"},
            {"ip_cidr": list(_PRIVATE_CIDRS), "action": "reject"},
            {"inbound": active_inbounds, "network": "udp", "action": "reject"},
            {"inbound": active_inbounds, "domain_suffix": list(_DIRECT_SUFFIXES),
             "outbound": "direct"},
            *pool_rules,
        ]
    return {
        "log": {"level": "warn", "timestamp": True},
        "dns": {"servers": dns_servers, "strategy": "ipv4_only"},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {
            "rules": [*rules, {"action": "reject"}],
            "final": "direct",
            "default_domain_resolver": _DEFAULT_DNS_TAG,
        },
    }


def _write_private_json(path: Path, data: Any) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _dns_name_wire(name: str) -> bytes:
    name = name.rstrip(".")
    if not name:
        return b"\0"
    parts = name.encode("idna").split(b".")
    if any(not part or len(part) > 63 for part in parts) or sum(map(len, parts)) + len(parts) > 254:
        raise ValueError("Invalid DNS name")
    return b"".join(bytes([len(part)]) + part for part in parts) + b"\0"


def _read_dns_name(packet: bytes, cursor: int) -> tuple[str, int]:
    labels = []
    consumed = None
    size = 1
    pointers = set()
    while cursor < len(packet):
        start = cursor
        length = packet[cursor]
        cursor += 1
        if length == 0:
            return b".".join(labels).decode("ascii"), consumed or cursor
        if length & 0xC0 == 0xC0 and cursor < len(packet):
            pointer = ((length & 0x3F) << 8) | packet[cursor]
            if pointer >= start or pointer in pointers:
                break
            pointers.add(pointer)
            if consumed is None:
                consumed = cursor + 1
            cursor = pointer
            continue
        size += length + 1
        if length > 63 or size > 255 or cursor + length > len(packet):
            break
        label = packet[cursor:cursor + length]
        if b"." in label:
            break
        labels.append(label)
        cursor += length
    raise ValueError("Invalid DNS name")


def _read_question(packet: bytes) -> tuple[str, int, int, int]:
    name, cursor = _read_dns_name(packet, _DNS_HEADER.size)
    kind, qclass = struct.unpack_from("!HH", packet, cursor)
    return name, kind, qclass, cursor + 4


def _public_ipv4(value: Any) -> IPv4Address | None:
    if not isinstance(value, (str, bytes)):
        return None
    with suppress(ValueError):
        address = IPv4Address(value)
        if address.is_global and not address.is_multicast and not address.is_reserved:
            return address
    return None


def _dns_answer(packet: bytes, query_id: int, name: str) -> tuple[IPv4Address | None, str | None]:
    response_id, flags, questions, count, _, _ = _DNS_HEADER.unpack_from(packet)
    if response_id != query_id or flags & 0xFA0F != 0x8000 or questions != 1:
        raise ValueError("Invalid DNS response")
    question, kind, qclass, cursor = _read_question(packet)
    if (question.lower(), kind, qclass) != (name.lower(), 1, 1):
        raise ValueError("Unmatched DNS response")
    addresses: dict[str, IPv4Address] = {}
    aliases = {}
    for _ in range(count):
        owner, cursor = _read_dns_name(packet, cursor)
        kind, rclass, _, length = _DNS_RR.unpack_from(packet, cursor)
        start = cursor + _DNS_RR.size
        cursor = start + length
        if cursor > len(packet):
            raise ValueError("Invalid DNS record")
        owner = owner.lower()
        if rclass == 1 and kind == 1 and length == 4 and (ip := _public_ipv4(packet[start:cursor])):
            addresses.setdefault(owner, ip)
        if rclass == 1 and kind == 5:
            alias, end = _read_dns_name(packet, start)
            if end != cursor:
                raise ValueError("Invalid DNS alias")
            aliases[owner] = alias.lower()
    current = name.lower()
    for _ in range(_DNS_CHAIN_LIMIT):
        if current in addresses:
            return addresses[current], None
        if current not in aliases:
            return None, current if current != name.lower() else None
        current = aliases[current]
    return None, None


async def _query_dns_packet(server: str, query: bytes, *, tcp: bool) -> bytes:
    async with asyncio.timeout(_DNS_TIMEOUT):
        if tcp:
            reader, writer = await asyncio.open_connection(server, 53)
            try:
                writer.write(struct.pack("!H", len(query)) + query)
                await writer.drain()
                length, = struct.unpack("!H", await reader.readexactly(2))
                return await reader.readexactly(length)
            finally:
                writer.close()
        family = socket.AF_INET6 if ":" in server else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as connection:
            connection.setblocking(False)
            connection.connect((server, 53))
            loop = asyncio.get_running_loop()
            await loop.sock_sendall(connection, query)
            return await loop.sock_recv(connection, 65535)


class _LkgDatagrams(asyncio.DatagramProtocol):
    def __init__(self, server: LkgDnsServer) -> None:
        self._server = server

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self._transport = transport

    def datagram_received(self, data: bytes, address: tuple) -> None:
        if response := self._server.answer(data):
            self._transport.sendto(response, address)


class LkgDnsServer:
    """Serve one configured name locally using a validated last-known-good IPv4 address."""

    def __init__(self, settings: Settings, runtime_dir: Path) -> None:
        try:
            domain = settings.proxy_runtime_lkg_dns_domain.strip()
            if not domain or domain.endswith(".."):
                raise ValueError
            self._domain, _ = _read_dns_name(_dns_name_wire(domain), 0)
            self._domain = self._domain.lower()
            self._upstreams = tuple(str(ip_address(item.strip())) for item in
                                    settings.proxy_runtime_lkg_dns_upstreams.split(",")
                                    if item.strip())
            if not self._upstreams or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in self._domain.split(".")
            ):
                raise ValueError
        except ValueError:
            raise ProxyRuntimeError("Invalid last-known-good DNS settings") from None
        self._cache_file = runtime_dir / "lkg-dns-cache.json"
        self._seed_file = settings.proxy_runtime_lkg_dns_seed_file
        self._ip: IPv4Address | None = None
        self.port: int | None = None
        self._tcp: asyncio.Server | None = None
        self._udp: asyncio.DatagramTransport | None = None
        self._refresh: asyncio.Task | None = None
        self._clients: set[asyncio.Task] = set()

    def _load_seed(self) -> IPv4Address | None:
        for path in (self._cache_file, self._seed_file):
            if path is None:
                continue
            with suppress(OSError, ValueError, RecursionError):
                seed = _mapping(json.loads(path.read_text(encoding="utf-8")))
                if seed.get("domain", self._domain) == self._domain and (
                    ip := _public_ipv4(seed.get("ip"))
                ):
                    return ip
        return None

    async def start(self) -> int:
        if self.port is not None:
            return self.port
        self._ip = await asyncio.to_thread(self._load_seed)
        loop = asyncio.get_running_loop()
        try:
            # A TCP and UDP endpoint use the same numeric port in sing-box.
            for attempt in range(5):
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagrams:
                    datagrams.bind((_LOCAL_HOST, 0))
                    port = datagrams.getsockname()[1]
                    try:
                        self._tcp = await asyncio.start_server(self._accept_tcp, _LOCAL_HOST, port)
                    except OSError:
                        if attempt == 4:
                            raise
                        continue
                    self._udp, _ = await loop.create_datagram_endpoint(
                        lambda: _LkgDatagrams(self), sock=datagrams.dup(),
                    )
                    break
        except (OSError, asyncio.CancelledError) as error:
            await self.stop()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ProxyRuntimeError("Could not start last-known-good DNS") from None
        self.port = port
        self._refresh = asyncio.create_task(self._refresh_loop())
        return port

    async def stop(self) -> None:
        if self._tcp is not None:
            self._tcp.close()
        if self._udp is not None:
            self._udp.close()
            self._udp = None
        tasks = set(self._clients)
        if self._refresh is not None:
            tasks.add(self._refresh)
            self._refresh = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._tcp is not None:
            await self._tcp.wait_closed()
            self._tcp = None
        self.port = None

    def _accept_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._serve_tcp(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)
        task.add_done_callback(lambda _: writer.close())

    async def _serve_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                async with asyncio.timeout(_DNS_TIMEOUT):
                    size, = struct.unpack("!H", await reader.readexactly(2))
                    response = self.answer(await reader.readexactly(size))
                    if not response:
                        break
                    writer.write(struct.pack("!H", len(response)) + response)
                    await writer.drain()
        except (asyncio.IncompleteReadError, OSError, TimeoutError):
            pass

    def answer(self, packet: bytes) -> bytes | None:
        if len(packet) < _DNS_HEADER.size:
            return None
        query_id, flags, questions, _, _, _ = _DNS_HEADER.unpack_from(packet)
        if flags & 0x8000:
            return None
        reply_flags = 0x8480 | (flags & 0x7900)  # Response, authoritative, recursion available.
        try:
            if questions != 1:
                raise ValueError
            name, kind, qclass, _ = _read_question(packet)
            question = _dns_name_wire(name) + struct.pack("!HH", kind, qclass)
        except (ValueError, struct.error):
            return _DNS_HEADER.pack(query_id, reply_flags | 1, 0, 0, 0, 0)
        answer = b""
        if flags & 0x7800 or qclass != 1:
            reply_flags |= 4
        elif name.lower() != self._domain:
            reply_flags |= 3
        elif kind == 1 and self._ip is not None:
            answer = b"\xc0\x0c" + _DNS_RR.pack(1, 1, 30, 4) + self._ip.packed
        return _DNS_HEADER.pack(query_id, reply_flags, 1, bool(answer), 0, 0) + question + answer

    async def _resolve(self, upstream: str) -> IPv4Address | None:
        name = self._domain
        seen = set()
        for _ in range(_DNS_CHAIN_LIMIT):
            if name in seen:
                break
            seen.add(name)
            query_id = secrets.randbits(16)
            query = _DNS_HEADER.pack(query_id, 0x0100, 1, 0, 0, 0)
            query += _dns_name_wire(name) + struct.pack("!HH", 1, 1)
            alias = None
            for tcp in (False, True):
                try:
                    packet = await _query_dns_packet(upstream, query, tcp=tcp)
                    address, alias = _dns_answer(packet, query_id, name)
                except (
                    OSError, TimeoutError, ValueError, struct.error, asyncio.IncompleteReadError,
                ):
                    continue
                if address is not None:
                    return address
                if alias is not None:
                    break
            if alias is None:
                break
            name = alias
        return None

    async def refresh(self) -> None:
        for upstream in self._upstreams:
            address = await self._resolve(upstream)
            if address is None:
                continue
            self._ip = address
            with suppress(OSError):
                await asyncio.to_thread(
                    _write_private_json, self._cache_file,
                    {"ip": str(address), "domain": self._domain},
                )
            return

    async def _refresh_loop(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(_DNS_REFRESH)


def disabled_runtime_status(settings: Settings) -> RuntimeStatus:
    return {
        "enabled": settings.proxy_runtime_enabled,
        "managed": False,
        "state": "stopped" if settings.proxy_runtime_enabled else "disabled",
        "uptime_seconds": None,
        "restart_count": 0,
        "last_reload_at": None,
        "last_error": None,
        "pools": {
            pool_id: {
                "label": _status_label(settings, pool_id),
                "configured": _pool_source(settings, pool_id) is not None,
                "node_count": 0,
                "urltest_count": 0,
                "listening": False,
                "source_format": None,
                "source_updated_at": None,
            }
            for pool_id in POOL_IDS
        },
    }


def _status_label(settings: Settings, pool_id: PoolID) -> str:
    label = pool_label(settings, pool_id)
    if (
        len(label) > 80
        or not all(char.isalnum() or char in " -_（）()" for char in label)
        or re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", label, re.I)
    ):
        return f"{pool_id} 代理池"
    return label


def _tcp_listening(address: tuple[str, int]) -> bool:
    host, port = address
    if host in {"0.0.0.0", "::"}:
        host = _LOCAL_HOST if host == "0.0.0.0" else "::1"
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as connection:
            connection.setblocking(False)
            result = connection.connect_ex((host, port))
            if result == 0:
                return True
            if result not in {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR}:
                return False
            _, ready, _ = select.select([], [connection], [], _PROBE_TIMEOUT)
            return bool(ready) and connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
    except (OSError, ValueError):
        return False


async def _read_stderr(stream: asyncio.StreamReader) -> str | None:
    tail = b""
    while chunk := await stream.read(4096):
        tail = (tail + chunk)[-4096:]
    tail = tail.lower()
    for text, reason in (
        (b"address already in use", "A proxy pool listener is already in use"),
        (b"permission denied", "sing-box could not access a runtime resource"),
        (b"config", "sing-box reported a configuration error"),
    ):
        if text in tail:
            return reason
    return None


@dataclass
class _Child:
    process: asyncio.subprocess.Process
    stderr: asyncio.Task[str | None]


class ProxyPoolRuntimeManager:
    """Own the proxy process, its optional resolver, and a thread-safe public snapshot."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.runtime_dir = settings.proxy_runtime_config_dir or (
            settings.data_dir / "runtime" / "proxy-pools"
        )
        self.config_path = self.runtime_dir / "sing-box.json"
        self._operation_lock = asyncio.Lock()
        self._snapshot_lock = Lock()
        self._probe_lock = Lock()
        self._snapshot = disabled_runtime_status(settings)
        self._snapshot["managed"] = settings.proxy_runtime_enabled
        self._started_at: float | None = None
        self._addresses: dict[PoolID, tuple[str, int]] = {}
        self._next_probe = 0.0
        self._lease: BinaryIO | None = None
        self._dns: LkgDnsServer | None = None
        self._child: _Child | None = None
        self._watchdog: asyncio.Task | None = None
        self._config_warning: str | None = None

    def _set_state(self, state: RuntimeState, error: str | None = None) -> None:
        with self._snapshot_lock:
            self._snapshot.update(state=state, last_error=error)
            if state not in {"running", "degraded"}:
                self._started_at = None
                self._next_probe = 0.0
                for pool in self._snapshot["pools"].values():
                    pool["listening"] = False

    def _load_pools(self) -> tuple[dict[PoolID, ParsedPoolSource], str | None]:
        pools = {}
        warning = None
        for pool_id in POOL_IDS:
            source = _pool_source(self._settings, pool_id)
            if source is None:
                continue
            try:
                pool = load_pool_source(source, pool_id, pool_label(self._settings, pool_id))
                pools[pool_id] = pool
                if not pool.outbounds:
                    warning = f"Pool {pool_id} has no supported proxy nodes"
            except ProxyRuntimeError as error:
                warning = f"Pool {pool_id}: {error}"
        return pools, warning

    def _set_pools(self, pools: dict[PoolID, ParsedPoolSource]) -> None:
        addresses = {
            pool_id: _listen_address(self._settings, pool_id)
            for pool_id, pool in pools.items() if pool.outbounds
        }
        pool_statuses = disabled_runtime_status(self._settings)["pools"]
        for pool_id, pool in pools.items():
            pool_statuses[pool_id].update(
                node_count=len(pool.outbounds), urltest_count=len(pool.urltest_tags),
                source_format=pool.source_format, source_updated_at=pool.source_updated_at,
            )
        with self._snapshot_lock:
            self._snapshot["pools"] = pool_statuses
            self._addresses = addresses
            self._next_probe = 0.0

    def _new_dns(self) -> LkgDnsServer | None:
        if (
            self._settings.proxy_runtime_lkg_dns_domain.strip()
            and self._settings.proxy_runtime_lkg_dns_upstreams.strip()
        ):
            return LkgDnsServer(self._settings, self.runtime_dir)
        return None

    def _acquire_lease(self) -> None:
        if self._lease is not None:
            return
        try:
            self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(
                self.runtime_dir / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600,
            )
            file = os.fdopen(fd, "r+b")
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                file.close()
                raise
        except BlockingIOError:
            raise ProxyRuntimeError("Another process manages the proxy runtime") from None
        except OSError:
            raise ProxyRuntimeError("Could not access the proxy runtime directory") from None
        self._lease = file

    async def _release_resources(self) -> None:
        try:
            if self._dns is not None:
                await self._dns.stop()
                self._dns = None
        finally:
            if self._lease is not None:
                self._lease.close()
                self._lease = None

    async def _spawn(self, command: str, path: Path) -> _Child:
        try:
            process = await asyncio.create_subprocess_exec(
                self._settings.proxy_runtime_bin, command, "-c", str(path),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, ValueError):
            raise ProxyRuntimeError("Could not execute sing-box") from None
        assert process.stderr is not None
        return _Child(process, asyncio.create_task(_read_stderr(process.stderr)))

    @staticmethod
    async def _terminate(child: _Child) -> None:
        process = child.process
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        await child.stderr

    async def check(self) -> None:
        """Validate the local sources and generated config without starting the runtime."""
        pools, warning = await asyncio.to_thread(self._load_pools)
        if warning or not any(pool.outbounds for pool in pools.values()):
            raise ProxyRuntimeError(warning or "No proxy pool source has usable nodes")
        config = build_singbox_config(self._settings, pools, 53 if self._new_dns() else None)
        try:
            with TemporaryDirectory() as directory:
                path = Path(directory) / self.config_path.name
                await asyncio.to_thread(_write_private_json, path, config)
                child = await self._spawn("check", path)
                try:
                    if await asyncio.wait_for(child.process.wait(), timeout=10.0):
                        error = await child.stderr
                        raise ProxyRuntimeError(error or "sing-box rejected the generated config")
                except TimeoutError:
                    raise ProxyRuntimeError("sing-box configuration check timed out") from None
                finally:
                    await self._terminate(child)
        except OSError:
            raise ProxyRuntimeError("Could not write the generated proxy config") from None

    async def _stop_child(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            with suppress(asyncio.CancelledError):
                await self._watchdog
            self._watchdog = None
        if self._child is not None:
            await self._terminate(self._child)
            self._child = None

    async def start(self) -> bool:
        async with self._operation_lock:
            if self._child is not None and self._child.process.returncode is None:
                return True
            return await self._apply()

    async def stop(self) -> bool:
        async with self._operation_lock:
            await self._stop_child()
            await self._release_resources()
            self._set_state("stopped" if self._settings.proxy_runtime_enabled else "disabled")
            return True

    async def restart(self) -> bool:
        async with self._operation_lock:
            return await self._apply(restart=True)

    async def reload(self) -> bool:
        async with self._operation_lock:
            return await self._apply(reload=True)

    async def _apply(self, *, restart: bool = False, reload: bool = False) -> bool:
        if not self._settings.proxy_runtime_enabled:
            return False
        try:
            self._acquire_lease()
            pools, warning = await asyncio.to_thread(self._load_pools)
            if not any(pool.outbounds for pool in pools.values()):
                if self._child is None:
                    self._set_pools(pools)
                raise ProxyRuntimeError(warning or "No proxy pool source has usable nodes")
            if self._dns is None:
                self._dns = self._new_dns()
            port = await self._dns.start() if self._dns else None
            config = build_singbox_config(self._settings, pools, port)
            await asyncio.to_thread(_write_private_json, self.config_path, config)
        except (ProxyRuntimeError, OSError, TypeError, ValueError, RecursionError) as error:
            reason = str(error) if isinstance(error, ProxyRuntimeError) else (
                "Could not write the generated proxy config"
            )
            if self._child is not None and self._child.process.returncode is None:
                self._set_state("degraded", reason)
            else:
                await self._stop_child()
                await self._release_resources()
                self._set_state("error", reason)
            return False

        await self._stop_child()
        self._set_state("starting")
        self._set_pools(pools)
        self._config_warning = warning
        if restart:
            with self._snapshot_lock:
                self._snapshot["restart_count"] += 1
        try:
            child = await self._spawn("run", self.config_path)
        except ProxyRuntimeError as error:
            await self._release_resources()
            self._set_state("error", str(error))
            return False

        self._child = child
        self._watchdog = asyncio.create_task(self._watch(child))
        started = await self._wait_for_start(child)
        if started and reload:
            with self._snapshot_lock:
                self._snapshot["last_reload_at"] = _timestamp()
        return started

    async def _wait_for_start(self, child: _Child) -> bool:
        deadline = monotonic() + _STARTUP_GRACE
        while child.process.returncode is None:
            snapshot = await asyncio.to_thread(self.status)
            if all(pool["listening"] for pool in snapshot["pools"].values() if pool["node_count"]):
                break
            if monotonic() >= deadline:
                break
            await asyncio.sleep(0.05)
        if child.process.returncode is not None:
            self._set_state("error", await child.stderr or "sing-box exited during startup")
            return False
        with self._snapshot_lock:
            self._started_at = monotonic()
            self._snapshot.update(state="running", last_error=self._config_warning)
        return True

    async def _watch(self, child: _Child) -> None:
        delay_index = 0
        while True:
            await child.process.wait()
            error = await child.stderr or "sing-box exited unexpectedly"
            async with self._operation_lock:
                if self._started_at is not None and monotonic() - self._started_at >= 60.0:
                    delay_index = 0
                self._set_state("error", error)
            while True:
                await asyncio.sleep(_RESTART_DELAYS[delay_index])
                delay_index = min(delay_index + 1, len(_RESTART_DELAYS) - 1)
                async with self._operation_lock:
                    self._set_state("starting")
                    with self._snapshot_lock:
                        self._snapshot["restart_count"] += 1
                    try:
                        child = await self._spawn("run", self.config_path)
                    except ProxyRuntimeError as error:
                        self._set_state("error", str(error))
                        continue
                    self._child = child
                    await self._wait_for_start(child)
                    break

    def _refresh_probes(self) -> None:
        if not self._probe_lock.acquire(blocking=False):
            return
        try:
            with self._snapshot_lock:
                if self._snapshot["state"] not in {"starting", "running", "degraded"}:
                    return
                if monotonic() < self._next_probe:
                    return
                addresses = self._addresses
            listening = {pool_id: _tcp_listening(address) for pool_id, address in addresses.items()}
            with self._snapshot_lock:
                if addresses is not self._addresses or self._snapshot["state"] not in {
                    "starting", "running", "degraded",
                }:
                    return
                for pool_id, result in listening.items():
                    self._snapshot["pools"][pool_id]["listening"] = result
                self._next_probe = monotonic() + (
                    0.05 if self._snapshot["state"] == "starting" else _PROBE_TTL
                )
        finally:
            self._probe_lock.release()

    def status(self) -> RuntimeStatus:
        self._refresh_probes()
        with self._snapshot_lock:
            result = deepcopy(self._snapshot)
            started_at = self._started_at
        if started_at is not None:
            result["uptime_seconds"] = round(monotonic() - started_at, 2)
        if result["state"] == "running" and (
            result["last_error"]
            or any(not pool["listening"] for pool in result["pools"].values() if pool["configured"])
        ):
            result["state"] = "degraded"
        return result
