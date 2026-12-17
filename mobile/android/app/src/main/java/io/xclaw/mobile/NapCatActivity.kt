package io.xclaw.mobile

import android.content.Intent
import android.graphics.Bitmap
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.view.Gravity
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.isInvisible
import androidx.core.view.isVisible
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.google.android.material.button.MaterialButton
import io.xclaw.mobile.databinding.ActivityNapcatBinding
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

class NapCatActivity : AppCompatActivity() {
    private val app get() = application as XclawApplication
    private val manager get() = app.bridgeManager
    private lateinit var api: NapCatApiClient
    private lateinit var transport: NapCatTransport
    private lateinit var binding: ActivityNapcatBinding
    private lateinit var stateCard: SessionLoadingCard
    private lateinit var logs: NapCatLogPanel

    private val reload = MutableStateFlow(0)
    private val requestLock = Mutex()
    private var page: CoroutineScope? = null
    private var revision: Long? = null
    private var credential: String? = null
    private var tokenHash: String? = null
    private var poll: Job? = null
    private var details: Job? = null

    private var status: NapCatLoginStatus? = null
    private var account: NapCatAccountInfo? = null
    private var autoLoginUin: String? = null
    private var statusError = ""
    private var quickLoginBusy = false
    private var autoLoginBusy = false

