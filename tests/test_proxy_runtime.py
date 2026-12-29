"""Managed proxy pools without a real sing-box binary or external DNS service."""

import asyncio
import json
import os
import signal
import socket
import stat
import struct
import sys
from ipaddress import IPv4Address

import pytest
import yaml
from typer.testing import CliRunner

from xclaw import proxy_runtime
from xclaw.cli import app
from xclaw.config import Settings
from xclaw.network_policy import NETWORK_POLICY_KEY, network_policy_payload
from xclaw.proxy_runtime import (
    LkgDnsServer,
    ProxyPoolRuntimeManager,
    ProxyRuntimeError,
    build_singbox_config,
    load_pool_source,
)
from xclaw.storage.db import Database

HOST = "node.example.test"
SOURCE_TAG = "test-node-resolver"
NODE_ID = "00000000-0000-0000-0000-000000000000"
NODE_PASSWORD = "fixture-password"
PROXY_URL = "http://fixture-user:fixture-password@proxy.example.test:8080"
TEST_IP = IPv4Address("198.51.100.20")
OTHER_TEST_IP = IPv4Address("198.51.100.21")
DNS_HEADER = struct.Struct("!6H")
DNS_RR = struct.Struct("!HHIH")


def clash_node(name, kind="ss", **options):
    return {
        "name": name, "type": kind, "server": HOST, "port": 8443,
        "password": NODE_PASSWORD, "cipher": "aes-128-gcm", **options,
    }


def write_clash(path, nodes):
    path.write_text(yaml.safe_dump({"proxies": nodes}, allow_unicode=True), encoding="utf-8")
    return path


def write_singbox(path, nodes):
    path.write_text(json.dumps({"outbounds": nodes}), encoding="utf-8")
    return path


def test_load_clash_supported_nodes(tmp_path):
    source = write_clash(tmp_path / "source.yaml", [
        clash_node("reality", "vless", uuid=NODE_ID, flow="xtls-rprx-vision", **{
            "packet-encoding": "xudp", "servername": "tls.example.test",
            "reality-opts": {"public-key": "fixture-public-key", "short-id": "00"},
        }),
        clash_node("websocket", "trojan", sni="ws.example.test", network="ws", **{
            "skip-cert-verify": True, "client-fingerprint": "firefox",
            "ws-opts": {"path": "/test", "headers": {"Host": "ws.example.test"}},
        }),
        clash_node("grpc", "vmess", uuid=NODE_ID, alterId="0", cipher="", tls=True,
                   network="grpc", **{"grpc-opts": {"grpc-service-name": "fixture"}}),
        clash_node("http", "vless", uuid=NODE_ID, network="http", **{
            "http-opts": {"method": "GET", "path": ["/fixture"], "headers": {
                "Host": ["http.example.test"], "X-Example": ["one"],
            }},
        }),
        clash_node("ss"),
        clash_node("hysteria", "hysteria2"),
        clash_node("剩余流量 fixture"),
        clash_node("Traffic Information"),
        clash_node("Expire notice"),
        clash_node("bad server", server=None),
        clash_node("bad port", port=65536),
        clash_node("boolean port", port=True),
        clash_node("bad uuid", "vless"),
        clash_node("unknown", "wireguard"),
        {},
    ])
    parsed = load_pool_source(source, "ldy", "Fixture")
    assert (parsed.label, parsed.source_format) == ("Fixture", "clash")
    assert parsed.source_updated_at
    reality, trojan, vmess, http, ss, hysteria = parsed.outbounds
    assert reality == {
        "type": "vless", "tag": "ldy-reality", "server": HOST, "server_port": 8443,
        "uuid": NODE_ID, "flow": "xtls-rprx-vision", "packet_encoding": "xudp",
        "tls": {
            "enabled": True, "server_name": "tls.example.test", "insecure": False,
            "utls": {"enabled": True, "fingerprint": "chrome"},
            "reality": {"enabled": True, "public_key": "fixture-public-key", "short_id": "00"},
        },
    }
    assert trojan["type"] == "trojan"
    assert trojan["password"] == NODE_PASSWORD
    assert trojan["tls"]["insecure"] is True
    assert trojan["tls"]["utls"]["fingerprint"] == "firefox"
    assert trojan["transport"] == {
        "type": "ws", "path": "/test", "headers": {"Host": "ws.example.test"},
    }
    assert (vmess["uuid"], vmess["security"], vmess["alter_id"]) == (NODE_ID, "auto", 0)
    assert vmess["tls"]["enabled"] is True
    assert vmess["transport"] == {"type": "grpc", "service_name": "fixture"}
    assert http["transport"] == {
        "type": "http", "path": "/fixture", "method": "GET",
        "host": ["http.example.test"], "headers": {"X-Example": ["one"]},
    }
    assert ss["type"] == "shadowsocks" and ss["method"] == "aes-128-gcm"
    assert hysteria["type"] == "hysteria2"
    assert hysteria["tls"] == {"enabled": True, "server_name": HOST, "insecure": False}
    assert parsed.urltest_tags == [row["tag"] for row in parsed.outbounds]
    assert parsed.domain_resolver_tags == set()


