package io.xclaw.mobile

import androidx.appcompat.app.AppCompatDelegate

internal object ThemeController {
    val modes = listOf("system", "light", "dark")

    fun normalize(mode: String) = mode.takeIf { it in modes } ?: "system"

    fun nightMode(mode: String) = when (normalize(mode)) {
        "light" -> AppCompatDelegate.MODE_NIGHT_NO
        "dark" -> AppCompatDelegate.MODE_NIGHT_YES
        else -> AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM
    }

    fun apply(mode: String) = AppCompatDelegate.setDefaultNightMode(nightMode(mode))

    fun script(mode: String) = "window.__xclawSetTheme?.(\"${normalize(mode)}\")"
}
