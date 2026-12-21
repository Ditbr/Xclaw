package io.xclaw.mobile

import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.graphics.Bitmap
import android.os.Bundle
import android.os.PersistableBundle
import android.view.WindowManager
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.net.toUri
import androidx.core.view.isVisible
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import io.xclaw.mobile.databinding.ActivityNapcatWebviewBinding
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.ByteArrayInputStream

class NapCatWebViewActivity : AppCompatActivity() {
    private enum class LoadingStage { PROXY, SESSION, PAGE }

    private lateinit var binding: ActivityNapcatWebviewBinding
    private lateinit var sessionCard: SessionLoadingCard
    private val app get() = application as XclawApplication
    private val manager get() = app.bridgeManager
    private val mobileScript by lazy {
        resources.openRawResource(R.raw.napcat_mobile).bufferedReader().use { it.readText() }
    }

    private var webView: WebView? = null
    private var webOrigin = ""
    private var webRevision = -1L
    private var failedRevision: Long? = null
    private var token = ""
    private var retrying = false
    private val settingsLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        if (result.resultCode == RESULT_OK) {
            setResult(RESULT_OK, result.data)
            finish()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (redirectIfLocked()) return
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        binding = ActivityNapcatWebviewBinding.inflate(layoutInflater)
        sessionCard = SessionLoadingCard(binding.stateCard)
        setContentView(binding.root)
        applySystemBars(binding.root)

        binding.backButton.setOnClickListener { finish() }
        binding.fillTokenButton.setOnClickListener { fillToken() }
        binding.saveQrButton.setOnClickListener { saveQr() }
        binding.refreshButton.setOnClickListener { readyView()?.reload() ?: retry() }
        binding.retryButton.setOnClickListener { retry() }
        binding.settingsButton.setOnClickListener { settingsLauncher.launch(Intent(this, SettingsActivity::class.java)) }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val view = readyView()
                if (view != null && view.canGoBack()) view.goBack() else finish()
            }
        })
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                token = withContext(Dispatchers.IO) { app.configStore.load().getOrNull()?.napcatToken.orEmpty() }
                binding.fillTokenButton.isVisible = token.isNotBlank()
                manager.state.collect(::render)
            }
        }
    }

    override fun onStart() {
        super.onStart()
        webView?.onResume()
    }

    override fun onResume() {
        super.onResume()
        redirectIfLocked()
    }

    override fun onStop() {
        webView?.onPause()
        token = ""
        if (::binding.isInitialized) binding.fillTokenButton.isVisible = false
        super.onStop()
    }

    override fun onDestroy() {
        destroyWebView()
        super.onDestroy()
    }

    private fun render(state: BridgeUiState) {
        if (retrying) return
        if (state.state == "running" && state.napcatProxyOrigin.isNotEmpty()) {
            if (failedRevision != state.napcatRevision) showWebView(state)
            return
        }

        failedRevision = null
        destroyWebView()
        when {
            !state.napcatConfigured -> showCard("未配置 NapCat", "请在设置中填写 NapCat WebUI 地址。")
            state.state == "running" -> showCard("NapCat 代理未就绪", "请检查 NapCat WebUI 地址后重试。")
            state.state == "unconfigured" -> showCard("未配置 Tailscale", "请先在设置中填写看板地址。")
            state.state == "needs_login" -> showCard("等待 Tailscale 授权", "请返回看板完成 Tailscale 授权后重试。")
            state.state == "connecting" -> showCard(
                "正在连接私网代理", state.message.ifEmpty { "正在等待 Tailscale 连接。" }, stage = LoadingStage.PROXY,
            )
            else -> showCard("Tailscale 尚未连接", state.message.ifEmpty { "请连接 Tailscale 后重试。" })
        }
    }

    private fun showCard(title: String, message: String, stage: LoadingStage? = null) {
        binding.stateTitle.text = title
        binding.stateMessage.text = message
        binding.retryButton.isVisible = stage == null
        binding.settingsButton.isVisible = stage == null
        binding.fillTokenButton.isEnabled = false
        binding.saveQrButton.isEnabled = false
        sessionCard.show(stage?.ordinal)
    }

    private fun retry() {
        if (retrying) return
        retrying = true
        failedRevision = null
        destroyWebView()
        showCard("正在打开 NapCat", "正在检查私网代理。", stage = LoadingStage.PROXY)
        lifecycleScope.launch {
            val config = withContext(Dispatchers.IO) { app.configStore.load().getOrNull() }
            if (config != null) manager.applyConfig(config)
            retrying = false
            if (config == null) {
                failedRevision = manager.state.value.napcatRevision
                showCard("无法读取配置", "请重试读取加密配置。")
            } else {
                render(manager.state.value)
            }
        }
    }

    private fun showWebView(state: BridgeUiState) {
        val origin = state.napcatProxyOrigin
        if (webView != null && origin == webOrigin && webRevision == state.napcatRevision) return
        destroyWebView()
        val view = makeWebView(origin)
        webView = view
        webOrigin = origin
        webRevision = state.napcatRevision
        binding.webContainer.addView(view, 0, FrameLayout.LayoutParams(-1, -1))
        showCard("正在打开 NapCat", "正在建立 NapCat 本地会话。", stage = LoadingStage.SESSION)
        bootstrap(view, origin)
    }

    private fun bootstrap(view: WebView, origin: String) {
        lifecycleScope.launch {
            val bootstrap = manager.napcatBootstrapUrl(origin).getOrNull()
            if (webView !== view || !isCurrentProxy()) return@launch
            if (ConfigValidator.isAllowedWebViewUrl(bootstrap, origin)) {
                view.loadUrl(requireNotNull(bootstrap))
            } else {
                showLoadError(view, "本地会话建立失败")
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
            useWideViewPort = true
            loadWithOverviewMode = true
            builtInZoomControls = true
            displayZoomControls = false
            allowFileAccess = false
            allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            setSupportMultipleWindows(false)
        }
        webViewClient = object : WebViewClient() {
            private var firstPage = true

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                if (view !== webView || !isCurrentProxy()) return true
                val target = request.url.toString()
                if (ConfigValidator.isAllowedWebViewUrl(target, origin)) return false
                if (request.isForMainFrame) {
                    if (request.isRedirect) showLoadError(view, "页面跳转受限")
                    else openExternal(target)
                }
                return true
            }

            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                if (ConfigValidator.isAllowedWebViewUrl(request.url.toString(), origin)) return null
                return WebResourceResponse(
                    "text/plain", "UTF-8", 403, "Forbidden", emptyMap(), ByteArrayInputStream(byteArrayOf()),
                )
            }

            override fun onPageStarted(view: WebView, url: String, favicon: Bitmap?) {
                if (view !== webView || !isCurrentProxy()) return
                binding.fillTokenButton.isEnabled = false
                binding.saveQrButton.isEnabled = false
                if (!ConfigValidator.isAllowedWebViewUrl(url, origin)) {
                    showLoadError(view, "页面跳转受限")
                } else if (firstPage && isNapCatPage(url)) {
                    binding.stateMessage.text = "正在载入 NapCat WebUI。"
                    sessionCard.selectStep(LoadingStage.PAGE.ordinal)
                }
            }

            override fun onPageFinished(view: WebView, url: String) {
                if (view !== webView || !isCurrentProxy()) return
                if (!isNapCatPage(url)) return
                view.evaluateJavascript(mobileScript) {
                    if (view !== webView || !isCurrentProxy() || !isNapCatPage(view.url)) return@evaluateJavascript
                    if (firstPage) {
                        view.clearHistory()
                        firstPage = false
                    }
                    sessionCard.hide()
                    binding.fillTokenButton.isEnabled = true
                    binding.saveQrButton.isEnabled = true
                }
            }

            override fun onReceivedError(
                view: WebView,
                request: WebResourceRequest,
                error: WebResourceError,
            ) {
                if (request.isForMainFrame) showLoadError(view, "网络错误 (${error.errorCode})")
            }

            override fun onReceivedHttpError(view: WebView, request: WebResourceRequest, errorResponse: WebResourceResponse) {
                if (request.isForMainFrame) showLoadError(view, "HTTP ${errorResponse.statusCode}")
            }
        }
    }

    private fun isCurrentProxy(): Boolean = manager.state.value.let {
        it.state == "running" && it.napcatProxyOrigin == webOrigin && it.napcatRevision == webRevision
    }

    private fun isNapCatPage(url: String?): Boolean =
        ConfigValidator.isAllowedWebViewUrl(url, webOrigin) && url?.toUri()?.path != "/__xclaw_app/bootstrap"

    private fun readyView(): WebView? = webView?.takeIf {
        !sessionCard.isShowing && isCurrentProxy() && isNapCatPage(it.url)
    }

    private fun showLoadError(view: WebView, reason: String = "") {
        if (webView !== view || !isCurrentProxy()) return
        failedRevision = webRevision
        destroyWebView()
        val message = "请检查 WebUI 是否可访问，然后重试。"
        showCard("无法打开 NapCat", if (reason.isEmpty()) message else "$reason\n$message")
    }

    private fun destroyWebView() {
        val view = webView ?: return
        webView = null
        binding.webContainer.removeView(view)
        view.stopLoading()
        view.destroy()
    }

    private fun openExternal(url: String) {
        if (ConfigValidator.normalizeTargetUrl(url).isFailure) return
        try {
            startActivity(Intent(Intent.ACTION_VIEW, url.toUri().normalizeScheme()).addCategory(Intent.CATEGORY_BROWSABLE))
        } catch (_: ActivityNotFoundException) {
            toast("未找到可打开链接的浏览器")
        }
    }

    private fun fillToken() {
        val view = readyView() ?: return
        val value = token.ifBlank { return }
        val script = "location.origin === ${JSONObject.quote(webOrigin)} && " +
            "window.__xclawNapCatFillToken && window.__xclawNapCatFillToken(${JSONObject.quote(value)})"
        view.evaluateJavascript(script) { result ->
            if (readyView() !== view || token != value) return@evaluateJavascript
            if (result == "\"filled\"") {
                toast("已自动填入 Token")
            } else {
                val clip = ClipData.newPlainText("NapCat Token", value)
                clip.description.extras = PersistableBundle().apply {
                    putBoolean("android.content.extra.IS_SENSITIVE", true)
                }
                getSystemService(ClipboardManager::class.java).setPrimaryClip(clip)
                toast("已复制 Token 到剪贴板")
            }
        }
    }

    private fun saveQr() {
        val view = readyView() ?: return
        val script = "location.origin === ${JSONObject.quote(webOrigin)} && window.__xclawNapCatExtractQR" +
            " ? window.__xclawNapCatExtractQR() : null"
        view.evaluateJavascript(script) { result ->
            if (readyView() !== view) return@evaluateJavascript
            lifecycleScope.launch { exportNapCatQr(result) }
        }
    }
}
