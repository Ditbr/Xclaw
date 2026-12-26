import asyncio
import json
import os
import socket
import stat
from hashlib import sha256

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from xclaw.config import Settings
from xclaw.observability import updates
from xclaw.observability.app import _UpdateApkResponse, create_dashboard_app
from xclaw.storage.db import Database

MANIFEST_URL = "https://release.example.test/app/update-manifest.json"
APK_URL = "https://release.example.test/app/xclaw.apk"
MIRRORS = ["https://mirror1.example.test/", "https://mirror2.example.test/"]
APK = b"verified APK bytes" * 2048


def manifest(data=APK, **overrides):
    return {
        "version_code": 102,
        "version_name": "1.0.2",
        "apk_url": APK_URL,
        "sha256": sha256(data).hexdigest(),
        "size_bytes": len(data),
        "notes": "更新说明",
        "published_at": "2026-12-17T00:00:00Z",
        **overrides,
    }


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def streamed_manifest(value):
    return httpx.Response(200, stream=Chunks(json.dumps(value).encode()))


@pytest.fixture
async def make_relay(tmp_path, monkeypatch):
    relays = []

    def resolve(host, port, **_kwargs):
        ip = "192.168.0.8" if host == "private.example.test" else "8.8.8.8"
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)

    async def make(handler, **options):
        config = {
            "_env_file": None,
            "data_dir": tmp_path,
            "android_update_manifest_url": MANIFEST_URL,
            "android_update_mirrors": MIRRORS,
            **options,
        }
        relay = updates.AndroidUpdateRelay(Settings(**config))
        relay._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        relays.append(relay)
        return relay

    yield make
    for relay in relays:
        await relay.aclose()


def test_update_settings(monkeypatch):
    monkeypatch.setenv(
        "XCLAW_ANDROID_UPDATE_MIRRORS", " https://one.example.test, , https://two.example.test/ ",
    )
    assert Settings(_env_file=None).android_update_mirrors == [
        "https://one.example.test", "https://two.example.test/",
    ]
    monkeypatch.setenv("XCLAW_ANDROID_UPDATE_MIRRORS", "")
    assert Settings(_env_file=None).android_update_mirrors == []
    monkeypatch.setenv("XCLAW_ANDROID_UPDATE_MIRRORS", json.dumps(MIRRORS))
    assert Settings(_env_file=None).android_update_mirrors == MIRRORS
    settings = Settings(
        _env_file=None, android_update_mirrors=[], android_update_proxy_url="fixture",
    )
    assert settings.android_update_mirrors == []
    assert "android_update_proxy_url" not in repr(settings)
    for invalid in [-1, 86401, float("nan"), float("inf")]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, android_update_cache_ttl_seconds=invalid)


@pytest.mark.parametrize(("relay_proxy", "outbound_proxy", "expected"), [
    (" ", " http://outbound.example.test ", "http://outbound.example.test"),
    (" https://relay.example.test ", "http://outbound.example.test", "https://relay.example.test"),
    ("", " ", None),
])
async def test_update_relay_uses_outbound_proxy_fallback(
    tmp_path, monkeypatch, relay_proxy, outbound_proxy, expected,
):
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))

    def create_client(*, proxy, trust_env, follow_redirects, **kwargs):
        assert proxy == expected
        assert trust_env is follow_redirects is False
        return client

    monkeypatch.setattr(updates.httpx, "AsyncClient", create_client)
    relay = updates.AndroidUpdateRelay(Settings(
        _env_file=None, data_dir=tmp_path, android_update_proxy_url=relay_proxy,
        outbound_proxy_url=outbound_proxy,
    ))
    async with client:
        assert relay._get_client() is client
        assert relay._http_proxy is bool(expected)