def test_clash_urltest_sampling_spans_source(tmp_path):
    source = write_clash(tmp_path / "source.yml", [clash_node(f"n-{i}") for i in range(60)])
    parsed = load_pool_source(source, "claw", "Fixture")
    assert len(parsed.outbounds) == 60
    indexes = [int(tag.rsplit("-", 1)[1]) for tag in parsed.urltest_tags]
    assert len(indexes) == 24 and indexes[0] == 0 and indexes[-1] == 59
    assert {b - a for a, b in zip(indexes, indexes[1:], strict=False)} == {2, 3}


def test_singbox_import_prefers_urltest_and_rewrites_references(tmp_path):
    source = write_singbox(tmp_path / "source.json", [
        {"type": "direct", "tag": "original-direct"},
        {"type": "selector", "tag": "ignore"},
        {"type": "http", "tag": "one", "server": HOST, "server_port": 8080},
        {"type": "socks", "tag": "two", "server": HOST, "server_port": 1080,
         "detour": "one", "domain_resolver": {"server": SOURCE_TAG, "strategy": "ipv4_only"}},
        {"type": "anytls", "tag": "auto", "server": HOST, "server_port": 443,
         "detour": "original-direct", "domain_resolver": "unknown"},
        {"type": "tuic", "tag": "bad", "detour": "ignore"},
        {"type": "urltest", "tag": "existing",
         "outbounds": ["two", "ignore", "bad", "two", "auto"]},
    ])
    parsed = load_pool_source(source, "claw", "Fixture")
    assert parsed.source_format == "sing-box"
    assert [row["tag"] for row in parsed.outbounds] == ["claw-one", "claw-two", "claw-auto-2"]
    assert parsed.urltest_tags == ["claw-two", "claw-auto-2"]
    assert parsed.outbounds[1]["detour"] == "claw-one"
    assert parsed.outbounds[2]["detour"] == "direct"
    assert parsed.domain_resolver_tags == {SOURCE_TAG, "unknown"}


