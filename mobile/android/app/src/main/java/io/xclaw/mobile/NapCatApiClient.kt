package io.xclaw.mobile

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.net.URLEncoder
import java.security.MessageDigest
import java.util.concurrent.CancellationException

internal interface NapCatTransport {
    fun napCatApiRequest(method: String, apiPath: String, bearerToken: String, bodyJSON: String): String
    fun startNapCatLogStream(bearerToken: String, listener: NapCatLogListener)
    fun stopNapCatLogStream()
}

internal interface NapCatLogListener {
    fun onLogLine(line: String)
    fun onClosed(reason: String)
}

internal open class NapCatApiException(message: String) : Exception(message)
internal class NapCatUnauthorizedException : NapCatApiException("NapCat 鉴权已过期")
internal class NapCatTwoFactorRequiredException : NapCatApiException("请输入 6 位动态验证码")
internal class NapCatLoginRejectedException(message: String) : NapCatApiException(message)

internal sealed interface NapCatAuthentication {
    class Authenticated(val credential: String) : NapCatAuthentication
    data object RequiresTwoFactor : NapCatAuthentication
}

internal data class NapCatLoginStatus(
    val isLogin: Boolean,
    val isOffline: Boolean,
    val loginPhase: String,
    val qrLoginAccepted: Boolean,
    val coreReady: Boolean,
    val qrcodeUrl: String,
    val loginError: String,
)

internal data class NapCatAccountInfo(val uin: String, val nick: String, val online: Boolean, val avatarUrl: String)
internal data class NapCatQuickAccount(val uin: String, val nick: String)
internal data class NapCatQrRefresh(val qrcodeUrl: String, val restarting: Boolean)
internal class NapCatAuthorized<T>(val credential: String, val value: T)

internal class NapCatApiClient(private val transport: NapCatTransport) {
    fun hashToken(token: String): String {
        val hex = "0123456789abcdef"
        val digest = MessageDigest.getInstance("SHA-256").digest("$token.napcat".toByteArray(Charsets.UTF_8))
        return buildString(digest.size * 2) {
            for (byte in digest) {
                val value = byte.toInt() and 0xff
                append(hex[value ushr 4])
                append(hex[value and 0xf])
            }
        }
    }

    fun login(token: String, totpCode: String = ""): NapCatAuthentication = loginWithHash(hashToken(token), totpCode)

    fun loginWithHash(hash: String, totpCode: String = ""): NapCatAuthentication {
        val body = JSONObject().put("hash", hash).put("totpCode", totpCode)
        val data = try {
            request("POST", "/api/auth/login", body = body, secrets = listOf(hash, totpCode)).asObject()
        } catch (error: NapCatResponseFailure) {
            throw NapCatLoginRejectedException(error.message.orEmpty())
        }
        if (data.optBoolean("require2FA")) return NapCatAuthentication.RequiresTwoFactor
        return NapCatAuthentication.Authenticated(data.text("Credential").ifBlank {
            throw NapCatApiException("NapCat 未返回登录凭证")
        })
    }

    fun <T> withFreshCredential(
        credential: String,
        reauthenticate: () -> NapCatAuthentication,
        operation: (String) -> T,
    ): NapCatAuthorized<T> {
        try {
            return NapCatAuthorized(credential, operation(credential))
        } catch (_: NapCatUnauthorizedException) {
            val renewed = when (val result = reauthenticate()) {
                is NapCatAuthentication.Authenticated -> result.credential
                NapCatAuthentication.RequiresTwoFactor -> throw NapCatTwoFactorRequiredException()
            }
            return NapCatAuthorized(renewed, operation(renewed))
        }
    }

    fun checkLoginStatus(credential: String): NapCatLoginStatus = qq("CheckLoginStatus", credential).asObject().let {
        NapCatLoginStatus(
            isLogin = it.optBoolean("isLogin"),
            isOffline = it.optBoolean("isOffline"),
            loginPhase = it.text("loginPhase"),
            qrLoginAccepted = it.optBoolean("qrLoginAccepted"),
            coreReady = it.optBoolean("coreReady"),
            qrcodeUrl = it.text("qrcodeurl"),
            loginError = it.text("loginError"),
        )
    }

    fun getLoginInfo(credential: String): NapCatAccountInfo = qq("GetQQLoginInfo", credential).asObject().let {
        NapCatAccountInfo(it.text("uin"), it.nickname(), it.optBoolean("online"), it.text("avatarUrl"))
    }

