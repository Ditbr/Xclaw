package io.xclaw.mobile

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.io.InterruptedIOException
import java.net.HttpURLConnection
import java.net.URI
import java.net.URISyntaxException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.MessageDigest
import java.util.Locale
import java.util.concurrent.CancellationException

data class UpdateManifest(
    val versionCode: Int,
    val versionName: String,
    val apkUrl: String,
    val sha256: String,
    val sizeBytes: Long,
    val notes: String,
    val publishedAt: String,
)

enum class UpdateChannel(val label: String) {
    CUSTOM("自定义更新源"),
    DASHBOARD_RELAY("私网看板中继"),
    BUILTIN_MIRROR("国内加速镜像"),
    GITHUB_DIRECT("GitHub 直连"),
}

data class UpdateCheckResult(val manifest: UpdateManifest, val channel: UpdateChannel)

interface DashboardUpdateRelay {
    fun isRunning(): Boolean
    fun fetchDashboardUpdateManifest(refresh: Boolean): String
    fun downloadDashboardUpdateApk(expectedSha256: String, expectedSize: Long, destPath: String, onProgress: (Int) -> Unit)
}

object AppUpdater {
    private const val TIMEOUT_MS = 15_000
    private const val MAX_REDIRECTS = 5
    private const val MAX_MANIFEST_BYTES = 256 * 1024
    private const val MAX_APK_BYTES = 120L * 1024 * 1024
    private val builtinMirrors = listOf("https://gh-proxy.org", "https://hk.gh-proxy.org", "https://cdn.gh-proxy.org")
    private val sha256Pattern = Regex("[0-9a-fA-F]{64}")

    fun parseUpdateManifest(rawJson: String): Result<UpdateManifest> = updateResult("更新清单格式无效") {
        val json = JSONObject(rawJson)
        val versionCode = (json.opt("version_code") as? Int)?.takeIf { it > 0 }
            ?: throw UpdateException("更新清单中的版本号无效")
        val versionName = (json.opt("version_name") as? String)?.trim()?.takeIf { it.isNotEmpty() }
            ?: throw UpdateException("更新清单缺少版本名称")
        val apkUrl = (json.opt("apk_url") as? String)?.let { requireHttpsUri(it).toString() }
            ?: throw UpdateException("更新清单缺少安装包 HTTPS 地址")
        val sha256 = (json.opt("sha256") as? String)?.takeIf(sha256Pattern::matches)
            ?: throw UpdateException("更新清单中的 SHA-256 无效")
        val size = json.opt("size_bytes")
        val sizeBytes = when (size) {
            is Int -> size.toLong()
            is Long -> size
            else -> 0L
        }
        if (sizeBytes !in 1..MAX_APK_BYTES) throw UpdateException("更新清单中的安装包大小无效")

        UpdateManifest(
            versionCode, versionName, apkUrl, sha256.lowercase(Locale.ROOT), sizeBytes,
            (json.opt("notes") as? String).orEmpty(), (json.opt("published_at") as? String).orEmpty(),
        )
    }

    fun resolveManifestUrl(customInput: String, defaultUrl: String): Result<String> = updateResult("更新源无效") {
        val source = customInput.trim().takeIf { it.isNotEmpty() }?.let(::requireHttpsUri)
        when {
            source == null -> requireHttpsUri(defaultUrl).toString()
            source.isManifestUrl() -> source.toString()
            else -> applyMirror(source, requireHttpsUri(defaultUrl)).toString()
        }
    }

    internal fun resolveApkUrl(customSource: String, apkUrl: String): Result<String> = updateResult("安装包地址无效") {
        val target = requireHttpsUri(apkUrl)
        val source = customSource.trim().takeIf { it.isNotEmpty() }?.let(::requireHttpsUri)
        (if (source == null || source.isManifestUrl()) target else applyMirror(source, target)).toString()
    }

    fun isUpdateAvailable(currentVersionCode: Int, manifest: UpdateManifest): Boolean =
        manifest.versionCode > currentVersionCode

