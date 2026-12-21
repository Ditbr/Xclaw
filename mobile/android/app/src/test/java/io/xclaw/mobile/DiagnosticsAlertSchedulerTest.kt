package io.xclaw.mobile

import org.junit.Assert.assertEquals
import org.junit.Test

class DiagnosticsAlertSchedulerTest {
    @Test fun limitsIntervalToSupportedPeriodicSchedules() {
        for (minutes in listOf(15, 30, 60)) assertEquals(minutes, DiagnosticsAlertScheduler.interval(minutes))
        for (minutes in listOf(-1, 0, 1, 14, 120)) assertEquals(30, DiagnosticsAlertScheduler.interval(minutes))
    }
}
