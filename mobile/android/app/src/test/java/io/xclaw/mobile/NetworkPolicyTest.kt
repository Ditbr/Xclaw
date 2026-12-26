package io.xclaw.mobile

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NetworkPolicyTest {
    @Test
    fun parsesLegacyAndExplicitSharedPolicies() {
        val legacy = NetworkPolicy.parse(
            """{"pool":null,"using_legacy_defaults":true,"options":[{"id":"direct","available":true},{"id":"ldy","available":true},{"id":"claw","available":false}],"available":true,"disabled_reason":null}""",
        )
        assertNull(legacy.pool)
        assertTrue(legacy.usingLegacyDefaults)
        assertEquals(listOf("direct", "ldy", "claw"), legacy.options.map { it.id })
        assertFalse(legacy.options.last().available)

        val selected = NetworkPolicy.parse(
            """{"pool":"claw","using_legacy_defaults":false,"options":[],"available":true,"disabled_reason":null}""",
        )
        assertEquals("claw", selected.pool)
        assertFalse(selected.usingLegacyDefaults)
    }

    @Test(expected = IllegalArgumentException::class)
    fun rejectsUnknownPool() {
        NetworkPolicy.parse(
            """{"pool":"other","using_legacy_defaults":false,"options":[],"available":true}""",
        )
    }
}