    fun checkForUpdate(
        customSource: String,
        currentVersionCode: Int,
        relay: DashboardUpdateRelay? = null,
        refresh: Boolean = false,
    ): Result<UpdateCheckResult?> = checkForUpdate(
        customSource, currentVersionCode, relay, refresh, BuildConfig.DEFAULT_UPDATE_MANIFEST_URL, ::fetchManifest,
    )

    internal fun checkForUpdate(
        customSource: String,
        currentVersionCode: Int,
        relay: DashboardUpdateRelay?,
        refresh: Boolean,
        defaultUrl: String,
        fetchManifest: (String) -> String,
    ): Result<UpdateCheckResult?> = updateResult("无法检查更新，请检查网络或更新源后重试") {
        val result = trySources(updateSources(customSource, relay)) { source ->
            val rawJson = if (source.channel == UpdateChannel.DASHBOARD_RELAY) {
                requireNotNull(relay).fetchDashboardUpdateManifest(refresh)
            } else {
                fetchManifest(resolveManifestUrl(source.prefix, defaultUrl).getOrThrow())
            }
            UpdateCheckResult(parseUpdateManifest(rawJson).getOrThrow(), source.channel)
        }
        result.takeIf { isUpdateAvailable(currentVersionCode, it.manifest) }
    }

