package io.xclaw.mobile

import androidx.appcompat.app.AppCompatDelegate
import org.junit.Assert.assertEquals
import org.junit.Test

class ThemeControllerTest {
    @Test fun mapsAllSupportedModesAndFallsBackToSystem() {
        assertEquals(AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM, ThemeController.nightMode("system"))
        assertEquals(AppCompatDelegate.MODE_NIGHT_NO, ThemeController.nightMode("light"))
        assertEquals(AppCompatDelegate.MODE_NIGHT_YES, ThemeController.nightMode("dark"))
        assertEquals(AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM, ThemeController.nightMode("unknown"))
    }

    @Test fun javascriptUsesOnlyAllowlistedModes() {
        for (mode in ThemeController.modes) {
            assertEquals("window.__xclawSetTheme?.(\"$mode\")", ThemeController.script(mode))
        }
        assertEquals("window.__xclawSetTheme?.(\"system\")", ThemeController.script("dark\");alert(1)"))
    }

    @Test fun javascriptUsesOnlyTheFiveOfflineSkins() {
        val expected = listOf("signal", "porcelain", "graphite", "ocean", "terracotta")
        assertEquals(expected, ThemeController.skins.map { it.id })
        for (skin in expected) {
            assertEquals(skin, ThemeController.normalizeSkin(skin))
            assertEquals("window.__xclawSetSkin?.(\"$skin\")", ThemeController.skinScript(skin))
        }
        assertEquals("signal", ThemeController.normalizeSkin(""))
        assertEquals("window.__xclawSetSkin?.(\"signal\")", ThemeController.skinScript("ocean\");alert(1)"))
    }
}
