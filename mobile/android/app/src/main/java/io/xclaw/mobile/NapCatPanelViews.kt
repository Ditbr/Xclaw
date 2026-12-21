package io.xclaw.mobile

import android.content.Context
import android.graphics.drawable.GradientDrawable
import android.widget.TextView
import androidx.core.content.ContextCompat

internal fun Context.detailText(value: String, color: Int = R.color.xclaw_muted) = TextView(this).apply {
    text = value
    textSize = 13f
    setTextColor(ContextCompat.getColor(this@detailText, color))
}

internal fun Context.badge(label: String, enabled: Boolean) = detailText(label).apply {
    background = rounded(if (enabled) R.color.xclaw_loading_complete else R.color.napcat_offline_tint, 20f)
    setPadding(dp(8), dp(3), dp(8), dp(3))
}

internal fun Context.dp(value: Int): Int = (value * resources.displayMetrics.density + 0.5f).toInt()

internal fun Context.rounded(color: Int, radius: Float) = GradientDrawable().apply {
    setColor(ContextCompat.getColor(this@rounded, color))
    cornerRadius = radius * resources.displayMetrics.density
}