def test_config_orders_private_and_udp_rejection_before_routing(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, proxy_runtime_lkg_dns_tag=SOURCE_TAG,
        proxy_runtime_dns_server="198.51.100.53",
    )
    ldy = load_pool_source(write_clash(tmp_path / "ldy.yaml", [clash_node("one")]), "ldy", "A")
    claw = load_pool_source(write_singbox(tmp_path / "claw.json", [
        {"type": "http", "tag": "one", "server": HOST, "server_port": 8080,
         "domain_resolver": SOURCE_TAG},
        {"type": "http", "tag": "two", "server": HOST, "server_port": 8080,
         "domain_resolver": "unknown"},
    ]), "claw", "B")
    pools = {"ldy": ldy, "claw": claw}

    without_lkg = build_singbox_config(settings, pools)
    assert len(without_lkg["dns"]["servers"]) == 1
    assert all("domain_resolver" not in row for row in without_lkg["outbounds"])
    assert claw.outbounds[0]["domain_resolver"] == SOURCE_TAG

    config = build_singbox_config(settings, pools, lkg_port=5353)
    assert config["log"] == {"level": "warn", "timestamp": True}
    assert config["dns"]["servers"][1] == {
        "tag": SOURCE_TAG, "type": "tcp", "server": "127.0.0.1", "server_port": 5353,
    }
    assert config["dns"]["strategy"] == "ipv4_only"
    assert [row["tag"] for row in config["inbounds"]] == ["ldy-in", "claw-in"]
    by_tag = {row["tag"]: row for row in config["outbounds"]}
    assert by_tag["claw-one"]["domain_resolver"] == SOURCE_TAG
    assert "domain_resolver" not in by_tag["claw-two"]
    assert by_tag["ldy-auto"]["outbounds"] == ["ldy-one"]
    assert by_tag["claw-auto"]["outbounds"] == ["claw-one", "claw-two"]

    resolve, private, networks, udp, direct, ldy_rule, claw_rule, reject = config["route"]["rules"]
    assert resolve == {
        "inbound": ["ldy-in", "claw-in"],
        "domain_suffix": proxy_runtime._DIRECT_SUFFIXES,
        "network": "tcp",
        "action": "resolve",
        "server": "alidns",
    }
    assert private == {"ip_is_private": True, "action": "reject"}
    assert networks["action"] == "reject" and set(networks["ip_cidr"]) == {
        "100.64.0.0/10", "169.254.0.0/16", "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12",
        "192.168.0.0/16", "::1/128", "fc00::/7", "fe80::/10",
    }
    assert udp == {"inbound": ["ldy-in", "claw-in"], "network": "udp", "action": "reject"}
    assert direct["outbound"] == "direct"
    assert direct["domain_suffix"] == proxy_runtime._DIRECT_SUFFIXES
    assert ldy_rule == {"inbound": ["ldy-in"], "outbound": "ldy-auto"}
    assert claw_rule == {"inbound": ["claw-in"], "outbound": "claw-auto"}
    assert reject == {"action": "reject"}
    assert config["route"]["final"] == "direct"


def dns_name(name):
    return b"".join(bytes([len(label)]) + label.encode() for label in name.split(".")) + b"\0"


def dns_query(name, qtype=1):
    return DNS_HEADER.pack(101, 0x0100, 1, 0, 0, 0) + dns_name(name) + struct.pack("!HH", qtype, 1)


async def ask_udp(port, query):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        sock.connect(("127.0.0.1", port))
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(sock, query)
        return await asyncio.wait_for(loop.sock_recv(sock, 2048), 1)


async def ask_tcp(reader, writer, query):
    writer.write(struct.pack("!H", len(query)) + query)
    await writer.drain()
    async with asyncio.timeout(1):
        length, = struct.unpack("!H", await reader.readexactly(2))
        return await reader.readexactly(length)


@pytest.mark.parametrize("address", [
    "10.0.0.1", "127.0.0.1", "169.254.1.1", "100.64.0.1", "224.0.0.1",
    "198.51.100.20", "2001:db8::1", "not-an-address",
])
def test_lkg_rejects_nonpublic_addresses(address):
    assert proxy_runtime._public_ipv4(address) is None


