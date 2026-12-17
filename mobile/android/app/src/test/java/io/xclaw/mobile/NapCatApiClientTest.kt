package io.xclaw.mobile

import com.google.zxing.BinaryBitmap
import com.google.zxing.RGBLuminanceSource
import com.google.zxing.common.HybridBinarizer
import com.google.zxing.qrcode.QRCodeReader
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class NapCatApiClientTest {
    @Test
    fun tokenHashMatchesNapCatSha256() {
        val client = NapCatApiClient(FakeTransport())
        assertEquals(
            "a3962ceb4f67505942d9b8dba8915ff72a61ddc731d3fcae0b5eddce5f2ea5f5",
            client.hashToken("fixture-token"),
        )
    }

    @Test
    fun loginHandlesCredentialsAndTwoFactor() {
        val transport = FakeTransport(
            ok("""{"require2FA":true}"""),
            ok("""{"Credential":"test-credential","require2FA":false}"""),
        )
        val client = NapCatApiClient(transport)
        assertEquals(NapCatAuthentication.RequiresTwoFactor, client.login("fixture-token"))
        val result = client.login("fixture-token", "123456") as NapCatAuthentication.Authenticated
        assertEquals("test-credential", result.credential)
        assertEquals(listOf("", "123456"), transport.calls.map { JSONObject(it.body).getString("totpCode") })
        for (call in transport.calls) {
            assertEquals("POST", call.method)
            assertEquals("/api/auth/login", call.path)
            assertEquals("", call.credential)
            assertEquals(client.hashToken("fixture-token"), JSONObject(call.body).getString("hash"))
        }
    }

    @Test
    fun unauthorizedRetriesTheOperationWithOneFreshLogin() {
        val transport = FakeTransport(
            failure("Unauthorized"),
            ok("""{"Credential":"fresh"}"""),
            ok("""{"isLogin":true,"coreReady":true}"""),
        )
        val client = NapCatApiClient(transport)
        val result = client.withFreshCredential("expired", { client.login("fixture-token") }, client::checkLoginStatus)
        assertTrue(result.value.isLogin)
        assertEquals("fresh", result.credential)
        assertEquals(listOf("expired", "", "fresh"), transport.calls.map { it.credential })
        assertEquals(
            listOf("/api/QQLogin/CheckLoginStatus", "/api/auth/login", "/api/QQLogin/CheckLoginStatus"),
            transport.calls.map { it.path },
        )
    }

    @Test
    fun aSecondUnauthorizedResponseAndTwoFactorDoNotCauseAThirdRequestAttempt() {
        val transport = FakeTransport(
            failure("Unauthorized"),
            ok("""{"Credential":"fresh"}"""),
            failure("Unauthorized"),
            failure("Unauthorized"),
            ok("""{"require2FA":true}"""),
        )
        val client = NapCatApiClient(transport)
        assertThrows(NapCatUnauthorizedException::class.java) {
            client.withFreshCredential("expired", { client.login("fixture-token") }, client::checkLoginStatus)
        }
        assertEquals(3, transport.calls.size)
        assertThrows(NapCatTwoFactorRequiredException::class.java) {
            client.withFreshCredential("expired", { client.login("fixture-token") }, client::checkLoginStatus)
        }
        assertEquals(5, transport.calls.size)
    }

    @Test
    fun envelopeErrorsExposeTheMessageAndRedactCredentials() {
        val transport = FakeTransport(failure("token is invalid"), failure("refused fixture-credential"))
        val client = NapCatApiClient(transport)
        val authError = assertThrows(NapCatLoginRejectedException::class.java) { client.login("fixture-token") }
        assertEquals("token is invalid", authError.message)
        val operationError = assertThrows(NapCatApiException::class.java) { client.getLoginInfo("fixture-credential") }
        assertEquals("refused ***", operationError.message)
        assertThrows(NapCatApiException::class.java) { NapCatApiClient(FakeTransport("invalid JSON")).getLogList("c") }
    }

    @Test
    fun parsesStatusAccountInfoAndQrResponses() {
        val client = NapCatApiClient(FakeTransport(
            ok("""{"isLogin":false,"isOffline":true,"loginPhase":"qrcode_scanned","qrLoginAccepted":true,"coreReady":false,"qrcodeurl":"https://qr.invalid/a","loginError":"等待确认"}"""),
            ok("""{"uin":12345,"nickName":"QQ Nick","online":true,"avatarUrl":"https://avatar.invalid/a"}"""),
            ok("""{"nickname":"备用昵称"}"""),
            ok("""{"qrcode":"https://qr.invalid/a"}"""),
            ok("""{"qrcodeurl":"https://qr.invalid/b"}"""),
            ok("""{"qrcodeurl":"","restarting":true}"""),
        ))
        val status = client.checkLoginStatus("c")
        assertEquals(NapCatLoginStatus(false, true, "qrcode_scanned", true, false, "https://qr.invalid/a", "等待确认"), status)
        assertEquals(NapCatAccountInfo("12345", "QQ Nick", true, "https://avatar.invalid/a"), client.getLoginInfo("c"))
        assertEquals(NapCatAccountInfo("", "备用昵称", false, ""), client.getLoginInfo("c"))
        assertEquals("https://qr.invalid/a", client.getQrCode("c"))
        assertEquals(NapCatQrRefresh("https://qr.invalid/b", false), client.refreshQrCode("c"))
        assertEquals(NapCatQrRefresh("", true), client.refreshQrCode("c"))
    }

    @Test
    fun quickLoginListSupportsNewObjectsAndFallsBackToLegacyUins() {
        val transport = FakeTransport(
            ok("""[{"uin":"12345","nickName":"新昵称"},{"uin":67890,"nick":"昵称"}]"""),
            ok("""["12345"]"""),
            ok("""["12345","67890"]"""),
            failure("endpoint unavailable"),
            ok("""["67890"]"""),
            failure("Unauthorized"),
        )
        val client = NapCatApiClient(transport)
        assertEquals(
            listOf(NapCatQuickAccount("12345", "新昵称"), NapCatQuickAccount("67890", "昵称")),
            client.getQuickLoginList("c"),
        )
        assertEquals(listOf(NapCatQuickAccount("12345", ""), NapCatQuickAccount("67890", "")), client.getQuickLoginList("c"))
        assertEquals(listOf(NapCatQuickAccount("67890", "")), client.getQuickLoginList("c"))
        assertThrows(NapCatUnauthorizedException::class.java) { client.getQuickLoginList("expired") }
        assertEquals(
            listOf("GetQuickLoginListNew", "GetQuickLoginListNew", "GetQuickLoginList", "GetQuickLoginListNew", "GetQuickLoginList", "GetQuickLoginListNew"),
            transport.calls.map { it.path.substringAfterLast('/') },
        )
    }

    @Test
    fun quickLoginAndAutoLoginUseTheExpectedBodies() {
        val transport = FakeTransport(ok("null"), ok(""""12345""""), ok("null"), ok("null"))
        val client = NapCatApiClient(transport)
        client.requestQuickLogin("c", "12345")
        assertEquals("12345", client.getAutoLoginUin("c"))
        client.setAutoLoginUin("c", "67890")
        client.setAutoLoginUin("c", "")
        assertEquals(
            listOf("SetQuickLogin", "GetQuickLoginQQ", "SetQuickLoginQQ", "SetQuickLoginQQ"),
            transport.calls.map { it.path.substringAfterLast('/') },
        )
        assertEquals(listOf("12345", "", "67890", ""), transport.calls.map { JSONObject(it.body).optString("uin") })
        assertTrue(transport.calls.all { it.method == "POST" && it.credential == "c" })
    }

    @Test
    fun versionsAcceptStringsAndVersionFields() {
        val transport = FakeTransport(
            ok("""{"version":"4.18.42"}"""),
            ok(""""v4.18.42""""),
            ok(""""9.9.28""""),
            ok("""{"version":"9.9.29","ver":"unused"}"""),
            ok("""{"ver":"9.9.30"}"""),
            ok("null"),
        )
        val client = NapCatApiClient(transport)
        assertEquals("4.18.42", client.getNapCatVersion("c"))
        assertEquals("v4.18.42", client.getNapCatVersion("c"))
        assertEquals("9.9.28", client.getQqVersion("c"))
        assertEquals("9.9.29", client.getQqVersion("c"))
        assertEquals("9.9.30", client.getQqVersion("c"))
        assertEquals("", client.getQqVersion("c"))
        assertEquals(
            List(2) { "/api/base/GetNapCatVersion" } + List(4) { "/api/base/QQVersion" },
            transport.calls.map { it.path },
        )
        assertTrue(transport.calls.all { it.method == "GET" && it.body.isEmpty() && it.credential == "c" })
    }

    @Test
    fun contactsAcceptBothDebugEnvelopesAndKeepAtMostTwoThousandValidRows() {
        val friends = JSONArray()
            .put(JSONObject().put("nickname", "缺少 QQ 号"))
            .put(JSONObject().put("user_id", 12345678901L).put("remark", "备注").put("nickname", "昵称"))
            .put(JSONObject().put("user_id", "12345678902").put("remark", " ").put("nickname", "名字"))
        val groups = JSONArray()
            .put(JSONObject.NULL)
            .put(JSONObject("""{"group_id":"991","group_name":"测试群","member_count":42,"max_member_count":500}"""))
            .put(JSONObject("""{"group_id":992,"member_count":"12"}"""))
        repeat(2_001) { index ->
            friends.put(JSONObject().put("user_id", "friend-$index"))
            groups.put(JSONObject().put("group_id", "group-$index"))
        }
        val transport = FakeTransport(ok(friends.toString()), ok(JSONObject().put("data", groups).toString()))
        val client = NapCatApiClient(transport)
        val friendList = client.getFriendList("c")
        val groupList = client.getGroupList("c")
        assertEquals(listOf(
            NapCatContactItem("12345678901", "备注", "昵称"),
            NapCatContactItem("12345678902", "名字", ""),
        ), friendList.take(2))
        assertEquals(listOf(
            NapCatContactItem("991", "测试群", "成员 42/500"),
            NapCatContactItem("992", "992", "成员 12"),
        ), groupList.take(2))
        assertEquals(2_000, friendList.size)
        assertEquals(2_000, groupList.size)
        assertEquals("friend-1997", friendList.last().id)
        assertEquals("group-1997", groupList.last().id)
        assertEquals(listOf("get_friend_list", "get_group_list"), transport.calls.map { JSONObject(it.body).getString("action") })
        for (call in transport.calls) {
            assertEquals("POST", call.method)
            assertEquals("/api/Debug/call", call.path)
            assertEquals("c", call.credential)
            assertEquals(0, JSONObject(call.body).getJSONObject("params").length())
        }
    }

    @Test
    fun restartUsesFallbackOnlyAfterAnAuthorizedFailure() {
        val transport = FakeTransport(ok("null"), failure("unsupported route"), ok("null"))
        val client = NapCatApiClient(transport)
        client.restartNapCat("c")
        client.restartNapCat("c")
        val primary = "/api/QQLogin/RestartNapCat"
        assertEquals(listOf(primary, primary, "/api/Process/Restart"), transport.calls.map { it.path })
        assertTrue(transport.calls.all { it.method == "POST" && it.body == "{}" && it.credential == "c" })

        val expired = FakeTransport(failure("Unauthorized"), ok("null"))
        val renewedClient = NapCatApiClient(expired)
        val result = renewedClient.withFreshCredential(
            "expired", { NapCatAuthentication.Authenticated("fresh") }, renewedClient::restartNapCat,
        )
        assertEquals("fresh", result.credential)
        assertEquals(listOf(primary, primary), expired.calls.map { it.path })
        assertEquals(listOf("expired", "fresh"), expired.calls.map { it.credential })

        val denied = FakeTransport("""{"code":401,"message":"凭证已失效"}""")
        assertThrows(NapCatUnauthorizedException::class.java) { NapCatApiClient(denied).restartNapCat("expired") }
        assertEquals(listOf(primary), denied.calls.map { it.path })

        val failed = FakeTransport(failure("unavailable"), failure("refused fixture-credential"))
        val error = assertThrows(NapCatApiException::class.java) { NapCatApiClient(failed).restartNapCat("fixture-credential") }
        assertEquals("refused ***", error.message)
    }

    @Test
    fun oneBotEndpointModelsAreRedactedAndUpdatesPreserveTheFullConfig() {
        val raw = """
            {
              "network": {
                "websocketServers": [null, {"name":"forward","enable":true,"host":"::1","port":3001,"messagePostFormat":"array","heartInterval":30000,"token":"fixture-ws-token","other":{"unknown":[null,42]}}],
                "websocketClients": [{"name":"reverse","enable":true,"url":"wss://fixture.invalid/fixture-client-token","token":"fixture-client-token"}],
                "httpServers": [{"name":"http","enable":false,"host":"127.0.0.1","port":3002,"token":""}],
                "httpSseServers": [{"name":"sse","enable":true,"host":"localhost","port":"3003","token":"   "}],
                "httpClients": [{"name":"callback","enable":false,"url":"https://fixture.invalid/post"}],
                "futureAdapters": [{"token":"fixture-unknown-token","enable":true}]
              },
              "futureOption": {"list":[true,false],"text":"保留原内容"}
            }
        """.trimIndent()
        val transport = FakeTransport(ok(raw), ok("null"), failure("echo fixture-ws-token"), failure("get fixture-unknown-token"))
        val client = NapCatApiClient(transport)
        val original = client.getOb11Config("c")
        assertEquals(listOf(
            NapCatNetworkEndpoint("websocketServers", 1, "WS 服务端", "forward", "[::1]:3001", true, true, "array", 30_000),
            NapCatNetworkEndpoint("websocketClients", 0, "WS 客户端", "reverse", "wss://fixture.invalid/***", true, true, "", 0),
            NapCatNetworkEndpoint("httpServers", 0, "HTTP 服务端", "http", "127.0.0.1:3002", false, false, "", 0),
            NapCatNetworkEndpoint("httpSseServers", 0, "HTTP SSE", "sse", "localhost:3003", true, false, "", 0),
            NapCatNetworkEndpoint("httpClients", 0, "HTTP 客户端", "callback", "https://fixture.invalid/post", false, false, "", 0),
        ), original.endpoints)
        assertFalse(original.toString().contains("fixture-ws-token"))
        assertFalse(original.endpoints.toString().contains("fixture-client-token"))
        assertFalse(original.endpoints.toString().contains("fixture-ws-token"))

        val updated = client.setOb11EndpointEnabled("c", original.rawJson, "websocketServers", 1, false)
        assertFalse(updated.endpoints.first().enabled)
        assertEquals(original.endpoints.drop(1), updated.endpoints.drop(1))
        val setBody = JSONObject(transport.calls[1].body)
        assertEquals(setOf("config"), setBody.keySet())
        val sent = JSONObject(setBody.getString("config"))
        assertTrue(sent.similar(JSONObject(updated.rawJson)))
        val server = sent.getJSONObject("network").getJSONArray("websocketServers").getJSONObject(1)
        assertFalse(server.getBoolean("enable"))
        assertEquals("fixture-ws-token", server.getString("token"))
        server.put("enable", true)
        assertTrue(sent.similar(JSONObject(raw)))
        assertTrue(JSONObject(original.rawJson).similar(JSONObject(raw)))
        assertEquals(listOf(
            Call("POST", "/api/OB11Config/GetConfig", "c", "{}"),
            Call("POST", "/api/OB11Config/SetConfig", "c", transport.calls[1].body),
        ), transport.calls.toList())

        val invalid = assertThrows(NapCatApiException::class.java) {
            client.setOb11EndpointEnabled("c", raw, "websocketServers", 0, false)
        }
        assertEquals("OneBot 连接不存在", invalid.message)
        assertEquals(2, transport.calls.size)
        val setError = assertThrows(NapCatApiException::class.java) {
            client.setOb11EndpointEnabled("c", raw, "websocketServers", 1, true)
        }
        val getError = assertThrows(NapCatApiException::class.java) { client.getOb11Config("c") }
        assertEquals("NapCat 操作失败", setError.message)
        assertEquals("NapCat 操作失败", getError.message)
    }

    @Test
    fun runtimeConfigurationParsesBypassStatesAndAllowsOnlyThreeConsoleLevels() {
        val transport = FakeTransport(
            ok("""{"fileLog":true,"consoleLog":false,"fileLogLevel":"info","consoleLogLevel":"error","bypass":{"hook":true,"window":false,"module":true,"process":false,"container":true,"js":false,"unknown":true}}"""),
            ok("null"), ok("null"), ok("null"),
        )
        val client = NapCatApiClient(transport)
        val config = client.getNapCatConfig("c")
        assertEquals(NapCatRuntimeConfig(true, false, "info", "error", mapOf(
            "hook" to true, "window" to false, "module" to true,
            "process" to false, "container" to true, "js" to false,
        )), config)
        assertEquals(Call("GET", "/api/NapCatConfig/GetConfig", "c", ""), transport.calls.single())
        for (invalid in listOf("WARN", "warn", "DEBUG", " info ", "")) {
            assertThrows(NapCatApiException::class.java) { client.updateNapCatConfig("c", true, invalid) }
        }
        assertEquals(1, transport.calls.size)
        for ((index, level) in listOf("debug", "info", "error").withIndex()) {
            val fileLog = index != 1
            client.updateNapCatConfig("c", fileLog, level)
            val call = transport.calls.last()
            assertEquals("/api/NapCatConfig/SetConfig", call.path)
            assertEquals("POST", call.method)
            assertEquals("c", call.credential)
            val body = JSONObject(call.body)
            assertEquals(setOf("fileLog", "consoleLogLevel"), body.keySet())
            assertEquals(fileLog, body.getBoolean("fileLog"))
            assertEquals(level, body.getString("consoleLogLevel"))
        }
    }

    @Test
    fun logFiltersCombineSeverityAndKeywordWithoutChangingTheLines() {
        val lines = listOf(
            "\u001b[32m[2026-12-17 12:00:01] [INFO] Ready\u001b[0m",
            "12-17 12:00:02 [warn] READY after delay",
            "[NapCat] [ERROR] Ready check failed",
            "[DEBUG] Ready but mentioned INFO and [ERROR]",
            "plain ready text",
            "ERROR: unrelated",
        )
        val original = lines.toList()
        assertEquals("[2026-12-17 12:00:01] [INFO] Ready", filterNapCatLogs(lines, NapCatLogLevel.INFO, " ready "))
        assertEquals(lines[1], filterNapCatLogs(lines, NapCatLogLevel.WARN, "DELAY"))
        assertEquals(lines[2], filterNapCatLogs(lines, NapCatLogLevel.ERROR, "ready"))
        assertEquals(listOf(lines[2], lines[5]).joinToString("\n"), filterNapCatLogs(lines, NapCatLogLevel.ERROR, ""))
        assertEquals("", filterNapCatLogs(lines, NapCatLogLevel.INFO, "missing"))
        assertEquals(5, filterNapCatLogs(lines, null, "ready").lines().size)
        assertEquals(original, lines)
    }

    @Test
    fun historyTailKeepsFourHundredUnmodifiedLinesForFiltering() {
        val lines = List(405) { "INFO line $it" } + "\u001b[31m[ERROR] xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\u001b[0m"
        val tail = napCatHistoryTail(lines.joinToString("\r\n", postfix = "\r\n"))
        assertEquals(lines.takeLast(400), tail)
        val displayed = filterNapCatLogs(tail, NapCatLogLevel.ERROR, "")
        assertTrue(displayed.startsWith("[ERROR] "))
        assertTrue(displayed.endsWith("…"))
        assertEquals(1_025, displayed.length)
        assertTrue(napCatHistoryTail("").isEmpty())
        assertEquals(listOf("first", "", "third"), napCatHistoryTail("first\n\nthird"))
    }

    @Test
    fun logIdsAreValidatedAndQueryEncoded() {
        val transport = FakeTransport(
            ok("""["napcat_2026-10-02","napcat_2026-12-17","../private","dir/log"]"""),
            ok(""""latest line""""),
        )
        val client = NapCatApiClient(transport)
        assertEquals(listOf("napcat_2026-12-17", "napcat_2026-10-02"), client.getLogList("c"))
        for (id in listOf("", " ", "..", "hidden..log", "../private", "a/b", "a\\b", "/absolute", "line\nbreak")) {
            assertThrows(NapCatApiException::class.java) { client.getLogContent("c", id) }
        }
        assertEquals(1, transport.calls.size)
        assertEquals("latest line", client.getLogContent("c", "2026 年+12&17"))
        assertEquals("/api/Log/GetLog?id=2026%20%E5%B9%B4%2B12%2617", transport.calls.last().path)
        assertTrue(transport.calls.all { it.method == "GET" && it.body.isEmpty() })
    }

    @Test
    fun qrEncodingHasAWhiteQuietZoneAndDecodesToTheOriginalUrl() {
        val url = "https://qr.invalid/confirm?ticket=fixture"
        val qr = NapCatQrRenderer.encode(url)
        assertEquals(640, qr.width)
        assertEquals(640, qr.height)
        for (pixel in 0..639) {
            assertFalse(qr[pixel, 0])
            assertFalse(qr[pixel, 639])
            assertFalse(qr[0, pixel])
            assertFalse(qr[639, pixel])
        }
        val pixels = IntArray(qr.width * qr.height) { if (qr[it % qr.width, it / qr.width]) 0xff000000.toInt() else -1 }
        val image = BinaryBitmap(HybridBinarizer(RGBLuminanceSource(qr.width, qr.height, pixels)))
        assertEquals(url, QRCodeReader().decode(image).text)
    }

    private data class Call(val method: String, val path: String, val credential: String, val body: String)

    private class FakeTransport(vararg responses: String) : NapCatTransport {
        private val responseQueue = ArrayDeque(responses.toList())
        val calls = mutableListOf<Call>()

        override fun napCatApiRequest(method: String, apiPath: String, bearerToken: String, bodyJSON: String): String {
            calls += Call(method, apiPath, bearerToken, bodyJSON)
            return responseQueue.removeFirst()
        }

        override fun startNapCatLogStream(bearerToken: String, listener: NapCatLogListener) = Unit
        override fun stopNapCatLogStream() = Unit
    }

    private fun ok(data: String) = """{"code":0,"data":$data}"""
    private fun failure(message: String) = JSONObject().put("code", -1).put("message", message).toString()
}
