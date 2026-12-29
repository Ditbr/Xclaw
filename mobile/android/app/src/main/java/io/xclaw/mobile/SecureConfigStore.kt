package io.xclaw.mobile

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import java.io.IOException

internal data class MobileConfig(
    val targetUrl: String = "",
    val dashboardToken: String = "",
    val tailscaleAuthKey: String = "",
    val hostname: String = "xclaw-mobile",
    val biometricLockEnabled: Boolean = false,
    val fallbackDnsServers: String = "",
    val napcatUrl: String = "",
    val napcatToken: String = "",
    val updateSource: String = "",
    val profileId: String = "default",
    val profileName: String = "默认服务器",
    val biometricRelockTimeoutMs: Long = 60_000L,
    val screenSecurityEnabled: Boolean = true,
    val themeMode: String = "system",
    val dashboardSkin: String = "signal",
    val diagnosticAlertsEnabled: Boolean = false,
    val diagnosticAlertIntervalMinutes: Int = 30,
) {
    override fun toString() = "MobileConfig(profileId=$profileId)"
}

@Suppress("DEPRECATION")
internal class SecureConfigStore(private val openPreferences: () -> SharedPreferences) {
    constructor(context: Context) : this({
        val masterKey = MasterKey.Builder(context).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build()
        EncryptedSharedPreferences.create(
            context, "xclaw_config", masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    })

    private val preferences by lazy(openPreferences)

    private fun readProfiles(): ProfileStoreData {
        preferences.getString("profiles", null)?.let { return ProfileStoreData.decode(it) }
        val profile = ServerProfile(
            id = "default", name = "默认服务器",
            targetUrl = preferences.getString("targetUrl", "").orEmpty(),
            dashboardToken = preferences.getString("dashboardToken", "").orEmpty(),
            tailscaleAuthKey = preferences.getString("tailscaleAuthKey", "").orEmpty(),
            hostname = preferences.getString("hostname", null) ?: "xclaw-mobile",
            fallbackDnsServers = preferences.getString("fallbackDnsServers", "").orEmpty(),
            napcatUrl = preferences.getString("napcatUrl", "").orEmpty(),
            napcatToken = preferences.getString("napcatToken", "").orEmpty(),
        )
        val data = ProfileStoreData(profile.id, listOf(profile))
        val editor = preferences.edit().putString("profiles", data.encode())
        listOf("targetUrl", "dashboardToken", "tailscaleAuthKey", "hostname", "fallbackDnsServers",
            "napcatUrl", "napcatToken").forEach { editor.remove(it) }
        editor.commitOrThrow()
        return data
    }

    fun loadProfiles(): Result<ProfileStoreData> = locked { readProfiles() }
    fun saveProfiles(data: ProfileStoreData): Result<Unit> = locked { writeProfiles(data) }
    fun switchProfile(id: String): Result<Unit> = locked { writeProfiles(readProfiles().switch(id)) }
    fun addProfile(profile: ServerProfile): Result<Unit> = locked { writeProfiles(readProfiles().add(profile)) }
    fun deleteProfile(id: String): Result<Unit> = locked { writeProfiles(readProfiles().delete(id)) }

    private fun writeProfiles(data: ProfileStoreData) {
        preferences.edit().putString("profiles", data.encode()).commitOrThrow()
    }

    fun load(): Result<MobileConfig> = locked { readConfig() }

    private fun readConfig(): MobileConfig =
        readProfiles().active.applyTo(MobileConfig(
            biometricLockEnabled = preferences.getBoolean("biometricLockEnabled", false),
            updateSource = preferences.getString("updateSource", "").orEmpty(),
            biometricRelockTimeoutMs = preferences.getLong("biometricRelockTimeoutMs", 60_000L),
            screenSecurityEnabled = preferences.getBoolean("screenSecurityEnabled", true),
            themeMode = preferences.getString("themeMode", "system") ?: "system",
            dashboardSkin = ThemeController.normalizeSkin(preferences.getString("dashboardSkin", "signal").orEmpty()),
            diagnosticAlertsEnabled = preferences.getBoolean("diagnosticAlertsEnabled", false),
            diagnosticAlertIntervalMinutes = preferences.getInt("diagnosticAlertIntervalMinutes", 30),
        ))

    fun save(config: MobileConfig): Result<Unit> = updateProfiles(config) { it }.map { Unit }

    // Save the current form and select the next profile in one encrypted preference transaction.
    fun updateProfiles(
        config: MobileConfig? = null,
        transform: (ProfileStoreData) -> ProfileStoreData,
    ): Result<ProfileStoreData> = locked {
        val data = readProfiles()
        val edited = if (config == null) data else {
            check(data.activeProfileId == config.profileId) { "服务器配置档已切换" }
            data.replace(config.toProfile())
        }
        val next = transform(edited)
        val editor = preferences.edit().putString("profiles", next.encode())
        if (config != null) editor
            .putAppPreferences(config)
            .putString("updateSource", config.updateSource)
        editor.commitOrThrow()
        next
    }

    // Immediate preferences are global; never write a stale connection draft or profile.
    fun savePreferences(config: MobileConfig): Result<MobileConfig> = locked {
        val current = readConfig()
        check(current.profileId == config.profileId) { "服务器配置档已切换" }
        preferences.edit().putAppPreferences(config).commitOrThrow()
        readConfig()
    }

    private fun SharedPreferences.Editor.putAppPreferences(config: MobileConfig) =
        putBoolean("biometricLockEnabled", config.biometricLockEnabled)
            .putLong("biometricRelockTimeoutMs", config.biometricRelockTimeoutMs)
            .putBoolean("screenSecurityEnabled", config.screenSecurityEnabled)
            .putString("themeMode", ThemeController.normalize(config.themeMode))
            .putString("dashboardSkin", ThemeController.normalizeSkin(config.dashboardSkin))
            .putBoolean("diagnosticAlertsEnabled", config.diagnosticAlertsEnabled)
            .putInt("diagnosticAlertIntervalMinutes", config.diagnosticAlertIntervalMinutes)

    fun saveThemeMode(mode: String): Result<Unit> = locked {
        preferences.edit().putString("themeMode", ThemeController.normalize(mode)).commitOrThrow()
    }

    fun saveDashboardSkin(skin: String): Result<Unit> = locked {
        preferences.edit().putString("dashboardSkin", ThemeController.normalizeSkin(skin)).commitOrThrow()
    }

    fun saveAppearance(themeMode: String, dashboardSkin: String): Result<Unit> = locked {
        preferences.edit()
            .putString("themeMode", ThemeController.normalize(themeMode))
            .putString("dashboardSkin", ThemeController.normalizeSkin(dashboardSkin))
            .commitOrThrow()
    }

    fun loadNapCatToken(): Result<String> = locked { readProfiles().active.napcatToken }

    fun saveNapCatToken(token: String, expectedProfileId: String? = null): Result<Unit> = locked {
        val data = readProfiles()
        check(expectedProfileId == null || data.activeProfileId == expectedProfileId)
        writeProfiles(data.replace(data.active.copy(napcatToken = token)))
    }

    private fun SharedPreferences.Editor.commitOrThrow() {
        if (!commit()) throw IOException("无法保存加密配置")
    }

    private fun <T> locked(action: () -> T): Result<T> = synchronized(lock) { runCatching(action) }

    private companion object {
        val lock = Any()
    }
}
