package io.xclaw.mobile

data class ChangelogEntry(val version: String, val bullets: List<String>)

object UpdateNotesFormatter {
    fun parseHistory(rawMarkdown: String): List<ChangelogEntry> {
        val entries = mutableListOf<ChangelogEntry>()
        val versionHeading = Regex("^##\\s+[vV]?(\\d+(?:\\.\\d+)+(?:[-+][A-Za-z0-9.-]+)?)\\s*$")
        var version: String? = null
        val body = mutableListOf<String>()
        fun flush() {
            version?.let { entries.add(ChangelogEntry(it, parseItems(body.joinToString("\n")))) }
            body.clear()
        }
        rawMarkdown.lineSequence().forEach { line ->
            val match = versionHeading.matchEntire(line.trim())
            if (match != null) {
                flush()
                version = match.groupValues[1]
            } else if (version != null) body.add(line)
        }
        flush()
        return entries
    }

    private val heading = Regex("^#{1,6}(?:\\s+.*)?$")
    private val listPrefix = Regex("^(?:[-*•]|\\d+\\.)(?:\\s+|$)")

    private data class Item(val text: String, val isListItem: Boolean)

    private fun items(notes: String): List<Item> = notes.lineSequence()
        .map(String::trim)
        .filter { it.isNotEmpty() && !heading.matches(it) }
        .map { line -> Item(listPrefix.replaceFirst(line, "").trim(), listPrefix.containsMatchIn(line)) }
        .filter { it.text.isNotEmpty() }
        .toList()

    fun parseItems(notes: String): List<String> = items(notes).map { it.text }

    fun bannerPreview(notes: String, maxChars: Int = 42): String {
        val first = parseItems(notes).firstOrNull() ?: return ""
        if (maxChars <= 0) return ""
        if (first.codePointCount(0, first.length) <= maxChars) return first
        val end = first.offsetByCodePoints(0, maxChars - 1)
        return first.substring(0, end).trimEnd() + "…"
    }

    fun formatDisplayBlock(notes: String): String {
        val items = items(notes)
        if (items.isEmpty()) return "暂无更新日志"
        if (items.size == 1 && !items.first().isListItem) return items.first().text
        return items.joinToString("\n") { "• ${it.text}" }
    }
}
