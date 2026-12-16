package io.xclaw.mobile

import android.content.ClipData
import android.content.Intent
import android.os.Bundle
import android.webkit.CookieManager
import android.webkit.WebView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.FileProvider
import androidx.lifecycle.lifecycleScope
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.Proxy
import java.net.URL

internal class DashboardDownloads(
    private val activity: MainActivity,
    savedState: Bundle?,
) {
    private val folder = File(activity.cacheDir, "diagnostics")
    private var pendingSave = savedState?.getString(SAVE_KEY)
        ?.takeIf { it.matches(Regex("xclaw-[0-9]+-[0-9]+\\.json")) }
        ?.let { File(folder, it) }
    private val script by lazy {
        activity.resources.openRawResource(R.raw.dashboard_download).bufferedReader().use { it.readText() }
    }
    private val saveDocument = activity.registerForActivityResult(ActivityResultContracts.CreateDocument(MIME)) { uri ->
        val file = pendingSave
        pendingSave = null
        if (file != null) activity.lifecycleScope.launch {
            if (uri != null) {
                val saved = withContext(Dispatchers.IO) {
                    runCatching {
                        val output = requireNotNull(activity.contentResolver.openOutputStream(uri))
                        output.use { destination -> file.inputStream().use { it.copyTo(destination) } }
                    }.isSuccess
                }
                activity.toast(if (saved) "诊断 JSON 已保存" else "无法保存诊断 JSON")
            }
            withContext(Dispatchers.IO) { file.delete() }
        }
    }

    fun attach(view: WebView, origin: String) {
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            var json: StringBuilder? = null
            WebViewCompat.addWebMessageListener(view, "xclawExport", setOf(origin)) { _, message, source, mainFrame, _ ->
                if (!mainFrame || source.toString() != origin || !view.isAttachedToWindow) return@addWebMessageListener
                val data = message.data ?: return@addWebMessageListener
                when {
                    data == "begin" -> json = StringBuilder()
                    data == "invalid" -> {
                        json = null
                        activity.toast("无法读取诊断 JSON")
                    }
                    data == "finish" -> {
                        val document = json?.toString()
                        json = null
                        if (!document.isNullOrBlank()) export { file -> file.writeText(document, Charsets.UTF_8) }
                    }
                    data.startsWith('+') -> {
                        val buffer = json ?: return@addWebMessageListener
                        if (buffer.length + data.length - 1 <= LIMIT) {
                            buffer.append(data, 1, data.length)
                        } else {
                            json = null
                            activity.toast("诊断 JSON 超出大小上限")
                        }
                    }
                }
            }
            if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
                WebViewCompat.addDocumentStartJavaScript(view, script, setOf(origin))
            }
        }
        view.setDownloadListener { url, _, disposition, mimeType, _ ->
            if (url.startsWith("blob:") || mimeType?.substringBefore(';') == MIME ||
                disposition?.contains(".json", ignoreCase = true) == true
            ) download(view, origin, url)
        }
    }

    fun onPageFinished(view: WebView) {
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) &&
            !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)
        ) view.evaluateJavascript(script, null)
    }

    fun download(view: WebView, origin: String, url: String) {
        if (url.startsWith("blob:")) {
            if (!ConfigValidator.isAllowedWebViewUrl(url.removePrefix("blob:"), origin)) return
            if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
                view.evaluateJavascript("window.__xclawDownloadJson?.(${JSONObject.quote(url)})", null)
            } else {
                activity.toast("请更新系统 WebView 后重试导出")
            }
            return
        }
        if (!ConfigValidator.isAllowedWebViewUrl(url, origin)) return
        val cookie = CookieManager.getInstance().getCookie(url).orEmpty()
        export { file ->
            val connection = URL(url).openConnection(Proxy.NO_PROXY) as HttpURLConnection
            try {
                connection.instanceFollowRedirects = false
                connection.connectTimeout = 5_000
                connection.readTimeout = 10_000
                connection.setRequestProperty("Cookie", cookie)
                check(connection.responseCode in 200..299)
                connection.inputStream.use { input ->
                    file.outputStream().use { output ->
                        val buffer = ByteArray(8192)
                        var total = 0
                        while (true) {
                            val count = input.read(buffer)
                            if (count == -1) break
                            total += count
                            check(total <= LIMIT)
                            output.write(buffer, 0, count)
                        }
                    }
                }
            } finally {
                connection.disconnect()
            }
        }
    }

    fun saveState(state: Bundle) {
        pendingSave?.let { state.putString(SAVE_KEY, it.name) }
    }

    private fun export(write: (File) -> Unit) {
        activity.lifecycleScope.launch {
            val file = withContext(Dispatchers.IO) {
                val now = System.currentTimeMillis()
                folder.mkdirs()
                folder.listFiles()?.filter { now - it.lastModified() > 24 * 60 * 60 * 1000L }?.forEach { it.delete() }
                runCatching {
                    val candidate = File.createTempFile("xclaw-$now-", ".json", folder)
                    try {
                        write(candidate)
                        check(candidate.length() in 1..LIMIT.toLong())
                        candidate
                    } catch (error: Exception) {
                        candidate.delete()
                        throw error
                    }
                }.getOrNull()
            }
            if (file == null) {
                activity.toast("无法读取诊断 JSON")
                return@launch
            }
            MaterialAlertDialogBuilder(activity)
                .setTitle("导出诊断 JSON")
                .setItems(arrayOf("保存文件", "分享文件")) { _, index ->
                    if (index == 0) {
                        pendingSave = file
                        saveDocument.launch("xclaw-diagnostics.json")
                    } else {
                        share(file)
                    }
                }
                .setNegativeButton("取消") { _, _ -> file.delete() }
                .setOnCancelListener { file.delete() }
                .show()
        }
    }

    private fun share(file: File) {
        val uri = FileProvider.getUriForFile(activity, "${activity.packageName}.exports", file, "xclaw-diagnostics.json")
        val intent = Intent(Intent.ACTION_SEND)
            .setType(MIME)
            .putExtra(Intent.EXTRA_STREAM, uri)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        intent.clipData = ClipData.newUri(activity.contentResolver, "Xclaw 诊断 JSON", uri)
        activity.startActivity(Intent.createChooser(intent, "分享诊断 JSON"))
    }

    private companion object {
        const val MIME = "application/json"
        const val LIMIT = 8 * 1024 * 1024
        const val SAVE_KEY = "pending_diagnostic_export"
    }
}
