package io.xclaw.mobile

import android.content.ComponentCallbacks2
import android.content.Intent
import android.os.Bundle
import android.view.Gravity
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.isVisible
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.google.android.material.button.MaterialButton
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import io.xclaw.mobile.databinding.ActivityNapcatBinding
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class NapCatActivity : AppCompatActivity() {
    private val app get() = application as XclawApplication
    private val manager get() = app.bridgeManager
    private lateinit var auth: NapCatAuthenticationController
    private lateinit var qr: NapCatQrController
    private lateinit var contacts: NapCatContactsDialog
    private lateinit var panels: NapCatSettingsPanels
    private val credential get() = auth.credential
    private val api get() = auth.api
    private lateinit var transport: NapCatTransport
    private lateinit var binding: ActivityNapcatBinding
    private lateinit var stateCard: SessionLoadingCard
    private lateinit var logs: NapCatLogPanel
    private val permissionJumpLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        if (result.resultCode == RESULT_OK) {
            setResult(RESULT_OK, result.data)
            finish()
        }
    }

    private val reload = MutableStateFlow(0)
    private var page: CoroutineScope? = null
    private var revision: Long? = null
    private var poll: Job? = null
    private var details: Job? = null
    private var management: Job? = null
    private var onlineDetails: Job? = null

    private var status: NapCatLoginStatus? = null
    private var account: NapCatAccountInfo? = null
    private var autoLoginUin: String? = null
    private var statusError = ""
    private var quickLoginBusy = false
    private var autoLoginBusy = false
    private var restartBusy = false
    private var selectedTab = NapCatTab.STATUS
    private var contentReady = false
    private var accountManagementExpanded = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (redirectIfLocked()) return
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        binding = ActivityNapcatBinding.inflate(layoutInflater)
        setContentView(binding.root)
        applySystemBars(binding.root)
        stateCard = SessionLoadingCard(binding.stateCard)
        auth = NapCatAuthenticationController(this, binding, app.configStore, ::showAuth, ::openContent)
        qr = NapCatQrController(this, binding, auth, { page }, { status })
        contacts = NapCatContactsDialog(this, binding, auth)
        panels = NapCatSettingsPanels(this, binding, auth, { page }, { status?.isLogin == true })
        logs = NapCatLogPanel(
            this, binding,
            currentCredential = { credential },
            reauthenticate = auth::renewLogCredential,
            listFiles = { auth.authorized(api::getLogList) },
            readFile = { id -> auth.authorized { api.getLogContent(it, id) } },
            authenticationError = auth::handleAuthenticationError,
        )
        selectedTab = NapCatTab.entries.getOrElse(savedInstanceState?.getInt(STATE_TAB) ?: 0) { NapCatTab.STATUS }
        accountManagementExpanded = savedInstanceState?.getBoolean(STATE_ACCOUNT_MANAGEMENT) == true
        binding.pageTabs.check(when (selectedTab) {
            NapCatTab.STATUS -> R.id.tab_status
            NapCatTab.CONFIG -> R.id.tab_config
            NapCatTab.LOGS -> R.id.tab_logs
        })
        binding.pageTabs.addOnButtonCheckedListener { _, id, checked ->
            if (checked) {
                selectedTab = when (id) {
                    R.id.tab_config -> NapCatTab.CONFIG
                    R.id.tab_logs -> NapCatTab.LOGS
                    else -> NapCatTab.STATUS
                }
                renderTabs()
            }
        }
        binding.accountManagementToggle.setOnClickListener {
            accountManagementExpanded = !accountManagementExpanded
            renderAccountManagement()
        }
        binding.backButton.setOnClickListener { finish() }
        binding.openWebui.setOnClickListener { permissionJumpLauncher.launch(Intent(this, NapCatWebViewActivity::class.java)) }
        binding.settingsButton.setOnClickListener { permissionJumpLauncher.launch(Intent(this, SettingsActivity::class.java)) }
        binding.refreshButton.setOnClickListener { reloadPage() }
        binding.authButton.setOnClickListener { page?.launch { auth.submitAuthentication() } }
        binding.autoLoginButton.setOnClickListener {
            account?.uin?.takeIf(String::isNotBlank)?.let { uin -> page?.launch { updateAutoLogin(uin) } }
        }
        binding.cancelAutoLoginButton.setOnClickListener { page?.launch { updateAutoLogin("") } }
        binding.restartButton.setOnClickListener { confirmRestart() }
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                val routes = manager.state.map(::Route).distinctUntilChanged()
                combine(routes, reload) { route, _ -> route }.collectLatest { route ->
                    coroutineScope {
                        page = this
                        try {
                            openPage(route)
                            awaitCancellation()
                        } finally {
                            logs.stop()
                            poll?.cancel()
                            details?.cancel()
                            qr.close()
                            clearManagement()
                            page = null
                        }
                    }
                }
            }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putInt(STATE_TAB, selectedTab.ordinal)
        outState.putBoolean(STATE_ACCOUNT_MANAGEMENT, accountManagementExpanded)
    }

    override fun onResume() {
        super.onResume()
        redirectIfLocked()
    }

    override fun onStop() {
        if (::binding.isInitialized) {
            logs.stop()
            poll?.cancel()
            auth.clearHash()
            binding.napcatTokenInput.text?.clear()
            binding.totpInput.text?.clear()
            qr.close()
            contacts.dismiss()
        }
        super.onStop()
    }

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        if (level >= ComponentCallbacks2.TRIM_MEMORY_UI_HIDDEN && ::contacts.isInitialized) contacts.trimMemory()
    }

    override fun onDestroy() {
        if (::qr.isInitialized) qr.close()
        super.onDestroy()
    }

    private fun reloadPage() {
        val scope = page ?: return
        if (Route(manager.state.value).ready) {
            reload.value++
        } else {
            scope.launch {
                showState("正在连接私网代理", "正在检查 NapCat 配置。", 0)
                val config = withContext(Dispatchers.IO) { app.configStore.load().getOrNull() }
                if (config == null) {
                    showState("无法读取配置", "请在设置中检查本机加密配置。", settings = true)
                } else {
                    manager.applyConfig(config)
                    reload.value++
                }
            }
        }
    }

    private suspend fun openPage(route: Route) {
        val wantedRevision = route.revision.takeIf { route.ready }
        if (revision != wantedRevision) {
            if (revision != null) accountManagementExpanded = false
            revision = wantedRevision
            auth.clearSession()
            binding.napcatTokenInput.text?.clear()
            binding.totpInput.text?.clear()
            logs.reset()
        }
        binding.authCard.isVisible = false
        renderTabs(ready = false)
        clearManagement()
        if (!route.ready) {
            when {
                !route.configured -> showState("未配置 NapCat", "请在设置中填写 NapCat WebUI 地址。", settings = true)
                route.state == "connecting" -> showState("正在连接私网代理", "正在等待 Tailscale 连接。", 0)
                route.state == "needs_login" -> showState("等待 Tailscale 授权", "请返回看板完成 Tailscale 授权。")
                route.state == "running" -> showState("NapCat 代理未就绪", "请检查 NapCat WebUI 地址后重试。", settings = true)
                else -> showState("Tailscale 尚未连接", route.message.ifBlank { "请在设置中连接 Tailscale。" }, settings = true)
            }
            return
        }
        transport = manager.napCatTransport(route.revision)
        auth.configure(transport, route.profileId)
        showState("正在打开 NapCat", "已接入私网代理。", 0)
        if (credential == null) {
            showState("正在鉴权", "正在读取本机加密配置并登录 NapCat。", 1)
            try {
                if (!auth.loginSaved()) return
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                if (!auth.handleAuthenticationError(error)) {
                    showState("无法打开 NapCat", error.message ?: "请检查私网连接后重试。", settings = true)
                }
                return
            }
        }
        openContent()
    }

    private fun showState(title: String, message: String, step: Int? = null, settings: Boolean = false) {
        binding.authCard.isVisible = false
        renderTabs(ready = false)
        binding.stateTitle.text = title
        binding.stateMessage.text = message
        binding.settingsButton.isVisible = settings
        stateCard.show(step)
    }

    private fun showAuth(message: String, twoFactor: Boolean = false) {
        auth.clearCredential()
        poll?.cancel()
        details?.cancel()
        renderTabs(ready = false)
        clearManagement()
        qr.updateQr("")
        stateCard.hide()
        binding.authMessage.text = message
        binding.totpField.isVisible = twoFactor
        binding.authCard.isVisible = true
    }

    private suspend fun openContent() {
        binding.authCard.isVisible = false
        showState("正在读取 QQ 状态", "正在同步登录状态与二维码。", 2)
        status = null
        account = null
        autoLoginUin = null
        statusError = ""
        qr.reset()
        renderQuickAccounts(emptyList())
        refreshStatus()
        if (credential == null) return

        stateCard.hide()
        renderTabs(ready = true)
        management = page?.launch { panels.loadManagement() }
        poll = page?.launch {
            while (isActive && status?.isLogin != true && credential != null) {
                delay(2_500)
                if (status?.isLogin != true) refreshStatus()
            }
        }
    }

    private suspend fun refreshStatus() {
        val fresh = auth.request({ statusError = it }) { auth.authorized(api::checkLoginStatus) }
        if (fresh != null) {
            val previous = status
            status = fresh
            statusError = ""
            qr.onStatusChanged(fresh, previous)
            if (previous == null || previous.isLogin != fresh.isLogin || previous.isOffline != fresh.isOffline) {
                details?.cancel()
                details = page?.launch { loadDetails(fresh) }
            }
            if (previous?.isLogin != fresh.isLogin) {
                onlineDetails?.cancel()
                if (fresh.isLogin) onlineDetails = page?.launch { loadOnlineDetails() }
                else clearOnlineDetails()
            }
            if (previous == null && binding.mainContent.isVisible && !panels.hasRuntimeConfig) {
                management?.cancel()
                management = page?.launch { panels.loadManagement() }
            }
        }
        renderStatus()
    }

    private suspend fun loadDetails(snapshot: NapCatLoginStatus) {
        if (snapshot.isLogin || snapshot.isOffline) {
            account = auth.request({ statusError = it }) { auth.authorized(api::getLoginInfo) }
            renderStatus()
        }
        if (credential == null) return
        autoLoginUin = auth.request({ statusError = it }) { auth.authorized(api::getAutoLoginUin) }
        renderStatus()
        if (snapshot.isLogin || credential == null) return
        renderQuickAccounts(auth.request({ statusError = it }) { auth.authorized(api::getQuickLoginList) }.orEmpty())
        qr.loadIfNeeded(snapshot)
        renderStatus()
    }

    private fun renderStatus() {
        val current = status
        val online = current?.isLogin == true
        val pending = current?.awaitingConfirmation() == true
        val (label, color, tint) = when {
            online -> Triple("在线", R.color.xclaw_direct, R.color.xclaw_loading_complete)
            pending -> Triple("已扫码待确认", R.color.xclaw_pending, R.color.napcat_pending_tint)
            current?.isOffline == true -> Triple("已离线", R.color.xclaw_muted, R.color.napcat_offline_tint)
            else -> Triple("未登录", R.color.xclaw_muted, R.color.napcat_offline_tint)
        }
        binding.statusLabel.text = label
        binding.statusLabel.setTextColor(ContextCompat.getColor(this, color))
        binding.statusDot.background = rounded(color, 8f)
        binding.statusBadge.background = rounded(tint, 20f)
        val user = account
        binding.accountName.text = user?.nick.orEmpty().ifBlank { if (online) "QQ 账号" else "" }
        binding.accountName.isVisible = binding.accountName.text.isNotEmpty()
        binding.accountUin.text = user?.uin.orEmpty().let { if (it.isBlank()) "" else "QQ $it" }
        binding.accountUin.isVisible = binding.accountUin.text.isNotEmpty()
        val automatic = autoLoginUin
        binding.autoLoginStatus.text = when {
            automatic == null -> "自动登录配置暂不可用"
            automatic.isBlank() -> "未设置自动登录"
            else -> "自动登录 QQ $automatic"
        }
        val error = current?.loginError.orEmpty().ifBlank { statusError }
        binding.statusError.text = error
        binding.statusError.isVisible = error.isNotBlank()
        binding.autoLoginButton.isVisible = online && !user?.uin.isNullOrBlank() && automatic != null && automatic != user?.uin
        binding.autoLoginButton.isEnabled = !autoLoginBusy
        binding.cancelAutoLoginButton.isVisible = online && !automatic.isNullOrBlank()
        binding.cancelAutoLoginButton.isEnabled = !autoLoginBusy
        binding.qrCard.isVisible = !online
        binding.quickCard.isVisible = !online && binding.quickAccounts.childCount > 0
        binding.restartButton.isEnabled = credential != null && !restartBusy
        binding.contactShortcuts.isVisible = online
        binding.networkCard.isVisible = online
        renderAccountManagement()
        contacts.render()
        qr.renderQr()
    }

    private fun renderTabs(ready: Boolean = contentReady) {
        contentReady = ready
        val visibility = NapCatTabVisibility(selectedTab, ready)
        if (!visibility.showLogs) logs.stop()
        binding.mainContent.isVisible = visibility.showTabs
        binding.gatePage.isVisible = !visibility.showTabs
        binding.statusPage.isVisible = visibility.showStatus
        binding.configPage.isVisible = visibility.showConfig
        binding.logsPage.isVisible = visibility.showLogs
        if (visibility.showLogs) {
            page?.let { logs.start(it, transport) }
        }
    }

    private fun renderAccountManagement() {
        binding.accountManagement.isVisible = accountManagementExpanded
        binding.accountManagementToggle.text = "账号管理（自动登录 / 重启）" +
            if (accountManagementExpanded) " ▴" else " ▾"
    }

    private fun clearManagement() {
        management?.cancel()
        onlineDetails?.cancel()
        contacts.dismiss()
        contacts.clearContacts()
        panels.clear()
    }

    private fun clearOnlineDetails() {
        contacts.clearContacts()
        panels.clearNetwork()
    }

    private suspend fun loadOnlineDetails() {
        panels.loadNetwork()
        if (credential != null) contacts.load()
    }

    private fun confirmRestart() {
        if (restartBusy || credential == null) return
        contacts.showManagementDialog(MaterialAlertDialogBuilder(this)
            .setTitle("重启 NapCat？")
            .setMessage("QQ 和 OneBot 连接会暂时中断。")
            .setNegativeButton("取消", null)
            .setPositiveButton("重启") { _, _ -> page?.launch { restart() } }
            .create())
    }

    private suspend fun restart() {
        if (restartBusy || credential == null) return
        restartBusy = true
        renderStatus()
        try {
            auth.request({ toast("重启失败：$it") }) { auth.authorized(api::restartNapCat) } ?: return
            toast("已请求重启 NapCat")
            poll?.cancel()
            details?.cancel()
            clearManagement()
            showState("NapCat 正在重启", "正在等待服务恢复。", 2)
            delay(2_000)
            reloadPage()
        } finally {
            restartBusy = false
            renderStatus()
        }
    }

    private suspend fun updateAutoLogin(uin: String) {
        if (autoLoginBusy || status?.isLogin != true || autoLoginUin == null) return
        autoLoginBusy = true
        renderStatus()
        try {
            auth.request({ statusError = it }) { auth.authorized { api.setAutoLoginUin(it, uin) } }?.let {
                autoLoginUin = uin
                statusError = ""
            }
        } finally {
            autoLoginBusy = false
            renderStatus()
        }
    }

    private fun renderQuickAccounts(accounts: List<NapCatQuickAccount>) {
        binding.quickAccounts.removeAllViews()
        for (account in accounts) {
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            val label = TextView(this).apply {
                text = account.nick.ifBlank { "QQ 账号" } + "\n" + account.uin
                setTextColor(ContextCompat.getColor(this@NapCatActivity, R.color.xclaw_ink))
                textSize = 14f
            }
            val button = MaterialButton(this, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
                text = "一键登录"
                setOnClickListener { page?.launch { quickLogin(account.uin) } }
            }
            row.addView(label, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            row.addView(button)
            binding.quickAccounts.addView(row)
        }
        binding.quickCard.isVisible = status?.isLogin != true && accounts.isNotEmpty()
    }

    private suspend fun quickLogin(uin: String) {
        if (quickLoginBusy || status?.isLogin == true) return
        quickLoginBusy = true
        setQuickLoginEnabled(false)
        try {
            auth.request({ statusError = it }) { auth.authorized { api.requestQuickLogin(it, uin) } }?.let { refreshStatus() }
        } finally {
            quickLoginBusy = false
            setQuickLoginEnabled(true)
            renderStatus()
        }
    }

    private fun setQuickLoginEnabled(enabled: Boolean) {
        for (index in 0 until binding.quickAccounts.childCount) {
            (binding.quickAccounts.getChildAt(index) as LinearLayout).getChildAt(1).isEnabled = enabled
        }
    }

    private companion object {
        const val STATE_TAB = "selected_tab"
        const val STATE_ACCOUNT_MANAGEMENT = "account_management_expanded"
    }

    private data class Route(
        val state: String,
        val message: String,
        val configured: Boolean,
        val origin: String,
        val revision: Long,
        val profileId: String,
    ) {
        constructor(ui: BridgeUiState) : this(ui.state, ui.message, ui.napcatConfigured, ui.napcatProxyOrigin, ui.napcatRevision, ui.profileId)
        val ready get() = state == "running" && origin.isNotEmpty()
    }
}
