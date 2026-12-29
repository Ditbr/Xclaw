package io.xclaw.mobile

import android.content.Context
import android.content.res.Configuration
import android.graphics.Color
import androidx.appcompat.app.AppCompatDelegate
import androidx.core.content.ContextCompat

internal data class DashboardSkin(val id: String, val name: String, val description: String) {
    val pickerLabel get() = "$name\n$description"
}

internal data class SkinPalette(val surface: Int, val pill: Int, val ink: Int)

internal object ThemeController {
    val modes = listOf("system", "light", "dark")
    val modeLabels = listOf("跟随系统", "浅色", "深色")
    val skins = listOf(
        DashboardSkin("signal", "森影默认", "经典深林绿"),
        DashboardSkin("porcelain", "宣纸雅墨", "温润米白与墨韵"),
        DashboardSkin("graphite", "极客石墨", "冷灰极简工程风"),
        DashboardSkin("ocean", "深海石板", "蓝青静谧质感"),
        DashboardSkin("terracotta", "暖陶书房", "温暖赤陶与羊皮纸"),
    )

    fun normalize(mode: String) = mode.takeIf { it in modes } ?: "system"

    fun normalizeSkin(skin: String) = skin.takeIf { id -> skins.any { it.id == id } } ?: "signal"

    fun nightMode(mode: String) = when (normalize(mode)) {
        "light" -> AppCompatDelegate.MODE_NIGHT_NO
        "dark" -> AppCompatDelegate.MODE_NIGHT_YES
        else -> AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM
    }

    fun apply(mode: String) = AppCompatDelegate.setDefaultNightMode(nightMode(mode))

    fun script(mode: String) = "window.__xclawSetTheme?.(\"${normalize(mode)}\")"

    fun skinScript(skin: String) = "window.__xclawSetSkin?.(\"${normalizeSkin(skin)}\")"

    fun skinPalette(context: Context, skin: String): SkinPalette {
        val night = (context.resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
            Configuration.UI_MODE_NIGHT_YES
        return when (normalizeSkin(skin)) {
            "porcelain" -> if (night) palette("#28241E", "#3A342A", "#F3E9D5") else palette("#FAF5EB", "#EFE6D5", "#342B22")
            "graphite" -> if (night) palette("#1B1F25", "#2B313A", "#EEF1F4") else palette("#F1F3F5", "#E1E5EA", "#21272F")
            "ocean" -> if (night) palette("#142632", "#203B49", "#DEF3F7") else palette("#ECF6F7", "#D6EAEE", "#183741")
            "terracotta" -> if (night) palette("#30221C", "#473026", "#FAE8DA") else palette("#FCF0E6", "#F3DDCD", "#432A20")
            else -> SkinPalette(
                ContextCompat.getColor(context, R.color.xclaw_surface_subtle),
                ContextCompat.getColor(context, R.color.xclaw_soft),
                ContextCompat.getColor(context, R.color.xclaw_ink),
            )
        }
    }

    private fun palette(surface: String, pill: String, ink: String) =
        SkinPalette(Color.parseColor(surface), Color.parseColor(pill), Color.parseColor(ink))
}