    fun getQrCode(credential: String): String = qq("GetQQLoginQrcode", credential).asObject().text("qrcode")

    fun refreshQrCode(credential: String): NapCatQrRefresh = qq("RefreshQRcode", credential).asObject().let {
        NapCatQrRefresh(it.text("qrcodeurl"), it.optBoolean("restarting"))
    }

    fun getQuickLoginList(credential: String): List<NapCatQuickAccount> {
        val modern = try {
            qq("GetQuickLoginListNew", credential) as? JSONArray
        } catch (error: NapCatUnauthorizedException) {
            throw error
        } catch (error: CancellationException) {
            throw error
        } catch (_: Exception) {
            null
        }
        if (modern != null && (0 until modern.length()).all { modern.optJSONObject(it) != null }) {
            return (0 until modern.length()).mapNotNull { index ->
                val entry = modern.getJSONObject(index)
                entry.text("uin").takeIf(String::isNotBlank)?.let { NapCatQuickAccount(it, entry.nickname()) }
            }
        }
        return qq("GetQuickLoginList", credential).strings()
            .filter(String::isNotBlank).map { NapCatQuickAccount(it, "") }
    }

    fun requestQuickLogin(credential: String, uin: String) {
        qq("SetQuickLogin", credential, JSONObject().put("uin", uin))
    }

    fun getAutoLoginUin(credential: String): String = when (val value = qq("GetQuickLoginQQ", credential)) {
        is JSONObject -> value.text("uin")
        is String -> value
        is Number -> value.toString()
        else -> ""
    }

    fun setAutoLoginUin(credential: String, uin: String) {
        qq("SetQuickLoginQQ", credential, JSONObject().put("uin", uin))
    }

    fun getLogList(credential: String): List<String> =
        request("GET", "/api/Log/GetLogList", credential).strings().filter(::validLogId).sortedDescending()

    fun getLogContent(credential: String, id: String): String {
        if (!validLogId(id)) throw NapCatApiException("日志 ID 不合法")
        val encoded = URLEncoder.encode(id, Charsets.UTF_8.name()).replace("+", "%20")
        return request("GET", "/api/Log/GetLog?id=$encoded", credential) as? String
            ?: throw NapCatApiException("NapCat 日志格式无效")
    }

    private fun validLogId(id: String): Boolean =
        id.isNotBlank() && ".." !in id && '/' !in id && '\\' !in id && id.none(Char::isISOControl)

    private fun qq(path: String, credential: String, body: JSONObject = JSONObject()): Any? =
        request("POST", "/api/QQLogin/$path", credential, body)

    private fun request(
        method: String,
        path: String,
        credential: String = "",
        body: JSONObject? = null,
        secrets: List<String> = emptyList(),
    ): Any? {
        val response = try {
            transport.napCatApiRequest(method, path, credential, body?.toString().orEmpty())
        } catch (error: Exception) {
            if (error.message == "NapCat 请求失败（HTTP 401）") throw NapCatUnauthorizedException()
            throw error
        }
        val envelope = try {
            JSONObject(response)
        } catch (_: JSONException) {
            throw NapCatApiException("NapCat 响应格式无效")
        }
        val code = envelope.optInt("code", Int.MIN_VALUE)
        if (code == Int.MIN_VALUE) throw NapCatApiException("NapCat 响应缺少状态码")
        if (code != 0) {
            var message = envelope.text("message").ifBlank { "NapCat 操作失败" }
            if (message.contains("Unauthorized", ignoreCase = true)) throw NapCatUnauthorizedException()
            for (secret in secrets + credential) {
                if (secret.isNotEmpty()) message = message.replace(secret, "***")
            }
            throw NapCatResponseFailure(message)
        }
        return envelope.opt("data").takeUnless { it == JSONObject.NULL }
    }

    private fun Any?.asObject(): JSONObject = this as? JSONObject
        ?: throw NapCatApiException("NapCat 响应数据格式无效")

    private fun Any?.strings(): List<String> {
        val array = this as? JSONArray ?: throw NapCatApiException("NapCat 响应列表格式无效")
        return (0 until array.length()).mapNotNull { array.opt(it) as? String }
    }

    private fun JSONObject.text(key: String): String = when (val value = opt(key)) {
        is String -> value
        is Number -> value.toString()
        else -> ""
    }

    private fun JSONObject.nickname(): String =
        text("nick").ifBlank { text("nickName").ifBlank { text("nickname") } }

    private class NapCatResponseFailure(message: String) : NapCatApiException(message)
}
