package io.xclaw.mobile

import org.junit.Assert.*
import org.junit.Test

class SettingsDisclosureStateTest {
    @Test fun defaultSettingsKeepSecondaryControlsCollapsed() {
        val state = SettingsDisclosureState.forSource("")
        assertFalse(state.advancedExpanded)
        assertFalse(state.updateSourceExpanded)
        assertFalse(state.diagnosticsExpanded)
        assertFalse(state.showRelock)
        assertFalse(state.showAlertControls)
    }

    @Test fun configuredSourceStartsExpanded() {
        assertTrue(SettingsDisclosureState.forSource("custom source").updateSourceExpanded)
        assertFalse(SettingsDisclosureState.forSource(" ").updateSourceExpanded)
    }

    @Test fun validationRevealsOnlyTheSectionWithTheInvalidField() {
        val state = SettingsDisclosureState()
        val advanced = state.revealAdvanced()
        assertTrue(advanced.advancedExpanded)
        assertFalse(advanced.updateSourceExpanded)
        assertFalse(advanced.diagnosticsExpanded)
        val updateSource = state.revealUpdateSource()
        assertTrue(updateSource.updateSourceExpanded)
        assertFalse(updateSource.advancedExpanded)
        assertFalse(updateSource.diagnosticsExpanded)
    }

    @Test fun preferenceControlsFollowTheirRespectiveSwitches() {
        val initial = SettingsDisclosureState()
        val biometric = initial.copy(biometricEnabled = true)
        assertTrue(biometric.showRelock)
        assertFalse(biometric.showAlertControls)
        val alerts = biometric.copy(alertsEnabled = true, biometricEnabled = false)
        assertFalse(alerts.showRelock)
        assertTrue(alerts.showAlertControls)
        assertFalse(alerts.copy(alertsEnabled = false).showAlertControls)
    }
}
