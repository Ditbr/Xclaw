package io.xclaw.mobile

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat

internal fun Context.canPostNotifications(): Boolean =
    Build.VERSION.SDK_INT < 33 || ContextCompat.checkSelfPermission(
        this, Manifest.permission.POST_NOTIFICATIONS,
    ) == PackageManager.PERMISSION_GRANTED

internal class DiagnosticsAlertNotifier(private val context: Context) {
    private val manager = requireNotNull(context.getSystemService(NotificationManager::class.java))
    private val channelId = "xclaw_alerts"

    fun notify(decision: DiagnosticsAlertDecision): Boolean {
        if (!context.canPostNotifications() || !manager.areNotificationsEnabled()) return false
        manager.createNotificationChannel(NotificationChannel(channelId, "系统告警", NotificationManager.IMPORTANCE_HIGH))
        if (manager.getNotificationChannel(channelId)?.importance == NotificationManager.IMPORTANCE_NONE) return false
        val content = decision.report.issues.sortedByDescending { it.rank }.joinToString("\n") {
            it.title.ifBlank { it.category }
        }.take(1000)
        val notification = NotificationCompat.Builder(context, channelId)
            .setSmallIcon(android.R.drawable.stat_notify_error)
            .setContentTitle("Xclaw 系统告警")
            .setContentText(decision.report.summary)
            .setStyle(NotificationCompat.BigTextStyle().bigText(content))
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(intent(1, false))
        if (decision.openNapCat) notification.addAction(0, "打开 NapCat", intent(2, true))
        return try {
            manager.notify(NOTIFICATION_ID, notification.build())
            true
        } catch (_: SecurityException) { false }
    }

    fun clear() = manager.cancel(NOTIFICATION_ID)

    private fun intent(code: Int, napcat: Boolean): PendingIntent {
        val target = Intent(context, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        if (napcat) target.putExtra(MainActivity.EXTRA_OPEN_NAPCAT, true)
        else target.putExtra(MainActivity.EXTRA_OPEN_VIEW, "diagnostics")
        return PendingIntent.getActivity(context, code, target, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }

    private companion object {
        const val NOTIFICATION_ID = 42
    }
}