async def test_lkg_dns_serves_seed_and_refreshes_via_tcp_cname(tmp_path, monkeypatch):
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"ip": str(TEST_IP)}))
    settings = Settings(
        _env_file=None, proxy_runtime_lkg_dns_domain="Node.Example.Test.",
        proxy_runtime_lkg_dns_upstreams="198.51.100.53",
        proxy_runtime_lkg_dns_seed_file=seed,
    )
    public_ipv4 = proxy_runtime._public_ipv4

    def allow_documentation_fixture(value):
        for address in (TEST_IP, OTHER_TEST_IP):
            if value in (str(address), address.packed):
                return address
        return public_ipv4(value)

    monkeypatch.setattr(proxy_runtime, "_public_ipv4", allow_documentation_fixture)
    release_refresh = asyncio.Event()
    calls = []

    async def query(upstream, query, *, tcp):
        assert upstream == "198.51.100.53"
        await release_refresh.wait()
        name = proxy_runtime._read_question(query)[0]
        calls.append((name, tcp))
        ident, *_ = DNS_HEADER.unpack_from(query)
        if not tcp:
            return DNS_HEADER.pack(ident, 0x8380, 1, 0, 0, 0) + query[12:]
        if name == HOST:
            alias = dns_name("alias.example.test")
            answer = b"\xc0\x0c" + DNS_RR.pack(5, 1, 30, len(alias)) + alias
        else:
            answer = b"\xc0\x0c" + DNS_RR.pack(1, 1, 30, 4) + OTHER_TEST_IP.packed
        return DNS_HEADER.pack(ident, 0x8180, 1, 1, 0, 0) + query[12:] + answer

    monkeypatch.setattr(proxy_runtime, "_query_dns_packet", query)
    runtime_dir = tmp_path / "runtime"
    server = LkgDnsServer(settings, runtime_dir)
    port = await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        response = await ask_udp(port, dns_query(HOST.upper()))
        assert DNS_HEADER.unpack_from(response)[3] == 1
        assert response[-4:] == TEST_IP.packed
        assert (await ask_tcp(reader, writer, dns_query(HOST)))[-4:] == TEST_IP.packed
        nxdomain = await ask_tcp(reader, writer, dns_query("other.example.test"))
        assert DNS_HEADER.unpack_from(nxdomain)[1] & 0xF == 3
        empty = await ask_udp(port, dns_query(HOST, 28))
        assert DNS_HEADER.unpack_from(empty)[1] & 0xF == 0
        assert DNS_HEADER.unpack_from(empty)[3] == 0

        release_refresh.set()
        cache = runtime_dir / "lkg-dns-cache.json"
        async with asyncio.timeout(2):
            while not cache.exists():
                await asyncio.sleep(0.01)
        assert calls == [
            (HOST, False), (HOST, True),
            ("alias.example.test", False), ("alias.example.test", True),
        ]
        assert json.loads(cache.read_text())["ip"] == str(OTHER_TEST_IP)
        assert stat.S_IMODE(cache.stat().st_mode) == 0o600
        assert (await ask_tcp(reader, writer, dns_query(HOST)))[-4:] == OTHER_TEST_IP.packed
    finally:
        await server.stop()
        writer.close()
        await writer.wait_closed()
    assert json.loads(seed.read_text()) == {"ip": str(TEST_IP)}
    assert server._load_seed() == OTHER_TEST_IP


@pytest.fixture
def runtime_settings(tmp_path):
    script = tmp_path / "fake-sing-box"
    script.write_text(f"#!{sys.executable}\n" + """
import json
import select
import socket
import sys
from pathlib import Path

command, _, config_path = sys.argv[1:]
path = Path(config_path)
config = json.loads(path.read_text())
if command == "check":
    assert config["inbounds"] and config["route"]["final"] == "direct"
    sys.exit(0)
assert command == "run"
if path.with_name("fail").exists():
    print("invalid config with fixture-password at https://node.example.test", file=sys.stderr)
    sys.exit(1)
listeners = []
for inbound in config["inbounds"]:
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((inbound["listen"], inbound["listen_port"]))
    listener.listen()
    listeners.append(listener)
while True:
    for listener in select.select(listeners, [], [], 1)[0]:
        client, _ = listener.accept()
        client.close()
""", encoding="utf-8")
    script.chmod(0o700)
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        ports = first.getsockname()[1], second.getsockname()[1]
    return Settings(
        _env_file=None, data_dir=tmp_path, proxy_runtime_enabled=True,
        proxy_runtime_bin=str(script),
        proxy_pool_ldy_listen=f"127.0.0.1:{ports[0]}",
        proxy_pool_claw_listen=f"127.0.0.1:{ports[1]}",
        proxy_pool_ldy_source=write_clash(tmp_path / "private-ldy.yaml", [clash_node("one")]),
        proxy_pool_claw_source=write_clash(tmp_path / "private-claw.yaml", [clash_node("two")]),
        proxy_runtime_dns_server="198.51.100.53",
        llm_proxy_url=PROXY_URL, llm_preserve_dedicated_proxy=True,
        dashboard_token="fixture-dashboard-token", dashboard_enable_actions=True,
    )


