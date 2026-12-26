"""Verified Android release assets for the private Dashboard update API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, suppress
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from xclaw.config import Settings
from xclaw.network_policy import OutboundRoute, resolve_outbound_route_async
from xclaw.storage.db import Database

MAX_APK_BYTES = 120 * 1024 * 1024
SHA256_PATTERN = r"[0-9a-fA-F]{64}"
_MAX_MANIFEST_BYTES = 256 * 1024
_CHUNK_BYTES = 64 * 1024
_REDIRECTS = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5
_DEFAULT_APK_NAME = "xclaw-android-arm64.apk"
_LOCAL_MANIFEST = "local-manifest.json"


class UpdateRelayUpstreamError(Exception):
    """No upstream could provide the requested verified release asset."""


class UpdateRelayConflictError(Exception):
    """The release has changed since the client checked its manifest."""


def _https_url(raw: str) -> httpx.URL:
    from xclaw.pipeline.ingest import _is_public, _parse_url

    url = _parse_url(raw)
    if (
        url.scheme != "https" or url.port is not None or "#" in raw
        or urlsplit(raw).netloc.endswith(":")
    ):
        raise ValueError("Update URLs must use HTTPS on port 443 without fragments")
    hostname = url.host.removesuffix(".")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            # The system resolver also accepts abbreviated and non-decimal IPv4 literals.
            ip = ipaddress.IPv4Address(socket.inet_aton(hostname))
        except OSError:
            return url
    if not _is_public(ip):
        raise ValueError("Update URLs must use public addresses")
    return url


def _decode_manifest(raw: bytes | bytearray) -> dict[str, Any]:
    if len(raw) > _MAX_MANIFEST_BYTES:
        raise ValueError("Update manifest exceeds 256 KiB")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Update manifest must be a JSON object")
    version_code = value.get("version_code")
    version_name = value.get("version_name")
    apk_name = value.get("apk_name", _DEFAULT_APK_NAME)
    apk_url = value.get("apk_url")
    checksum = value.get("sha256")
    size = value.get("size_bytes")
    notes = value.get("notes", "")
    published_at = value.get("published_at", "")
    if type(version_code) is not int or version_code <= 0:
        raise ValueError("Invalid update version code")
    if not isinstance(version_name, str) or not version_name.strip():
        raise ValueError("Invalid update version name")
    if not isinstance(apk_name, str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,254}", apk_name,
    ):
        raise ValueError("Invalid update APK filename")
    if not isinstance(apk_url, str):
        raise ValueError("Invalid update APK URL")
    if not isinstance(checksum, str) or not re.fullmatch(SHA256_PATTERN, checksum):
        raise ValueError("Invalid update SHA-256")
    if type(size) is not int or not 1 <= size <= MAX_APK_BYTES:
        raise ValueError("Invalid update APK size")
    if not isinstance(notes, str) or not isinstance(published_at, str):
        raise ValueError("Invalid update metadata")
    manifest = {
        "version_code": version_code,
        "version_name": version_name.strip(),
        "apk_name": apk_name,
        "apk_url": str(_https_url(apk_url)),
        "sha256": checksum.lower(),
        "size_bytes": size,
        "notes": notes,
        "published_at": published_at,
    }
    # Reject unpaired Unicode surrogates and ensure the normalized API body also fits.
    if len(_encode_manifest(manifest)) > _MAX_MANIFEST_BYTES:
        raise ValueError("Normalized update manifest exceeds 256 KiB")
    return manifest


def _encode_manifest(manifest: dict[str, Any]) -> bytes:
    return json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _matches_apk(path: Path, manifest: dict[str, Any]) -> bool:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != manifest["size_bytes"]:
            return False
        with path.open("rb") as stream:
            return file_digest(stream, "sha256").hexdigest() == manifest["sha256"]
    except OSError:
        return False


def _read_manifest(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        return _decode_manifest(stream.read(_MAX_MANIFEST_BYTES + 1))


class AndroidUpdateRelay:
    def __init__(self, settings: Settings, db: Database | None = None) -> None:
        self.directory = settings.data_dir / "app_updates"
        self._settings = settings
        self._db = db
        self._manifest_url = settings.android_update_manifest_url
        self._mirrors = tuple(settings.android_update_mirrors)
        self._ttl = settings.android_update_cache_ttl_seconds
        self._proxy = (
            settings.android_update_proxy_url.strip() or settings.outbound_proxy_url.strip()
        )
        self._http_proxy = bool(
            self._proxy and httpx.URL(self._proxy).scheme in {"http", "https"}
        )
        self._client: httpx.AsyncClient | None = None
        self._clients: dict[str, tuple[httpx.AsyncClient, bool]] = {}
        self._manifest_lock = asyncio.Lock()
        self._apk_lock = asyncio.Lock()
        self._cached_manifest: tuple[float, dict[str, Any]] | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                proxy=self._proxy or None, trust_env=False, follow_redirects=False,
                limits=httpx.Limits(max_keepalive_connections=0),
                timeout=httpx.Timeout(20, connect=5),
            )
        return self._client

    def _get_routed_client(self, route: OutboundRoute) -> tuple[httpx.AsyncClient, bool]:
        if not route.selected:
            return self._get_client(), self._http_proxy
        cached = self._clients.get(route.cache_key)
        if cached is not None:
            return cached
        client = httpx.AsyncClient(
            **route.client_kwargs(), follow_redirects=False,
            limits=httpx.Limits(max_keepalive_connections=0),
            timeout=httpx.Timeout(20, connect=5),
        )
        cached = (client, route.is_http_proxy)
        self._clients[route.cache_key] = cached
        return cached

    async def aclose(self) -> None:
        clients, self._clients = self._clients, {}
        legacy, self._client = self._client, None
        if legacy is not None:
            await legacy.aclose()
        for client, _ in clients.values():
            await client.aclose()

    def _sources(self, target: str) -> Iterator[str]:
        try:
            target = str(_https_url(target))
        except ValueError:
            return
        for mirror in self._mirrors:
            try:
                prefix = _https_url(mirror)
                if "?" not in mirror:
                    yield f"{str(prefix).rstrip('/')}/{target}"
            except ValueError:
                continue
        yield target

    @asynccontextmanager
    async def _open(self, source: str) -> AsyncIterator[httpx.Response]:
        from xclaw.pipeline.ingest import _resolve_public_url

        route = await resolve_outbound_route_async(self._settings, self._db)
        client, http_proxy = self._get_routed_client(route)
        for hop in range(_MAX_REDIRECTS + 1):
            url = _https_url(source)
            target, address = await asyncio.to_thread(_resolve_public_url, str(url), None)
            hostname = target.raw_host.decode("ascii").removesuffix(".")
            extensions: dict[str, Any] = {"sni_hostname": hostname}
            if http_proxy:
                # CONNECT uses the checked IP. TLS inside the tunnel uses the release hostname.
                async def set_tunnel_hostname(
                    event: str, kwargs: dict[str, Any], hostname: str = hostname,
                ) -> None:
                    if event == "proxy.start_tls.started":
                        kwargs["server_hostname"] = hostname

                extensions = {"trace": set_tunnel_hostname}
            async with client.stream(
                "GET", target.copy_with(host=address), extensions=extensions,
                headers={"Host": target.netloc.decode("ascii"), "Accept-Encoding": "identity"},
            ) as response:
                if response.status_code in _REDIRECTS:
                    location = response.headers.get("location", "")
                    if not location or "#" in location or hop == _MAX_REDIRECTS:
                        raise ValueError("Invalid update redirect")
                    source = urljoin(str(target), location)
                    continue
                response.raise_for_status()
                encoding = response.headers.get("content-encoding", "identity").lower()
                if response.status_code != 200 or encoding != "identity":
                    raise ValueError("Expected a complete, uncompressed update response")
                yield response
                return

    def _local_release(self) -> tuple[Path, dict[str, Any]] | None:
        try:
            manifest = _read_manifest(self.directory / _LOCAL_MANIFEST)
        except (OSError, ValueError, RecursionError):
            return None
        for name in ("local-release.apk", manifest["apk_name"]):
            path = self.directory / name
            if _matches_apk(path, manifest):
                return path, manifest
        return None

    def _fresh_manifest(self) -> dict[str, Any] | None:
        if self._ttl == 0:
            return None
        now = time.time()
        if self._cached_manifest is not None:
            timestamp, manifest = self._cached_manifest
            if 0 <= now - timestamp < self._ttl:
                return manifest.copy()
        path = self.directory / "cached-manifest.json"
        try:
            timestamp = path.stat().st_mtime
            if 0 <= now - timestamp < self._ttl:
                manifest = _read_manifest(path)
                self._cached_manifest = timestamp, manifest
                return manifest.copy()
        except (OSError, ValueError, RecursionError):
            pass
        return None

    def _store_manifest(self, manifest: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.directory, suffix=".part", delete=False) as output:
            temp_path = Path(output.name)
            try:
                temp_path.chmod(0o600)
                output.write(_encode_manifest(manifest))
                output.close()
                temp_path.replace(self.directory / "cached-manifest.json")
            finally:
                temp_path.unlink(missing_ok=True)
        self._cached_manifest = time.time(), manifest

    async def get_manifest(self, *, refresh: bool = False) -> dict[str, Any]:
        if local := await asyncio.to_thread(self._local_release):
            return local[1]
        return await self._get_upstream_manifest(refresh=refresh)

    async def _get_upstream_manifest(self, *, refresh: bool) -> dict[str, Any]:
        async with self._manifest_lock:
            if not refresh and (cached := self._fresh_manifest()) is not None:
                return cached
            for source in self._sources(self._manifest_url):
                try:
                    async with asyncio.timeout(4), self._open(source) as response:
                        raw = bytearray()
                        async for chunk in response.aiter_raw(_CHUNK_BYTES):
                            if len(raw) + len(chunk) > _MAX_MANIFEST_BYTES:
                                raise ValueError("Update manifest exceeds 256 KiB")
                            raw.extend(chunk)
                        manifest = _decode_manifest(raw)
                    self._store_manifest(manifest)
                    return manifest.copy()
                except (httpx.HTTPError, OSError, ValueError, RecursionError):
                    continue
        raise UpdateRelayUpstreamError("Could not fetch a valid Android update manifest")

    async def get_apk(self, *, expected_sha256: str | None = None) -> tuple[Path, dict[str, Any]]:
        if expected_sha256 is not None:
            if not re.fullmatch(SHA256_PATTERN, expected_sha256):
                raise ValueError("Invalid update SHA-256")
            expected_sha256 = expected_sha256.lower()

        local = await asyncio.to_thread(self._local_release)
        manifest = local[1] if local else await self._get_upstream_manifest(refresh=False)
        if expected_sha256 is not None and manifest["sha256"] != expected_sha256:
            local = await asyncio.to_thread(self._local_release)
            manifest = local[1] if local else await self._get_upstream_manifest(refresh=True)
            if manifest["sha256"] != expected_sha256:
                raise UpdateRelayConflictError("Android update changed. Check for updates again.")
        if local:
            return local

        checksum = manifest["sha256"]
        path = self.directory / f"xclaw-{checksum}.apk"
        if await asyncio.to_thread(_matches_apk, path, manifest):
            return path, manifest
        async with self._apk_lock:
            if await asyncio.to_thread(_matches_apk, path, manifest):
                return path, manifest
            for source in self._sources(manifest["apk_url"]):
                try:
                    await self._download(source, path, manifest)
                except (httpx.HTTPError, OSError, ValueError):
                    continue
                offline_name = None
                with suppress(OSError, ValueError, RecursionError):
                    offline_name = _read_manifest(self.directory / _LOCAL_MANIFEST)["apk_name"]
                for old in self.directory.glob("xclaw-*.apk"):
                    if old != path and old.name != offline_name:
                        with suppress(OSError):
                            old.unlink(missing_ok=True)
                return path, manifest
        raise UpdateRelayUpstreamError("Could not fetch a verified Android APK")

    async def _download(self, source: str, path: Path, manifest: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        size = manifest["size_bytes"]
        digest = sha256()
        downloaded = 0
        with NamedTemporaryFile(dir=self.directory, suffix=".part", delete=False) as output:
            temp_path = Path(output.name)
            try:
                temp_path.chmod(0o600)
                async with asyncio.timeout(70), self._open(source) as response:
                    length = response.headers.get("content-length")
                    if length is not None and int(length) != size:
                        raise ValueError("Update APK has the wrong content length")
                    async for chunk in response.aiter_raw(_CHUNK_BYTES):
                        downloaded += len(chunk)
                        if downloaded > size or downloaded > MAX_APK_BYTES:
                            raise ValueError("Update APK exceeded its declared size")
                        digest.update(chunk)
                        output.write(chunk)
                if downloaded != size or digest.hexdigest() != manifest["sha256"]:
                    raise ValueError("Update APK size or SHA-256 mismatch")
                output.close()
                temp_path.replace(path)
            finally:
                temp_path.unlink(missing_ok=True)
