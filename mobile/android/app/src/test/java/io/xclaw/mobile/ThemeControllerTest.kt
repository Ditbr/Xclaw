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
}
