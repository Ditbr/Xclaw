package io.xclaw.mobile

import org.junit.Assert.assertEquals
import org.junit.Test

class NapCatLogFilterTest {
    @Test fun stripsAnsiAndFiltersLevelsAndKeywords() {
        val lines = listOf("\u001b[32m[INFO]\u001b[0m connected", "[WARN] Connection delayed", "[ERROR] disconnected")
        assertEquals("[INFO] connected", filterNapCatLogs(lines, NapCatLogLevel.INFO, "CONNECTED"))
        assertEquals("[WARN] Connection delayed", filterNapCatLogs(lines, NapCatLogLevel.WARN, " "))
        assertEquals("[ERROR] disconnected", filterNapCatLogs(lines, NapCatLogLevel.ERROR, "connected"))
        assertEquals("", filterNapCatLogs(lines, NapCatLogLevel.INFO, "missing"))
    }

    @Test fun boundsDisplayAndHistory() {
        assertEquals("x".repeat(1024) + "…", napCatDisplayLine("x".repeat(1025)))
        val lines = (1..450).map { "Line $it" }
        assertEquals(lines.takeLast(400), napCatHistoryTail(lines.joinToString("\n") + "\n"))
        assertEquals(emptyList<String>(), napCatHistoryTail("\n"))
    }
}
