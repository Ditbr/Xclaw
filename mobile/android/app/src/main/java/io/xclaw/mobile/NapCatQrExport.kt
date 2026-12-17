package io.xclaw.mobile

import android.content.ClipData
import android.content.ContentValues
import android.content.Intent
import android.graphics.BitmapFactory
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.util.Base64
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.FileProvider
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONTokener
import java.io.File

private const val PNG_MIME = "image/png"
private const val PNG_DATA_PREFIX = "data:image/png;base64,"
private const val MAX_BASE64_LENGTH = 6 * 1024 * 1024
private const val MAX_PNG_DIMENSION = 4096
private val PNG_SIGNATURE = byteArrayOf(0x89.toByte(), 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a)

internal suspend fun NapCatWebViewActivity.exportNapCatQr(result: String?) {
    val png = withContext(Dispatchers.IO) { decodeQrPng(result) }
    exportNapCatQrPng(png)
}

internal suspend fun AppCompatActivity.exportNapCatQrPng(png: ByteArray?) {
    if (png == null) {
        toast("未检测到二维码，请先在页面打开扫码登录")
        return
    }

    val name = "napcat-qr-${System.currentTimeMillis()}.png"
    if (Build.VERSION.SDK_INT >= 29) {
        val saved = withContext(Dispatchers.IO) { runCatching { saveQrToPictures(name, png) }.isSuccess }
        toast(if (saved) "二维码已保存到相册，可打开 QQ 扫一扫从相册选取" else "无法保存二维码")
    } else {
        val file = withContext(Dispatchers.IO) {
            runCatching {
                val folder = File(cacheDir, "napcat-qr")
                folder.mkdirs()
                folder.listFiles()?.filter { System.currentTimeMillis() - it.lastModified() > 86_400_000L }
                    ?.forEach { it.delete() }
                File(folder, name).apply {
                    try {
                        writeBytes(png)
                    } catch (error: Exception) {
                        delete()
                        throw error
                    }
                }
            }.getOrNull()
        }
        val shared = file != null && runCatching { shareQr(file) }.isSuccess
        if (!shared) {
            file?.delete()
            toast("无法分享二维码")
        }
    }
}

private fun decodeQrPng(result: String?): ByteArray? {
    if (result == null || result.length > MAX_BASE64_LENGTH + PNG_DATA_PREFIX.length + 2) return null
    val dataUrl = runCatching { JSONTokener(result).nextValue() as? String }.getOrNull() ?: return null
    if (!dataUrl.startsWith(PNG_DATA_PREFIX)) return null
    val png = runCatching { Base64.decode(dataUrl.removePrefix(PNG_DATA_PREFIX), Base64.NO_WRAP) }
        .getOrNull() ?: return null
    if (png.size < PNG_SIGNATURE.size || PNG_SIGNATURE.indices.any { png[it] != PNG_SIGNATURE[it] }) return null
    val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
    BitmapFactory.decodeByteArray(png, 0, png.size, bounds)
    return png.takeIf {
        bounds.outMimeType == PNG_MIME && bounds.outWidth in 1..MAX_PNG_DIMENSION &&
            bounds.outHeight in 1..MAX_PNG_DIMENSION
    }
}

@androidx.annotation.RequiresApi(29)
private fun AppCompatActivity.saveQrToPictures(name: String, png: ByteArray) {
    val values = ContentValues().apply {
        put(MediaStore.Images.Media.DISPLAY_NAME, name)
        put(MediaStore.Images.Media.MIME_TYPE, PNG_MIME)
        put(MediaStore.Images.Media.RELATIVE_PATH, "${Environment.DIRECTORY_PICTURES}/Xclaw")
        put(MediaStore.Images.Media.IS_PENDING, 1)
    }
    val collection = MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
    val uri = checkNotNull(contentResolver.insert(collection, values))
    try {
        checkNotNull(contentResolver.openOutputStream(uri)).use { it.write(png) }
        values.clear()
        values.put(MediaStore.Images.Media.IS_PENDING, 0)
        check(contentResolver.update(uri, values, null, null) > 0)
    } catch (error: Exception) {
        contentResolver.delete(uri, null, null)
        throw error
    }
}

private fun AppCompatActivity.shareQr(file: File) {
    val uri = FileProvider.getUriForFile(this, "${packageName}.exports", file)
    val intent = Intent(Intent.ACTION_SEND)
        .setType(PNG_MIME)
        .putExtra(Intent.EXTRA_STREAM, uri)
        .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
    intent.clipData = ClipData.newUri(contentResolver, "NapCat 二维码", uri)
    startActivity(Intent.createChooser(intent, "保存或分享二维码"))
}