async def test_update_relay_cache_is_keyed_by_selected_pool(tmp_path, monkeypatch):
    from xclaw.network_policy import NETWORK_POLICY_KEY, OutboundRoute

    settings = Settings(
        _env_file=None, data_dir=tmp_path, android_update_proxy_url="http://legacy.example.test",
        proxy_pool_ldy_url="http://ldy.example.test:18082",
    )
    db = Database(settings.db_path)
    db.init_schema()
    db.set_app_setting(NETWORK_POLICY_KEY, "direct")
    relay = updates.AndroidUpdateRelay(settings, db)
    created = []
    original_client = updates.httpx.AsyncClient

    def client(**kwargs):
        created.append(kwargs)
        return original_client(**kwargs)

    monkeypatch.setattr(updates.httpx, "AsyncClient", client)
    direct, direct_http = relay._get_routed_client(OutboundRoute("direct", trust_env=False))
    ldy, ldy_http = relay._get_routed_client(
        OutboundRoute("ldy", settings.proxy_pool_ldy_url, trust_env=False),
    )
    assert relay._get_routed_client(OutboundRoute("direct", trust_env=False))[0] is direct
    assert direct is not ldy
    assert direct_http is False and ldy_http is True
    assert created[0]["proxy"] is None and created[0]["trust_env"] is False
    assert created[1]["proxy"] == settings.proxy_pool_ldy_url
    await relay.aclose()


@pytest.mark.parametrize(("field", "value"), [
    ("version_code", 0),
    ("version_code", True),
    ("version_code", "102"),
    ("version_name", " "),
    ("apk_name", "../test.apk"),
    ("apk_name", "bad\\name.apk"),
    ("apk_name", "a\r.apk"),
    ("apk_url", "http://release.example.test/app.apk"),
    ("apk_url", "https://name:password@release.example.test/app.apk"),
    ("apk_url", "https://release.example.test:8443/app.apk"),
    ("apk_url", "https://release.example.test:/app.apk"),
    ("apk_url", "https://release.example.test/app.apk#"),
    ("apk_url", "https://127.0.0.1/app.apk"),
    ("apk_url", "https://127.1/app.apk"),
    ("apk_url", "https://[::ffff:127.0.0.1]/app.apk"),
    ("apk_url", "https://[fe80::1]/app.apk"),
    ("apk_url", "https://169.254.169.254/app.apk"),
    ("sha256", "g" * 64),
    ("size_bytes", 0),
    ("size_bytes", True),
    ("size_bytes", updates.MAX_APK_BYTES + 1),
    ("notes", False),
    ("published_at", []),
])
async def test_manifest_validation(make_relay, field, value):
    relay = await make_relay(
        lambda _: streamed_manifest(manifest(**{field: value})), android_update_mirrors=[],
    )
    with pytest.raises(updates.UpdateRelayUpstreamError):
        await relay.get_manifest()
    assert not (relay.directory / "cached-manifest.json").exists()


async def test_local_update_does_not_create_http_client(tmp_path, monkeypatch):
    def unexpected_client(**_kwargs):
        pytest.fail("local update instantiated httpx.AsyncClient")

    monkeypatch.setattr(httpx, "AsyncClient", unexpected_client)
    relay = updates.AndroidUpdateRelay(Settings(_env_file=None, data_dir=tmp_path))
    relay.directory.mkdir()
    source = manifest(apk_name="offline.apk")
    (relay.directory / "local-manifest.json").write_text(json.dumps(source))
    path = relay.directory / "local-release.apk"
    path.write_bytes(APK)

    assert await relay.get_manifest(refresh=True) == source
    assert await relay.get_apk() == (path, source)
    await relay.aclose()


@pytest.mark.parametrize("local_apk", ["local-release.apk", "offline.apk"])
async def test_offline_override_avoids_upstream(make_relay, local_apk):
    def unexpected(_):
        pytest.fail("local override contacted upstream")

    relay = await make_relay(unexpected, android_update_cache_ttl_seconds=0)
    relay.directory.mkdir()
    source = manifest(apk_name="offline.apk")
    (relay.directory / "local-manifest.json").write_text(json.dumps(source))
    path = relay.directory / local_apk
    path.write_bytes(APK)
    assert await relay.get_manifest(refresh=True) == source
    assert await relay.get_apk(expected_sha256=source["sha256"].upper()) == (path, source)
    with pytest.raises(updates.UpdateRelayConflictError):
        await relay.get_apk(expected_sha256="a" * 64)


