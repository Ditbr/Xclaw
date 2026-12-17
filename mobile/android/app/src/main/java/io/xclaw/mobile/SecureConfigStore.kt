package io.xclaw.mobile

import android.content.Context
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
)

@Suppress("DEPRECATION")
internal class SecureConfigStore(private val context: Context) {
    private val preferences by lazy {
        val masterKey = MasterKey.Builder(context)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()
        EncryptedSharedPreferences.create(
            context,
            "xclaw_config",
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    }

    fun load(): Result<MobileConfig> = runCatching {
        MobileConfig(
            targetUrl = preferences.getString("targetUrl", "").orEmpty(),
            dashboardToken = preferences.getString("dashboardToken", "").orEmpty(),
            tailscaleAuthKey = preferences.getString("tailscaleAuthKey", "").orEmpty(),
            hostname = preferences.getString("hostname", null) ?: "xclaw-mobile",
            biometricLockEnabled = preferences.getBoolean("biometricLockEnabled", false),
            fallbackDnsServers = preferences.getString("fallbackDnsServers", "").orEmpty(),
            napcatUrl = preferences.getString("napcatUrl", "").orEmpty(),
            napcatToken = preferences.getString("napcatToken", "").orEmpty(),
            updateSource = preferences.getString("updateSource", "").orEmpty(),
        )
    }

    fun save(config: MobileConfig): Result<Unit> = runCatching {
        if (!preferences.edit()
                .putString("targetUrl", config.targetUrl)
                .putString("dashboardToken", config.dashboardToken)
                .putString("tailscaleAuthKey", config.tailscaleAuthKey)
                .putString("hostname", config.hostname)
                .putBoolean("biometricLockEnabled", config.biometricLockEnabled)
                .putString("fallbackDnsServers", config.fallbackDnsServers)
                .putString("napcatUrl", config.napcatUrl)
                .putString("napcatToken", config.napcatToken)
                .putString("updateSource", config.updateSource)
                .commit()
        ) throw IOException("无法保存加密配置")
    }

    fun loadNapCatToken(): Result<String> = runCatching {
        preferences.getString("napcatToken", "").orEmpty()
    }

    fun saveNapCatToken(token: String): Result<Unit> = runCatching {
        if (!preferences.edit().putString("napcatToken", token).commit()) {
            throw IOException("无法保存 NapCat Token")
        }
    }
}
