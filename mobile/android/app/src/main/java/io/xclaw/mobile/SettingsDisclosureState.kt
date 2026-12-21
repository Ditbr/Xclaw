package io.xclaw.mobile

internal data class SettingsDisclosureState(
    val advancedExpanded: Boolean = false,
    val updateSourceExpanded: Boolean = false,
    val diagnosticsExpanded: Boolean = false,
    val biometricEnabled: Boolean = false,
    val alertsEnabled: Boolean = false,
) {
    val showRelock get() = biometricEnabled
    val showAlertControls get() = alertsEnabled

    fun revealAdvanced() = copy(advancedExpanded = true)
    fun revealUpdateSource() = copy(updateSourceExpanded = true)

    companion object {
        fun forSource(source: String) = SettingsDisclosureState(updateSourceExpanded = source.isNotBlank())
    }
}
