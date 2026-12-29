package io.xclaw.mobile

import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.ComponentCallbacks2
import android.content.Intent
import android.content.res.ColorStateList
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.SystemClock
import android.text.format.Formatter
import android.view.View
import android.view.WindowManager
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.ActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.app.AlertDialog
import androidx.biometric.BiometricPrompt
import androidx.browser.customtabs.CustomTabsIntent
import androidx.core.content.ContextCompat
import androidx.core.net.toUri
import androidx.core.os.BundleCompat
import androidx.core.view.isVisible
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.withResumed
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import io.xclaw.mobile.databinding.ActivityMainBinding
import io.xclaw.mobile.databinding.DialogUpdateChangelogBinding
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.ByteArrayInputStream

class MainActivity : AppCompatActivity() {
    private enum class LoadingStage { CONFIG, TAILSCALE, DASHBOARD }

    private lateinit var binding: ActivityMainBinding
    private lateinit var sessionCard: SessionLoadingCard
    private lateinit var downloads: DashboardDownloads
    private val app get() = application as XclawApplication
    private val manager get() = app.bridgeManager

    private var webView: WebView? = null
    private var webOrigin = ""
    private var webRevision = -1L
    private var dashboardPageReady = false
    private var pendingPermissionJump: PermissionJumpTarget? = null
    private val napCatLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        handlePermissionJumpResult(it)
    }
    private val settingsLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        handlePermissionJumpResult(it)
    }
    private var pendingOpenView = false
    private var pendingOpenNapCat = false
    private var refreshTimeout: Job? = null
    private var previousBridgeState: BridgeUiState? = null
    private var reconnecting = false
    private var authenticating = false
    private var entered = false
    private var readingConfig = false
    private var pendingBridgeState: BridgeUiState? = null
    private var startupFailed = false
    private var backPressedAt = -2_000L
    private var appearanceBusy = false
    private var appearanceDialog: AlertDialog? = null
    private var proxyDialog: AlertDialog? = null
    private var networkPolicyTarget: NetworkPolicyTarget? = null
    private var networkPolicy: NetworkPolicy? = null
    private var networkPolicyError = ""
    private var networkPolicyBusy = false
    private var pendingNetworkPolicyRefresh = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        pendingPermissionJump = savedInstanceState?.let {
            PermissionJumpTarget.fromIntent(BundleCompat.getParcelable(it, STATE_PERMISSION_JUMP, Intent::class.java))
        }
        pendingOpenView = savedInstanceState?.getBoolean(EXTRA_OPEN_VIEW) == true
        pendingOpenNapCat = savedInstanceState?.getBoolean(EXTRA_OPEN_NAPCAT) == true
        if (savedInstanceState == null) handleLaunchIntent(intent)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        binding = ActivityMainBinding.inflate(layoutInflater)
        sessionCard = SessionLoadingCard(binding.stateCard)
        setContentView(binding.root)
        applySystemBars(binding.root)
        downloads = DashboardDownloads(this, savedInstanceState)
        binding.settingsButton.setOnClickListener { openSettings() }
        binding.skinQuickButton.setOnClickListener { chooseAppearance() }
        binding.proxyQuickButton.setOnClickListener { chooseQuickProxy() }
        val showChangelog = View.OnClickListener {
            app.startupUpdate.value?.result?.let(::showUpdateChangelogDialog)
        }
        binding.updateNoticeContent.setOnClickListener(showChangelog)
        binding.openUpdate.setOnClickListener(showChangelog)
        binding.dismissUpdate.setOnClickListener { app.dismissStartupUpdate() }
        binding.swipeRefresh.setColorSchemeResources(R.color.xclaw_primary)
        binding.swipeRefresh.setProgressBackgroundColorSchemeResource(R.color.xclaw_surface)
        binding.swipeRefresh.setOnChildScrollUpCallback { _, _ -> (webView?.scrollY ?: 0) > 0 || sessionCard.isShowing }
        binding.swipeRefresh.setOnRefreshListener { refreshDashboard() }
        binding.dismissReconnect.setOnClickListener { binding.reconnectBanner.isVisible = false }
        binding.reconnectButton.setOnClickListener { reconnect() }
        binding.refreshButton.setOnClickListener {
            val view = webView
            if (view != null && !sessionCard.isShowing) {
                refreshDashboard()
            } else {
                hideDashboard()
                val state = manager.state.value
                if (state.state == "running") render(state) else loadConfig()
            }
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val current = webView
                if (current == null || !current.isVisible) {
                    pressBackAgain()
                } else {
                    current.evaluateJavascript("window.__xclawBack ? window.__xclawBack() : false") {
                        if (it != "true") pressBackAgain()
                    }
                }
            }
        })

        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                launch {
                    manager.state.collect {
                        if (app.unlocked && !startupFailed && !readingConfig && it != pendingBridgeState &&
                            it.profileId == app.preferences.profileId) render(it)
                    }
                }
                launch { app.startupUpdate.collect(::renderUpdateNotice) }
            }
        }
        loadConfig()
    }

    private fun loadConfig() {
        if (readingConfig || authenticating || (pendingBridgeState != null && app.unlocked)) return
        readingConfig = true
        showCard("正在启动 Xclaw", "正在读取本机配置。", stage = LoadingStage.CONFIG)
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) { app.configStore.load() }
            readingConfig = false
            val config = result.getOrNull()
            if (config == null) {
                startupFailed = true
                hideDashboard()
                binding.topBar.isVisible = false
                renderUpdateNotice(null)
                showCard("无法读取配置", "加密存储暂时不可用。", "重试", ::loadConfig)
                return@launch
            }
            startupFailed = false
            if (config != app.preferences) app.updatePreferences(config)
            applyScreenSecurity(config)
            if (config.biometricLockEnabled && !app.unlocked) {
                showCard("Xclaw 已锁定", "请验证生物识别后继续。", "解锁", { unlock(config) })
                unlock(config)
            } else {
                enter(config)
            }
        }
    }

    private fun unlock(config: MobileConfig) {
        if (authenticating) return
        authenticating = true
        val prompt = BiometricPrompt(this, ContextCompat.getMainExecutor(this), object : BiometricPrompt.AuthenticationCallback() {
            override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult) {
                authenticating = false
                enter(config)
            }

            override fun onAuthenticationError(errorCode: Int, errString: CharSequence) {
                authenticating = false
                showCard("Xclaw 已锁定", errString.toString(), "解锁", { unlock(config) })
            }
        })
        prompt.authenticate(
            BiometricPrompt.PromptInfo.Builder()
                .setTitle("解锁 Xclaw")
                .setAllowedAuthenticators(androidx.biometric.BiometricManager.Authenticators.BIOMETRIC_WEAK)
                .setNegativeButtonText("取消")
                .build(),
        )
    }

    private fun enter(config: MobileConfig) {
        app.unlocked = true
        entered = true
        applyScreenSecurity(config)
        binding.topBar.isVisible = true
        syncAppearance(config)
        val state = manager.state.value
        val startingBridge = config.targetUrl.isNotBlank() &&
            (state.profileId != config.profileId || state.state in listOf("unconfigured", "stopped", "error"))
        if (startingBridge) {
            pendingBridgeState = state
            render(state.copy(state = "connecting", message = "正在启动 Tailscale 私网通道。"))
        } else {
            render(state)
        }
        renderUpdateNotice(app.startupUpdate.value)
        app.checkStartupUpdate(config.updateSource)
        dispatchLaunchIntent()
        lifecycleScope.launch {
            manager.applyConfig(config)
            if (startingBridge) {
                pendingBridgeState = null
                if (app.unlocked) render(manager.state.value)
            }
        }
    }

    private fun renderUpdateNotice(update: StartupUpdate?) {
        binding.updateNotice.isVisible = app.unlocked && !startupFailed && update != null
        if (update != null) {
            val manifest = update.result.manifest
            binding.updateNoticeTitle.text = "发现新版本 v${manifest.versionName}"
            val preview = UpdateNotesFormatter.bannerPreview(manifest.notes)
            binding.updateNoticePreview.text = preview
            binding.updateNoticePreview.isVisible = preview.isNotEmpty()
        }
    }

    private fun showUpdateChangelogDialog(update: UpdateCheckResult) {
        val (manifest, channel) = update
        val content = DialogUpdateChangelogBinding.inflate(layoutInflater)
        val size = Formatter.formatFileSize(this, manifest.sizeBytes)
        content.updateMeta.text = "build ${manifest.versionCode} · $size · ${channel.label}"
        content.updateChangelog.text = UpdateNotesFormatter.formatDisplayBlock(manifest.notes)
        MaterialAlertDialogBuilder(this)
            .setTitle("发现新版本 v${manifest.versionName}")
            .setView(content.root)
            .setPositiveButton("立即更新") { _, _ -> openSettings(showUpdate = true) }
            .setNegativeButton("稍后", null)
            .show()
    }

    private fun render(state: BridgeUiState) {
        val previous = previousBridgeState
        if (previous != null && ((previous.state == "running" && state.state != "running") ||
                (state.state == "running" && previous.networkEvent != state.networkEvent) ||
                (state.state == "error" && previous.state != "error"))) {
            showReconnect(if (!state.isNetworkOnline) "网络已断开" else "网络或连接状态已变化")
        }
        previousBridgeState = state
        val (label, color) = when {
            state.peerSummary.startsWith("直连") -> "直连" to R.color.xclaw_direct
            state.peerSummary.startsWith("中继") -> "中继" to R.color.xclaw_relay
            state.state == "running" -> "已连接" to R.color.xclaw_direct
            state.state == "needs_login" -> "待授权" to R.color.xclaw_pending
            state.state == "connecting" -> "连接中" to R.color.xclaw_pending
            state.state == "unconfigured" -> "未配置" to R.color.xclaw_muted
            else -> "未连接" to R.color.xclaw_muted
        }
        binding.statusLabel.text = label
        binding.statusDot.background = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(ContextCompat.getColor(this@MainActivity, color))
        }
        updateQuickProxy(state)
        if (state.state == "running" && state.proxyOrigin.isNotEmpty()) {
            showDashboard(state)
            syncWebViewAppCapabilities(webView, state.napcatConfigured)
            return
        }

        hideDashboard()
        when (state.state) {
            "unconfigured" -> showCard("连接你的 Xclaw 看板", "填写看板地址后，通过 Tailscale 访问私网。", "前往配置", { openSettings() })
            "needs_login" -> {
                val action = if (state.authUrl.isNotBlank()) "打开 Tailscale 授权登录" else null
                showCard("等待授权登录", state.message, action, { openAuthUrl(state.authUrl) }, showSettings = true)
            }
            "error", "stopped" -> showCard("未连接", state.message, "重试", ::loadConfig, showSettings = true)
            "connecting", "running" -> showCard(
                "连接中", state.message, showSettings = true, stage = LoadingStage.TAILSCALE,
            )
            else -> showCard("未连接", state.message, showSettings = true)
        }
    }

    private fun chooseAppearance() {
        if (!app.unlocked || appearanceBusy) return
        val config = app.preferences
        val skin = ThemeController.normalizeSkin(config.dashboardSkin)
        val mode = ThemeController.normalize(config.themeMode)
        appearanceDialog = MaterialAlertDialogBuilder(this)
            .setTitle("看板皮肤")
            .setSingleChoiceItems(
                ThemeController.skins.map { it.pickerLabel }.toTypedArray(),
                ThemeController.skins.indexOfFirst { it.id == skin },
            ) { dialog, index ->
                dialog.dismiss()
                saveQuickAppearance(mode, ThemeController.skins[index].id)
            }
            .setNeutralButton("主题：${ThemeController.modeLabels[ThemeController.modes.indexOf(mode)]}") { _, _ ->
                chooseQuickTheme()
            }
            .setNegativeButton("关闭", null)
            .showSecure()
    }

    private fun chooseQuickTheme() {
        if (!app.unlocked || appearanceBusy) return
        val config = app.preferences
        appearanceDialog = MaterialAlertDialogBuilder(this)
            .setTitle("主题模式")
            .setSingleChoiceItems(
                ThemeController.modeLabels.toTypedArray(),
                ThemeController.modes.indexOf(ThemeController.normalize(config.themeMode)),
            ) { dialog, index ->
                dialog.dismiss()
                saveQuickAppearance(ThemeController.modes[index], config.dashboardSkin)
            }
            .setNegativeButton("关闭", null)
            .showSecure()
    }

    private fun saveQuickAppearance(mode: String, skin: String) {
        if (!app.unlocked || appearanceBusy) return
        val current = app.preferences
        if (current.themeMode == mode && current.dashboardSkin == skin) return
        appearanceBusy = true
        binding.skinQuickButton.isEnabled = false
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO + NonCancellable) {
                app.configStore.saveAppearance(mode, skin).onSuccess {
                    withContext(Dispatchers.Main) {
                        val updated = app.preferences.copy(themeMode = mode, dashboardSkin = skin)
                        if (!isDestroyed && app.unlocked) syncAppearance(updated)
                        app.updatePreferences(updated)
                    }
                }
            }
            appearanceBusy = false
            binding.skinQuickButton.isEnabled = true
            result.onFailure { toast("无法保存外观设置") }
        }
    }

    private fun syncAppearance(config: MobileConfig) {
        val palette = ThemeController.skinPalette(this, config.dashboardSkin)
        binding.topBar.setBackgroundColor(palette.surface)
        binding.connectionPill.backgroundTintList = ColorStateList.valueOf(palette.pill)
        binding.proxyQuickButton.backgroundTintList = ColorStateList.valueOf(palette.pill)
        listOf(binding.topBarTitle, binding.statusLabel, binding.proxyQuickButton).forEach { it.setTextColor(palette.ink) }
        listOf(binding.skinQuickButton, binding.refreshButton, binding.settingsButton).forEach {
            it.imageTintList = ColorStateList.valueOf(palette.ink)
        }
        readyDashboard()?.let {
            it.evaluateJavascript(ThemeController.script(config.themeMode), null)
            it.evaluateJavascript(ThemeController.skinScript(config.dashboardSkin), null)
        }
    }

    private fun readyDashboard(): WebView? = webView?.takeIf {
        app.unlocked && dashboardPageReady && isDashboardPage(it.url, webOrigin)
    }

    private fun syncWebNetworkPolicy() {
        val view = readyDashboard()
        pendingNetworkPolicyRefresh = view == null
        view?.evaluateJavascript("window.__xclawRefreshNetworkPolicy?.()", null)
    }

    private fun currentPolicyTarget(state: BridgeUiState = manager.state.value): NetworkPolicyTarget? =
        if (app.unlocked) state.networkPolicyTarget(app.preferences.profileId) else null

    private fun updateQuickProxy(state: BridgeUiState = manager.state.value, refresh: Boolean = false) {
        val target = currentPolicyTarget(state)
        val changed = target != networkPolicyTarget
        if (changed) {
            proxyDialog?.dismiss()
            networkPolicyTarget = target
            networkPolicy = null
            networkPolicyError = ""
            pendingNetworkPolicyRefresh = false
        }
        renderQuickProxy()
        if (target != null && (changed || refresh)) loadQuickProxy()
    }

    private fun renderQuickProxy() {
        val policy = networkPolicy
        binding.proxyQuickButton.isVisible = networkPolicyTarget != null && app.unlocked
        binding.proxyQuickButton.isEnabled = !networkPolicyBusy
        binding.proxyQuickButton.text = policy?.shortLabelFor(policy.selectedPool) ?: "代理池"
        binding.proxyQuickButton.contentDescription = "外网代理池：${policy?.routeLabel() ?: "尚未读取"}"
    }

    private fun loadQuickProxy() = requestQuickProxy(operation = manager::fetchNetworkPolicy)

    private fun chooseQuickProxy() {
        val target = currentPolicyTarget() ?: return
        if (target != networkPolicyTarget || networkPolicyBusy) return
        val policy = networkPolicy
        val canReload = policy?.available == true && policy.runtime?.enabled == true
        proxyDialog = showNetworkPolicyPicker(
            policy,
            error = networkPolicyError,
            neutralLabel = if (canReload) "重载代理节点" else "刷新状态",
            onNeutral = {
                if (target == currentPolicyTarget()) {
                    if (canReload) requestQuickProxy("代理节点已重载") { manager.controlProxyRuntime("reload") }
                    else loadQuickProxy()
                }
            },
        ) { pool ->
            if (target == currentPolicyTarget()) {
                requestQuickProxy(if (pool == null) "已恢复启动配置" else "外网访问策略已保存") {
                    if (pool == null) manager.resetNetworkPolicy() else manager.updateNetworkPolicy(pool)
                }
            }
        }
    }

    private fun requestQuickProxy(successMessage: String? = null, operation: () -> NetworkPolicy) {
        val target = currentPolicyTarget() ?: return
        if (target != networkPolicyTarget || networkPolicyBusy) return
        val previousPolicy = networkPolicy
        networkPolicyBusy = true
        networkPolicyError = ""
        renderQuickProxy()
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) { runCatching(operation) }
            networkPolicyBusy = false
            if (target != currentPolicyTarget() || target != networkPolicyTarget) {
                updateQuickProxy(refresh = true)
                return@launch
            }
            result.onSuccess {
                networkPolicy = it
                val dashboardStatusChanged = previousPolicy != null && previousPolicy != it.copy(
                    summary = previousPolicy.summary,
                    runtime = it.runtime?.copy(uptimeSeconds = previousPolicy.runtime?.uptimeSeconds ?: 0.0),
                )
                if (successMessage != null || dashboardStatusChanged) {
                    syncWebNetworkPolicy()
                }
                if (successMessage != null) toast(it.summary ?: successMessage)
            }.onFailure {
                networkPolicyError = (if (successMessage == null) "读取失败：" else "操作失败：") +
                    (it.message ?: "无法连接看板")
                if (successMessage != null) toast(networkPolicyError)
            }
            renderQuickProxy()
        }
    }

    private fun showCard(
        title: String,
        message: String,
        action: String? = null,
        run: (() -> Unit)? = null,
        showSettings: Boolean = false,
        stage: LoadingStage? = null,
    ) {
        binding.stateTitle.text = title
        binding.stateMessage.text = message
        binding.primaryButton.isVisible = action != null
        binding.primaryButton.text = action
        binding.primaryButton.setOnClickListener { run?.invoke() }
        binding.secondaryButton.isVisible = showSettings
        binding.secondaryButton.text = "设置"
        binding.secondaryButton.setOnClickListener { openSettings() }
        sessionCard.show(stage?.ordinal)
    }

    private fun showDashboard(state: BridgeUiState) {
        if (webView != null && webOrigin == state.proxyOrigin && webRevision == state.dashboardRevision) return
        val switching = webOrigin == state.proxyOrigin && webRevision != state.dashboardRevision
        hideDashboard()
        val view = makeWebView(state.proxyOrigin)
        webView = view
        webOrigin = state.proxyOrigin
        webRevision = state.dashboardRevision
        if (switching) view.clearCache(true)
        binding.webContainer.addView(view, 0, FrameLayout.LayoutParams(-1, -1))
        showCard("正在打开看板", "正在通过私网建立看板会话。", stage = LoadingStage.DASHBOARD)
        lifecycleScope.launch {
            val bootstrap = manager.bootstrapUrl(state.proxyOrigin).getOrNull()
            if (webView !== view) return@launch
            if (ConfigValidator.isAllowedWebViewUrl(bootstrap, state.proxyOrigin)) {
                view.loadUrl(requireNotNull(bootstrap))
            } else {
                hideDashboard()
                showCard("无法打开看板", "本地会话未能建立。", "重试", { render(manager.state.value) }, true)
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun makeWebView(origin: String): WebView = WebView(this).apply {
        setBackgroundColor(androidx.core.content.ContextCompat.getColor(context, R.color.xclaw_background))
        settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            cacheMode = WebSettings.LOAD_DEFAULT
            allowFileAccess = false
            allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            setSupportMultipleWindows(false)
        }
        downloads.attach(this, origin)
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            WebViewCompat.addWebMessageListener(this, "xclawApp", setOf(origin)) { view, message, source, mainFrame, _ ->
                if (mainFrame && source.toString() == origin && view === webView && view.isAttachedToWindow &&
                    isDashboardPage(view.url, origin) && message.data == "open_napcat" && app.unlocked
                ) {
                    napCatLauncher.launch(Intent(this@MainActivity, NapCatActivity::class.java))
                }
            }
        }
        webViewClient = object : WebViewClient() {
            private var mainFrameFailed = false

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val target = request.url.toString()
                if (ConfigValidator.isAllowedWebViewUrl(target, origin)) return false
                if (request.isForMainFrame) {
                    if (target.startsWith("blob:")) downloads.download(view, origin, target)
                    else openExternal(target)
                }
                return true
            }

            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                if (ConfigValidator.isAllowedWebViewUrl(request.url.toString(), origin)) return null
                return WebResourceResponse("text/plain", "UTF-8", 403, "Forbidden", emptyMap(), ByteArrayInputStream(byteArrayOf()))
            }

            override fun onPageStarted(view: WebView, url: String, favicon: android.graphics.Bitmap?) {
                if (webView === view) {
                    dashboardPageReady = false
                    mainFrameFailed = false
                }
                if (!ConfigValidator.isAllowedWebViewUrl(url, origin)) {
                    view.stopLoading()
                    openExternal(url)
                }
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (webView === view && request.isForMainFrame) {
                    mainFrameFailed = true
                    dashboardPageReady = false
                    stopRefresh()
                    showReconnect("看板连接中断")
                }
            }

            override fun onReceivedHttpError(view: WebView, request: WebResourceRequest, errorResponse: WebResourceResponse) {
                if (webView === view && request.isForMainFrame) {
                    mainFrameFailed = true
                    dashboardPageReady = false
                    stopRefresh()
                    showReconnect("看板连接异常")
                }
            }

            override fun onPageFinished(view: WebView, url: String) {
                if (webView === view && !mainFrameFailed && app.unlocked && ConfigValidator.isAllowedWebViewUrl(url, origin) &&
                    requestIsDashboard(url)
                ) {
                    stopRefresh()
                    sessionCard.hide()
                    downloads.onPageFinished(view)
                    syncWebViewAppCapabilities(view, manager.state.value.napcatConfigured)
                    if (isDashboardPage(url, origin) && isDashboardPage(view.url, webOrigin)) {
                        dashboardPageReady = true
                        syncAppearance(app.preferences)
                        if (pendingNetworkPolicyRefresh) syncWebNetworkPolicy()
                        dispatchPermissionJump()
                        dispatchLaunchIntent()
                    }
                }
            }
        }
    }

    private fun handlePermissionJumpResult(result: ActivityResult) {
        if (result.resultCode != RESULT_OK) return
        pendingPermissionJump = PermissionJumpTarget.fromIntent(result.data) ?: return
        dispatchPermissionJump()
    }

    private fun dispatchPermissionJump() {
        val target = pendingPermissionJump ?: return
        val view = webView ?: return
        if (app.unlocked && dashboardPageReady && view.isAttachedToWindow && isDashboardPage(view.url, webOrigin)) {
            view.evaluateJavascript(target.toBridgeScript(), null)
            pendingPermissionJump = null
        }
    }

    private fun syncWebViewAppCapabilities(view: WebView?, napcatConfigured: Boolean) {
        if (view != null && view === webView && view.isAttachedToWindow &&
            WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) && isDashboardPage(view.url, webOrigin)
        ) {
            view.evaluateJavascript("window.__xclawSetNapCatAvailable?.($napcatConfigured)", null)
        }
    }

    private fun requestIsDashboard(url: String): Boolean =
        url.toUri().path != "/__xclaw_app/bootstrap"

    private fun hideDashboard() {
        stopRefresh()
        dashboardPageReady = false
        val view = webView ?: return
        webView = null
        binding.webContainer.removeView(view)
        view.stopLoading()
        view.destroy()
    }

    private fun openSettings(showUpdate: Boolean = false) {
        if (app.unlocked && !appearanceBusy) {
            settingsLauncher.launch(Intent(this, SettingsActivity::class.java).putExtra(SettingsActivity.EXTRA_OPEN_UPDATE, showUpdate))
        }
    }

    private fun openAuthUrl(url: String) {
        if (ConfigValidator.normalizeTargetUrl(url).isFailure) return
        val uri = url.toUri().normalizeScheme()
        if (uri.scheme != "https") return
        try {
            CustomTabsIntent.Builder().build().launchUrl(this, uri)
        } catch (_: ActivityNotFoundException) {
            openExternal(url)
        }
    }

    private fun openExternal(url: String) {
        if (ConfigValidator.normalizeTargetUrl(url).isFailure) return
        try {
            startActivity(Intent(Intent.ACTION_VIEW, url.toUri().normalizeScheme()).addCategory(Intent.CATEGORY_BROWSABLE))
        } catch (_: ActivityNotFoundException) {
            toast("未找到可打开链接的浏览器")
        }
    }

    private fun pressBackAgain() {
        val now = SystemClock.elapsedRealtime()
        if (now - backPressedAt < 2_000) {
            finish()
        } else {
            backPressedAt = now
            toast("再按一次退出 Xclaw")
        }
    }

    private fun applyScreenSecurity(config: MobileConfig) {
        if (config.screenSecurityEnabled) window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        else window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
    }

    private fun refreshDashboard() {
        val view = webView
        if (!app.unlocked || view == null || sessionCard.isShowing) {
            stopRefresh()
            return
        }
        dashboardPageReady = false
        view.reload()
        refreshTimeout?.cancel()
        refreshTimeout = lifecycleScope.launch {
            delay(20_000)
            stopRefresh()
        }
    }

    private fun stopRefresh() {
        refreshTimeout?.cancel()
        refreshTimeout = null
        if (::binding.isInitialized) binding.swipeRefresh.isRefreshing = false
    }

    private fun showReconnect(message: String) {
        if (!app.unlocked) return
        binding.reconnectMessage.text = message
        binding.reconnectBanner.isVisible = true
    }

    private fun reconnect() {
        if (reconnecting || !app.unlocked) return
        reconnecting = true
        binding.reconnectButton.isEnabled = false
        lifecycleScope.launch {
            try {
                val config = withContext(Dispatchers.IO) { app.configStore.load().getOrThrow() }
                if (manager.isRunning() && dashboardPageReady) refreshDashboard()
                else {
                    hideDashboard()
                    manager.applyConfig(config, forceRestart = !manager.isRunning()).getOrThrow()
                    render(manager.state.value)
                }
                binding.reconnectBanner.isVisible = false
            } catch (error: kotlinx.coroutines.CancellationException) {
                throw error
            } catch (_: Exception) {
                showReconnect("重连失败，请重试")
            } finally {
                reconnecting = false
                binding.reconnectButton.isEnabled = true
            }
        }
    }

    private fun handleLaunchIntent(intent: Intent) {
        pendingOpenView = pendingOpenView || intent.getStringExtra(EXTRA_OPEN_VIEW) == "diagnostics"
        pendingOpenNapCat = pendingOpenNapCat || intent.getBooleanExtra(EXTRA_OPEN_NAPCAT, false)
        intent.removeExtra(EXTRA_OPEN_VIEW)
        intent.removeExtra(EXTRA_OPEN_NAPCAT)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleLaunchIntent(intent)
        dispatchLaunchIntent()
    }

    private fun dispatchLaunchIntent() {
        if (!app.unlocked || !lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)) return
        if (pendingOpenNapCat) {
            pendingOpenNapCat = false
            napCatLauncher.launch(Intent(this, NapCatActivity::class.java))
        }
        val view = webView
        if (pendingOpenView && dashboardPageReady && view != null && isDashboardPage(view.url, webOrigin)) {
            view.evaluateJavascript("window.__xclawOpenView?.(\"diagnostics\")", null)
            pendingOpenView = false
        }
    }

    override fun onResume() {
        super.onResume()
        applyScreenSecurity(app.preferences)
        if (!app.unlocked && entered) {
            entered = false
            appearanceDialog?.dismiss()
            updateQuickProxy()
            hideDashboard()
            binding.topBar.isVisible = false
            binding.reconnectBanner.isVisible = false
            renderUpdateNotice(null)
            loadConfig()
        } else if (app.unlocked) {
            if (!readingConfig && !startupFailed && pendingBridgeState == null &&
                manager.state.value.profileId == app.preferences.profileId
            ) {
                render(manager.state.value)
                updateQuickProxy(refresh = true)
            }
            syncAppearance(app.preferences)
        }
        lifecycleScope.launch { lifecycle.withResumed { dispatchLaunchIntent() } }
    }

    override fun onStart() {
        super.onStart()
        webView?.onResume()
        if (app.unlocked) dispatchPermissionJump()
    }

    override fun onStop() {
        webView?.onPause()
        super.onStop()
    }

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        if (level >= ComponentCallbacks2.TRIM_MEMORY_RUNNING_CRITICAL) {
            runCatching { webView?.clearCache(false) }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        downloads.saveState(outState)
        outState.putBoolean(EXTRA_OPEN_VIEW, pendingOpenView)
        outState.putBoolean(EXTRA_OPEN_NAPCAT, pendingOpenNapCat)
        pendingPermissionJump?.let { outState.putParcelable(STATE_PERMISSION_JUMP, it.toIntent()) }
        super.onSaveInstanceState(outState)
    }

    override fun onDestroy() {
        appearanceDialog?.dismiss()
        proxyDialog?.dismiss()
        hideDashboard()
        super.onDestroy()
    }

    companion object {
        internal const val EXTRA_OPEN_VIEW = "open_view"
        internal const val EXTRA_OPEN_NAPCAT = "open_napcat"
        const val STATE_PERMISSION_JUMP = "pendingPermissionJump"

        internal fun isDashboardPage(url: String?, origin: String): Boolean =
            ConfigValidator.isAllowedWebViewUrl(url, origin) &&
                when (url?.toUri()?.path) {
                    "/", "/classic" -> true
                    else -> false
                }
    }
}
