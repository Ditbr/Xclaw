package io.xclaw.mobile

import android.view.View
import android.content.Intent
import android.content.res.Configuration
import android.view.WindowManager
import android.widget.Toast
import androidx.activity.SystemBarStyle
import androidx.activity.enableEdgeToEdge
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.appcompat.app.AlertDialog
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.updatePadding

internal fun AppCompatActivity.applySystemBars(root: View) {
    val background = ContextCompat.getColor(this, R.color.xclaw_background)
    val night = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES
    val style = if (night) SystemBarStyle.dark(background) else SystemBarStyle.light(background, background)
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

internal fun AppCompatActivity.redirectIfLocked(): Boolean {
    if (isFinishing) return true
    if ((application as XclawApplication).unlocked) return false
    window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP))
    finish()
    return true
}

internal fun AlertDialog.showSecure() {
    window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
    show()
    window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
}

internal fun AlertDialog.Builder.showSecure(): AlertDialog = create().also { it.showSecure() }
