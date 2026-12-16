package io.xclaw.mobile

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ConfigValidatorTest {
    @Test
    fun normalizeTargetPreservesPathPortQueryAndFragment() {
        val cases = mapOf(
            " HTTPS://dashboard.invalid/// " to "https://dashboard.invalid",
            "http://dashboard:8080/space%20name///?key=%2F#page" to
                "http://dashboard:8080/space%20name?key=%2F#page",
            "http://[::1]:8000/" to "http://[::1]:8000",
            "http://127.0.0.1:1" to "http://127.0.0.1:1",
            "http://dashboard.invalid.:65535" to "http://dashboard.invalid.:65535",
        )
        cases.forEach { (input, expected) ->
            assertEquals(input, expected, ConfigValidator.normalizeTargetUrl(input).getOrThrow())
        }
    }

    @Test
    fun normalizeTargetRejectsMalformedAndUnsupportedUrls() {
        listOf(
            "", "dashboard.invalid", "//dashboard.invalid", "javascript:alert(1)", "file:///tmp/file",
            "https://", "https:///path", "https:dashboard.invalid", "http://a b.invalid",
            "https://user:pass@dashboard.invalid", "http://-bad.invalid", "http://bad..invalid",
            "http://bad_host.invalid", "http://${"a".repeat(64)}.invalid", "http://dashboard.invalid:0",
            "http://dashboard.invalid:65536", "http://dashboard.invalid:", "http://dashboard.invalid:abc",
            "http://127.0.0.999", "http://[::1", "http://[fe80::1%scope]",
            "https://dashboard.invalid/a b", "https://dashboard.invalid/%ZZ",
        ).forEach { input ->
            assertTrue(input, ConfigValidator.normalizeTargetUrl(input).isFailure)
        }
    }

    @Test
    fun sanitizeHostnameUsesAsciiLabelAndDefault() {
        assertEquals("xclaw-mobile", ConfigValidator.sanitizeHostname(""))
        assertEquals("xclaw-mobile", ConfigValidator.sanitizeHostname(" 中文 :) "))
        assertEquals("demo--phone-7", ConfigValidator.sanitizeHostname(" DEMO/_Phone 7 "))
        assertEquals("local-node", ConfigValidator.sanitizeHostname("---Local-Node---"))
        assertEquals("p".repeat(63), ConfigValidator.sanitizeHostname("P".repeat(90)))
        assertEquals("p".repeat(62), ConfigValidator.sanitizeHostname("p".repeat(62) + "-a"))
    }

    @Test
    fun webViewAllowsOnlyExactLoopbackOrigin() {
        val origin = "http://127.0.0.1:54321"
        listOf(origin, "$origin/", "$origin/api/snapshot?mode=light", "$origin/#path", "$origin//other.invalid/").forEach {
            assertTrue(it, ConfigValidator.isAllowedWebViewUrl(it, origin))
        }
        listOf(
            null, "", "http://127.0.0.1", "http://127.0.0.1:54322", "https://127.0.0.1:54321",
            "http://localhost:54321", "http://[::1]:54321", "http://127.1:54321", "http://2130706433:54321",
            "http://127.0.0.1.:54321", "http://127.0.0.1:054321", "http://127.0.0.1:54321.other.invalid",
            "http://127.0.0.1:54321@other.invalid", "http://user@127.0.0.1:54321", "//127.0.0.1:54321",
            "data:text/html,local", "javascript:alert(1)", "blob:$origin/diagnostics", "file:///tmp/file",
            "/api/snapshot", "$origin/with space",
        ).forEach { assertFalse(it, ConfigValidator.isAllowedWebViewUrl(it, origin)) }

        listOf("", "$origin/", "$origin?query", "$origin#page", "http://dashboard.invalid:54321",
            "http://127.0.0.1:0", "http://127.0.0.1:65536", "https://127.0.0.1:54321")
            .forEach { assertFalse(it, ConfigValidator.isAllowedWebViewUrl(origin, it)) }
    }

    @Test
    fun napcatTargetStripsTrailingWebUiSegment() {
        val base = "https://host.invalid:6099"
        val cases = mapOf(
            base to base,
            "$base/webui" to base,
            " HTTPS://host.invalid:6099/webui/ " to base,
            "$base/prefix/webui" to "$base/prefix",
            "$base/prefix/webui/" to "$base/prefix",
            "$base/space%20name/%77ebui/?key=%2F#page" to "$base/space%20name?key=%2F#page",
            "$base/prefix%2Fpart/webui/" to "$base/prefix%2Fpart",
            "$base/prefix%2Fwebui" to "$base/prefix%2Fwebui",
            "$base/next" to "$base/next",
            "$base/webui/next" to "$base/webui/next",
        )
        cases.forEach { (input, expected) ->
            assertEquals(input, expected, ConfigValidator.normalizeNapCatUrl(input).getOrThrow())
        }
        assertEquals("$base/webui", ConfigValidator.normalizeTargetUrl("$base/webui/").getOrThrow())
        assertTrue(ConfigValidator.normalizeNapCatUrl("https://host.invalid:60999:1").isFailure)
    }

    @Test
    fun napcatAndDashboardWebViewsAllowOnlyTheirOwnProxy() {
        val napcat = "http://127.0.0.1:54322"
        val dashboard = "http://127.0.0.1:54321"
        assertTrue(ConfigValidator.isAllowedWebViewUrl("$napcat/webui/", napcat))
        assertFalse(ConfigValidator.isAllowedWebViewUrl("$dashboard/api/snapshot", napcat))
        assertFalse(ConfigValidator.isAllowedWebViewUrl("$napcat/webui/", dashboard))
        assertFalse(ConfigValidator.isAllowedWebViewUrl("https://host.invalid:6099/webui/", napcat))
    }
}
