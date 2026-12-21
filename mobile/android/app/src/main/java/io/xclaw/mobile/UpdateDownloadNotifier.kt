package io.xclaw.mobile

import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import androidx.core.app.NotificationCompat

internal class UpdateDownloadNotifier(private val context: Context) {
    private val manager = requireNotNull(context.getSystemService(NotificationManager::class.java))
    private val channelId = "xclaw_updates"

    fun progress(percent: Int) {
        val value = percent.coerceIn(0, 100)
        publish(if (value == 100) "正在校验安装包…" else "正在下载 $value%", value, true)
    }

    fun ready() = publish("安装包已通过校验", null, false)
    fun failed() = publish("更新下载或校验失败", null, false)

    private fun publish(message: String, percent: Int?, ongoing: Boolean) {
        if (!context.canPostNotifications()) return
        manager.createNotificationChannel(NotificationChannel(channelId, "应用更新", NotificationManager.IMPORTANCE_LOW))
        val notification = NotificationCompat.Builder(context, channelId)
            .setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentTitle("Xclaw 应用更新")
            .setContentText(message)
            .setSilent(true)
            .setOnlyAlertOnce(true)
            .setOngoing(ongoing)
            .setAutoCancel(!ongoing)
        if (percent != null) notification.setProgress(100, percent, percent == 100)
        try {
            manager.notify(41, notification.build())
        } catch (_: SecurityException) {
            // Permission may have been revoked during the download.
        }
    }
}
