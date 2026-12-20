package io.xclaw.mobile

import android.content.Intent
import org.json.JSONObject

@ConsistentCopyVisibility
internal data class PermissionJumpTarget private constructor(
    val scope: String,
    val channel: String,
    val groupId: String,
    val userId: String,
    val label: String,
) {
    init {
        require(scope == "group" || scope == "private")
        require(channel == "onebot")
        require(groupId.isEmpty() || QQ_ID.matches(groupId))
        require(userId.isEmpty() || QQ_ID.matches(userId))
        require(scope != "group" || groupId.isNotEmpty())
        require(scope != "private" || userId.isNotEmpty())
    }

    fun toIntent(): Intent = Intent()
        .putExtra("scope", scope)
        .putExtra("channel", channel)
        .putExtra("group_id", groupId)
        .putExtra("user_id", userId)
        .putExtra("label", label)

    fun toBridgeScript(): String {
        val payload = JSONObject()
            .put("scope", scope)
            .put("channel", channel)
            .put("group_id", groupId)
            .put("user_id", userId)
            .put("label", label)
            .toString()
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        return "window.__xclawOpenPermissionRule?.($payload)"
    }

    companion object {
        private val QQ_ID = Regex("^[1-9][0-9]{4,19}$")

        operator fun invoke(
            scope: String,
            channel: String = "onebot",
            groupId: String = "",
            userId: String = "",
            label: String = "",
        ): PermissionJumpTarget {
            val trimmed = label.trim()
            val end = trimmed.offsetByCodePoints(0, minOf(40, trimmed.codePointCount(0, trimmed.length)))
            return PermissionJumpTarget(scope, channel, groupId, userId, trimmed.substring(0, end).trimEnd())
        }

        fun fromIntent(data: Intent?): PermissionJumpTarget? {
            if (data == null) return null
            return runCatching {
                fun extra(name: String, default: String = ""): String =
                    if (data.hasExtra(name)) requireNotNull(data.getStringExtra(name)) else default

                invoke(
                    scope = extra("scope"),
                    channel = extra("channel", "onebot"),
                    groupId = extra("group_id"),
                    userId = extra("user_id"),
                    label = extra("label"),
                )
            }.getOrNull()
        }
    }
}