async def test_manifest_mirror_order_redirect_pinning_and_cache(make_relay):
    requests = []
    source = manifest(sha256=sha256(APK).hexdigest().upper())

    def respond(request):
        host = request.headers["host"]
        requests.append((host, request.url.path))
        assert request.headers["accept-encoding"] == "identity"
        assert request.url.host == "8.8.8.8"
        assert request.extensions["sni_hostname"] == host
        if host == "mirror1.example.test":
            return httpx.Response(503)
        if host == "mirror2.example.test":
            return httpx.Response(302, headers={"Location": "https://cdn.example.test/manifest.json"})
        assert host == "cdn.example.test"
        return streamed_manifest(source)

    relay = await make_relay(respond)
    relay.directory.mkdir()
    (relay.directory / "local-manifest.json").write_text(json.dumps(source))
    (relay.directory / "local-release.apk").write_bytes(b"x" * len(APK))
    result = await relay.get_manifest()
    expected = manifest(apk_name="xclaw-android-arm64.apk")
    assert result == expected
    assert requests == [
        ("mirror1.example.test", "/" + MANIFEST_URL),
        ("mirror2.example.test", "/" + MANIFEST_URL),
        ("cdn.example.test", "/manifest.json"),
    ]
    cache = relay.directory / "cached-manifest.json"
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    result["version_code"] = -1
    assert await relay.get_manifest() == expected
    restarted = await make_relay(respond)
    assert await restarted.get_manifest() == expected
    assert len(requests) == 3
    assert await relay.get_manifest(refresh=True) == expected
    assert len(requests) == 6
    os.utime(cache, (1, 1))
    expired = await make_relay(respond)
    assert await expired.get_manifest() == expected
    assert len(requests) == 9


@pytest.mark.parametrize("location", [
    "http://release.example.test/cdn",
    "//127.0.0.1/cdn",
    "//private.example.test/cdn",
    "//release.example.test:444/cdn",
    "//fixture@release.example.test/cdn",
    "/other#",
])
async def test_unsafe_redirect_falls_back_to_next_source(make_relay, location):
    hosts = []

    def respond(request):
        host = request.headers["host"]
        hosts.append(host)
        if host == "mirror1.example.test":
            return httpx.Response(307, headers={"Location": location})
        return streamed_manifest(manifest())

    relay = await make_relay(respond, android_update_mirrors=[
        "http://skip.example.test/",
        "https://127.0.0.1/",
        "https://private.example.test/",
        MIRRORS[0],
    ])
    await relay.get_manifest()
    assert hosts == ["mirror1.example.test", "release.example.test"]


async def test_redirect_limit_and_oversized_manifest(make_relay):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        match request.headers["host"]:
            case "mirror1.example.test":
                return httpx.Response(302, headers={"Location": f"/redirect{len(paths)}"})
            case "mirror2.example.test":
                return httpx.Response(200, stream=Chunks(b"x" * (256 * 1024 + 1)))
            case _:
                return streamed_manifest(manifest())

    relay = await make_relay(respond)
    assert (await relay.get_manifest())["version_code"] == 102
    assert paths == [
        "/" + MANIFEST_URL, "/redirect1", "/redirect2", "/redirect3", "/redirect4", "/redirect5",
        "/" + MANIFEST_URL, "/app/update-manifest.json",
    ]


async def test_apk_retry_verification_and_concurrent_cache(make_relay):
    downloads = []

    async def respond(request):
        if request.url.path.endswith(".json"):
            return streamed_manifest(manifest())
        host = request.headers["host"]
        downloads.append(host)
        if host == "mirror1.example.test":
            return httpx.Response(200, stream=Chunks(b"x" * len(APK)))
        if host == "mirror2.example.test":
            return httpx.Response(200, stream=Chunks(APK, b"extra"))
        await asyncio.sleep(0.01)
        return httpx.Response(200, stream=Chunks(APK[:1000], APK[1000:]))

    relay = await make_relay(respond)
    relay.directory.mkdir()
    previous = relay.directory / f"xclaw-{'0' * 64}.apk"
    previous.write_bytes(b"old APK")
    checksum = sha256(APK).hexdigest()
    path = relay.directory / f"xclaw-{checksum}.apk"
    path.write_bytes(b"!" * len(APK))
    result = await asyncio.gather(*[relay.get_apk(expected_sha256=checksum) for _ in range(6)])
    assert all(item[0] == path and item[1]["sha256"] == checksum for item in result)
    assert path.read_bytes() == APK
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert downloads == ["mirror1.example.test", "mirror2.example.test", "release.example.test"]
    assert not previous.exists()
    assert not list(relay.directory.glob("*.part"))
    assert (await relay.get_apk())[0] == path
    assert len(downloads) == 3


