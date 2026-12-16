package io.xclaw.mobile

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Locale

class AppUpdaterTest {
    private val defaultUrl = "https://updates.example.invalid/releases/update-manifest.json"
    private val apkUrl = "https://updates.example.invalid/releases/xclaw-android-arm64.apk"
    private val sha256 = "a1b2c3d4".repeat(8)
    private val publishedAt = "2026-12-16T00:00:00Z"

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
        assertTrue(AppUpdater.parseUpdateManifest(manifestJson().put("size_bytes", 0).toString()).isFailure)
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
}
