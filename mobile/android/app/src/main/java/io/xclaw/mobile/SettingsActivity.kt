package io.xclaw.mobile

import android.content.Intent
import android.net.InetAddresses
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import androidx.appcompat.app.AppCompatActivity
import androidx.biometric.BiometricManager
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import io.xclaw.mobile.databinding.ActivitySettingsBinding
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class SettingsActivity : AppCompatActivity() {
    private lateinit var binding: ActivitySettingsBinding
    private val app get() = application as XclawApplication
    private val manager get() = app.bridgeManager

    private var savedConfig: MobileConfig? = null
    private var working = false
    private var diagnostic = ""
    private var testing = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (!app.unlocked) {
            startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP))
            finish()
            return
        }
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        binding = ActivitySettingsBinding.inflate(layoutInflater)
        setContentView(binding.root)
        applyLightSystemBars(binding.root)

        binding.toolbar.setNavigationIcon(R.drawable.ic_back)
        binding.toolbar.setNavigationContentDescription("返回")
        binding.toolbar.setNavigationOnClickListener { finish() }
        binding.save.setOnClickListener { save() }
        binding.testConnection.setOnClickListener { testConnection() }
        binding.logout.setOnClickListener { confirmLogout() }

        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) { app.configStore.load() }
            result.onSuccess {
                savedConfig = it
                binding.targetUrl.setText(it.targetUrl)
                binding.dashboardToken.setText(it.dashboardToken)
                binding.authKey.setText(it.tailscaleAuthKey)
                binding.hostname.setText(it.hostname)
                binding.fallbackDns.setText(it.fallbackDnsServers)
                binding.biometricLock.isChecked = it.biometricLockEnabled
            }.onFailure { toast("无法读取加密配置") }
            render(manager.state.value)
        }
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) { manager.state.collect(::render) }
        }
    }

    private fun save() {
        val previous = savedConfig ?: return
        val rawUrl = binding.targetUrl.text.toString()
        val target = if (rawUrl.isBlank()) "" else ConfigValidator.normalizeTargetUrl(rawUrl).getOrNull()
        binding.targetLayout.error = if (target == null) "请输入有效的 HTTP 或 HTTPS 地址" else null
        if (target == null) return

        val fallbackDns = binding.fallbackDns.text.toString().split(',').map(String::trim).filter(String::isNotEmpty)
        if (fallbackDns.any { !isNumericAddress(it) }) {
            binding.dnsLayout.error = "请填写逗号分隔的 IPv4 或 IPv6 地址"
            return
        }
        binding.dnsLayout.error = null

        val lockEnabled = binding.biometricLock.isChecked
        if (lockEnabled && !previous.biometricLockEnabled &&
            BiometricManager.from(this).canAuthenticate(BiometricManager.Authenticators.BIOMETRIC_WEAK) !=
            BiometricManager.BIOMETRIC_SUCCESS
        ) {
            toast("请先在系统设置中添加可用的生物识别方式")
            return
        }
        val config = MobileConfig(
            targetUrl = target,
            dashboardToken = binding.dashboardToken.text.toString().trim(),
            tailscaleAuthKey = binding.authKey.text.toString().trim(),
            hostname = ConfigValidator.sanitizeHostname(binding.hostname.text.toString()),
            biometricLockEnabled = lockEnabled,
            fallbackDnsServers = fallbackDns.joinToString(","),
        )
        withWorkingState {
            val applied = persistAndApply(config) { manager.applyConfig(config).isSuccess }
            if (applied == true) {
                toast("设置已保存")
                finish()
            } else if (applied == false) {
                val state = manager.state.value
                toast(if (state.state == "error") state.message else "设置已保存，连接更新失败")
            }
        }
    }

    private fun isNumericAddress(value: String): Boolean {
        if (Build.VERSION.SDK_INT >= 29) return InetAddresses.isNumericAddress(value)
        if (isLegacyIPv4(value)) return true
        if (':' !in value || !value.matches(Regex("[0-9A-Fa-f:.]+"))) return false
        return runCatching { java.net.URI("http://[$value]").host != null }.getOrDefault(false)
    }

    private fun isLegacyIPv4(value: String): Boolean = value.split('.').let { parts ->
        parts.size == 4 && parts.all { part ->
            part.isNotEmpty() && part.all { it in '0'..'9' } && (part.toIntOrNull() ?: -1) in 0..255
        }
    }

    private fun testConnection() {
        testing = true
        diagnostic = "正在测试…"
        render(manager.state.value)
        lifecycleScope.launch {
            diagnostic = manager.testConnection().getOrElse {
                "连接测试失败，请检查地址、网络和 Tailnet 访问权限"
            }
            testing = false
            render(manager.state.value)
        }
    }

    private fun confirmLogout() {
        MaterialAlertDialogBuilder(this)
            .setTitle("退出 Tailscale 登录")
            .setMessage("退出后将清除已保存的 Tailscale Auth Key。")
            .setNegativeButton("取消", null)
            .setPositiveButton("退出") { _, _ ->
                withWorkingState {
                    val config = savedConfig?.copy(tailscaleAuthKey = "") ?: return@withWorkingState
                    val loggedOut = persistAndApply(config) {
                        val success = manager.logout().isSuccess
                        if (success) manager.applyConfig(config)
                        success
                    } ?: return@withWorkingState
                    binding.authKey.setText("")
                    if (loggedOut) diagnostic = ""
                    toast(if (loggedOut) "已退出 Tailscale 登录" else "退出失败，请检查网络后重试")
                }
            }
            .show()
    }

    private suspend fun persistAndApply(config: MobileConfig, apply: suspend () -> Boolean): Boolean? {
        // Once a save starts, finish applying it if the activity is recreated.
        val applied = withContext(Dispatchers.IO + NonCancellable) {
            if (app.configStore.save(config).isSuccess) apply() else null
        }
        if (applied == null) toast("无法保存加密配置") else savedConfig = config
        return applied
    }

    private fun withWorkingState(action: suspend () -> Unit) {
        if (working) return
        working = true
        render(manager.state.value)
        lifecycleScope.launch {
            try {
                action()
            } finally {
                working = false
                render(manager.state.value)
            }
        }
    }

    private fun render(state: BridgeUiState) {
        binding.save.isEnabled = !working && savedConfig != null
        binding.testConnection.isEnabled = !working && !testing && state.state == "running"
        binding.logout.isEnabled = !working && savedConfig != null && state.state == "running"
        binding.diagnostics.text = buildString {
            append("Tailscale IP  ").append(state.tailscaleIp.ifEmpty { "—" })
            append("\n连接方式  ").append(state.peerSummary.ifEmpty { state.message.ifEmpty { "—" } })
            if (diagnostic.isNotEmpty()) append('\n').append(diagnostic)
        }
    }
}
