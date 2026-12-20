package io.xclaw.mobile

import org.junit.Assert.assertEquals
import org.junit.Test

class UpdateNotesFormatterTest {
    @Test
    fun parsesBulletPrefixesAndTrimsWhitespace() {
        assertEquals(
            listOf("新增更新日志", "优化提示", "修复显示", "旧版说明"),
            UpdateNotesFormatter.parseItems("  - 新增更新日志  \r\n* 优化提示\n\n• 修复显示\n旧版说明"),
        )
    }

    @Test
    fun stripsMarkdownHeadingsAndNumberedListPrefixes() {
        assertEquals(
            listOf("新增功能", "修复问题", "OneBot 11 通道"),
            UpdateNotesFormatter.parseItems("## v0.1.10\n### 更新日志\n1. 新增功能\n12. 修复问题\n- OneBot 11 通道"),
        )
    }

    @Test
    fun preservesPunctuationInsideItems() {
        assertEquals(
            listOf("1.2 版本", "-无空格", "QQ • 群聊", "*强调*"),
            UpdateNotesFormatter.parseItems("1.2 版本\n-无空格\n- QQ • 群聊\n*强调*"),
        )
    }

    @Test
    fun emptyOrWhitespaceNotesHaveNoPreviewAndShowPlaceholder() {
        for (notes in listOf("", " \n\t \r\n", "### 更新日志\n\n", "- \n* \n• \n1. ")) {
            assertEquals(emptyList<String>(), UpdateNotesFormatter.parseItems(notes))
            assertEquals("", UpdateNotesFormatter.bannerPreview(notes))
            assertEquals("暂无更新日志", UpdateNotesFormatter.formatDisplayBlock(notes))
        }
    }

    @Test
    fun previewUsesOnlyFirstItemAndTruncatesWithEllipsis() {
        val notes = "### 更新日志\n- 新增结构化更新日志\n- 优化提示"
        assertEquals("新增结构化更新日志", UpdateNotesFormatter.bannerPreview(notes))
        assertEquals("新增结构…", UpdateNotesFormatter.bannerPreview(notes, maxChars = 5))
        assertEquals("新增结构化更新日志", UpdateNotesFormatter.bannerPreview(notes, maxChars = 9))
        assertEquals("…", UpdateNotesFormatter.bannerPreview(notes, maxChars = 1))
        val longNotes = "- ${"更".repeat(50)}\n- 其他内容"
        assertEquals("${"更".repeat(41)}…", UpdateNotesFormatter.bannerPreview(longNotes))
    }

    @Test
    fun previewDoesNotSplitSupplementaryCharacters() {
        assertEquals("新🚀…", UpdateNotesFormatter.bannerPreview("- 新🚀功能", maxChars = 3))
    }

    @Test
    fun displayBlockFormatsListItemsAsBullets() {
        val notes = "### 更新日志\n- 新增功能\n* 优化提示\n2. 修复问题\n普通说明"
        assertEquals("• 新增功能\n• 优化提示\n• 修复问题\n• 普通说明", UpdateNotesFormatter.formatDisplayBlock(notes))
        assertEquals("• 新增功能", UpdateNotesFormatter.formatDisplayBlock("- 新增功能"))
    }

    @Test
    fun displayBlockPreservesLegacySingleLineNotes() {
        assertEquals("更新说明", UpdateNotesFormatter.formatDisplayBlock("  更新说明 \n"))
        assertEquals("更新说明", UpdateNotesFormatter.formatDisplayBlock("### 更新日志\n更新说明"))
    }
}
