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
internal data class NapCatContactItem(val id: String, val name: String, val subtitle: String)
internal data class NapCatNetworkEndpoint(
    val bucket: String,
    val index: Int,
    val typeLabel: String,
    val name: String,
    val endpoint: String,
    val enabled: Boolean,
    val hasToken: Boolean,
    val messageFormat: String,
    val heartIntervalMs: Long,
)

internal data class NapCatOb11Config(val rawJson: String, val endpoints: List<NapCatNetworkEndpoint>) {
    override fun toString(): String = "NapCatOb11Config(endpointCount=${endpoints.size})"
}

internal data class NapCatRuntimeConfig(
    val fileLog: Boolean,
    val consoleLog: Boolean,
    val fileLogLevel: String,
    val consoleLogLevel: String,
    val bypass: Map<String, Boolean>,
)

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

    fun getNapCatVersion(credential: String): String =
        version(request("GET", "/api/base/GetNapCatVersion", credential))

    fun getQqVersion(credential: String): String =
        version(request("GET", "/api/base/QQVersion", credential))

    fun getFriendList(credential: String): List<NapCatContactItem> =
        contacts(credential, "get_friend_list", "user_id") { id, entry ->
            val nickname = entry.text("nickname")
            val name = entry.text("remark").ifBlank { nickname }.ifBlank { id }
            NapCatContactItem(id, name, nickname.takeUnless { it == name }.orEmpty())
        }

    fun getGroupList(credential: String): List<NapCatContactItem> =
        contacts(credential, "get_group_list", "group_id") { id, entry ->
            val count = entry.text("member_count")
            val max = entry.text("max_member_count")
            val subtitle = when {
                count.isBlank() -> ""
                max.isBlank() -> "成员 $count"
                else -> "成员 $count/$max"
            }
            NapCatContactItem(id, entry.text("group_name").ifBlank { id }, subtitle)
        }

    fun restartNapCat(credential: String) {
        try {
            qq("RestartNapCat", credential)
        } catch (error: NapCatUnauthorizedException) {
            throw error
        } catch (error: CancellationException) {
            throw error
        } catch (_: Exception) {
            request("POST", "/api/Process/Restart", credential, JSONObject())
        }
    }

    fun getOb11Config(credential: String): NapCatOb11Config {
        val data = request("POST", "/api/OB11Config/GetConfig", credential, JSONObject(), hideErrorDetail = true)
        return parseOb11Config(data.asObject())
    }

    fun setOb11EndpointEnabled(
        credential: String,
        rawConfigJson: String,
        bucket: String,
        index: Int,
        enabled: Boolean,
    ): NapCatOb11Config {
        val config = try {
            JSONObject(rawConfigJson)
        } catch (_: JSONException) {
            throw NapCatApiException("OneBot 配置格式无效")
        }
        val endpoint = config.optJSONObject("network")?.optJSONArray(bucket)?.optJSONObject(index)
        if (bucket !in networkBuckets || endpoint == null) throw NapCatApiException("OneBot 连接不存在")
        endpoint.put("enable", enabled)
        val updated = parseOb11Config(config)
        request("POST", "/api/OB11Config/SetConfig", credential,
            JSONObject().put("config", updated.rawJson), hideErrorDetail = true)
        return updated
    }

    fun getNapCatConfig(credential: String): NapCatRuntimeConfig {
        val config = request("GET", "/api/NapCatConfig/GetConfig", credential).asObject()
        val bypass = config.optJSONObject("bypass")
        return NapCatRuntimeConfig(
            fileLog = config.optBoolean("fileLog"),
            consoleLog = config.optBoolean("consoleLog"),
            fileLogLevel = config.text("fileLogLevel"),
            consoleLogLevel = config.text("consoleLogLevel"),
            bypass = listOf("hook", "window", "module", "process", "container", "js")
                .associateWith { bypass?.optBoolean(it) == true },
        )
    }

    fun updateNapCatConfig(credential: String, fileLog: Boolean, consoleLogLevel: String) {
        if (consoleLogLevel !in consoleLogLevels) throw NapCatApiException("控制台日志级别无效")
        val body = JSONObject().put("fileLog", fileLog).put("consoleLogLevel", consoleLogLevel)
        request("POST", "/api/NapCatConfig/SetConfig", credential, body)
    }

    private fun version(data: Any?): String = when (data) {
        is String -> data
        is JSONObject -> data.text("version").ifBlank { data.text("ver") }
        else -> ""
    }.trim()

    private fun contacts(
        credential: String,
        action: String,
        idKey: String,
        transform: (String, JSONObject) -> NapCatContactItem,
    ): List<NapCatContactItem> {
        val body = JSONObject().put("action", action).put("params", JSONObject())
        val data = request("POST", "/api/Debug/call", credential, body)
        val entries = (data as? JSONArray) ?: (data as? JSONObject)?.optJSONArray("data")
            ?: throw NapCatApiException("NapCat 联系人列表格式无效")
        return (0 until entries.length()).asSequence().mapNotNull { index ->
            val entry = entries.optJSONObject(index) ?: return@mapNotNull null
            val id = entry.text(idKey).ifBlank { return@mapNotNull null }
            transform(id, entry)
        }.take(2_000).toList()
    }

    private fun parseOb11Config(config: JSONObject): NapCatOb11Config {
        val network = config.optJSONObject("network") ?: throw NapCatApiException("OneBot 配置缺少 network")
        val endpoints = buildList {
            for ((bucket, label) in networkBuckets) {
                val items = network.optJSONArray(bucket) ?: continue
                for (index in 0 until items.length()) {
                    val item = items.optJSONObject(index) ?: continue
                    val token = item.text("token").takeIf(String::isNotBlank)
                    fun display(value: String): String = token?.let { value.replace(it, "***") } ?: value
                    val address = item.text("url").ifBlank {
                        val host = item.text("host")
                        val port = item.text("port")
                        when {
                            host.isBlank() -> port
                            port.isBlank() -> host
                            ':' in host && !host.startsWith("[") -> "[$host]:$port"
                            else -> "$host:$port"
                        }
                    }
                    add(NapCatNetworkEndpoint(
                        bucket, index, label, display(item.text("name")), display(address),
                        item.optBoolean("enable"), token != null,
                        display(item.text("messagePostFormat")), item.optLong("heartInterval"),
                    ))
                }
            }
        }
        return NapCatOb11Config(config.toString(), endpoints)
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
        hideErrorDetail: Boolean = false,
    ): Any? {
        val response = try {
            transport.napCatApiRequest(method, path, credential, body?.toString().orEmpty())
        } catch (error: CancellationException) {
            throw error
        } catch (error: NapCatUnauthorizedException) {
            throw error
        } catch (error: Exception) {
            if (error.message == "NapCat 请求失败（HTTP 401）") throw NapCatUnauthorizedException()
            if (hideErrorDetail) throw NapCatApiException("无法访问 NapCat 配置")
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
            if (code == 401 || message.contains("Unauthorized", ignoreCase = true)) throw NapCatUnauthorizedException()
            if (hideErrorDetail) throw NapCatResponseFailure("NapCat 操作失败")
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

    companion object {
        val consoleLogLevels = listOf("debug", "info", "error")
        private val networkBuckets = mapOf(
            "websocketServers" to "WS 服务端",
            "websocketClients" to "WS 客户端",
            "httpServers" to "HTTP 服务端",
            "httpSseServers" to "HTTP SSE",
            "httpClients" to "HTTP 客户端",
        )
    }
}
