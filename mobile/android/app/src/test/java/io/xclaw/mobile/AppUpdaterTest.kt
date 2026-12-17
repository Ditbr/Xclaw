package io.xclaw.mobile

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.security.MessageDigest
import java.util.Locale

class AppUpdaterTest {
    @get:Rule val temporaryFolder = TemporaryFolder()

    private val defaultUrl = "https://updates.example.invalid/releases/update-manifest.json"
    private val apkUrl = "https://updates.example.invalid/releases/xclaw-android-arm64.apk"
    private val sha256 = "a1b2c3d4".repeat(8)
    private val publishedAt = "2026-12-16T00:00:00Z"
    private val mirrors = listOf("https://gh-proxy.org", "https://hk.gh-proxy.org", "https://cdn.gh-proxy.org")
    private val apkBody = "correct APK".toByteArray()

    private fun manifestJson() = JSONObject()
        .put("version_code", 105)
        .put("version_name", "0.1.5")
        .put("apk_name", "xclaw-android-arm64.apk")
        .put("apk_url", apkUrl)
        .put("sha256", sha256.uppercase(Locale.ROOT))
        .put("size_bytes", 29_000_000L)
        .put("notes", "更新说明")
        .put("published_at", publishedAt)

    @Test
    fun parsesManifestAndNormalizesSha256() {
        assertEquals(
            UpdateManifest(105, "0.1.5", apkUrl, sha256, 29_000_000L, "更新说明", publishedAt),
            AppUpdater.parseUpdateManifest(manifestJson().toString()).getOrThrow(),
        )
    }

    @Test
    fun rejectsMissingRequiredFieldsAndMalformedJson() {
        for (key in listOf("version_code", "version_name", "apk_url", "sha256", "size_bytes")) {
            val input = manifestJson().apply { remove(key) }.toString()
            assertTrue(key, AppUpdater.parseUpdateManifest(input).isFailure)
        }
        assertTrue(AppUpdater.parseUpdateManifest("{").isFailure)
    }

    @Test
    fun rejectsInvalidVersionAndSize() {
        for (value in listOf(0, -1, "105", 1.5, Int.MAX_VALUE.toLong() + 1L)) {
            assertTrue("version_code=$value", AppUpdater.parseUpdateManifest(manifestJson().put("version_code", value).toString()).isFailure)
        }
        assertTrue(AppUpdater.parseUpdateManifest(manifestJson().put("version_name", "  ").toString()).isFailure)
        for (value in listOf(0, 120L * 1024 * 1024 + 1)) {
            assertTrue(AppUpdater.parseUpdateManifest(manifestJson().put("size_bytes", value).toString()).isFailure)
        }
    }

    @Test
    fun rejectsNonHttpsAndMalformedApkUrls() {
        for (url in listOf("http://example.invalid/app.apk", "https:///app.apk", "https://name@example.invalid/app.apk")) {
            assertTrue(url, AppUpdater.parseUpdateManifest(manifestJson().put("apk_url", url).toString()).isFailure)
        }
    }

    @Test
    fun rejectsInvalidSha256() {
        for (value in listOf(sha256.dropLast(1), "g" + sha256.drop(1), "$sha256\n", "0$sha256")) {
            assertTrue(AppUpdater.parseUpdateManifest(manifestJson().put("sha256", value).toString()).isFailure)
        }
    }

    @Test
    fun resolvesDefaultAndCompleteManifestUrls() {
        assertEquals(defaultUrl, AppUpdater.resolveManifestUrl("  ", defaultUrl).getOrThrow())
        val customUrl = "https://mirror.invalid/app/updates.JSON?channel=stable"
        assertEquals(customUrl, AppUpdater.resolveManifestUrl(" $customUrl ", defaultUrl).getOrThrow())
        assertEquals(apkUrl, AppUpdater.resolveApkUrl(customUrl, apkUrl).getOrThrow())
    }

    @Test
    fun appliesMirrorToManifestAndApk() {
        val prefix = "https://mirror.invalid/"
        assertEquals("$prefix$defaultUrl", AppUpdater.resolveManifestUrl(prefix, defaultUrl).getOrThrow())
        assertEquals("$prefix$apkUrl", AppUpdater.resolveApkUrl(prefix, apkUrl).getOrThrow())
        assertEquals("https://mirror.invalid/proxy/$defaultUrl", AppUpdater.resolveManifestUrl("${prefix}proxy", defaultUrl).getOrThrow())
    }

