package io.xclaw.mobile

import android.content.ComponentCallbacks2
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.ArrayAdapter
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.isInvisible
import androidx.core.view.isVisible
import androidx.core.widget.doAfterTextChanged
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.google.android.material.button.MaterialButton
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.materialswitch.MaterialSwitch
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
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
    private val permissionJumpLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        if (result.resultCode == RESULT_OK) {
            setResult(RESULT_OK, result.data)
            finish()
        }
    }

    private val reload = MutableStateFlow(0)
    private val requestLock = Mutex()
    private var page: CoroutineScope? = null
    private var revision: Long? = null
    private var credential: String? = null
    private var tokenHash: String? = null
    private var poll: Job? = null
    private var details: Job? = null
    private var management: Job? = null
    private var onlineDetails: Job? = null
    private var managementDialog: AlertDialog? = null

    private var status: NapCatLoginStatus? = null
    private var account: NapCatAccountInfo? = null
    private var autoLoginUin: String? = null
    private var statusError = ""
    private var quickLoginBusy = false
    private var autoLoginBusy = false
    private var restartBusy = false
    private var friends: List<NapCatContactItem>? = null
    private var groups: List<NapCatContactItem>? = null
    private var friendsUnavailable = false
    private var groupsUnavailable = false
    private var networkConfig: NapCatOb11Config? = null
    private var networkError = ""
    private var networkBusy = false
    private var runtimeConfig: NapCatRuntimeConfig? = null
    private var runtimeError = ""
    private var runtimeBusy = false
    private var renderingRuntime = false

    private val consoleButtons = listOf(R.id.console_debug, R.id.console_info, R.id.console_error)
    private val consoleLevels get() = NapCatApiClient.consoleLogLevels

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
        binding.openWebui.setOnClickListener { permissionJumpLauncher.launch(Intent(this, NapCatWebViewActivity::class.java)) }
        binding.settingsButton.setOnClickListener { permissionJumpLauncher.launch(Intent(this, SettingsActivity::class.java)) }
        binding.refreshButton.setOnClickListener { reloadPage() }
        binding.authButton.setOnClickListener { page?.launch { submitAuthentication() } }
        binding.refreshQrButton.setOnClickListener { page?.launch { refreshQr() } }
        binding.saveQrButton.setOnClickListener { page?.launch { saveQr() } }
        binding.autoLoginButton.setOnClickListener {
            account?.uin?.takeIf(String::isNotBlank)?.let { uin -> page?.launch { updateAutoLogin(uin) } }
        }
        binding.cancelAutoLoginButton.setOnClickListener { page?.launch { updateAutoLogin("") } }
        binding.restartButton.setOnClickListener { confirmRestart() }
        binding.friendsButton.setOnClickListener { friends?.let { showContacts("好友", "QQ 号", it, "private") } }
        binding.groupsButton.setOnClickListener { groups?.let { showContacts("群聊", "群号", it, "group") } }
        binding.consoleLevel.addOnButtonCheckedListener { _, id, checked ->
            if (checked && !renderingRuntime) {
                consoleLevels.getOrNull(consoleButtons.indexOf(id))?.let { level ->
                    page?.launch { saveRuntime(consoleLevel = level) }
                }
            }
        }
        binding.fileLogSwitch.setOnCheckedChangeListener { _, enabled ->
            if (!renderingRuntime) page?.launch { saveRuntime(fileLog = enabled) }
        }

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
                            clearManagement()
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
            setQrBitmap(null)
            managementDialog?.dismiss()
        }
        super.onStop()
    }

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        if (level >= ComponentCallbacks2.TRIM_MEMORY_UI_HIDDEN && managementDialog?.isShowing != true) {
            clearContacts()
            if (::binding.isInitialized) {
                renderContactCount(binding.friendsButton, "好友", friends, friendsUnavailable)
                renderContactCount(binding.groupsButton, "群聊", groups, groupsUnavailable)
            }
        }
    }

    override fun onDestroy() {
        qrRender?.cancel()
        if (::binding.isInitialized) setQrBitmap(null)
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
            revision = wantedRevision
            credential = null
            tokenHash = null
            binding.napcatTokenInput.text?.clear()
            binding.totpInput.text?.clear()
            logs.reset()
        }
        binding.authCard.isVisible = false
        binding.mainContent.isVisible = false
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
        clearManagement()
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
        management = page?.launch { loadManagement() }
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
            if (previous?.isLogin != fresh.isLogin) {
                onlineDetails?.cancel()
                if (fresh.isLogin) onlineDetails = page?.launch { loadOnlineDetails() }
                else clearOnlineDetails()
            }
            if (previous == null && binding.mainContent.isVisible && runtimeConfig == null) {
                management?.cancel()
                management = page?.launch { loadManagement() }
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
        binding.restartButton.isEnabled = credential != null && !restartBusy
        binding.contactShortcuts.isVisible = online
        binding.networkCard.isVisible = online
        renderContactCount(binding.friendsButton, "好友", friends, friendsUnavailable)
        renderContactCount(binding.groupsButton, "群聊", groups, groupsUnavailable)
        renderQr()
    }

    private fun clearManagement() {
        management?.cancel()
        onlineDetails?.cancel()
        managementDialog?.dismiss()
        managementDialog = null
        binding.versionInfo.isVisible = false
        binding.runtimeCard.isVisible = false
        runtimeConfig = null
        runtimeError = ""
        clearOnlineDetails()
    }

    private fun clearContacts() {
        friends = null
        groups = null
        friendsUnavailable = false
        groupsUnavailable = false
    }

    private fun clearOnlineDetails() {
        clearContacts()
        networkConfig = null
        networkError = ""
        renderNetwork()
    }

    private suspend fun loadManagement() {
        binding.runtimeCard.isVisible = true
        renderRuntime()
        runtimeConfig = request({ runtimeError = "无法读取运行配置，请刷新重试。" }) {
            authorized(api::getNapCatConfig)
        }
        renderRuntime()
        if (credential == null) return
        val napCat = request({}) { authorized(api::getNapCatVersion) }
        if (credential == null) return
        val qq = request({}) { authorized(api::getQqVersion) }
        if (credential == null) return
        val versions = listOfNotNull(
            napCat?.takeIf(String::isNotBlank)?.let { "NapCat v${it.removePrefix("v").removePrefix("V")}" },
            qq?.takeIf(String::isNotBlank)?.let { "QQ $it" },
        )
        binding.versionInfo.text = versions.joinToString(" · ")
        binding.versionInfo.isVisible = versions.isNotEmpty()
    }

    private suspend fun loadOnlineDetails() {
        renderNetwork()
        networkConfig = request({ networkError = "无法读取 OneBot 连接，请刷新重试。" }) {
            authorized(api::getOb11Config)
        }
        renderNetwork()
        if (credential == null) return
        friends = request({ friendsUnavailable = true }) { authorized(api::getFriendList) }
        renderStatus()
        if (credential == null) return
        groups = request({ groupsUnavailable = true }) { authorized(api::getGroupList) }
        renderStatus()
    }

    private fun renderContactCount(
        button: MaterialButton,
        label: String,
        contacts: List<NapCatContactItem>?,
        unavailable: Boolean,
    ) {
        val count = contacts?.size?.toString() ?: if (unavailable) "暂不可用" else "加载中…"
        button.text = "$label\n$count"
        button.isEnabled = contacts != null
    }

    private fun showContacts(title: String, idLabel: String, contacts: List<NapCatContactItem>, scope: String) {
        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(8), dp(20), 0)
        }
        val search = TextInputEditText(this).apply {
            isSingleLine = true
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
        }
        content.addView(TextInputLayout(this).apply {
            hint = "搜索名称或$idLabel"
            endIconMode = TextInputLayout.END_ICON_CLEAR_TEXT
            addView(search, LinearLayout.LayoutParams(-1, -2))
        }, LinearLayout.LayoutParams(-1, -2))
        val adapter = object : ArrayAdapter<NapCatContactItem>(this, android.R.layout.simple_list_item_2, mutableListOf()) {
            override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
                val row = convertView ?: layoutInflater.inflate(android.R.layout.simple_list_item_2, parent, false)
                val item = requireNotNull(getItem(position))
                row.findViewById<TextView>(android.R.id.text1).text = item.name
                row.findViewById<TextView>(android.R.id.text2).text =
                    listOf(item.id, item.subtitle).filter(String::isNotBlank).joinToString(" · ")
                return row
            }
        }
        val results = FrameLayout(this)
        val list = ListView(this).apply { this.adapter = adapter }
        val empty = detailText("").apply { gravity = Gravity.CENTER }
        results.addView(list, ViewGroup.LayoutParams(-1, -1))
        results.addView(empty, ViewGroup.LayoutParams(-1, -1))
        content.addView(results, LinearLayout.LayoutParams(-1, (resources.displayMetrics.heightPixels * 0.37f).toInt().coerceAtMost(dp(320))))
        list.emptyView = empty
        fun filter(query: String) {
            val keyword = query.trim()
            adapter.setNotifyOnChange(false)
            adapter.clear()
            adapter.addAll(contacts.filter {
                it.name.contains(keyword, ignoreCase = true) || it.id.contains(keyword) ||
                    it.subtitle.contains(keyword, ignoreCase = true)
            })
            empty.text = if (contacts.isEmpty()) "暂无$title" else "没有匹配的$title"
            adapter.notifyDataSetChanged()
            list.setSelection(0)
        }
        search.doAfterTextChanged { filter(it?.toString().orEmpty()) }
        filter("")
        content.isFocusableInTouchMode = true
        content.requestFocus()
        val popup = MaterialAlertDialogBuilder(this)
            .setTitle(title)
            .setView(content)
            .setNegativeButton("关闭", null)
            .create()
        list.setOnItemClickListener { _, _, position, _ ->
            val item = adapter.getItem(position) ?: return@setOnItemClickListener
            showManagementDialog(MaterialAlertDialogBuilder(this)
                .setTitle(item.name)
                .setItems(arrayOf("复制$idLabel", "去看板配置权限")) { _, choice ->
                    when (choice) {
                        0 -> {
                            copyNapCatText(idLabel, item.id)
                            toast("已复制$idLabel")
                        }
                        1 -> {
                            val target = runCatching {
                                if (scope == "group") {
                                    PermissionJumpTarget(scope = scope, groupId = item.id, label = item.name)
                                } else {
                                    PermissionJumpTarget(scope = scope, userId = item.id, label = item.name)
                                }
                            }.getOrNull()
                            if (target == null) {
                                toast("${idLabel}格式无效，无法配置权限")
                                showManagementDialog(popup)
                            } else {
                                setResult(RESULT_OK, target.toIntent())
                                finish()
                            }
                        }
                    }
                }
                .setNegativeButton("取消") { _, _ -> showManagementDialog(popup) }
                .setOnCancelListener { showManagementDialog(popup) }
                .create())
        }
        showManagementDialog(popup)
        popup.window?.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
    }

    private fun confirmRestart() {
        if (restartBusy || credential == null) return
        showManagementDialog(MaterialAlertDialogBuilder(this)
            .setTitle("重启 NapCat？")
            .setMessage("QQ 和 OneBot 连接会暂时中断。")
            .setNegativeButton("取消", null)
            .setPositiveButton("重启") { _, _ -> page?.launch { restart() } }
            .create())
    }

    private fun showManagementDialog(dialog: AlertDialog) {
        managementDialog?.dismiss()
        managementDialog = dialog
        dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        dialog.setOnDismissListener { if (managementDialog === dialog) managementDialog = null }
        dialog.show()
    }

    private suspend fun restart() {
        if (restartBusy || credential == null) return
        restartBusy = true
        renderStatus()
        try {
            request({ toast("重启失败：$it") }) { authorized(api::restartNapCat) } ?: return
            toast("已请求重启 NapCat")
            poll?.cancel()
            details?.cancel()
            clearManagement()
            logs.stop()
            binding.mainContent.isVisible = false
            showState("NapCat 正在重启", "正在等待服务恢复。", 2)
            delay(2_000)
            reloadPage()
        } finally {
            restartBusy = false
            renderStatus()
        }
    }

    private fun renderNetwork(pending: NapCatNetworkEndpoint? = null) {
        val config = networkConfig
        binding.networkStatus.text = when {
            networkBusy -> "正在保存连接配置…"
            networkError.isNotEmpty() -> networkError
            config == null -> "正在读取连接配置…"
            config.endpoints.isEmpty() -> "暂无已配置的连接"
            else -> ""
        }
        binding.networkStatus.isVisible = binding.networkStatus.text.isNotEmpty()
        binding.networkEndpoints.removeAllViews()
        for (entry in config?.endpoints.orEmpty()) {
            val name = entry.name.ifBlank { entry.typeLabel }
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(12), dp(8), dp(10), dp(8))
                background = rounded(R.color.napcat_offline_tint, 12f)
            }
            val labels = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
            labels.addView(detailText(name, R.color.xclaw_ink).apply {
                setTextAppearance(com.google.android.material.R.style.TextAppearance_Material3_TitleSmall)
            })
            labels.addView(badge(entry.typeLabel, false).apply {
                background = rounded(R.color.napcat_protocol_tint, 20f)
            }, LinearLayout.LayoutParams(-2, -2))
            if (entry.endpoint.isNotBlank()) labels.addView(detailText(entry.endpoint))
            labels.addView(detailText(if (entry.hasToken) "已设 Token" else "无 Token"))
            row.addView(labels, LinearLayout.LayoutParams(0, -2, 1f))
            row.addView(MaterialSwitch(this).apply {
                minimumHeight = dp(48)
                contentDescription = "$name ${entry.typeLabel} 启停"
                isChecked = if (entry.bucket == pending?.bucket && entry.index == pending.index) pending.enabled else entry.enabled
                isEnabled = !networkBusy
                setOnCheckedChangeListener { _, enabled -> page?.launch { saveEndpoint(entry, enabled) } }
            })
            binding.networkEndpoints.addView(row, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(8) })
        }
    }

    private suspend fun saveEndpoint(entry: NapCatNetworkEndpoint, enabled: Boolean) {
        if (networkBusy || networkConfig == null || status?.isLogin != true) return
        networkBusy = true
        renderNetwork(entry.copy(enabled = enabled))
        try {
            val updated = request({ toast("保存连接失败：$it") }) {
                authorized { current ->
                    val latest = api.getOb11Config(current)
                    val target = latest.endpoints.find { it.bucket == entry.bucket && it.index == entry.index }
                    if (target == null || target.copy(enabled = entry.enabled) != entry) {
                        return@authorized latest to false
                    }
                    val config = if (target.enabled == enabled) latest
                    else api.setOb11EndpointEnabled(current, latest.rawJson, entry.bucket, entry.index, enabled)
                    config to true
                }
            }
            if (updated != null) {
                networkConfig = updated.first
                toast(if (updated.second) "已保存连接配置" else "连接配置已有变化，请重新选择。")
            }
        } finally {
            networkBusy = false
            renderNetwork()
        }
    }

    private fun renderRuntime(pendingFileLog: Boolean? = null, pendingLevel: String? = null) {
        val config = runtimeConfig
        binding.runtimeStatus.text = when {
            runtimeBusy -> "正在保存运行配置…"
            runtimeError.isNotEmpty() -> runtimeError
            config == null -> "正在读取运行配置…"
            config.consoleLogLevel !in consoleLevels -> "请先选择控制台日志级别。"
            else -> ""
        }
        binding.runtimeStatus.isVisible = binding.runtimeStatus.text.isNotEmpty()
        binding.bypassBadges.removeAllViews()
        for ((name, enabled) in config?.bypass.orEmpty()) {
            binding.bypassBadges.addView(badge(name, enabled).apply {
                val color = if (enabled) R.color.xclaw_direct else R.color.xclaw_muted
                val dot = rounded(color, 8f).apply { setBounds(0, 0, dp(7), dp(7)) }
                setCompoundDrawablesRelative(dot, null, null, null)
                compoundDrawablePadding = dp(6)
                contentDescription = "$name ${if (enabled) "开启" else "关闭"}"
            }, ViewGroup.LayoutParams(-2, -2))
        }
        renderingRuntime = true
        val levelId = consoleButtons.getOrNull(consoleLevels.indexOf(pendingLevel ?: config?.consoleLogLevel))
        if (levelId == null) binding.consoleLevel.clearChecked() else binding.consoleLevel.check(levelId)
        for (id in consoleButtons) binding.consoleLevel.findViewById<View>(id).isEnabled = config != null && !runtimeBusy
        binding.fileLogSwitch.isChecked = pendingFileLog ?: (config?.fileLog == true)
        binding.fileLogSwitch.isEnabled = levelId != null && !runtimeBusy
        binding.consoleLevelLabel.isVisible = config != null
        binding.consoleLevel.isVisible = config != null
        binding.fileLogSwitch.isVisible = config != null
        renderingRuntime = false
    }

    private suspend fun saveRuntime(fileLog: Boolean? = null, consoleLevel: String? = null) {
        if (runtimeBusy || runtimeConfig == null) return
        runtimeBusy = true
        renderRuntime(fileLog, consoleLevel)
        try {
            request({ toast("保存运行配置失败：$it") }) {
                authorized {
                    val latest = api.getNapCatConfig(it)
                    val enabled = fileLog ?: latest.fileLog
                    val level = consoleLevel ?: latest.consoleLogLevel
                    api.updateNapCatConfig(it, enabled, level)
                    latest.copy(fileLog = enabled, consoleLogLevel = level)
                }
            }?.let {
                runtimeConfig = it
                toast("已保存运行配置")
            }
        } finally {
            runtimeBusy = false
            renderRuntime()
        }
    }

    private fun detailText(value: String, color: Int = R.color.xclaw_muted) = TextView(this).apply {
        text = value
        textSize = 13f
        setTextColor(ContextCompat.getColor(this@NapCatActivity, color))
    }

    private fun badge(label: String, enabled: Boolean) = detailText(label).apply {
        background = rounded(if (enabled) R.color.xclaw_loading_complete else R.color.napcat_offline_tint, 20f)
        setPadding(dp(8), dp(3), dp(8), dp(3))
    }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density + 0.5f).toInt()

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
        setQrBitmap(null)
        if (url.isNotEmpty()) {
            qrError = ""
            qrRender = page?.launch {
                val newBitmap = withContext(Dispatchers.Default) {
                    runCatching { NapCatQrRenderer.render(url) }.getOrNull()
                }
                if (newBitmap == null) qrError = "无法生成二维码，请刷新重试。"
                setQrBitmap(newBitmap)
                renderQr()
            }
        }
        renderQr()
    }

    private fun setQrBitmap(newBitmap: Bitmap?) {
        val prev = qrBitmap
        if (newBitmap == null) binding.qrImage.setImageDrawable(null)
        else binding.qrImage.setImageBitmap(newBitmap)
        qrBitmap = newBitmap
        if (prev != null && prev !== newBitmap && !prev.isRecycled) prev.recycle()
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
        val current = qrBitmap ?: return
        // The displayed bitmap can be recycled while PNG encoding is running.
        val bitmap = runCatching { current.copy(Bitmap.Config.ARGB_8888, false) }.getOrNull()
        val png = try {
            bitmap?.let {
                withContext(Dispatchers.Default) { runCatching { NapCatQrRenderer.encodePng(it) }.getOrNull() }
            }
        } finally {
            bitmap?.recycle()
        }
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
