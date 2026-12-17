package io.xclaw.mobile

import com.google.zxing.BinaryBitmap
import com.google.zxing.RGBLuminanceSource
import com.google.zxing.common.HybridBinarizer
import com.google.zxing.qrcode.QRCodeReader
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
