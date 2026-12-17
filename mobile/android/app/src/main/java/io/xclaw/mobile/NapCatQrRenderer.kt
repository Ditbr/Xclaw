package io.xclaw.mobile

import android.graphics.Bitmap
import android.graphics.Color
import com.google.zxing.BarcodeFormat
import com.google.zxing.EncodeHintType
import com.google.zxing.common.BitMatrix
import com.google.zxing.qrcode.QRCodeWriter
import com.google.zxing.qrcode.decoder.ErrorCorrectionLevel
import java.io.ByteArrayOutputStream

internal object NapCatQrRenderer {
    private const val SIZE = 640

    fun encode(qrcodeUrl: String): BitMatrix = QRCodeWriter().encode(
        qrcodeUrl, BarcodeFormat.QR_CODE, SIZE, SIZE,
        mapOf(
            EncodeHintType.ERROR_CORRECTION to ErrorCorrectionLevel.M,
            EncodeHintType.MARGIN to 4,
            EncodeHintType.CHARACTER_SET to "UTF-8",
        ),
    )

    fun render(qrcodeUrl: String): Bitmap {
        val code = encode(qrcodeUrl)
        val pixels = IntArray(SIZE * SIZE) { index ->
            if (code[index % SIZE, index / SIZE]) Color.BLACK else Color.WHITE
        }
        return Bitmap.createBitmap(pixels, SIZE, SIZE, Bitmap.Config.ARGB_8888)
    }

    fun encodePng(bitmap: Bitmap): ByteArray = ByteArrayOutputStream().use { output ->
        check(bitmap.compress(Bitmap.CompressFormat.PNG, 100, output))
        output.toByteArray()
    }
}
