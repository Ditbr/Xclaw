package io.xclaw.mobile

import android.app.Application
import android.content.ComponentCallbacks2
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.runInterruptible
import kotlinx.coroutines.withContext

internal data class StartupUpdate(val source: String, val result: UpdateCheckResult)

class XclawApplication : Application() {
    internal val configStore by lazy { SecureConfigStore(this) }
    internal val bridgeManager by lazy { BridgeManager(this) }

    internal var unlocked = false
    private val updateScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val _startupUpdate = MutableStateFlow<StartupUpdate?>(null)
    internal val startupUpdate = _startupUpdate.asStateFlow()
    private var startupUpdateChecked = false
    private var startupUpdateDismissed = false

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        if (level >= ComponentCallbacks2.TRIM_MEMORY_RUNNING_LOW) {
            bridgeManager.trimMemory()
        }
    }

    internal fun checkStartupUpdate(source: String) {
        if (startupUpdateChecked) return
        startupUpdateChecked = true
        updateScope.launch {
            val firstConnection = if (source.isBlank() && !bridgeManager.isRunning()) {
                async(start = CoroutineStart.UNDISPATCHED) {
                    bridgeManager.state.first { it.state == "running" && it.proxyOrigin.isNotEmpty() }
                }
            } else null
            val initial = findUpdate(source)
            val result = if (initial == null && firstConnection != null && !startupUpdateDismissed) {
                firstConnection.await()
                val savedSource = withContext(Dispatchers.IO) { configStore.load().getOrNull()?.updateSource }
                if (savedSource?.isBlank() == true) findUpdate(savedSource) else null
            } else {
                firstConnection?.cancel()
                initial
            }
            if (result != null && !startupUpdateDismissed) _startupUpdate.value = StartupUpdate(source, result)
        }
    }

    private suspend fun findUpdate(source: String): UpdateCheckResult? = runInterruptible(Dispatchers.IO) {
        AppUpdater.checkForUpdate(source, BuildConfig.VERSION_CODE, bridgeManager).getOrNull()
    }

    internal fun dismissStartupUpdate() {
        startupUpdateDismissed = true
        _startupUpdate.value = null
    }
}
