package io.xclaw.mobile

import android.content.Intent
import android.net.InetAddresses
import android.os.Build
import android.os.Bundle
import android.text.format.Formatter
import android.view.WindowManager
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.biometric.BiometricManager
import androidx.core.view.doOnLayout
import androidx.core.view.isVisible
import androidx.core.widget.doAfterTextChanged
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.withResumed
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import io.xclaw.mobile.databinding.ActivitySettingsBinding
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.launch
import kotlinx.coroutines.runInterruptible
import kotlinx.coroutines.withContext
import java.io.File

class SettingsActivity : AppCompatActivity() {
    private lateinit var binding: ActivitySettingsBinding
    private val app get() = application as XclawApplication
    private val manager get() = app.bridgeManager

    private var savedConfig: MobileConfig? = null
    private var working = false
    private var diagnostic = ""
    private var testing = false
    private var napcatDiagnostic = ""
    private var testingNapcat = false
    private var availableUpdate: UpdateCheckResult? = null
    private var downloadedApk: File? = null
    private var updating = false
    private val installPermission = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        if (packageManager.canRequestPackageInstalls()) installDownloadedApk()
    }
    private val napCatLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        if (result.resultCode == RESULT_OK) {
            setResult(RESULT_OK, result.data)
            finish()
        }
    }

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
        binding.testNapcat.setOnClickListener { testNapCat() }
        binding.openNapcat.setOnClickListener { napCatLauncher.launch(Intent(this, NapCatActivity::class.java)) }
        binding.napcatUrl.doAfterTextChanged { render(manager.state.value) }
        binding.napcatToken.doAfterTextChanged { render(manager.state.value) }
        binding.logout.setOnClickListener { confirmLogout() }
        binding.currentVersion.text = "当前版本：v${BuildConfig.VERSION_NAME} (build ${BuildConfig.VERSION_CODE})"
        binding.updateStatus.doAfterTextChanged { binding.updateStatus.isVisible = !it.isNullOrEmpty() }
        binding.checkUpdate.setOnClickListener { checkUpdate() }
        binding.downloadUpdate.setOnClickListener {
            if (downloadedApk != null) installDownloadedApk() else downloadUpdate()
        }
        if (savedInstanceState?.getBoolean(STATE_VERIFIED_APK) == true) {
            downloadedApk = AppUpdater.cachedApk(this).takeIf { it.isFile }
            if (downloadedApk != null) binding.updateStatus.text = "安装包已通过校验"
        }
        val openUpdate = intent.getBooleanExtra(EXTRA_OPEN_UPDATE, false)

        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) { app.configStore.load() }
            result.onSuccess {
                savedConfig = it
                binding.targetUrl.setText(it.targetUrl)
                binding.dashboardToken.setText(it.dashboardToken)
                binding.authKey.setText(it.tailscaleAuthKey)
                binding.hostname.setText(it.hostname)
                binding.fallbackDns.setText(it.fallbackDnsServers)
                binding.napcatUrl.setText(it.napcatUrl)
                binding.napcatToken.setText(it.napcatToken)
                binding.biometricLock.isChecked = it.biometricLockEnabled
                binding.updateSource.setText(it.updateSource)
                binding.updateSource.doAfterTextChanged {
                    binding.updateSourceLayout.error = null
                    binding.updateStatus.text = ""
                    availableUpdate = null
                    downloadedApk = null
                    renderUpdate()
                }
                if (openUpdate) {
                    availableUpdate = app.startupUpdate.value?.takeIf { update -> update.source == it.updateSource }?.result
                }
            }.onFailure { toast("无法读取加密配置") }
            render(manager.state.value)
            if (openUpdate && savedInstanceState == null) {
                binding.settingsScroll.doOnLayout { binding.settingsScroll.smoothScrollTo(0, binding.updateCard.top) }
            }
        }
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) { manager.state.collect(::render) }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putBoolean(STATE_VERIFIED_APK, downloadedApk != null)
    }

    private fun save() {
        val previous = savedConfig ?: return
        val rawUrl = binding.targetUrl.text.toString()
        val target = if (rawUrl.isBlank()) "" else ConfigValidator.normalizeTargetUrl(rawUrl).getOrNull()
        binding.targetLayout.error = if (target == null) "请输入有效的 HTTP 或 HTTPS 地址" else null
        if (target == null) return

        val rawNapcat = binding.napcatUrl.text.toString()
        val napcat = if (rawNapcat.isBlank()) "" else ConfigValidator.normalizeNapCatUrl(rawNapcat).getOrNull()
        binding.napcatLayout.error = if (napcat == null) "请输入有效的 HTTP 或 HTTPS 地址" else null
        if (napcat == null) return

        val fallbackDns = binding.fallbackDns.text.toString().split(',').map(String::trim).filter(String::isNotEmpty)
        if (fallbackDns.any { !isNumericAddress(it) }) {
            binding.dnsLayout.error = "请填写逗号分隔的 IPv4 或 IPv6 地址"
            return
        }
        binding.dnsLayout.error = null
        val updateSource = validatedUpdateSource() ?: return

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
            napcatUrl = napcat,
            napcatToken = binding.napcatToken.text.toString().trim(),
            updateSource = updateSource,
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

    private fun validatedUpdateSource(): String? {
        val source = binding.updateSource.text.toString().trim()
        val error = AppUpdater.resolveManifestUrl(source, BuildConfig.DEFAULT_UPDATE_MANIFEST_URL).exceptionOrNull()
        binding.updateSourceLayout.error = error?.message
        return source.takeIf { error == null }
    }

    private fun checkUpdate() {
        val source = validatedUpdateSource() ?: return
        availableUpdate = null
        downloadedApk = null
        withUpdateState("正在检查更新…") {
            runInterruptible(Dispatchers.IO) {
                AppUpdater.checkForUpdate(source, BuildConfig.VERSION_CODE, manager, refresh = true)
            }
                .onSuccess {
                    availableUpdate = it
                    binding.updateStatus.text = if (it == null) "已是最新版本" else ""
                }
                .onFailure { binding.updateStatus.text = it.message }
        }
    }

    private fun downloadUpdate() {
        val update = availableUpdate ?: return
        val source = validatedUpdateSource() ?: return
        withUpdateState("正在下载 0%…") {
            runInterruptible(Dispatchers.IO) {
                AppUpdater.downloadAndVerifyApk(applicationContext, update, source, manager) { percent ->
                    lifecycleScope.launch {
                        if (updating) {
                            binding.updateStatus.text = if (percent == 100) "正在校验安装包…" else "正在下载 $percent%…"
                        }
                    }
                }
            }.onSuccess {
                downloadedApk = it
                binding.updateStatus.text = "安装包已通过校验"
                lifecycle.withResumed { installDownloadedApk() }
            }.onFailure { binding.updateStatus.text = it.message }
        }
    }

    private fun installDownloadedApk() {
        val apk = downloadedApk ?: return
        if (!apk.isFile) {
            downloadedApk = null
            binding.updateStatus.text = "安装包缓存已清除，请重新下载"
            renderUpdate()
            return
        }
        AppUpdater.installApk(this, apk) { installPermission.launch(it) }
    }

    private fun withUpdateState(status: String, action: suspend () -> Unit) {
        if (updating || working) return
        updating = true
        binding.updateStatus.text = status
        render(manager.state.value)
        lifecycleScope.launch {
            try {
                action()
            } finally {
                updating = false
                render(manager.state.value)
            }
        }
    }

    private fun renderUpdate() {
        val canUpdate = savedConfig != null && !working && !updating
        binding.updateSource.isEnabled = !updating && !working
        binding.checkUpdate.isEnabled = canUpdate
        binding.downloadUpdate.isEnabled = canUpdate
        binding.downloadUpdate.isVisible = availableUpdate != null || downloadedApk != null
        binding.downloadUpdate.text = if (downloadedApk == null) "下载并安装" else "安装已校验的更新"
        binding.updateDetails.isVisible = availableUpdate != null
        binding.updateChangelogBox.isVisible = availableUpdate != null
        binding.updateDetails.text = availableUpdate?.let { (manifest, channel) ->
            val size = Formatter.formatFileSize(this, manifest.sizeBytes)
            "新版本 v${manifest.versionName} (build ${manifest.versionCode}) · $size\n${channel.label}"
        }
        binding.updateChangelog.text = availableUpdate?.let {
            UpdateNotesFormatter.formatDisplayBlock(it.manifest.notes)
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

    private fun testNapCat() {
        val revision = manager.state.value.napcatRevision
        testingNapcat = true
        napcatDiagnostic = "正在测试…"
        render(manager.state.value)
        lifecycleScope.launch {
            val result = manager.testNapCatConnection()
            val state = manager.state.value
            napcatDiagnostic = if (state.napcatRevision != revision) "" else result.getOrElse {
                "连接测试失败，请检查地址、网络和 Tailnet 访问权限"
            }
            testingNapcat = false
            render(state)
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
        if (applied == null) {
            toast("无法保存加密配置")
        } else {
            if (savedConfig?.napcatUrl != config.napcatUrl) napcatDiagnostic = ""
            if (savedConfig?.updateSource != config.updateSource) app.dismissStartupUpdate()
            savedConfig = config
        }
        return applied
    }

    private fun withWorkingState(action: suspend () -> Unit) {
        if (working || updating) return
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
        binding.save.isEnabled = !working && !updating && savedConfig != null
        binding.testConnection.isEnabled = !working && !testing && state.state == "running"
        val napcatUrl = binding.napcatUrl.text.toString().trim()
        val napcatSaved = napcatUrl.isNotEmpty() && napcatUrl == savedConfig?.napcatUrl
        val napcatReady = napcatSaved && state.napcatConfigured &&
            state.state == "running" && state.napcatProxyOrigin.isNotEmpty()
        binding.testNapcat.isVisible = napcatUrl.isNotEmpty()
        binding.testNapcat.isEnabled = !working && !testingNapcat && napcatReady
        binding.openNapcat.isVisible = napcatReady &&
            binding.napcatToken.text.toString().trim() == savedConfig?.napcatToken
        binding.openNapcat.isEnabled = binding.openNapcat.isVisible && !working
        binding.logout.isEnabled = !working && !updating && savedConfig != null && state.state == "running"
        binding.diagnostics.text = buildString {
            append("Tailscale IP  ").append(state.tailscaleIp.ifEmpty { "—" })
            append("\n连接方式  ").append(state.peerSummary.ifEmpty { state.message.ifEmpty { "—" } })
            if (diagnostic.isNotEmpty()) append('\n').append(diagnostic)
            if (napcatSaved && napcatDiagnostic.isNotEmpty()) append("\nNapCat  ").append(napcatDiagnostic)
        }
        renderUpdate()
    }

    companion object {
        internal const val EXTRA_OPEN_UPDATE = "open_update"
        private const val STATE_VERIFIED_APK = "verified_update_apk"
    }
}
