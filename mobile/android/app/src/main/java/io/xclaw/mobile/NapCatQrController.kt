package io.xclaw.mobile

import android.graphics.Bitmap
import androidx.core.view.isInvisible
import androidx.core.view.isVisible
import io.xclaw.mobile.databinding.ActivityNapcatBinding
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

internal fun NapCatLoginStatus.awaitingConfirmation(): Boolean =
        !isLogin && !isOffline && (qrLoginAccepted || loginPhase == "qrcode_scanned" || loginPhase == "initializing")

internal class NapCatQrController(
    private val activity: NapCatActivity,
    private val binding: ActivityNapcatBinding,
    private val auth: NapCatAuthenticationController,
    private val scope: () -> CoroutineScope?,
    private val status: () -> NapCatLoginStatus?,
) {
    private var qrUrl = ""
    private var qrBitmap: Bitmap? = null
    private var qrRender: Job? = null
    private var qrRefreshing = false
    private var qrRestarting = false
    private var qrError = ""

    init {
        binding.refreshQrButton.setOnClickListener { scope()?.launch { refreshQr() } }
        binding.saveQrButton.setOnClickListener { scope()?.launch { saveQr() } }
    }

    fun reset() {
        qrError = ""
        qrRefreshing = false
        qrRestarting = false
        close()
    }

    fun close() {
        qrRender?.cancel()
        qrUrl = ""
        setQrBitmap(null)
    }

    fun onStatusChanged(fresh: NapCatLoginStatus, previous: NapCatLoginStatus?) {
        if (qrRefreshing) return
        val waitingForWorker = fresh.loginPhase == "reconnecting"
        qrRestarting = waitingForWorker
        when {
            fresh.isLogin || waitingForWorker -> updateQr("")
            fresh.qrcodeUrl.isNotBlank() -> updateQr(fresh.qrcodeUrl)
            fresh.isOffline && previous?.isOffline != true -> updateQr("")
        }
    }

    suspend fun loadIfNeeded(snapshot: NapCatLoginStatus) {
        if (qrUrl.isEmpty() && !qrRestarting && !snapshot.awaitingConfirmation() && auth.credential != null) {
            val url = auth.request({ qrError = it }) { auth.authorized(auth.api::getQrCode) }
            if (!qrRefreshing && qrUrl.isEmpty() && status()?.isLogin != true && !url.isNullOrBlank()) updateQr(url)
        }
    }

    private fun recycleBitmap(bitmap: Bitmap?) {
        if (bitmap != null && !bitmap.isRecycled) bitmap.recycle()
    }

    fun updateQr(url: String) {
        if (url == qrUrl) return
        qrUrl = url
        qrRender?.cancel()
        setQrBitmap(null)
        if (url.isNotEmpty()) {
            qrError = ""
            qrRender = scope()?.launch {
                var rendered: Bitmap? = null
                try {
                    withContext(Dispatchers.Default) {
                        rendered = runCatching { NapCatQrRenderer.render(url) }.getOrNull()
                    }
                    if (rendered == null) qrError = "无法生成二维码，请刷新重试。"
                    setQrBitmap(rendered)
                    rendered = null
                    renderQr()
                } finally {
                    recycleBitmap(rendered)
                }
            }
        }
        renderQr()
    }

    private fun setQrBitmap(newBitmap: Bitmap?) {
        val prev = qrBitmap
        if (newBitmap == null) binding.qrImage.setImageDrawable(null)
        else binding.qrImage.setImageBitmap(newBitmap)
        qrBitmap = newBitmap
        if (prev !== newBitmap) recycleBitmap(prev)
    }

    fun renderQr() {
        val pending = status()?.awaitingConfirmation() == true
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
        if (qrRefreshing || status()?.isLogin == true) return
        qrRefreshing = true
        qrError = ""
        updateQr("")
        renderQr()
        try {
            val refreshed = auth.request({ qrError = it }) { auth.authorized(auth.api::refreshQrCode) }
            if (refreshed != null && status()?.isLogin != true) {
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
            recycleBitmap(bitmap)
        }
        if (png == null) activity.toast("无法生成二维码图片") else activity.exportNapCatQrPng(png)
    }

}