    @Test
    fun rejectsHttpAndInvalidUpdateSources() {
        assertTrue(AppUpdater.resolveManifestUrl("http://mirror.invalid/updates.json", defaultUrl).isFailure)
        assertTrue(AppUpdater.resolveManifestUrl("http://mirror.invalid/", defaultUrl).isFailure)
        assertTrue(AppUpdater.resolveManifestUrl("", "http://example.invalid/updates.json").isFailure)
        assertTrue(AppUpdater.resolveManifestUrl("https://mirror.invalid/?prefix=", defaultUrl).isFailure)
        assertTrue(AppUpdater.resolveApkUrl("http://mirror.invalid/", apkUrl).isFailure)
    }

    @Test
    fun offersOnlyStrictlyNewerVersions() {
        val manifest = AppUpdater.parseUpdateManifest(manifestJson().toString()).getOrThrow()
        assertTrue(AppUpdater.isUpdateAvailable(104, manifest))
        assertFalse(AppUpdater.isUpdateAvailable(105, manifest))
        assertFalse(AppUpdater.isUpdateAvailable(106, manifest))
        assertTrue(AppUpdater.isUpdateAvailable(0, manifest.copy(versionCode = 1)))
        assertTrue(AppUpdater.isUpdateAvailable(Int.MAX_VALUE - 1, manifest.copy(versionCode = Int.MAX_VALUE)))
        assertFalse(AppUpdater.isUpdateAvailable(Int.MAX_VALUE, manifest.copy(versionCode = Int.MAX_VALUE)))
    }

    @Test
    fun usesRelayFirstAndPassesRefreshFlag() {
        val relay = FakeRelay(fetch = { manifestJson().toString() })
        val result = checkUpdate(relay = relay, refresh = true) { error("HTTP source was contacted") }.getOrThrow()
        assertEquals(UpdateChannel.DASHBOARD_RELAY, result?.channel)
        assertEquals(listOf(true), relay.refreshes)
        assertNull(checkUpdate(relay = relay, currentVersionCode = 105) { error("HTTP source was contacted") }.getOrThrow())
    }

    @Test
    fun fallsBackFromInvalidRelayAndMirrorsInOrder() {
        val relay = FakeRelay(fetch = { "{}" })
        val attempts = mutableListOf<String>()
        val result = checkUpdate(relay = relay) { url ->
            attempts.add(url)
            when (url) {
                "${mirrors[0]}/$defaultUrl" -> throw IOException("unreachable")
                "${mirrors[1]}/$defaultUrl" -> manifestJson().put("size_bytes", 0).toString()
                "${mirrors[2]}/$defaultUrl" -> manifestJson().toString()
                else -> error("unexpected URL $url")
            }
        }.getOrThrow()
        assertEquals(listOf(false), relay.refreshes)
        assertEquals(mirrors.map { "$it/$defaultUrl" }, attempts)
        assertEquals(UpdateChannel.BUILTIN_MIRROR, result?.channel)
    }

    @Test
    fun usesGitHubAfterMirrorsWhenRelayIsDisconnected() {
        val relay = FakeRelay(running = false)
        val attempts = mutableListOf<String>()
        val result = checkUpdate(relay = relay) { url ->
            attempts.add(url)
            if (url != defaultUrl) throw IOException("unreachable")
            manifestJson().toString()
        }.getOrThrow()
        assertTrue(relay.refreshes.isEmpty())
        assertEquals(mirrors.map { "$it/$defaultUrl" } + defaultUrl, attempts)
        assertEquals(UpdateChannel.GITHUB_DIRECT, result?.channel)
    }

    @Test
    fun customManifestCheckNeverFallsBackToAutomaticSources() {
        val custom = "https://custom.example.invalid/update.json"
        val relay = FakeRelay(fetch = { manifestJson().toString() })
        val attempts = mutableListOf<String>()
        val unavailable = checkUpdate(custom, relay) {
            attempts.add(it)
            throw IOException("custom source unavailable")
        }
        assertTrue(unavailable.isFailure)
        assertEquals(listOf(custom), attempts)
        val available = checkUpdate(custom, relay) {
            assertEquals(custom, it)
            manifestJson().toString()
        }.getOrThrow()
        assertEquals(UpdateChannel.CUSTOM, available?.channel)
        assertTrue(relay.refreshes.isEmpty())
    }

    @Test
    fun hashesRelayDownloadBeforePackageVerificationAndFallsBack() {
        val attempts = mutableListOf<String>()
        val partial = File(temporaryFolder.root, "relay.part")
        val update = downloadUpdate(UpdateChannel.DASHBOARD_RELAY)
        val relay = FakeRelay(download = { hash, size, file, progress ->
            attempts.add("relay")
            assertEquals(update.manifest.sha256, hash)
            assertEquals(update.manifest.sizeBytes, size)
            assertEquals(partial, file)
            file.writeBytes(ByteArray(apkBody.size))
            progress(50)
        })
        val reportedProgress = mutableListOf<Int>()
        AppUpdater.downloadFromSources(update, "", relay, partial, { reportedProgress.add(it) },
            { url, file, _, _ ->
                attempts.add(url)
                assertFalse("rejected relay file survived", file.exists())
                file.writeBytes(apkBody)
            },
        ) {
            attempts.add("package")
            assertTrue(apkBody.contentEquals(it.readBytes()))
        }
        assertEquals(listOf("relay", "${mirrors[0]}/$apkUrl", "package"), attempts)
        assertEquals(listOf(0, 50, 0), reportedProgress)
    }