    private var qrUrl = ""
    private var qrBitmap: Bitmap? = null
    private var qrRender: Job? = null
    private var qrRefreshing = false
    private var qrRestarting = false
    private var qrError = ""

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (!app.unlocked) {
            finish()
            return
        }
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        binding = ActivityNapcatBinding.inflate(layoutInflater)
        setContentView(binding.root)
        applyLightSystemBars(binding.root)
        stateCard = SessionLoadingCard(binding.stateCard)
        logs = NapCatLogPanel(
            this, binding,
            currentCredential = { credential },
            reauthenticate = ::renewLogCredential,
            listFiles = { authorized(api::getLogList) },
            readFile = { id -> authorized { api.getLogContent(it, id) } },
            authenticationError = ::handleAuthenticationError,
        )
        binding.backButton.setOnClickListener { finish() }
        binding.openWebui.setOnClickListener { startActivity(Intent(this, NapCatWebViewActivity::class.java)) }
        binding.settingsButton.setOnClickListener { startActivity(Intent(this, SettingsActivity::class.java)) }
        binding.refreshButton.setOnClickListener { reloadPage() }
        binding.authButton.setOnClickListener { page?.launch { submitAuthentication() } }
        binding.refreshQrButton.setOnClickListener { page?.launch { refreshQr() } }
        binding.saveQrButton.setOnClickListener { page?.launch { saveQr() } }
        binding.autoLoginButton.setOnClickListener {
            account?.uin?.takeIf(String::isNotBlank)?.let { uin -> page?.launch { updateAutoLogin(uin) } }
        }
        binding.cancelAutoLoginButton.setOnClickListener { page?.launch { updateAutoLogin("") } }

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
                            qrRender?.cancel()
                            page = null
                        }
                    }
                }
            }
        }
    }

    override fun onStop() {
        if (::binding.isInitialized) {
            logs.stop()
            poll?.cancel()
            tokenHash = null
            binding.napcatTokenInput.text?.clear()
            binding.totpInput.text?.clear()
            qrRender?.cancel()
            qrUrl = ""
            qrBitmap = null
            binding.qrImage.setImageDrawable(null)
        }
        super.onStop()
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
            revision = wantedRevision
            credential = null
            tokenHash = null
            binding.napcatTokenInput.text?.clear()
            binding.totpInput.text?.clear()
            logs.reset()
        }
        binding.authCard.isVisible = false
        binding.mainContent.isVisible = false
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
        api = NapCatApiClient(transport)
        showState("正在打开 NapCat", "已接入私网代理。", 0)
        if (credential == null) {
            showState("正在鉴权", "正在读取本机加密配置并登录 NapCat。", 1)
            try {
                val hash = tokenHash ?: withContext(Dispatchers.IO) { loadSavedHash() }
                if (hash == null) {
                    showAuth("请输入 NapCat WebUI Token。")
                    return
                }
                tokenHash = hash
                if (!acceptLogin(withContext(Dispatchers.IO) { api.loginWithHash(hash) })) return
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                if (!handleAuthenticationError(error)) {
                    showState("无法打开 NapCat", error.message ?: "请检查私网连接后重试。", settings = true)
                }
                return
            }
        }
        openContent()
    }

    private fun loadSavedHash(): String? = app.configStore.loadNapCatToken().getOrThrow()
        .takeIf(String::isNotBlank)?.let(api::hashToken)

    private fun showState(title: String, message: String, step: Int? = null, settings: Boolean = false) {
        binding.stateTitle.text = title
        binding.stateMessage.text = message
        binding.settingsButton.isVisible = settings
        stateCard.show(step)
    }

    private fun showAuth(message: String, twoFactor: Boolean = false) {
        credential = null
        poll?.cancel()
        details?.cancel()
        logs.stop()
        updateQr("")
        binding.mainContent.isVisible = false
        stateCard.hide()
        binding.authMessage.text = message
        binding.totpField.isVisible = twoFactor
        binding.authCard.isVisible = true
    }

    private fun handleAuthenticationError(error: Exception): Boolean {
        when (error) {
            is NapCatTwoFactorRequiredException -> showAuth("请输入 6 位动态验证码。", twoFactor = true)
            is NapCatUnauthorizedException -> {
                tokenHash = null
                showAuth("NapCat 鉴权已过期，请重新输入 Token。")
            }
            is NapCatLoginRejectedException -> {
                if (!binding.totpField.isVisible) tokenHash = null
                showAuth(error.message.orEmpty(), twoFactor = binding.totpField.isVisible)
            }
            else -> return false
        }
        return true
    }

    private fun acceptLogin(result: NapCatAuthentication): Boolean = when (result) {
        is NapCatAuthentication.Authenticated -> {
            credential = result.credential
            true
        }
        NapCatAuthentication.RequiresTwoFactor -> {
            showAuth("请输入 6 位动态验证码。", twoFactor = true)
            false
        }
    }

    private suspend fun submitAuthentication() {
        if (!binding.authButton.isEnabled) return
        val input = binding.napcatTokenInput.text
        val hasTypedToken = !input.isNullOrBlank()
        val twoFactor = binding.totpField.isVisible
        val totp = binding.totpInput.text?.toString().orEmpty()
        if (twoFactor && (totp.length != 6 || totp.any { it !in '0'..'9' })) {
            binding.authMessage.text = "请输入 6 位数字验证码。"
            return
        }
        setAuthEnabled(false)
        val save = binding.saveToken.isChecked && hasTypedToken
        try {
            val hash = when {
                hasTypedToken -> api.hashToken(input.toString().trim())
                tokenHash != null -> tokenHash
                twoFactor -> withContext(Dispatchers.IO) { loadSavedHash() }
                else -> null
            }
            if (hash == null) {
                binding.authMessage.text = "请输入 NapCat WebUI Token。"
                return
            }
            tokenHash = hash
            val result = withContext(Dispatchers.IO) { api.loginWithHash(hash, totp) }
            if (!acceptLogin(result)) return
            if (save) {
                val tokenToSave = input.toString().trim()
                input?.clear()
                val saved = withContext(Dispatchers.IO) { app.configStore.saveNapCatToken(tokenToSave).isSuccess }
                if (!saved) toast("无法保存 NapCat Token")
            }
            binding.napcatTokenInput.text?.clear()
            binding.totpInput.text?.clear()
            openContent()
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            if (!handleAuthenticationError(error)) binding.authMessage.text = error.message ?: "无法登录 NapCat"
        } finally {
            setAuthEnabled(true)
        }
    }

    private fun setAuthEnabled(enabled: Boolean) {
        binding.authButton.isEnabled = enabled
        binding.napcatTokenInput.isEnabled = enabled
        binding.totpInput.isEnabled = enabled
        binding.saveToken.isEnabled = enabled
    }

    private suspend fun <T> authorized(operation: (String) -> T): T = requestLock.withLock {
        val current = credential ?: throw NapCatUnauthorizedException()
        val knownHash = tokenHash
        val jobContext = currentCoroutineContext()
        val result = withContext(Dispatchers.IO) {
            api.withFreshCredential(current, reauthenticate = {
                jobContext.ensureActive()
                val hash = knownHash ?: loadSavedHash() ?: throw NapCatUnauthorizedException()
                api.loginWithHash(hash)
            }) {
                jobContext.ensureActive()
                operation(it)
            }
        }
        if (credential != current) throw CancellationException("NapCat 会话已切换")
        credential = result.credential
        result.value
    }

    private suspend fun renewLogCredential(expired: String) {
        authorized { current -> if (current == expired) throw NapCatUnauthorizedException() }
    }

    private suspend fun <T> request(showError: (String) -> Unit, block: suspend () -> T): T? = try {
        block()
    } catch (error: CancellationException) {
        throw error
    } catch (error: Exception) {
        if (!handleAuthenticationError(error)) showError(error.message ?: "无法访问 NapCat")
        null
    }

    private suspend fun openContent() {
        binding.authCard.isVisible = false
        showState("正在读取 QQ 状态", "正在同步登录状态与二维码。", 2)
        status = null
        account = null
        autoLoginUin = null
        statusError = ""
        qrError = ""
        qrRefreshing = false
        qrRestarting = false
        renderQuickAccounts(emptyList())
        updateQr("")
        refreshStatus()
        if (credential == null) return

        stateCard.hide()
        binding.mainContent.isVisible = true
        page?.let { logs.start(it, transport) }
        poll = page?.launch {
            while (isActive && status?.isLogin != true && credential != null) {
                delay(2_500)
                if (status?.isLogin != true) refreshStatus()
            }
        }
    }

    private suspend fun refreshStatus() {
        val fresh = request({ statusError = it }) { authorized(api::checkLoginStatus) }
        if (fresh != null) {
            val previous = status
            status = fresh
            statusError = ""
            if (!qrRefreshing) {
                val waitingForWorker = fresh.loginPhase == "reconnecting"
                qrRestarting = waitingForWorker
                when {
                    fresh.isLogin || waitingForWorker -> updateQr("")
                    fresh.qrcodeUrl.isNotBlank() -> updateQr(fresh.qrcodeUrl)
                    fresh.isOffline && previous?.isOffline != true -> updateQr("")
                }
            }
            if (previous == null || previous.isLogin != fresh.isLogin || previous.isOffline != fresh.isOffline) {
                details?.cancel()
                details = page?.launch { loadDetails(fresh) }
            }
        }
        renderStatus()
    }

    private suspend fun loadDetails(snapshot: NapCatLoginStatus) {
        if (snapshot.isLogin || snapshot.isOffline) {
            account = request({ statusError = it }) { authorized(api::getLoginInfo) }
            renderStatus()
        }
        if (credential == null) return
        autoLoginUin = request({ statusError = it }) { authorized(api::getAutoLoginUin) }
        renderStatus()
        if (snapshot.isLogin || credential == null) return
        renderQuickAccounts(request({ statusError = it }) { authorized(api::getQuickLoginList) }.orEmpty())
        if (qrUrl.isEmpty() && !qrRestarting && !snapshot.awaitingConfirmation() && credential != null) {
            val url = request({ qrError = it }) { authorized(api::getQrCode) }
            if (!qrRefreshing && qrUrl.isEmpty() && status?.isLogin != true && !url.isNullOrBlank()) updateQr(url)
        }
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
        renderQr()
    }

    private fun NapCatLoginStatus.awaitingConfirmation(): Boolean =
        !isLogin && !isOffline && (qrLoginAccepted || loginPhase == "qrcode_scanned" || loginPhase == "initializing")

    private fun rounded(color: Int, radius: Float) = GradientDrawable().apply {
        setColor(ContextCompat.getColor(this@NapCatActivity, color))
        cornerRadius = radius * resources.displayMetrics.density
    }

    private suspend fun updateAutoLogin(uin: String) {
        if (autoLoginBusy || status?.isLogin != true || autoLoginUin == null) return
        autoLoginBusy = true
        renderStatus()
        try {
            request({ statusError = it }) { authorized { api.setAutoLoginUin(it, uin) } }?.let {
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
            request({ statusError = it }) { authorized { api.requestQuickLogin(it, uin) } }?.let { refreshStatus() }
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

    private fun updateQr(url: String) {
        if (url == qrUrl) return
        qrUrl = url
        qrRender?.cancel()
        qrBitmap = null
        binding.qrImage.setImageDrawable(null)
        if (url.isNotEmpty()) {
            qrError = ""
            qrRender = page?.launch {
                qrBitmap = withContext(Dispatchers.Default) {
                    runCatching { NapCatQrRenderer.render(url) }.getOrNull()
                }
                if (qrBitmap == null) qrError = "无法生成二维码，请刷新重试。"
                binding.qrImage.setImageBitmap(qrBitmap)
                renderQr()
            }
        }
        renderQr()
    }

    private fun renderQr() {
        val pending = status?.awaitingConfirmation() == true
        binding.qrImage.isInvisible = qrBitmap == null
        binding.qrProgress.isVisible = qrRefreshing || qrRestarting
        binding.saveQrButton.isEnabled = qrBitmap != null && !qrRefreshing && !pending
        binding.refreshQrButton.isEnabled = !qrRefreshing
        binding.qrStatus.text = when {
            qrRefreshing -> "二维码刷新中…"
            qrRestarting -> "NapCat 正在重连，等待新的二维码…"
            pending -> "已扫码，请在手机 QQ 确认"
            qrError.isNotBlank() -> qrError
            qrBitmap != null -> "请使用手机 QQ 扫码"
            else -> "正在等待 QQ 登录二维码"
        }
    }

    private suspend fun refreshQr() {
        if (qrRefreshing || status?.isLogin == true) return
        qrRefreshing = true
        qrError = ""
        updateQr("")
        renderQr()
        try {
            val refreshed = request({ qrError = it }) { authorized(api::refreshQrCode) }
            if (refreshed != null && status?.isLogin != true) {
                qrRestarting = refreshed.restarting
                updateQr(refreshed.qrcodeUrl)
            }
        } finally {
            qrRefreshing = false
            renderQr()
        }
    }

    private suspend fun saveQr() {
        val bitmap = qrBitmap ?: return
        val png = withContext(Dispatchers.Default) { runCatching { NapCatQrRenderer.encodePng(bitmap) }.getOrNull() }
        if (png == null) toast("无法生成二维码图片") else exportNapCatQrPng(png)
    }

    private data class Route(
        val state: String,
        val message: String,
        val configured: Boolean,
        val origin: String,
        val revision: Long,
    ) {
        constructor(ui: BridgeUiState) : this(ui.state, ui.message, ui.napcatConfigured, ui.napcatProxyOrigin, ui.napcatRevision)
        val ready get() = state == "running" && origin.isNotEmpty()
    }
}