async def test_expected_checksum_refresh_and_conflict(make_relay):
    current = APK
    fetched = 0

    def respond(request):
        nonlocal fetched
        if request.url.path.endswith(".json"):
            fetched += 1
            return streamed_manifest(manifest(current))
        return httpx.Response(200, stream=Chunks(current))

    relay = await make_relay(respond)
    await relay.get_manifest()
    current = b"updated APK contents"
    checksum = sha256(current).hexdigest()
    path, _ = await relay.get_apk(expected_sha256=checksum)
    assert path.read_bytes() == current
    assert fetched == 2
    with pytest.raises(updates.UpdateRelayConflictError):
        await relay.get_apk(expected_sha256="a" * 64)
    assert fetched == 3
    with pytest.raises(ValueError):
        await relay.get_apk(expected_sha256="bad")
    assert fetched == 3


async def test_apk_response_survives_cache_eviction(tmp_path):
    path = tmp_path / f"xclaw-{sha256(APK).hexdigest()}.apk"
    path.write_bytes(APK)
    response = _UpdateApkResponse(path, filename="release.apk")
    path.unlink()
    messages = []

    async def send(message):
        messages.append(message)

    async def receive():
        await asyncio.Future()

    scope = {
        "type": "http", "method": "GET", "headers": [],
        "extensions": {"http.response.pathsend": {}},
    }
    await response(scope, receive, send)
    assert messages[0]["status"] == 200
    assert b"".join(message["body"] for message in messages[1:]) == APK
    assert not list(tmp_path.iterdir())


def test_dashboard_update_endpoints(tmp_path, monkeypatch):
    closed = []
    original_aclose = updates.AndroidUpdateRelay.aclose

    async def tracked_close(relay):
        await original_aclose(relay)
        closed.append(relay)

    monkeypatch.setattr(updates.AndroidUpdateRelay, "aclose", tracked_close)
    settings = Settings(
        _env_file=None, data_dir=tmp_path, dashboard_token="fixture",
        android_update_manifest_url="http://not-an-upstream.example.test",
    )
    db = Database(settings.db_path)
    db.init_schema()
    directory = settings.data_dir / "app_updates"
    directory.mkdir()
    local = directory / "local-release.apk"
    local.write_bytes(APK)
    (directory / "local-manifest.json").write_text(json.dumps(manifest(apk_name="release.apk")))

    with TestClient(create_dashboard_app(settings, db, start_alert_monitor=False)) as client:
        manifest_endpoint = "/api/app-update/manifest?refresh=1"
        apk_endpoint = "/api/app-update/apk"
        assert client.get(manifest_endpoint).status_code == 401
        assert client.get(apk_endpoint).status_code == 401
        headers = {"Authorization": "Bearer fixture", "Accept-Encoding": "gzip"}
        response = client.get(manifest_endpoint, headers=headers)
        assert response.json() == manifest(apk_name="release.apk")
        assert client.get(apk_endpoint + "?sha256=invalid", headers=headers).status_code == 422
        assert client.get(apk_endpoint + "?sha256=" + "a" * 64, headers=headers).status_code == 409
        response = client.get(apk_endpoint + "?sha256=" + sha256(APK).hexdigest(), headers=headers)
        assert response.status_code == 200
        assert response.headers["content-length"] == str(len(APK))
        assert "content-encoding" not in response.headers
        assert response.headers["content-type"] == "application/vnd.android.package-archive"
        assert response.headers["content-disposition"] == 'attachment; filename="release.apk"'
        assert response.content == APK
        local.unlink()
        assert client.get(manifest_endpoint, headers=headers).status_code == 502
        assert client.get(apk_endpoint, headers=headers).status_code == 502
    assert len(closed) == 1
