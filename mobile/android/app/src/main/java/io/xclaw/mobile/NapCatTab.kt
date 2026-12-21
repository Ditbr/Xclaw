package io.xclaw.mobile

internal enum class NapCatTab {
    STATUS, CONFIG, LOGS
}

internal data class NapCatTabVisibility(val selected: NapCatTab, val ready: Boolean) {
    val showTabs get() = ready
    val showStatus get() = ready && selected == NapCatTab.STATUS
    val showConfig get() = ready && selected == NapCatTab.CONFIG
    val showLogs get() = ready && selected == NapCatTab.LOGS
}
