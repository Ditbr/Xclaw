package io.xclaw.mobile

import android.view.View
import android.widget.Toast
import androidx.activity.SystemBarStyle
import androidx.activity.enableEdgeToEdge
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.updatePadding

internal fun AppCompatActivity.applyLightSystemBars(root: View) {
    val background = ContextCompat.getColor(this, R.color.xclaw_background)
    val style = SystemBarStyle.light(background, background)
    enableEdgeToEdge(statusBarStyle = style, navigationBarStyle = style)
    ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
        val padding = insets.getInsets(
            WindowInsetsCompat.Type.systemBars() or
                WindowInsetsCompat.Type.displayCutout() or WindowInsetsCompat.Type.ime(),
        )
        view.updatePadding(padding.left, padding.top, padding.right, padding.bottom)
        insets
    }
}

internal fun AppCompatActivity.toast(message: String) {
    Toast.makeText(this, message, Toast.LENGTH_SHORT).show()
}
