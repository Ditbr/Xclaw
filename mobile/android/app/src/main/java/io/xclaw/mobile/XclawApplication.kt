package io.xclaw.mobile

import android.app.Application

class XclawApplication : Application() {
    internal val configStore by lazy { SecureConfigStore(this) }
    internal val bridgeManager by lazy { BridgeManager(this) }

    internal var unlocked = false
}
