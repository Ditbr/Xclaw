package io.xclaw.mobile

import android.Manifest
import android.content.Intent
import android.widget.EditText
import android.text.InputType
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
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.withResumed
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import io.xclaw.mobile.databinding.ActivitySettingsBinding
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.launch
import kotlinx.coroutines.runInterruptible
import kotlinx.coroutines.withContext
import java.io.File
import java.util.UUID
import io.xclaw.mobile.databinding.DialogUpdateChangelogBinding

internal class SettingsThemeDraft : ViewModel() {
    var config: MobileConfig? = null
}

class SettingsActivity : AppCompatActivity() {
    private lateinit var binding: ActivitySettingsBinding
    private val app get() = application as XclawApplication
    private val manager get() = app.bridgeManager

    private var savedConfig: MobileConfig? = null
    private val themeDraft by lazy { ViewModelProvider(this)[SettingsThemeDraft::class.java] }
    private var working = false
    private var diagnostic = ""
    private var testing = false
    private var napcatDiagnostic = ""
    private var testingNapcat = false
    private var availableUpdate: UpdateCheckResult? = null
    private var downloadedApk: File? = null
    private var updating = false
    private var checkingDiagnostics = false
    private var profiles: ProfileStoreData? = null
    private var relockTimeout = 60_000L
    private var themeMode = "system"
    private var alertInterval = 30
    private val relockOptions = listOf(0L, 60_000L, 300_000L, -1L)
    private val relockLabels = listOf("立即", "1 分钟", "5 分钟", "仅冷启动")
    private val themeLabels = listOf("跟随系统", "浅色", "深色")
    private val alertIntervals = listOf(15, 30, 60)
    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) {}

    private val installPermission = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        if (packageManager.canRequestPackageInstalls()) installDownloadedApk()
    }
    private val napCatLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        if (result.resultCode == RESULT_OK) {
            setResult(RESULT_OK, result.data)
            finish()
        } else {
            refreshSavedNapCatToken()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (redirectIfLocked()) return
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        binding = ActivitySettingsBinding.inflate(layoutInflater)
        setContentView(binding.root)
        applySystemBars(binding.root)

        binding.toolbar.setNavigationIcon(R.drawable.ic_back)
        binding.toolbar.setNavigationContentDescription("返回")
        binding.toolbar.setNavigationOnClickListener { finish() }
        binding.save.setOnClickListener { save() }
        binding.profileSelector.setOnClickListener { chooseProfile() }
        binding.profileNew.setOnClickListener { nameProfile(true) }
        binding.profileRename.setOnClickListener { nameProfile(false) }
        binding.profileDelete.setOnClickListener { confirmDeleteProfile() }
        binding.biometricLock.setOnCheckedChangeListener { _, _ -> renderPreferences() }
        binding.relockTimeout.setOnClickListener {
            chooseOption("切后台自动重锁", relockLabels, relockOptions.indexOf(relockTimeout)) {
                relockTimeout = relockOptions[it]
                renderPreferences()
            }
        }
        binding.themeMode.setOnClickListener {
            chooseOption("外观主题", themeLabels, ThemeController.modes.indexOf(themeMode)) {
                val mode = ThemeController.modes[it]
                if (mode != themeMode) changeTheme(mode)
            }
        }
        binding.diagnosticAlerts.setOnCheckedChangeListener { _, enabled ->
            renderPreferences()
            if (enabled && Build.VERSION.SDK_INT >= 33 && !canPostNotifications() && savedConfig != null) {
                notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
        binding.alertInterval.setOnClickListener {
            chooseOption("告警检测间隔", alertIntervals.map { "$it 分钟" }, alertIntervals.indexOf(alertInterval)) {
                alertInterval = alertIntervals[it]
                renderPreferences()
            }
        }
        binding.checkDiagnostics.setOnClickListener { checkDiagnostics() }
        binding.historyButton.setOnClickListener { showHistory() }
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
                profiles = withContext(Dispatchers.IO) { app.configStore.loadProfiles().getOrNull() }
                populate(it)
                themeDraft.config?.takeIf { draft -> draft.profileId == it.profileId }?.let { draft ->
                    populate(draft.copy(themeMode = it.themeMode))
                    savedConfig = it
                }
                themeDraft.config = null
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

    override fun onResume() {
        super.onResume()
        redirectIfLocked()
    }

    override fun onDestroy() {
        if (!isChangingConfigurations && ::binding.isInitialized) themeDraft.config = null
        super.onDestroy()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        if (app.unlocked && ::binding.isInitialized) themeDraft.config = captureDraft()
        super.onSaveInstanceState(outState)
        outState.putBoolean(STATE_VERIFIED_APK, downloadedApk != null)
    }

    private fun save() {
        val config = readForm() ?: return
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

    private fun readForm(): MobileConfig? {
        val previous = savedConfig ?: return null
        val rawUrl = binding.targetUrl.text.toString()
        val target = if (rawUrl.isBlank()) "" else ConfigValidator.normalizeTargetUrl(rawUrl).getOrNull()
        binding.targetLayout.error = if (target == null) "请输入有效的 HTTP 或 HTTPS 地址" else null
        if (target == null) return null

        val rawNapcat = binding.napcatUrl.text.toString()
        val napcat = if (rawNapcat.isBlank()) "" else ConfigValidator.normalizeNapCatUrl(rawNapcat).getOrNull()
        binding.napcatLayout.error = if (napcat == null) "请输入有效的 HTTP 或 HTTPS 地址" else null
        if (napcat == null) return null

        val fallbackDns = binding.fallbackDns.text.toString().split(',').map(String::trim).filter(String::isNotEmpty)
        if (fallbackDns.any { !isNumericAddress(it) }) {
            binding.dnsLayout.error = "请填写逗号分隔的 IPv4 或 IPv6 地址"
            return null
        }
        binding.dnsLayout.error = null
        val updateSource = validatedUpdateSource() ?: return null

        val lockEnabled = binding.biometricLock.isChecked
        if (lockEnabled && !previous.biometricLockEnabled &&
            BiometricManager.from(this).canAuthenticate(BiometricManager.Authenticators.BIOMETRIC_WEAK) !=
            BiometricManager.BIOMETRIC_SUCCESS
        ) {
            toast("请先在系统设置中添加可用的生物识别方式")
            return null
        }
        return previous.copy(
            targetUrl = target,
            dashboardToken = binding.dashboardToken.text.toString().trim(),
            tailscaleAuthKey = binding.authKey.text.toString().trim(),
            hostname = ConfigValidator.sanitizeHostname(binding.hostname.text.toString()),
            biometricLockEnabled = lockEnabled,
            fallbackDnsServers = fallbackDns.joinToString(","),
            napcatUrl = napcat,
            napcatToken = binding.napcatToken.text.toString().trim(),
            updateSource = updateSource,
            biometricRelockTimeoutMs = relockTimeout,
            screenSecurityEnabled = binding.screenSecurity.isChecked,
            themeMode = themeMode,
            diagnosticAlertsEnabled = binding.diagnosticAlerts.isChecked,
            diagnosticAlertIntervalMinutes = alertInterval,
        )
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
            val notifier = UpdateDownloadNotifier(applicationContext)
            notifier.progress(0)
            try {
                runInterruptible(Dispatchers.IO) {
                    AppUpdater.downloadAndVerifyApk(applicationContext, update, source, manager) { percent ->
                        notifier.progress(percent)
                        lifecycleScope.launch {
                            if (updating) {
                                binding.updateStatus.text = if (percent == 100) "正在校验安装包…" else "正在下载 $percent%…"
                            }
                        }
                    }
                }.onSuccess {
                    notifier.ready()
                    downloadedApk = it
                    binding.updateStatus.text = "安装包已通过校验"
                    lifecycle.withResumed { installDownloadedApk() }
                }.onFailure {
                    notifier.failed()
                    binding.updateStatus.text = it.message
                }
            } catch (error: CancellationException) {
                if (downloadedApk == null) notifier.failed()
                throw error
            }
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
        if (updating || working || checkingDiagnostics) return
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
            .showSecure()
    }

    private suspend fun persistAndApply(config: MobileConfig, apply: suspend () -> Boolean): Boolean? {
        // Once a save starts, finish applying it if the activity is recreated.
        val applied = withContext(Dispatchers.IO + NonCancellable) {
            if (app.configStore.save(config).isSuccess) {
                val result = apply()
                withContext(Dispatchers.Main) { app.updatePreferences(config) }
                result
            } else null
        }
        if (applied == null) {
            toast("无法保存加密配置")
        } else {
            if (savedConfig?.napcatUrl != config.napcatUrl) napcatDiagnostic = ""
            if (savedConfig?.updateSource != config.updateSource) app.dismissStartupUpdate()
            savedConfig = config
            themeDraft.config = null
        }
        return applied
    }

    private fun withWorkingState(action: suspend () -> Unit) {
        if (working || updating || checkingDiagnostics) return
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
        val editable = !working && !updating && !checkingDiagnostics && savedConfig != null
        binding.save.isEnabled = editable
        binding.diagnosticAlerts.isEnabled = editable
        binding.biometricLock.isEnabled = editable
        binding.screenSecurity.isEnabled = editable
        binding.profileSelector.isEnabled = editable && profiles != null
        binding.profileNew.isEnabled = editable && profiles != null
        binding.profileRename.isEnabled = editable && profiles != null
        binding.profileDelete.isEnabled = editable && (profiles?.profiles?.size ?: 0) > 1
        binding.themeMode.isEnabled = editable
        binding.checkDiagnostics.isEnabled = editable && savedConfig?.targetUrl?.isNotBlank() == true
        renderPreferences()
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

    private fun changeTheme(mode: String) {
        val saved = savedConfig ?: return
        // Keep unsubmitted fields in memory across the theme-triggered recreation.
        themeDraft.config = captureDraft()
        withWorkingState {
            val next = saved.copy(themeMode = mode)
            val success = withContext(Dispatchers.IO + NonCancellable) {
                app.configStore.saveThemeMode(mode).isSuccess.also { persisted ->
                    if (persisted) withContext(Dispatchers.Main) { app.updatePreferences(next) }
                }
            }
            if (success) {
                savedConfig = next
                themeMode = mode
                renderPreferences()
            } else {
                themeDraft.config = null
                toast("无法保存外观主题")
            }
        }
    }

    private fun captureDraft(): MobileConfig? {
        val saved = savedConfig ?: return null
        return saved.copy(
            targetUrl = binding.targetUrl.text.toString(),
            dashboardToken = binding.dashboardToken.text.toString(),
            tailscaleAuthKey = binding.authKey.text.toString(),
            hostname = binding.hostname.text.toString(),
            fallbackDnsServers = binding.fallbackDns.text.toString(),
            napcatUrl = binding.napcatUrl.text.toString(),
            napcatToken = binding.napcatToken.text.toString(),
            updateSource = binding.updateSource.text.toString(),
            biometricLockEnabled = binding.biometricLock.isChecked,
            biometricRelockTimeoutMs = relockTimeout,
            screenSecurityEnabled = binding.screenSecurity.isChecked,
            diagnosticAlertsEnabled = binding.diagnosticAlerts.isChecked,
            diagnosticAlertIntervalMinutes = alertInterval,
        )
    }

    private fun populate(config: MobileConfig) {
        savedConfig = null
        binding.targetUrl.setText(config.targetUrl)
        binding.dashboardToken.setText(config.dashboardToken)
        binding.authKey.setText(config.tailscaleAuthKey)
        binding.hostname.setText(config.hostname)
        binding.fallbackDns.setText(config.fallbackDnsServers)
        binding.napcatUrl.setText(config.napcatUrl)
        binding.napcatToken.setText(config.napcatToken)
        binding.biometricLock.isChecked = config.biometricLockEnabled
        binding.screenSecurity.isChecked = config.screenSecurityEnabled
        binding.diagnosticAlerts.isChecked = config.diagnosticAlertsEnabled
        relockTimeout = config.biometricRelockTimeoutMs
        themeMode = ThemeController.normalize(config.themeMode)
        alertInterval = DiagnosticsAlertScheduler.interval(config.diagnosticAlertIntervalMinutes)
        binding.updateSource.setText(config.updateSource)
        binding.profileSelector.text = "${config.profileName} ▾"
        savedConfig = config
        renderPreferences()
    }

    private fun renderPreferences() {
        val editable = !working && !updating && savedConfig != null
        binding.relockTimeout.isVisible = binding.biometricLock.isChecked
        binding.relockTimeout.isEnabled = editable
        binding.relockTimeout.text = "切后台自动重锁：${relockLabels.getOrElse(relockOptions.indexOf(relockTimeout)) { "1 分钟" }}"
        binding.themeMode.text = "外观主题：${themeLabels[ThemeController.modes.indexOf(themeMode)]}"
        binding.alertInterval.isVisible = binding.diagnosticAlerts.isChecked
        binding.alertInterval.isEnabled = editable
        binding.alertInterval.text = "告警检测间隔：$alertInterval 分钟"
    }

    private fun chooseOption(title: String, labels: List<String>, selected: Int, choose: (Int) -> Unit) {
        MaterialAlertDialogBuilder(this).setTitle(title)
            .setSingleChoiceItems(labels.toTypedArray(), selected) { dialog, index ->
                dialog.dismiss()
                choose(index)
            }.setNegativeButton("取消", null).showSecure()
    }

    private fun chooseProfile() {
        val data = profiles ?: return
        chooseOption("服务器配置档", data.profiles.map { it.name },
            data.profiles.indexOfFirst { it.id == data.activeProfileId }) { index ->
            val id = data.profiles[index].id
            if (id != data.activeProfileId) changeProfiles { it.switch(id) }
        }
    }

    private fun nameProfile(create: Boolean) {
        val current = savedConfig ?: return
        val input = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT
            isSingleLine = true
            setText(if (create) "" else current.profileName)
            hint = "配置档名称"
        }
        val dialog = MaterialAlertDialogBuilder(this)
            .setTitle(if (create) "新建服务器配置档" else "重命名")
            .setView(input).setNegativeButton("取消", null)
            .setPositiveButton("确定", null).create()
        dialog.setOnShowListener {
            dialog.getButton(androidx.appcompat.app.AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val name = input.text.toString().trim()
                if (name.isBlank()) {
                    input.error = "请输入名称"
                    return@setOnClickListener
                }
                dialog.dismiss()
                changeProfiles { data ->
                    if (create) {
                        val profile = ServerProfile(UUID.randomUUID().toString(), name)
                        data.add(profile).switch(profile.id)
                    } else {
                        data.replace(data.active.copy(name = name))
                    }
                }
            }
        }
        dialog.showSecure()
    }

    private fun confirmDeleteProfile() {
        val config = savedConfig ?: return
        MaterialAlertDialogBuilder(this).setTitle("删除服务器配置档？")
            .setMessage("将删除「${config.profileName}」的已保存配置。")
            .setNegativeButton("取消", null)
            .setPositiveButton("删除") { _, _ ->
                changeProfiles(saveCurrent = false) { it.delete(config.profileId) }
            }.showSecure()
    }

    private fun changeProfiles(saveCurrent: Boolean = true, change: (ProfileStoreData) -> ProfileStoreData) {
        val current = if (saveCurrent) readForm() else null
        if (saveCurrent && current == null) {
            MaterialAlertDialogBuilder(this).setTitle("当前配置尚未保存")
                .setMessage("当前输入无法保存。继续将放弃本次编辑。")
                .setNegativeButton("取消", null)
                .setPositiveButton("继续") { _, _ -> changeProfiles(saveCurrent = false, change = change) }
                .showSecure()
            return
        }
        withWorkingState {
            val result = withContext(Dispatchers.IO + NonCancellable) {
                runCatching {
                    val data = app.configStore.updateProfiles(current, change).getOrThrow()
                    val config = app.configStore.load().getOrThrow()
                    val applied = manager.applyConfig(config).isSuccess
                    withContext(Dispatchers.Main) { app.updatePreferences(config) }
                    Triple(data, config, applied)
                }
            }
            result.onSuccess { (data, config, connected) ->
                profiles = data
                themeDraft.config = null
                diagnostic = ""
                napcatDiagnostic = ""
                availableUpdate = null
                downloadedApk = null
                app.dismissStartupUpdate()
                populate(config)
                toast(if (connected) "配置档已应用" else "配置档已保存，连接更新失败")
            }.onFailure { toast("无法更新服务器配置档") }
        }
    }

    private fun refreshSavedNapCatToken() {
        val previous = savedConfig ?: return
        lifecycleScope.launch {
            val latest = withContext(Dispatchers.IO) { app.configStore.load().getOrNull() } ?: return@launch
            if (savedConfig?.profileId != latest.profileId || previous.profileId != latest.profileId) return@launch
            if (binding.napcatToken.text.toString() == previous.napcatToken) binding.napcatToken.setText(latest.napcatToken)
            savedConfig = savedConfig?.copy(napcatToken = latest.napcatToken)
            render(manager.state.value)
        }
    }

    private fun checkDiagnostics() {
        if (checkingDiagnostics) return
        checkingDiagnostics = true
        render(manager.state.value)
        lifecycleScope.launch {
            try {
                val summary = DiagnosticsCheck.run(app, manual = true)
                MaterialAlertDialogBuilder(this@SettingsActivity).setTitle("系统检测")
                    .setMessage(summary).setPositiveButton("确定", null).showSecure()
            } catch (error: CancellationException) {
                throw error
            } catch (_: Exception) {
                toast("检测失败，请检查已保存的服务器配置和连接")
            } finally {
                checkingDiagnostics = false
                render(manager.state.value)
            }
        }
    }

    private fun showHistory() {
        val raw = resources.openRawResource(R.raw.changelog_history).bufferedReader().use { it.readText() }
        val entries = UpdateNotesFormatter.parseHistory(raw).toMutableList()
        val remote = availableUpdate?.manifest ?: app.startupUpdate.value?.result?.manifest
        if (remote != null) {
            val version = remote.versionName.trim().removePrefix("v").removePrefix("V")
            if (entries.none { it.version == version }) {
                entries.add(0, ChangelogEntry(version, UpdateNotesFormatter.parseItems(remote.notes)))
            }
        }
        val content = DialogUpdateChangelogBinding.inflate(layoutInflater)
        content.updateMeta.text = "共 ${entries.size} 个版本"
        content.updateChangelog.text = entries.joinToString("\n\n") { entry ->
            "v${entry.version}\n" + entry.bullets.joinToString("\n") { "• $it" }
        }
        MaterialAlertDialogBuilder(this).setTitle("历史更新日志").setView(content.root)
            .setPositiveButton("关闭", null).showSecure()
    }

    companion object {
        internal const val EXTRA_OPEN_UPDATE = "open_update"
        private const val STATE_VERIFIED_APK = "verified_update_apk"
    }
}