    @Test
    fun triesMatchingMirrorChannelAndRemovesHashAndSizeMismatches() {
        val attempts = mutableListOf<String>()
        val partial = File(temporaryFolder.root, "mirrors.part")
        val update = downloadUpdate(UpdateChannel.BUILTIN_MIRROR)
        val relay = FakeRelay(download = { _, _, _, _ -> error("relay should follow mirrors") })
        AppUpdater.downloadFromSources(update, "", relay, partial, {},
            { url, file, _, _ ->
                assertFalse("partial file survived", file.exists())
                attempts.add(url)
                when (url) {
                    "${mirrors[0]}/$apkUrl" -> file.writeBytes(ByteArray(apkBody.size))
                    "${mirrors[1]}/$apkUrl" -> file.writeBytes(apkBody + 0.toByte())
                    "${mirrors[2]}/$apkUrl" -> file.writeBytes(apkBody)
                    else -> error("unexpected URL $url")
                }
            },
        ) { assertTrue(apkBody.contentEquals(it.readBytes())) }
        assertEquals(mirrors.map { "$it/$apkUrl" }, attempts)
        assertEquals(0, relay.downloads)
    }

    @Test
    fun triesMatchedGitHubBeforeRelayAndVerifiesTheRelayFile() {
        val attempts = mutableListOf<String>()
        val partial = File(temporaryFolder.root, "direct.part")
        val update = downloadUpdate(UpdateChannel.GITHUB_DIRECT)
        val relay = FakeRelay(download = { _, _, file, _ ->
            attempts.add("relay")
            assertFalse("failed direct download survived", file.exists())
            file.writeBytes(apkBody)
        })
        AppUpdater.downloadFromSources(update, "", relay, partial, {},
            { url, file, _, _ ->
                attempts.add(url)
                file.writeBytes(apkBody)
                throw IOException("connection lost")
            },
        ) { attempts.add("package") }
        assertEquals(listOf(apkUrl, "relay", "package"), attempts)
    }

    @Test
    fun customApkFailureCleansUpWithoutTryingAutomaticSources() {
        val partial = File(temporaryFolder.root, "custom.part")
        val custom = "https://custom.example.invalid/"
        val attempts = mutableListOf<String>()
        val relay = FakeRelay()
        assertThrows(IOException::class.java) {
            AppUpdater.downloadFromSources(downloadUpdate(UpdateChannel.CUSTOM), custom, relay, partial, {},
                { url, file, _, _ ->
                    attempts.add(url)
                    file.writeBytes(apkBody)
                },
            ) { throw IOException("package verification rejected the archive") }
        }
        assertFalse(partial.exists())
        assertEquals(listOf("$custom$apkUrl"), attempts)
        assertEquals(0, relay.downloads)
    }

    private fun checkUpdate(
        customSource: String = "",
        relay: DashboardUpdateRelay? = null,
        refresh: Boolean = false,
        currentVersionCode: Int = 104,
        fetch: (String) -> String,
    ) = AppUpdater.checkForUpdate(customSource, currentVersionCode, relay, refresh, defaultUrl, fetch)

    private fun downloadUpdate(channel: UpdateChannel): UpdateCheckResult {
        val digest = MessageDigest.getInstance("SHA-256").digest(apkBody)
        val hash = digest.joinToString("") { "%02x".format(it) }
        val raw = manifestJson().put("size_bytes", apkBody.size).put("sha256", hash)
        return UpdateCheckResult(AppUpdater.parseUpdateManifest(raw.toString()).getOrThrow(), channel)
    }

    private class FakeRelay(
        private val running: Boolean = true,
        private val fetch: () -> String = { error("unexpected relay manifest request") },
        private val download: (String, Long, File, (Int) -> Unit) -> Unit =
            { _, _, _, _ -> error("unexpected relay download request") },
    ) : DashboardUpdateRelay {
        val refreshes = mutableListOf<Boolean>()
        var downloads = 0

        override fun isRunning() = running

        override fun fetchDashboardUpdateManifest(refresh: Boolean): String {
            refreshes.add(refresh)
            return fetch()
        }

        override fun downloadDashboardUpdateApk(
            expectedSha256: String, expectedSize: Long, destPath: String, onProgress: (Int) -> Unit,
        ) {
            downloads++
            download(expectedSha256, expectedSize, File(destPath), onProgress)
        }
    }
}
