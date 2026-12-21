package io.xclaw.mobile

import android.content.Context
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject

class DiagnosticsAlertWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result {
        val app = applicationContext as XclawApplication
        return try {
            DiagnosticsCheck.run(app, manual = false)
            Result.success()
        } catch (error: CancellationException) {
            throw error
        } catch (_: Exception) {
            Result.retry()
        }
    }
}

internal object DiagnosticsCheck {
    private val lock = Mutex()

    suspend fun run(app: XclawApplication, manual: Boolean): String = withContext(Dispatchers.IO) {
        lock.withLock {
            val config = app.configStore.load().getOrThrow()
            if (!manual && (!config.diagnosticAlertsEnabled || config.targetUrl.isBlank())) return@withLock ""
            check(config.targetUrl.isNotBlank()) { "请先配置看板地址" }
            val manager = app.bridgeManager
            try {
                manager.applyConfig(config, requireCurrent = {
                    app.configStore.load().getOrNull() == config
                }).getOrThrow()
                val bridgeState = withTimeoutOrNull(20_000L) {
                    manager.state.first {
                        manager.isRunning() || it.state in listOf("error", "stopped", "needs_login")
                    }
                }
                check(bridgeState?.state == "running") { "请先连接 Tailscale" }
                val raw = manager.fetchDiagnosticsFor(config, probe = manual)
                val latest = app.configStore.load().getOrThrow()
                check(latest.profileId == config.profileId && latest.targetUrl == config.targetUrl &&
                    latest.dashboardToken == config.dashboardToken) { "服务器配置已切换" }
                if (!manual && !latest.diagnosticAlertsEnabled) return@withLock ""
                val prefs = app.getSharedPreferences("diagnostics_alert_state", Context.MODE_PRIVATE)
                val key = DiagnosticsAlertEvaluator.hash(config.profileId + "\u0000" + config.targetUrl)
                val previous = JSONObject(prefs.getString(key, "{}") ?: "{}")
                val ranks = previous.optJSONObject("ranks") ?: JSONObject()
                val alertState = DiagnosticsAlertState(ranks.keys().asSequence().associateWith { ranks.getInt(it) },
                    previous.optLong("lastAlertAt"))
                val decision = DiagnosticsAlertEvaluator.evaluate(raw, alertState, System.currentTimeMillis())
                val notifier = DiagnosticsAlertNotifier(app)
                val notified = decision.shouldNotify && notifier.notify(decision)
                if (decision.report.issues.isEmpty()) notifier.clear()
                if (!decision.shouldNotify || notified) {
                    val next = decision.nextState
                    prefs.edit().putString(key, JSONObject().put("ranks", JSONObject(next.issueRanks))
                        .put("lastAlertAt", next.lastAlertAt).toString()).apply()
                }
                decision.report.summary + when {
                    notified -> " · 已发送告警"
                    decision.shouldNotify -> " · 通知未启用"
                    decision.report.issues.isNotEmpty() -> " · 告警已去重"
                    else -> ""
                }
            } finally {
                manager.trimMemory()
            }
        }
    }
}
