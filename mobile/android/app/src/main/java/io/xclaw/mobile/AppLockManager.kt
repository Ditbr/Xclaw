package io.xclaw.mobile

internal class AppLockManager {
    private var backgroundAt: Long? = null

    fun onBackground(now: Long) {
        backgroundAt = now
    }

    fun onForeground(now: Long, enabled: Boolean, timeoutMs: Long): Boolean {
        val since = backgroundAt
        backgroundAt = null
        return enabled && timeoutMs >= 0 && since != null && now - since >= timeoutMs
    }
}