async def test_runtime_lifecycle_watchdog_and_lease(runtime_settings, monkeypatch):
    monkeypatch.setattr(proxy_runtime, "_RESTART_DELAYS", (0.01, 0.05))
    manager = ProxyPoolRuntimeManager(runtime_settings)
    concurrent = ProxyPoolRuntimeManager(runtime_settings)
    try:
        assert manager.status()["state"] == "stopped"
        assert await manager.start()
        status = await asyncio.to_thread(manager.status)
        assert status["state"] == "running"
        assert status["managed"] is True and status["uptime_seconds"] >= 0
        assert status["pools"]["ldy"]["listening"] is True
        assert stat.S_IMODE(manager.config_path.stat().st_mode) == 0o600
        assert not await concurrent.start()
        assert concurrent.status()["last_error"] == "Another process manages the proxy runtime"
        first_pid = manager._child.process.pid

        assert await manager.start()
        assert manager._child.process.pid == first_pid
        write_clash(runtime_settings.proxy_pool_ldy_source, [clash_node("one"), clash_node("two")])
        assert await manager.reload()
        reloaded = manager.status()
        assert manager._child.process.pid != first_pid
        assert reloaded["last_reload_at"]
        assert reloaded["pools"]["ldy"]["node_count"] == 2
        assert reloaded["restart_count"] == 0

        assert await manager.restart()
        assert manager.status()["restart_count"] == 1
        restarted_pid = manager._child.process.pid
        os.kill(restarted_pid, signal.SIGKILL)
        async with asyncio.timeout(5):
            while (
                (status := manager.status())["restart_count"] < 2 or status["state"] != "running"
            ):
                await asyncio.sleep(0.02)
        assert manager._child.process.pid != restarted_pid

        assert await manager.stop()
        stopped = manager.status()
        assert stopped["state"] == "stopped"
        assert stopped["uptime_seconds"] is None
        assert not any(pool["listening"] for pool in stopped["pools"].values())
        assert await concurrent.start()
    finally:
        await manager.stop()
        await concurrent.stop()


async def test_runtime_partial_pool_and_startup_failure_are_redacted(runtime_settings):
    manager = ProxyPoolRuntimeManager(runtime_settings)
    runtime_settings.proxy_pool_claw_source.write_text("unexpected input")
    try:
        assert await manager.start()
        status = manager.status()
        assert status["state"] == "degraded"
        assert status["pools"]["ldy"]["listening"] is True
        assert status["pools"]["claw"]["configured"] is True
        assert status["pools"]["claw"]["node_count"] == 0
        await manager.stop()

        (manager.runtime_dir / "fail").touch()
        assert not await manager.start()
        status = manager.status()
        assert status["state"] == "error"
        assert status["last_error"] == "sing-box reported a configuration error"
        assert HOST not in json.dumps(status)
        assert NODE_PASSWORD not in json.dumps(status)
        assert str(runtime_settings.data_dir) not in json.dumps(status)
    finally:
        await manager.stop()


def test_runtime_cli_validation_does_not_start_or_publish(runtime_settings, monkeypatch):
    monkeypatch.setattr("xclaw.cli.Settings", lambda: runtime_settings)
    result = CliRunner().invoke(app, ["proxy-runtime", "--check-only"])
    assert result.exit_code == 0, result.output
    assert "configuration is valid" in result.output
    assert not ProxyPoolRuntimeManager(runtime_settings).config_path.exists()
    runtime_settings.proxy_pool_claw_source.write_text("unexpected input")
    result = CliRunner().invoke(app, ["proxy-runtime", "--check-only"])
    assert result.exit_code == 1
    assert "Pool claw" in result.output
    assert str(runtime_settings.proxy_pool_claw_source) not in result.output


def test_source_parse_error_excludes_source_data(tmp_path):
    source = tmp_path / "private-source.json"
    source.write_text(f'{{"outbounds": "{PROXY_URL}", "broken"}}')
    with pytest.raises(ProxyRuntimeError, match="could not be read or parsed") as error:
        load_pool_source(source, "ldy", "Fixture")
    assert PROXY_URL not in str(error.value)
    assert str(source) not in str(error.value)
    assert error.value.__suppress_context__


