package io.xclaw.mobile

import org.junit.Assert.*
import org.junit.Test

class DiagnosticsAlertEvaluatorTest {
    private fun issue(id: String, severity: String, category: String = "pipeline", title: String = "Fixture") =
        """{"id":"$id","severity":"$severity","category":"$category","title":"$title","summary":"Fixture summary"}"""
    private fun report(vararg issues: String) =
        """{"score":80,"status":"warning","issues":[${issues.joinToString(",")}]}"""

    @Test fun selectsWarningAndCriticalAndRecognizesNapCat() {
        val decision = DiagnosticsAlertEvaluator.evaluate(report(
            issue("onebot_link", "warning"), issue("database", "critical"),
            issue("informational", "info"), issue("ok", "passed"),
        ), DiagnosticsAlertState(), 100)
        assertEquals(80, decision.report.score)
        assertEquals("warning", decision.report.status)
        assertEquals(listOf("onebot_link", "database"), decision.report.issues.map { it.id })
        assertEquals("Fixture summary", decision.report.issues.first().summary)
        assertTrue(decision.shouldNotify)
        assertTrue(decision.openNapCat)
        assertTrue(DiagnosticsAlertEvaluator.evaluate(report(issue("link", "warning", "NAPCAT")), DiagnosticsAlertState(), 100).openNapCat)
        assertTrue(DiagnosticsAlertEvaluator.evaluate(report(issue("link", "warning", title = "OneBot status")), DiagnosticsAlertState(), 100).openNapCat)
        assertFalse(DiagnosticsAlertEvaluator.evaluate(report(issue("database", "critical")), DiagnosticsAlertState(), 100).openNapCat)
    }

    @Test fun fingerprintIsOrderIndependentAndCooldownBoundaryIsInclusive() {
        val a = issue("a", "warning")
        val b = issue("b", "critical")
        val initial = DiagnosticsAlertEvaluator.evaluate(report(a, b), DiagnosticsAlertState(), 100)
        val reordered = DiagnosticsAlertEvaluator.evaluate(report(b, a), initial.nextState, 101)
        assertFalse(reordered.shouldNotify)
        assertEquals(initial.nextState.fingerprint, reordered.nextState.fingerprint)
        assertFalse(DiagnosticsAlertEvaluator.evaluate(report(a, b), initial.nextState,
            100 + DiagnosticsAlertEvaluator.COOLDOWN_MS - 1).shouldNotify)
        assertTrue(DiagnosticsAlertEvaluator.evaluate(report(a, b), initial.nextState,
            100 + DiagnosticsAlertEvaluator.COOLDOWN_MS).shouldNotify)
    }

    @Test fun newAndEscalatedIssuesNotifyWhileResolvedIssuesDoNot() {
        val a = issue("a", "warning")
        val b = issue("b", "critical")
        val previous = DiagnosticsAlertEvaluator.evaluate(report(a, b), DiagnosticsAlertState(), 100).nextState
        val resolved = DiagnosticsAlertEvaluator.evaluate(report(a), previous, 101)
        assertFalse(resolved.shouldNotify)
        assertTrue(DiagnosticsAlertEvaluator.evaluate(report(a, b), resolved.nextState, 102).shouldNotify)
        assertTrue(DiagnosticsAlertEvaluator.evaluate(report(issue("a", "critical"), b), previous, 101).shouldNotify)
        assertTrue(DiagnosticsAlertEvaluator.evaluate(report(a, b, issue("c", "warning")), previous, 101).shouldNotify)
        assertFalse(DiagnosticsAlertEvaluator.evaluate(report(a, issue("b", "warning")), previous, 101).shouldNotify)
    }

    @Test fun healthyStateResetsDeduplicationAndMalformedReportFails() {
        val raw = report(issue("a", "warning"))
        val previous = DiagnosticsAlertEvaluator.evaluate(raw, DiagnosticsAlertState(), 100).nextState
        val healthy = DiagnosticsAlertEvaluator.evaluate(report(issue("a", "passed")), previous, 101)
        assertFalse(healthy.shouldNotify)
        assertEquals(DiagnosticsAlertState(), healthy.nextState)
        assertTrue(DiagnosticsAlertEvaluator.evaluate(raw, healthy.nextState, 102).shouldNotify)
        assertTrue(DiagnosticsAlertEvaluator.evaluate(raw, previous, 1).shouldNotify)
        assertTrue(runCatching { DiagnosticsAlertEvaluator.parse("{}") }.isFailure)
    }
}
