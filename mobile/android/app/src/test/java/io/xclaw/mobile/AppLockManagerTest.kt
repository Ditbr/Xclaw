package io.xclaw.mobile

import org.junit.Assert.*
import org.junit.Test

class AppLockManagerTest {
    @Test fun coldStartAndInternalResumeDoNotRelock() {
        val manager = AppLockManager()
        assertFalse(manager.onForeground(100, true, 0))
        assertFalse(manager.onForeground(200, true, 0))
    }

    @Test fun exactTimeoutAndImmediateMode() {
        val manager = AppLockManager()
        manager.onBackground(100)
        assertFalse(manager.onForeground(60_099, true, 60_000))
        manager.onBackground(100_000)
        assertTrue(manager.onForeground(160_000, true, 60_000))
        manager.onBackground(200_000)
        assertTrue(manager.onForeground(200_000, true, 0))
        assertFalse(manager.onForeground(200_001, true, 0))
    }

    @Test fun fiveMinutesColdStartOnlyAndDisabled() {
        val manager = AppLockManager()
        manager.onBackground(10)
        assertFalse(manager.onForeground(300_009, true, 300_000))
        manager.onBackground(10)
        assertTrue(manager.onForeground(300_010, true, 300_000))
        manager.onBackground(10)
        assertFalse(manager.onForeground(Long.MAX_VALUE, true, -1))
        manager.onBackground(10)
        assertFalse(manager.onForeground(500_000, false, 0))
        assertFalse(manager.onForeground(500_001, true, 0))
    }
}
