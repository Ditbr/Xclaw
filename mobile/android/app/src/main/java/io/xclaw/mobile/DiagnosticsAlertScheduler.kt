package io.xclaw.mobile

import android.content.Context
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import java.util.concurrent.TimeUnit

internal object DiagnosticsAlertScheduler {
    private const val WORK_NAME = "xclaw-diagnostics-alerts"

    fun interval(minutes: Int) = minutes.takeIf { it in listOf(15, 30, 60) } ?: 30

    fun apply(context: Context, config: MobileConfig) {
        val work = WorkManager.getInstance(context)
        if (config.diagnosticAlertsEnabled) {
            val request = PeriodicWorkRequestBuilder<DiagnosticsAlertWorker>(
                interval(config.diagnosticAlertIntervalMinutes).toLong(), TimeUnit.MINUTES,
            ).setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()).build()
            work.enqueueUniquePeriodicWork(WORK_NAME, ExistingPeriodicWorkPolicy.UPDATE, request)
        } else {
            work.cancelUniqueWork(WORK_NAME)
            DiagnosticsAlertNotifier(context).clear()
        }
    }
}
