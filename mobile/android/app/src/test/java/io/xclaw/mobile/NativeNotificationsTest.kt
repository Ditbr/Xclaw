package io.xclaw.mobile

import android.app.Application
import android.app.Notification
import android.app.NotificationManager
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE, application = Application::class)
class NativeNotificationsTest {
    private val app: Application get() = RuntimeEnvironment.getApplication()
    private val manager get() = requireNotNull(app.getSystemService(NotificationManager::class.java))

    @Test fun updateProgressVerifyingAndTerminalStates() {
        val notifier = UpdateDownloadNotifier(app)
        notifier.progress(40)
        val progress = requireNotNull(shadowOf(manager).getNotification(41))
        assertEquals(40, progress.extras.getInt(Notification.EXTRA_PROGRESS))
        assertEquals(100, progress.extras.getInt(Notification.EXTRA_PROGRESS_MAX))
        assertTrue((progress.flags and Notification.FLAG_ONGOING_EVENT) != 0)
        assertEquals(NotificationManager.IMPORTANCE_LOW, requireNotNull(manager.getNotificationChannel("xclaw_updates")).importance)

        notifier.progress(100)
        assertTrue(requireNotNull(shadowOf(manager).getNotification(41)).extras.getBoolean(Notification.EXTRA_PROGRESS_INDETERMINATE))
        notifier.ready()
        val ready = requireNotNull(shadowOf(manager).getNotification(41))
        assertEquals("安装包已通过校验", ready.extras.getCharSequence(Notification.EXTRA_TEXT).toString())
        assertEquals(0, ready.flags and Notification.FLAG_ONGOING_EVENT)
        notifier.failed()
        assertEquals("更新下载或校验失败", requireNotNull(shadowOf(manager).getNotification(41))
            .extras.getCharSequence(Notification.EXTRA_TEXT).toString())
    }

    @Test fun alertNotificationRoutesThroughMainActivityAndClears() {
        val report = DiagnosticsReport(80, "warning", listOf(DiagnosticsIssue(
            "onebot_fixture", "OneBot", "warning", "channels", "Fixture",
        )))
        val notifier = DiagnosticsAlertNotifier(app)
        assertTrue(notifier.notify(DiagnosticsAlertDecision(report, true, DiagnosticsAlertState())))
        val notification = requireNotNull(shadowOf(manager).getNotification(42))
        assertEquals(NotificationManager.IMPORTANCE_HIGH, requireNotNull(manager.getNotificationChannel("xclaw_alerts")).importance)
        assertEquals("diagnostics", shadowOf(notification.contentIntent).savedIntent
            .getStringExtra(MainActivity.EXTRA_OPEN_VIEW))
        assertEquals(1, notification.actions.size)
        assertTrue(shadowOf(notification.actions[0].actionIntent).savedIntent
            .getBooleanExtra(MainActivity.EXTRA_OPEN_NAPCAT, false))
        notifier.clear()
        assertNull(shadowOf(manager).getNotification(42))
    }
}
