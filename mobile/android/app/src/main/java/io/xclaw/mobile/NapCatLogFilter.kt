package io.xclaw.mobile

internal enum class NapCatLogLevel { INFO, WARN, ERROR }

private val colorEscape = Regex("\u001b\\[[0-9;]*m")
private val levelPrefix = Regex(
    """^\s*(?:\[?\d{2,4}[-/:T0-9 .+Z]+\]?\s*)?(?:\[[^\[\]\s]+]\s*)*?\[?(TRACE|DEBUG|INFO|WARN|ERROR|FATAL)(?=[\]\s:|]|$)""",
    RegexOption.IGNORE_CASE,
)
private const val DISPLAY_LINE_LIMIT = 1024

internal fun filterNapCatLogs(lines: List<String>, level: NapCatLogLevel?, keyword: String): String {
    val query = keyword.trim()
    return lines.asSequence().map(::napCatDisplayLine).filter { line ->
        (level == null || levelPrefix.find(line)?.groupValues?.get(1)?.equals(level.name, ignoreCase = true) == true) &&
            line.contains(query, ignoreCase = true)
    }.joinToString("\n")
}

internal fun napCatDisplayLine(raw: String): String {
    val line = raw.replace(colorEscape, "")
    return if (line.length > DISPLAY_LINE_LIMIT) line.take(DISPLAY_LINE_LIMIT) + "…" else line
}

internal fun napCatHistoryTail(raw: String): List<String> {
    val content = raw.removeSuffix("\n").removeSuffix("\r")
    if (content.isEmpty()) return emptyList()
    var start = content.length
    repeat(400) {
        start = content.lastIndexOf('\n', start - 1)
        if (start < 0) return content.lines()
    }
    return content.substring(start + 1).lines()
}
