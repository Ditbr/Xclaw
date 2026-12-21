package io.xclaw.mobile

import org.json.JSONArray
import org.json.JSONObject
import java.security.MessageDigest

internal fun profileStateDirectoryName(profileId: String): String {
    require(profileId.isNotBlank()) { "无效的服务器配置档 ID" }
    if (profileId == "default") return "tsnet"
    val sanitized = profileId.replace(Regex("[^A-Za-z0-9_-]"), "_").take(80)
    if (sanitized == profileId && !sanitized.startsWith("encoded-")) return "tsnet-$sanitized"
    val digest = MessageDigest.getInstance("SHA-256").digest(profileId.toByteArray(Charsets.UTF_8))
        .joinToString("") { "%02x".format(it) }
    return "tsnet-encoded-$digest"
}

internal data class ServerProfile(
    val id: String,
    val name: String,
    val targetUrl: String = "",
    val dashboardToken: String = "",
    val tailscaleAuthKey: String = "",
    val hostname: String = "xclaw-mobile",
    val fallbackDnsServers: String = "",
    val napcatUrl: String = "",
    val napcatToken: String = "",
) {
    override fun toString() = "ServerProfile(id=$id)"

    fun applyTo(config: MobileConfig) = config.copy(
        profileId = id, profileName = name, targetUrl = targetUrl, dashboardToken = dashboardToken,
        tailscaleAuthKey = tailscaleAuthKey, hostname = hostname, fallbackDnsServers = fallbackDnsServers,
        napcatUrl = napcatUrl, napcatToken = napcatToken,
    )
}

internal data class ProfileStoreData(val activeProfileId: String, val profiles: List<ServerProfile>) {
    init {
        require(profiles.isNotEmpty() && profiles.any { it.id == activeProfileId })
        require(profiles.map { it.id }.distinct().size == profiles.size)
        require(profiles.all { it.id.isNotBlank() && it.name.isNotBlank() })
    }

    val active get() = profiles.first { it.id == activeProfileId }

    fun switch(id: String) = copy(activeProfileId = id)
    fun add(profile: ServerProfile) = copy(profiles = profiles + profile)
    fun replace(profile: ServerProfile): ProfileStoreData {
        require(profiles.any { it.id == profile.id })
        return copy(profiles = profiles.map { if (it.id == profile.id) profile else it })
    }
    fun delete(id: String): ProfileStoreData {
        require(profiles.size > 1) { "至少保留一个服务器配置档" }
        require(profiles.any { it.id == id })
        val remaining = profiles.filterNot { it.id == id }
        return ProfileStoreData(if (activeProfileId == id) remaining.first().id else activeProfileId, remaining)
    }

    fun encode(): String = JSONObject().put("activeProfileId", activeProfileId)
        .put("profiles", JSONArray().apply {
            profiles.forEach { p ->
                put(JSONObject().put("id", p.id).put("name", p.name)
                    .put("targetUrl", p.targetUrl).put("dashboardToken", p.dashboardToken)
                    .put("tailscaleAuthKey", p.tailscaleAuthKey).put("hostname", p.hostname)
                    .put("fallbackDnsServers", p.fallbackDnsServers).put("napcatUrl", p.napcatUrl)
                    .put("napcatToken", p.napcatToken))
            }
        }).toString()

    companion object {
        fun decode(raw: String): ProfileStoreData {
            val json = JSONObject(raw)
            val array = json.getJSONArray("profiles")
            return ProfileStoreData(json.getString("activeProfileId"), List(array.length()) { i ->
                val p = array.getJSONObject(i)
                ServerProfile(p.getString("id"), p.getString("name"), p.optString("targetUrl"),
                    p.optString("dashboardToken"), p.optString("tailscaleAuthKey"),
                    p.optString("hostname", "xclaw-mobile"), p.optString("fallbackDnsServers"),
                    p.optString("napcatUrl"), p.optString("napcatToken"))
            })
        }
    }
}

internal fun MobileConfig.toProfile() = ServerProfile(
    profileId, profileName, targetUrl, dashboardToken, tailscaleAuthKey, hostname,
    fallbackDnsServers, napcatUrl, napcatToken,
)
