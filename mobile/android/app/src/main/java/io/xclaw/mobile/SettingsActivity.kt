package io.xclaw.mobile

import android.Manifest
import android.content.Intent
import android.widget.EditText
import android.text.InputType
import android.net.InetAddresses
import android.os.Build
import android.os.Bundle
import android.text.format.Formatter
import android.view.View
import android.view.WindowManager
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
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

internal class SettingsConnectionDraft : ViewModel() {
    var config: MobileConfig? = null
}

class SettingsActivity : AppCompatActivity() {
    private lateinit var binding: ActivitySettingsBinding
    private val app get() = application as XclawApplication
    private val manager get() = app.bridgeManager

    private var savedConfig: MobileConfig? = null
    private var disclosure = SettingsDisclosureState()
    private var renderingPreferences = false
    private val connectionDraft by lazy { ViewModelProvider(this)[SettingsConnectionDraft::class.java] }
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
    private var dashboardSkin = "signal"
    private var alertInterval = 30
    private var networkPolicy: NetworkPolicy? = null
    private var networkPolicyError = ""
    private var networkPolicyBusy = false
    private var networkPolicyWorkingMessage: String? = null
    private var networkPolicyTarget: NetworkPolicyTarget? = null
    private var networkPolicyDialog: AlertDialog? = null
    private val relockOptions = listOf(0L, 60_000L, 300_000L, -1L)
    private val relockLabels = listOf("立即", "1 分钟", "5 分钟", "仅冷启动")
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
        binding.toolbar.setNavigationOnClickListener { requestClose() }
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() { requestClose() }
        })
        binding.save.setOnClickListener { save() }
        binding.networkPolicySelector.setOnClickListener { chooseNetworkPolicy() }
        binding.proxyRuntimeReload.setOnClickListener { controlProxyRuntime("reload", "代理节点已重载") }
        binding.proxyRuntimeRestart.setOnClickListener { controlProxyRuntime("restart", "代理模块已重启") }
        binding.proxyRuntimeToggle.setOnClickListener {
            if (networkPolicy?.runtime?.canStop() == true) controlProxyRuntime("stop", "代理模块已停止")
            else controlProxyRuntime("start", "代理模块已启动")
        }
        binding.profileSelector.setOnClickListener { chooseProfile() }
        binding.advancedToggle.setOnClickListener {
            disclosure = disclosure.copy(advancedExpanded = !disclosure.advancedExpanded)
            renderDisclosure()
        }
        binding.updateSourceToggle.setOnClickListener {
            disclosure = disclosure.copy(updateSourceExpanded = !disclosure.updateSourceExpanded)
            renderDisclosure()
        }
        binding.diagnosticsToggle.setOnClickListener {
            disclosure = disclosure.copy(diagnosticsExpanded = !disclosure.diagnosticsExpanded)
            render(manager.state.value)
        }
        binding.biometricLock.setOnCheckedChangeListener { _, _ -> applyPreferences() }
        binding.screenSecurity.setOnCheckedChangeListener { _, _ -> applyPreferences() }
        binding.relockTimeout.setOnClickListener {
            chooseOption("切后台自动重锁", relockLabels, relockOptions.indexOf(relockTimeout)) {
                relockTimeout = relockOptions[it]
                applyPreferences()
            }
        }
        binding.themeMode.setOnClickListener {
            chooseOption("外观主题", ThemeController.modeLabels, ThemeController.modes.indexOf(themeMode)) {
                themeMode = ThemeController.modes[it]
                applyPreferences()
            }
        }
        binding.dashboardSkin.setOnClickListener {
            chooseOption(
                "看板皮肤", ThemeController.skins.map { it.pickerLabel },
                ThemeController.skins.indexOfFirst { it.id == dashboardSkin },
            ) {
                dashboardSkin = ThemeController.skins[it].id
                applyPreferences()
            }
        }
        binding.diagnosticAlerts.setOnCheckedChangeListener { _, _ -> applyPreferences() }
        binding.alertInterval.setOnClickListener {
            chooseOption("告警检测间隔", alertIntervals.map { "$it 分钟" }, alertIntervals.indexOf(alertInterval)) {
                alertInterval = alertIntervals[it]
                applyPreferences()
            }
        }
        binding.checkDiagnostics.setOnClickListener { checkDiagnostics() }
        binding.historyButton.setOnClickListener { showHistory() }
        binding.testConnection.setOnClickListener { testConnection() }
        binding.testNapcat.setOnClickListener { testNapCat() }
        binding.openNapcat.setOnClickListener { napCatLauncher.launch(Intent(this, NapCatActivity::class.java)) }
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
        render(manager.state.value)

        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) { app.configStore.load() }
            result.onSuccess {
                profiles = withContext(Dispatchers.IO) { app.configStore.loadProfiles().getOrNull() }
                populate(it)
                connectionDraft.config?.takeIf { draft -> draft.profileId == it.profileId }?.let { draft ->
                    populateConnection(draft)
                }
                connectionDraft.config = null
                disclosure = if (savedInstanceState == null) {
                    disclosure
                } else {
                    disclosure.copy(
                        advancedExpanded = savedInstanceState.getBoolean(STATE_ADVANCED),
                        updateSourceExpanded = savedInstanceState.getBoolean(
                            STATE_UPDATE_SOURCE, binding.updateSource.text.toString().isNotBlank(),
                        ),
                        diagnosticsExpanded = savedInstanceState.getBoolean(STATE_DIAGNOSTICS),
                    )
                }
                listOf(binding.targetUrl, binding.dashboardToken, binding.authKey, binding.hostname,
                    binding.fallbackDns, binding.napcatUrl, binding.napcatToken).forEach { field ->
                    field.doAfterTextChanged { render(manager.state.value) }
                }
                binding.updateSource.doAfterTextChanged {
                    binding.updateSourceLayout.error = null
                    binding.updateStatus.text = ""
                    availableUpdate = null
                    downloadedApk = null
                    render(manager.state.value)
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
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                manager.state.collect { state ->
                    updateNetworkPolicyTarget(state)
                    render(state)
                }
            }
        }
    }

    override fun onResume() {
        super.onResume()
        if (redirectIfLocked()) return
        if (::binding.isInitialized && savedConfig != null) updateNetworkPolicyTarget(refresh = true)
    }

    override fun onDestroy() {
        networkPolicyDialog?.dismiss()
        if (!isChangingConfigurations && ::binding.isInitialized) connectionDraft.config = null
        super.onDestroy()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        if (app.unlocked && ::binding.isInitialized) connectionDraft.config = captureDraft()
        super.onSaveInstanceState(outState)
        outState.putBoolean(STATE_VERIFIED_APK, downloadedApk != null)
        outState.putBoolean(STATE_ADVANCED, disclosure.advancedExpanded)
        outState.putBoolean(STATE_UPDATE_SOURCE, disclosure.updateSourceExpanded)
        outState.putBoolean(STATE_DIAGNOSTICS, disclosure.diagnosticsExpanded)
    }

    private fun save() {
        val config = readForm() ?: return
        withWorkingState {
            val applied = persistAndApply(config) { manager.applyConfig(config).isSuccess }
            if (applied == true) {
                toast("设置已保存")
                finish()
            } else if (applied == false) {
                populateConnection(config)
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
        if (target == null) {
            revealError(binding.targetLayout)
            return null
        }

        val rawNapcat = binding.napcatUrl.text.toString()
        val napcat = if (rawNapcat.isBlank()) "" else ConfigValidator.normalizeNapCatUrl(rawNapcat).getOrNull()
        binding.napcatLayout.error = if (napcat == null) "请输入有效的 HTTP 或 HTTPS 地址" else null
        if (napcat == null) {
            disclosure = disclosure.revealAdvanced()
            revealError(binding.napcatLayout)
            return null
        }

        val fallbackDns = binding.fallbackDns.text.toString().split(',').map(String::trim).filter(String::isNotEmpty)
        if (fallbackDns.any { !isNumericAddress(it) }) {
            binding.dnsLayout.error = "请填写逗号分隔的 IPv4 或 IPv6 地址"
            disclosure = disclosure.revealAdvanced()
            revealError(binding.dnsLayout)
            return null
        }
        binding.dnsLayout.error = null
        val updateSource = validatedUpdateSource() ?: return null

        return previous.copy(
            targetUrl = target,
            dashboardToken = binding.dashboardToken.text.toString().trim(),
            tailscaleAuthKey = binding.authKey.text.toString().trim(),
            hostname = ConfigValidator.sanitizeHostname(binding.hostname.text.toString()),
            fallbackDnsServers = fallbackDns.joinToString(","),
            napcatUrl = napcat,
            napcatToken = binding.napcatToken.text.toString().trim(),
            updateSource = updateSource,
        )
    }

    private fun validatedUpdateSource(): String? {
        val source = binding.updateSource.text.toString().trim()
        val error = AppUpdater.resolveManifestUrl(source, BuildConfig.DEFAULT_UPDATE_MANIFEST_URL).exceptionOrNull()
        binding.updateSourceLayout.error = error?.message
        if (error != null) {
            disclosure = disclosure.revealUpdateSource()
            revealError(binding.updateSourceLayout)
        }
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
        val canUpdate = savedConfig != null && !working && !updating && !checkingDiagnostics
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
            connectionDraft.config = null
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

    private fun currentPolicyTarget(state: BridgeUiState = manager.state.value): NetworkPolicyTarget? =
        savedConfig?.takeIf { app.unlocked }?.let { state.networkPolicyTarget(it.profileId) }

    private fun updateNetworkPolicyTarget(state: BridgeUiState = manager.state.value, refresh: Boolean = false) {
        val target = currentPolicyTarget(state)
        val changed = target != networkPolicyTarget
        if (changed) {
            networkPolicyDialog?.dismiss()
            networkPolicyTarget = target
            networkPolicy = null
            networkPolicyError = ""
        }
        if (target != null && (changed || refresh)) {
            requestNetworkPolicy(operation = manager::fetchNetworkPolicy)
        }
    }

    private fun chooseNetworkPolicy() {
        val policy = networkPolicy ?: return
        val target = currentPolicyTarget() ?: return
        if (networkPolicyBusy || !policy.available || target != networkPolicyTarget) return
        networkPolicyDialog = showNetworkPolicyPicker(policy) { pool ->
            if (target == currentPolicyTarget()) {
                requestNetworkPolicy(
                    if (pool == null) "已恢复启动配置" else "外网访问策略已保存",
                    workingMessage = "正在写入服务端共享策略",
                ) {
                    if (pool == null) manager.resetNetworkPolicy() else manager.updateNetworkPolicy(pool)
                }
            }
        }
    }

    private fun controlProxyRuntime(action: String, successMessage: String) {
        val policy = networkPolicy ?: return
        if (!policy.available || policy.runtime?.enabled != true) return
        requestNetworkPolicy(successMessage, "正在操作内置代理池模块…") { manager.controlProxyRuntime(action) }
    }

    private fun requestNetworkPolicy(
        successMessage: String? = null,
        workingMessage: String = "正在读取服务端共享策略",
        operation: () -> NetworkPolicy,
    ) {
        val target = currentPolicyTarget() ?: return
        if (networkPolicyBusy || target != networkPolicyTarget) return
        networkPolicyBusy = true
        networkPolicyWorkingMessage = workingMessage
        networkPolicyError = ""
        renderNetworkPolicy(manager.state.value)
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) { runCatching(operation) }
            networkPolicyBusy = false
            networkPolicyWorkingMessage = null
            if (target != currentPolicyTarget() || target != networkPolicyTarget) {
                updateNetworkPolicyTarget(refresh = true)
                renderNetworkPolicy(manager.state.value)
                return@launch
            }
            result.onSuccess {
                networkPolicy = it
                if (successMessage != null) toast(it.summary ?: successMessage)
            }.onFailure {
                networkPolicyError = (if (successMessage == null) "读取失败：" else "操作失败：") +
                    (it.message ?: "无法连接看板")
                if (successMessage != null) toast(networkPolicyError)
            }
            renderNetworkPolicy(manager.state.value)
        }
    }

    private fun renderNetworkPolicy(state: BridgeUiState) {
        val connected = currentPolicyTarget(state) != null
        val policy = networkPolicy.takeIf { connected }
        val runtime = policy?.runtime?.takeIf { it.enabled }
        val controlsEnabled = connected && policy?.available == true && !networkPolicyBusy &&
            !working && !updating && !checkingDiagnostics
        binding.networkPolicySelector.text = when {
            policy != null -> "外网访问：${policy.routeLabel()}"
            networkPolicyBusy -> "外网访问：读取中…"
            else -> "外网访问：未读取"
        }
        binding.networkPolicySelector.isEnabled = controlsEnabled
        binding.networkPolicyStatus.text = when {
            !connected -> "连接 Tailscale 后读取服务端策略"
            networkPolicyWorkingMessage != null -> networkPolicyWorkingMessage
            networkPolicyError.isNotEmpty() -> networkPolicyError
            policy == null -> "尚未读取服务端策略"
            !policy.available -> policy.disabledReason.ifEmpty { "当前部署未开放运行时网络策略" }
            policy.usingLegacyDefaults -> "当前继承启动配置；可选择显式直连或已配置代理池"
            else -> "看板与 App 共用此外网访问策略"
        }
        binding.dedicatedLlmProxyNote.text = DEDICATED_LLM_PROXY_NOTE
        binding.dedicatedLlmProxyNote.isVisible = policy?.llmUsesDedicatedProxy == true
        binding.proxyRuntime.isVisible = runtime != null
        binding.proxyRuntimeStatus.text = policy?.runtimeSummary(detailed = true)
        binding.proxyRuntimeToggle.text = if (runtime?.canStop() == true) "停止" else "启动"
        listOf(binding.proxyRuntimeReload, binding.proxyRuntimeRestart, binding.proxyRuntimeToggle).forEach {
            it.isEnabled = runtime != null && controlsEnabled
        }
    }

    private fun render(state: BridgeUiState) {
        val editable = !working && !updating && !checkingDiagnostics && savedConfig != null
        binding.save.isEnabled = editable
        binding.diagnosticAlerts.isEnabled = editable
        binding.biometricLock.isEnabled = editable
        binding.screenSecurity.isEnabled = editable
        binding.profileSelector.isEnabled = editable && profiles != null
        listOf(binding.targetUrl, binding.dashboardToken, binding.authKey, binding.hostname,
            binding.fallbackDns, binding.napcatUrl, binding.napcatToken, binding.updateSource).forEach {
            it.isEnabled = editable
        }
        binding.connectionSaveHint.text = if (hasUnsavedConnection()) {
            "有未保存的修改"
        } else {
            "连接与更新源修改后需保存"
        }
        binding.themeMode.isEnabled = editable
        binding.dashboardSkin.isEnabled = editable
        binding.checkDiagnostics.isEnabled = editable && savedConfig?.targetUrl?.isNotBlank() == true
        renderPreferences()
        renderDisclosure()
        val connectionLabel = when (state.state) {
            "running" -> "已连接"
            "connecting" -> "连接中"
            "needs_login" -> "待授权"
            "error" -> "连接异常"
            else -> "未连接"
        }
        binding.diagnosticsSummary.text = "$connectionLabel · ${state.tailscaleIp.ifEmpty { "—" }}"
        binding.diagnosticsToggle.text = if (disclosure.diagnosticsExpanded) "收起诊断 ▴" else "展开诊断 ▾"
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
        renderNetworkPolicy(state)
    }

    private fun applyPreferences() {
        val saved = savedConfig ?: return
        if (renderingPreferences) return
        if (working || updating || checkingDiagnostics) {
            populatePreferences(saved)
            return
        }
        val lockEnabled = binding.biometricLock.isChecked
        if (lockEnabled && !saved.biometricLockEnabled &&
            BiometricManager.from(this).canAuthenticate(BiometricManager.Authenticators.BIOMETRIC_WEAK) !=
            BiometricManager.BIOMETRIC_SUCCESS
        ) {
            populatePreferences(saved)
            toast("请先在系统设置中添加可用的生物识别方式")
            return
        }
        val next = saved.copy(
            biometricLockEnabled = lockEnabled,
            biometricRelockTimeoutMs = relockTimeout,
            screenSecurityEnabled = binding.screenSecurity.isChecked,
            themeMode = themeMode,
            dashboardSkin = dashboardSkin,
            diagnosticAlertsEnabled = binding.diagnosticAlerts.isChecked,
            diagnosticAlertIntervalMinutes = alertInterval,
        )
        if (next == saved) return
        // Preserve the unsaved connection draft if changing the theme recreates the activity.
        if (next.themeMode != saved.themeMode) connectionDraft.config = captureDraft()
        withWorkingState {
            val result = withContext(Dispatchers.IO + NonCancellable) {
                app.configStore.savePreferences(next).onSuccess { persisted ->
                    withContext(Dispatchers.Main) { app.updatePreferences(persisted) }
                }
            }
            result.onSuccess { persisted ->
                savedConfig = persisted
                populatePreferences(persisted)
                if (!saved.diagnosticAlertsEnabled && persisted.diagnosticAlertsEnabled &&
                    Build.VERSION.SDK_INT >= 33 && !canPostNotifications()
                ) {
                    lifecycle.withResumed { notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS) }
                }
            }.onFailure {
                connectionDraft.config = null
                populatePreferences(saved)
                toast("无法保存偏好设置")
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
        )
    }

    private fun hasUnsavedConnection(): Boolean = savedConfig != null && captureDraft() != savedConfig

    private fun requestClose() {
        if (working) return
        if (hasUnsavedConnection()) {
            MaterialAlertDialogBuilder(this).setTitle("有未保存的连接设置")
                .setMessage("离开前要保存本次修改吗？")
                .setNegativeButton("取消", null)
                .setNeutralButton("放弃修改") { _, _ -> finish() }
                .setPositiveButton("保存并连接") { _, _ -> save() }
                .showSecure()
        } else finish()
    }

    private fun populate(config: MobileConfig) {
        val profileChanged = savedConfig?.profileId != config.profileId
        savedConfig = null
        disclosure = SettingsDisclosureState.forSource(config.updateSource)
        populateConnection(config)
        populatePreferences(config)
        binding.activeProfile.text = config.profileName
        savedConfig = config
        updateNetworkPolicyTarget(refresh = profileChanged)
        render(manager.state.value)
    }

    private fun populateConnection(config: MobileConfig) {
        listOf(
            binding.targetUrl to config.targetUrl,
            binding.dashboardToken to config.dashboardToken,
            binding.authKey to config.tailscaleAuthKey,
            binding.hostname to config.hostname,
            binding.fallbackDns to config.fallbackDnsServers,
            binding.napcatUrl to config.napcatUrl,
            binding.napcatToken to config.napcatToken,
            binding.updateSource to config.updateSource,
        ).forEach { (field, value) ->
            if (field.text.toString() != value) field.setText(value)
        }
        binding.targetLayout.error = null
        binding.napcatLayout.error = null
        binding.dnsLayout.error = null
        binding.updateSourceLayout.error = null
    }

    private fun populatePreferences(config: MobileConfig) {
        renderingPreferences = true
        binding.biometricLock.isChecked = config.biometricLockEnabled
        binding.screenSecurity.isChecked = config.screenSecurityEnabled
        binding.diagnosticAlerts.isChecked = config.diagnosticAlertsEnabled
        relockTimeout = config.biometricRelockTimeoutMs
        themeMode = ThemeController.normalize(config.themeMode)
        dashboardSkin = ThemeController.normalizeSkin(config.dashboardSkin)
        val palette = ThemeController.skinPalette(this, dashboardSkin)
        binding.toolbar.setBackgroundColor(palette.surface)
        binding.toolbar.setTitleTextColor(palette.ink)
        binding.toolbar.setNavigationIconTint(palette.ink)
        alertInterval = DiagnosticsAlertScheduler.interval(config.diagnosticAlertIntervalMinutes)
        renderingPreferences = false
        renderPreferences()
    }

    private fun renderDisclosure() {
        binding.advancedConnection.isVisible = disclosure.advancedExpanded
        binding.advancedToggle.text = "高级连接设置（NapCat / Tailscale / DNS）" +
            if (disclosure.advancedExpanded) " ▴" else " ▾"
        binding.updateSourceLayout.isVisible = disclosure.updateSourceExpanded
        binding.updateSourceToggle.text = "自定义更新源" +
            if (disclosure.updateSourceExpanded) " ▴" else " ▾"
        binding.diagnosticsContent.isVisible = disclosure.diagnosticsExpanded
    }

    private fun revealError(field: View) {
        renderDisclosure()
        field.doOnLayout {
            field.requestRectangleOnScreen(android.graphics.Rect(0, 0, field.width, field.height), false)
        }
    }

    private fun renderPreferences() {
        val editable = !working && !updating && !checkingDiagnostics && savedConfig != null
        disclosure = disclosure.copy(
            biometricEnabled = binding.biometricLock.isChecked,
            alertsEnabled = binding.diagnosticAlerts.isChecked,
        )
        binding.relockTimeout.isVisible = disclosure.showRelock
        binding.relockTimeout.isEnabled = editable
        binding.relockTimeout.text = "切后台自动重锁：${relockLabels.getOrElse(relockOptions.indexOf(relockTimeout)) { "1 分钟" }}"
        binding.themeMode.text = "外观主题：${ThemeController.modeLabels[ThemeController.modes.indexOf(themeMode)]}"
        binding.dashboardSkin.text = "看板皮肤：${ThemeController.skins.first { it.id == dashboardSkin }.name}"
        binding.alertControls.isVisible = disclosure.showAlertControls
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
        val dialog = MaterialAlertDialogBuilder(this)
            .setTitle("切换 / 管理服务器")
            .setSingleChoiceItems(data.profiles.map { it.name }.toTypedArray(),
                data.profiles.indexOfFirst { it.id == data.activeProfileId }) { popup, index ->
                popup.dismiss()
                val id = data.profiles[index].id
                if (id != data.activeProfileId) changeProfiles { it.switch(id) }
            }
            .setPositiveButton("新建") { _, _ -> nameProfile(true) }
            .setNeutralButton("重命名") { _, _ -> nameProfile(false) }
            .setNegativeButton("删除") { _, _ -> confirmDeleteProfile() }
            .create()
        dialog.setOnShowListener {
            dialog.getButton(androidx.appcompat.app.AlertDialog.BUTTON_NEGATIVE).isEnabled = data.profiles.size > 1
        }
        dialog.showSecure()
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
        if (saveCurrent && hasUnsavedConnection()) {
            MaterialAlertDialogBuilder(this).setTitle("有未保存的连接设置")
                .setMessage("继续管理配置档前要保存本次修改吗？")
                .setNegativeButton("取消", null)
                .setNeutralButton("放弃修改") { _, _ -> applyProfileChange(null, change) }
                .setPositiveButton("保存并继续") { _, _ ->
                    readForm()?.let { applyProfileChange(it, change) }
                }
                .showSecure()
        } else {
            applyProfileChange(null, change)
        }
    }

    private fun applyProfileChange(current: MobileConfig?, change: (ProfileStoreData) -> ProfileStoreData) {
        val expectedProfileId = savedConfig?.profileId ?: return
        withWorkingState {
            val result = withContext(Dispatchers.IO + NonCancellable) {
                runCatching {
                    val data = app.configStore.updateProfiles(current) { data ->
                        check(data.activeProfileId == expectedProfileId) { "服务器配置档已切换" }
                        change(data)
                    }.getOrThrow()
                    val config = app.configStore.load().getOrThrow()
                    val applied = manager.applyConfig(config).isSuccess
                    withContext(Dispatchers.Main) { app.updatePreferences(config) }
                    Triple(data, config, applied)
                }
            }
            result.onSuccess { (data, config, connected) ->
                profiles = data
                connectionDraft.config = null
                diagnostic = ""
                napcatDiagnostic = ""
                availableUpdate = null
                downloadedApk = null
                binding.updateStatus.text = ""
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
        private const val STATE_ADVANCED = "advanced_expanded"
        private const val STATE_UPDATE_SOURCE = "update_source_expanded"
        private const val STATE_DIAGNOSTICS = "diagnostics_expanded"
    }
}
