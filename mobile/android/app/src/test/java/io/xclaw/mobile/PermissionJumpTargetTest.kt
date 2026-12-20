package io.xclaw.mobile

import android.app.Application
import android.content.Intent
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE, application = Application::class)
class PermissionJumpTargetTest {
    @Test
    fun validTargetsPreserveStringIdsAndDefaultChannel() {
        val group = PermissionJumpTarget(scope = "group", groupId = "12345", label = "测试群")
        assertEquals("group", group.scope)
        assertEquals("onebot", group.channel)
        assertEquals("12345", group.groupId)
        assertEquals("", group.userId)
        assertEquals("测试群", group.label)

        val friend = PermissionJumpTarget(scope = "private", userId = "98765432101234567890")
        assertEquals("private", friend.scope)
        assertEquals("onebot", friend.channel)
        assertEquals("", friend.groupId)
        assertEquals("98765432101234567890", friend.userId)
        assertEquals("", friend.label)

        val member = PermissionJumpTarget(scope = "group", groupId = "12345", userId = "67890")
        assertEquals("67890", member.userId)
    }

    @Test
    fun rejectsInvalidScopesAndChannels() {
        listOf("", "GROUP", "friend", " group ").forEach { scope ->
            assertThrows(IllegalArgumentException::class.java) {
                PermissionJumpTarget(scope = scope, groupId = "12345", userId = "67890")
            }
        }
        listOf("", "qq", "ONEBOT", " onebot ").forEach { channel ->
            assertThrows(IllegalArgumentException::class.java) {
                PermissionJumpTarget(scope = "private", channel = channel, userId = "12345")
            }
        }
    }

    @Test
    fun rejectsInvalidRequiredAndOptionalIds() {
        val invalidIds = listOf("", "1234", "0", "012345", "1234a", "-12345", "+12345",
            "12345 ", " 12345", "12345\n", "１２３４５", "123456789012345678901")
        invalidIds.forEach { id ->
            assertThrows(IllegalArgumentException::class.java) {
                PermissionJumpTarget(scope = "group", groupId = id)
            }
            assertThrows(IllegalArgumentException::class.java) {
                PermissionJumpTarget(scope = "private", userId = id)
            }
        }
        assertThrows(IllegalArgumentException::class.java) {
            PermissionJumpTarget(scope = "group", userId = "12345")
        }
        assertThrows(IllegalArgumentException::class.java) {
            PermissionJumpTarget(scope = "private", groupId = "12345")
        }
        assertThrows(IllegalArgumentException::class.java) {
            PermissionJumpTarget(scope = "group", groupId = "12345", userId = "invalid")
        }
        assertThrows(IllegalArgumentException::class.java) {
            PermissionJumpTarget(scope = "private", groupId = "invalid", userId = "12345")
        }
    }

    @Test
    fun labelsAreTrimmedAndCappedAtFortyCharacters() {
        assertEquals("好友", PermissionJumpTarget("private", userId = "12345", label = " \t好友\n ").label)
        assertEquals("", PermissionJumpTarget("group", groupId = "12345", label = " \n ").label)
        assertEquals("群".repeat(40), PermissionJumpTarget("group", groupId = "12345", label = "  ${"群".repeat(41)}  ").label)
        assertEquals("😀".repeat(40), PermissionJumpTarget("private", userId = "12345", label = "😀".repeat(41)).label)
    }

    @Test
    fun bridgeScriptSafelyRoundTripsSpecialCharacters() {
        val label = "群\"\\');<script>\u2028\u2029\n\t&好友"
        val target = PermissionJumpTarget("group", groupId = "12345", label = label)
        val script = target.toBridgeScript()
        val prefix = "window.__xclawOpenPermissionRule?.("
        assertTrue(script.startsWith(prefix))
        assertTrue(script.endsWith(")"))
        listOf("<", ">", "\u2028", "\u2029", "\n", "\t").forEach { assertFalse(script.contains(it)) }
        listOf("\\u003c", "\\u003e", "\\u2028", "\\u2029").forEach { assertTrue(script.contains(it)) }

        val payload = JSONObject(script.removePrefix(prefix).removeSuffix(")"))
        assertEquals("group", payload.getString("scope"))
        assertEquals("onebot", payload.getString("channel"))
        assertEquals("12345", payload.getString("group_id"))
        assertEquals("", payload.getString("user_id"))
        assertEquals(label, payload.getString("label"))

        val privatePayload = JSONObject(PermissionJumpTarget("private", userId = "98765432101234567890")
            .toBridgeScript().removePrefix(prefix).removeSuffix(")"))
        assertEquals("private", privatePayload.getString("scope"))
        assertEquals("", privatePayload.getString("group_id"))
        assertEquals("98765432101234567890", privatePayload.getString("user_id"))
    }

    @Test
    fun intentsRoundTripBothScopes() {
        val group = PermissionJumpTarget("group", groupId = "12345", label = " 群聊 ")
        val friend = PermissionJumpTarget("private", userId = "67890", label = "好友")
        val member = PermissionJumpTarget("group", groupId = "12345", userId = "67890")
        listOf(group, friend, member).forEach { target ->
            assertEquals(target, PermissionJumpTarget.fromIntent(target.toIntent()))
        }

        val minimal = Intent().putExtra("scope", "group").putExtra("group_id", "12345")
        assertEquals(PermissionJumpTarget("group", groupId = "12345"), PermissionJumpTarget.fromIntent(minimal))
        val rawLabel = Intent(minimal).putExtra("label", "  ${"群".repeat(41)}  ")
        assertEquals("群".repeat(40), PermissionJumpTarget.fromIntent(rawLabel)?.label)
    }

    @Test
    fun nullAndInvalidIntentsAreRejected() {
        assertNull(PermissionJumpTarget.fromIntent(null))
        assertNull(PermissionJumpTarget.fromIntent(Intent()))
        val group = PermissionJumpTarget("group", groupId = "12345").toIntent()
        val friend = PermissionJumpTarget("private", userId = "67890").toIntent()
        listOf(
            Intent(group).apply { removeExtra("scope") },
            Intent(group).apply { removeExtra("group_id") },
            Intent(friend).apply { removeExtra("user_id") },
            Intent(group).putExtra("scope", "unknown"),
            Intent(group).putExtra("channel", "qq"),
            Intent(group).putExtra("group_id", "012345"),
            Intent(friend).putExtra("user_id", "1234"),
            Intent(group).putExtra("group_id", 12345),
            Intent(friend).putExtra("label", 12345),
            Intent(friend).putExtra("channel", 12345),
        ).forEach { assertNull(PermissionJumpTarget.fromIntent(it)) }
    }
}