    @Synchronized
    fun downloadAndVerifyApk(
        context: Context,
        update: UpdateCheckResult,
        customSource: String,
        relay: DashboardUpdateRelay? = null,
        onProgress: (Int) -> Unit,
    ): Result<File> = updateResult("无法下载或读取安装包，请重试") {
        checkInterrupted()
        val apk = cachedApk(context)
        Files.createDirectories(apk.toPath().parent)
        // Keep the archive outside the FileProvider directory until all checks pass.
        val staging = Files.createTempDirectory(context.cacheDir.toPath(), "update-")
        val partial = staging.resolve(apk.name).toFile()
        try {
            downloadFromSources(update, customSource, relay, partial, onProgress, ::downloadHttpApk) {
                verifyPackage(context, it, update.manifest.versionCode)
            }
            checkInterrupted()
            Files.move(partial.toPath(), apk.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
            apk
        } finally {
            Files.deleteIfExists(partial.toPath())
            Files.deleteIfExists(staging)
        }
    }

    internal fun downloadFromSources(
        update: UpdateCheckResult,
        customSource: String,
        relay: DashboardUpdateRelay?,
        partial: File,
        onProgress: (Int) -> Unit,
        downloadHttp: (String, File, Long, (Int) -> Unit) -> Unit,
        verifyPackage: (File) -> Unit,
    ) {
        val manifest = update.manifest
        if (manifest.sizeBytes !in 1..MAX_APK_BYTES) throw UpdateException("安装包大小超出 120 MiB 下载限制")
        if (!sha256Pattern.matches(manifest.sha256)) throw UpdateException("更新清单中的 SHA-256 无效")
        val sources = updateSources(customSource, relay).sortedBy { it.channel != update.channel }
        trySources(sources) { source ->
            try {
                var lastProgress = 0
                onProgress(lastProgress)
                val progress: (Int) -> Unit = { percent ->
                    if (percent != lastProgress) {
                        lastProgress = percent
                        onProgress(percent)
                    }
                }
                if (source.channel == UpdateChannel.DASHBOARD_RELAY) {
                    requireNotNull(relay).downloadDashboardUpdateApk(
                        manifest.sha256, manifest.sizeBytes, partial.absolutePath, progress,
                    )
                } else {
                    val url = resolveApkUrl(source.prefix, manifest.apkUrl).getOrThrow()
                    downloadHttp(url, partial, manifest.sizeBytes, progress)
                }
                verifyApkBytes(partial, manifest)
                verifyPackage(partial)
            } catch (error: Exception) {
                Files.deleteIfExists(partial.toPath())
                throw error
            }
        }
    }

    private data class Source(val channel: UpdateChannel, val prefix: String = "")

    private fun updateSources(customSource: String, relay: DashboardUpdateRelay?): List<Source> {
        if (customSource.isNotBlank()) return listOf(Source(UpdateChannel.CUSTOM, customSource))
        return buildList {
            if (relay?.isRunning() == true) add(Source(UpdateChannel.DASHBOARD_RELAY))
            builtinMirrors.forEach { add(Source(UpdateChannel.BUILTIN_MIRROR, it)) }
            add(Source(UpdateChannel.GITHUB_DIRECT))
        }
    }

    private inline fun <T> trySources(sources: List<Source>, attempt: (Source) -> T): T {
        var lastError: Exception? = null
        for (source in sources) {
            checkInterrupted()
            try {
                return attempt(source)
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                checkInterrupted()
                lastError = error
            }
        }
        throw lastError ?: UpdateException("没有可用的更新源")
    }

    private fun fetchManifest(url: String): String = fetch(url) { connection, input ->
        if (connection.contentLengthLong > MAX_MANIFEST_BYTES) throw UpdateException("更新清单超过 256 KiB")
        val body = ByteArrayOutputStream()
        input.readChunks { buffer, count ->
            if (count > MAX_MANIFEST_BYTES - body.size()) throw UpdateException("更新清单超过 256 KiB")
            body.write(buffer, 0, count)
        }
        body.toByteArray().toString(Charsets.UTF_8)
    }

    private fun downloadHttpApk(url: String, partial: File, expectedSize: Long, onProgress: (Int) -> Unit) {
        fetch(url) { connection, input ->
            if (connection.contentLengthLong >= 0 && connection.contentLengthLong != expectedSize) {
                throw UpdateException("安装包大小与更新清单不符")
            }
            var downloaded = 0L
            partial.outputStream().buffered().use { output ->
                input.readChunks { buffer, count ->
                    downloaded += count
                    if (downloaded > expectedSize) throw UpdateException("安装包超出更新清单中的大小")
                    output.write(buffer, 0, count)
                    onProgress((downloaded * 100 / expectedSize).toInt())
                }
            }
        }
    }

    private fun verifyApkBytes(partial: File, manifest: UpdateManifest) {
        val digest = MessageDigest.getInstance("SHA-256")
        var size = 0L
        partial.inputStream().use { input ->
            input.readChunks { buffer, count ->
                size += count
                if (size > manifest.sizeBytes) throw UpdateException("安装包超出更新清单中的大小")
                digest.update(buffer, 0, count)
            }
        }
        if (size != manifest.sizeBytes) throw UpdateException("安装包大小与更新清单不符，已拒绝安装")
        val expected = ByteArray(32) { manifest.sha256.substring(it * 2, it * 2 + 2).toInt(16).toByte() }
        if (!MessageDigest.isEqual(digest.digest(), expected)) {
            throw UpdateException("安装包 SHA-256 校验失败，已拒绝安装")
        }
    }

    internal fun cachedApk(context: Context): File = File(context.cacheDir, "updates/xclaw-update.apk")

    fun installApk(
        activity: Activity,
        apkFile: File,
        openPermissionSettings: (Intent) -> Unit = activity::startActivity,
    ) {
        fun start(intent: Intent, launch: (Intent) -> Unit) {
            try {
                launch(intent)
            } catch (_: ActivityNotFoundException) {
                MaterialAlertDialogBuilder(activity).setMessage("系统无法打开安装界面")
                    .setPositiveButton("确定", null).show()
            } catch (_: SecurityException) {
                MaterialAlertDialogBuilder(activity).setMessage("系统限制了应用安装，请检查设备设置")
                    .setPositiveButton("确定", null).show()
            }
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !activity.packageManager.canRequestPackageInstalls()) {
            MaterialAlertDialogBuilder(activity)
                .setTitle("允许安装来自此来源的应用")
                .setMessage("请在系统设置中允许 Xclaw 安装更新，然后返回继续。")
                .setNegativeButton("取消", null)
                .setPositiveButton("前往设置") { _, _ ->
                    start(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${activity.packageName}")), openPermissionSettings)
                }
                .show()
            return
        }
        val uri = FileProvider.getUriForFile(activity, "${activity.packageName}.exports", apkFile)
        start(Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }, activity::startActivity)
    }

    @Suppress("DEPRECATION")
    private fun verifyPackage(context: Context, apk: File, expectedVersionCode: Int) {
        val manager = context.packageManager
        val modernSigning = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P
        val flags = if (modernSigning) PackageManager.GET_SIGNING_CERTIFICATES else PackageManager.GET_SIGNATURES
        val update = manager.getPackageArchiveInfo(apk.absolutePath, flags)
            ?: throw UpdateException("无法识别安装包，已拒绝安装")
        val version = if (modernSigning) update.longVersionCode else update.versionCode.toLong()
        if (update.packageName != context.packageName || version != expectedVersionCode.toLong()) {
            throw UpdateException("安装包的包名或版本号与更新清单不符，已拒绝安装")
        }
        fun PackageInfo.signers() = if (modernSigning) {
            signingInfo?.apkContentsSigners.orEmpty().toSet()
        } else {
            signatures.orEmpty().toSet()
        }
        val currentSigners = manager.getPackageInfo(context.packageName, flags).signers()
        if (currentSigners.isEmpty() || currentSigners != update.signers()) {
            throw UpdateException("安装包签名与当前应用不一致，已拒绝安装")
        }
    }

    private fun requireHttpsUri(value: String): URI {
        val uri = try { URI(value) } catch (_: URISyntaxException) { null }
        if (uri == null || !uri.scheme.equals("https", ignoreCase = true) || uri.host.isNullOrEmpty() ||
            uri.rawUserInfo != null || uri.rawFragment != null || (uri.port != -1 && uri.port !in 1..65535)
        ) throw UpdateException("请输入有效的 HTTPS 更新地址")
        return uri
    }

    private fun URI.isManifestUrl(): Boolean = path.orEmpty().endsWith(".json", ignoreCase = true)

    private fun applyMirror(prefix: URI, target: URI): URI {
        if (prefix.rawQuery != null) throw UpdateException("更新镜像前缀不能包含查询参数")
        return requireHttpsUri("${prefix.toString().trimEnd('/')}/$target")
    }

    private fun <T> fetch(url: String, read: (HttpURLConnection, InputStream) -> T): T {
        var uri = requireHttpsUri(url)
        repeat(MAX_REDIRECTS + 1) { attempt ->
            checkInterrupted()
            val connection = uri.toURL().openConnection() as HttpURLConnection
            try {
                connection.instanceFollowRedirects = false
                connection.connectTimeout = TIMEOUT_MS
                connection.readTimeout = TIMEOUT_MS
                connection.useCaches = false
                connection.setRequestProperty("Accept-Encoding", "identity")
                when (val status = connection.responseCode) {
                    HttpURLConnection.HTTP_OK -> {
                        val encoding = connection.getHeaderField("Content-Encoding")
                        if (encoding != null && !encoding.equals("identity", ignoreCase = true)) {
                            throw UpdateException("更新服务器返回了压缩响应")
                        }
                        return connection.inputStream.use { read(connection, it) }
                    }
                    301, 302, 303, 307, 308 -> {
                        if (attempt == MAX_REDIRECTS) throw UpdateException("更新服务器重定向次数过多")
                        val location = connection.getHeaderField("Location")
                            ?: throw UpdateException("更新服务器缺少重定向地址")
                        uri = requireHttpsUri(uri.resolve(location).toString())
                    }
                    else -> throw UpdateException("更新服务器请求失败（HTTP $status）")
                }
            } finally {
                connection.disconnect()
            }
        }
        error("No response after redirects")
    }

    private inline fun InputStream.readChunks(consume: (ByteArray, Int) -> Unit) {
        val buffer = ByteArray(32 * 1024)
        while (true) {
            checkInterrupted()
            val count = read(buffer)
            if (count == -1) return
            consume(buffer, count)
        }
    }

    private fun checkInterrupted() {
        if (Thread.currentThread().isInterrupted) throw InterruptedIOException()
    }

    private inline fun <T> updateResult(message: String, action: () -> T): Result<T> = try {
        Result.success(action())
    } catch (error: CancellationException) {
        throw error
    } catch (error: UpdateException) {
        Result.failure(error)
    } catch (error: Exception) {
        Result.failure(IOException(message, error))
    }

    private class UpdateException(message: String) : IOException(message)
}
