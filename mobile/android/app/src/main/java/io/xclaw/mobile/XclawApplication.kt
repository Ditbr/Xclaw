package io.xclaw.mobile

import android.app.Application
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.runInterruptible

internal data class StartupUpdate(val source: String, val manifest: UpdateManifest)

class XclawApplication : Application() {
    internal val configStore by lazy { SecureConfigStore(this) }
    internal val bridgeManager by lazy { BridgeManager(this) }

    internal var unlocked = false
    private val updateScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val _startupUpdate = MutableStateFlow<StartupUpdate?>(null)
    internal val startupUpdate = _startupUpdate.asStateFlow()
    private var startupUpdateChecked = false
    private var startupUpdateDismissed = false

    internal fun checkStartupUpdate(source: String) {
        if (startupUpdateChecked) return
        startupUpdateChecked = true
        updateScope.launch {
            val manifest = runInterruptible(Dispatchers.IO) {
                AppUpdater.checkForUpdate(source, BuildConfig.VERSION_CODE).getOrNull()
            }
            if (manifest != null && !startupUpdateDismissed) _startupUpdate.value = StartupUpdate(source, manifest)
        }
    }

    internal fun dismissStartupUpdate() {
        startupUpdateDismissed = true
        _startupUpdate.value = null
    }
}