def test_dashboard_runtime_api(runtime_settings):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from xclaw.observability.app import create_dashboard_app

    settings = runtime_settings
    settings.proxy_pool_ldy_label = "  Fixture Ldy  "
    settings.proxy_pool_claw_label = " "
    db = Database(settings.db_path)
    db.init_schema()
    headers = {"Authorization": f"Bearer {settings.dashboard_token}"}
    api = "/api/network-policy"
    dashboard = create_dashboard_app(
        settings, db, start_alert_monitor=False, start_proxy_runtime=False,
    )
    sensitive_values = (
        str(settings.proxy_pool_ldy_source), str(settings.proxy_pool_claw_source),
        str(settings.data_dir), HOST, PROXY_URL, NODE_PASSWORD, settings.dashboard_token,
        "127.0.0.1", settings.proxy_pool_ldy_listen.split(":")[1],
        settings.proxy_pool_claw_listen.split(":")[1],
    )
    with TestClient(dashboard, headers=headers) as client:
        assert client.post(f"{api}/runtime/start", headers={"Authorization": ""}).status_code == 401
        initial = client.get(api).json()
        assert initial["pool_labels"] == {
            "direct": "不使用代理（直连）", "ldy": "Fixture Ldy", "claw": "claw 代理池",
        }
        assert initial["options"] == [
            {"id": "direct", "available": True},
            {"id": "ldy", "available": True},
            {"id": "claw", "available": True},
        ]
        assert initial["llm_uses_dedicated_proxy"] is True
        assert initial["runtime"]["state"] == "stopped"
        assert initial["runtime"]["pools"]["ldy"]["configured"] is True
        invalid_action = client.post(f"{api}/runtime/{HOST}")
        assert invalid_action.status_code == 422
        assert HOST not in invalid_action.text

        for action, state in (
            ("start", "running"), ("reload", "running"),
            ("restart", "running"), ("stop", "stopped"),
        ):
            response = client.post(f"{api}/runtime/{action}")
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["ok"] is True and data["summary"]
            assert data["runtime"]["state"] == state
            assert set(data["runtime"]) == {
                "enabled", "managed", "state", "uptime_seconds", "restart_count",
                "last_reload_at", "last_error", "pools",
            }
            assert set(data["runtime"]["pools"]["ldy"]) == {
                "label", "configured", "node_count", "urltest_count", "listening",
                "source_format", "source_updated_at",
            }
            assert not any(value in response.text for value in sensitive_values[:-2])
            assert all(f":{port}" not in response.text for port in sensitive_values[-2:])

        update = client.put(api, json={"pool": "ldy"})
        assert update.json()["runtime"]["state"] == "stopped"
        assert db.get_app_setting(NETWORK_POLICY_KEY) == "ldy"
        reset = client.delete(api)
        assert reset.json()["runtime"]["state"] == "stopped"
        assert db.get_app_setting(NETWORK_POLICY_KEY) is None

    audit_path = settings.data_dir / "runtime" / "dashboard_actions.jsonl"
    audit = audit_path.read_text()
    entries = [json.loads(line) for line in audit.splitlines()]
    assert [entry["action_id"] for entry in entries[:4]] == [
        "proxy_runtime_start", "proxy_runtime_reload",
        "proxy_runtime_restart", "proxy_runtime_stop",
    ]
    assert all(entry["status"] == "completed" and entry["details"] == {} for entry in entries[:4])
    assert not any(value in audit for value in sensitive_values[:-2])


def test_dashboard_runtime_disabled_and_default_lifespan(runtime_settings):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from xclaw.observability.app import create_dashboard_app

    settings = runtime_settings
    db = Database(settings.db_path)
    db.init_schema()
    headers = {"Authorization": f"Bearer {settings.dashboard_token}"}
    api = "/api/network-policy"
    dashboard = create_dashboard_app(settings, db, start_alert_monitor=False)
    with TestClient(dashboard, headers=headers) as client:
        assert client.get(api).json()["runtime"]["state"] == "running"
    for listen in (settings.proxy_pool_ldy_listen, settings.proxy_pool_claw_listen):
        host, port = listen.rsplit(":", 1)
        assert not proxy_runtime._tcp_listening((host, int(port)))

    settings.proxy_runtime_enabled = False
    dashboard = create_dashboard_app(settings, db, start_alert_monitor=False)
    with TestClient(dashboard, headers=headers) as client:
        initial = client.get(api).json()
        assert initial["runtime"]["state"] == "disabled"
        assert initial["runtime"]["managed"] is False
        assert initial["runtime"] == network_policy_payload(settings, db)["runtime"]
        assert client.post(f"{api}/runtime/start").json()["detail"] == "内置代理池运行模块未启用"
        assert client.post(f"{api}/runtime/stop").status_code == 409
