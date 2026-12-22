package io.xclaw.mobile

import android.animation.ValueAnimator
import android.annotation.TargetApi
import android.content.Context
import android.database.ContentObserver
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.AttributeSet
import android.view.View
import android.view.animation.LinearInterpolator
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin

class SessionLoaderView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0,
) : View(context, attrs, defStyleAttr) {
    enum class Style { XCLAW, NAPCAT }

    private val primary = context.getColor(R.color.xclaw_primary)
    private val highlight = context.getColor(R.color.xclaw_accent)
    private val tint = context.getColor(R.color.xclaw_loading_tint)
    private val surface = context.getColor(R.color.xclaw_surface)
    private val line = context.getColor(R.color.xclaw_line)
    private val direct = context.getColor(R.color.xclaw_direct)
    private val relay = context.getColor(R.color.xclaw_relay)
    private val fill = Paint(Paint.ANTI_ALIAS_FLAG)
    private val stroke = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeJoin = Paint.Join.ROUND
    }
    private val primaryOrbit = RectF(-34f, -34f, 34f, 34f)
    private val secondaryOrbit = RectF(-27f, -27f, 27f, 27f)
    private val badge = Path().apply {
        moveTo(0f, -19f)
        cubicTo(16f, -19f, 19f, -16f, 19f, 0f)
        cubicTo(19f, 16f, 16f, 19f, 0f, 19f)
        cubicTo(-16f, 19f, -19f, 16f, -19f, 0f)
        cubicTo(-19f, -16f, -16f, -19f, 0f, -19f)
        close()
    }
    private val xMark = Path().apply {
        moveTo(-9f, -10f)
        lineTo(-3.6f, -10f)
        lineTo(0f, -4.1f)
        lineTo(3.6f, -10f)
        lineTo(9f, -10f)
        lineTo(3f, 0f)
        lineTo(9f, 10f)
        lineTo(3.6f, 10f)
        lineTo(0f, 4.1f)
        lineTo(-3.6f, 10f)
        lineTo(-9f, 10f)
        lineTo(-3f, 0f)
        close()
    }
    private val catMark = Path().apply {
        moveTo(-9f, -1f)
        lineTo(-9f, -8f)
        lineTo(-3.5f, -4.5f)
        lineTo(3.5f, -4.5f)
        lineTo(9f, -8f)
        lineTo(9f, 1.5f)
        quadTo(9f, 6.5f, 3.5f, 6.5f)
        lineTo(-0.5f, 6.5f)
        lineTo(-4.5f, 9.5f)
        lineTo(-4.5f, 6.5f)
        quadTo(-9f, 6.5f, -9f, 1.5f)
        close()
    }
    private val halo = RadialGradient(
        0f, 0f, 43f, intArrayOf(tint, tint, Color.TRANSPARENT),
        floatArrayOf(0f, 0.52f, 1f), Shader.TileMode.CLAMP,
    )
    private val badgeGradient = LinearGradient(
        -16f, -19f, 16f, 19f, surface, tint, Shader.TileMode.CLAMP,
    )
    private val xclawGlow = nodeGlow(highlight)
    private val napcatGlow = nodeGlow(relay)

    var style: Style = Style.XCLAW
        set(value) {
            field = value
            invalidate()
        }

    private var phase = 0f
    private val animator = ValueAnimator.ofFloat(0f, 1f).apply {
        duration = 5_600L
        repeatCount = ValueAnimator.INFINITE
        interpolator = LinearInterpolator()
        addUpdateListener {
            if (ValueAnimator.areAnimatorsEnabled()) {
                phase = it.animatedFraction
                invalidate()
            } else {
                stopAnimation()
            }
        }
    }
    private val syncAnimation = Runnable { updateAnimation() }
    private var unregisterScaleListener: (() -> Unit)? = null
    private val durationObserver = object : ContentObserver(Handler(Looper.getMainLooper())) {
        override fun onChange(selfChange: Boolean) {
            // Let the framework apply the new animator scale before checking it.
            if (isAttachedToWindow) postOnAnimation(syncAnimation)
        }
    }

    init {
        val attributes = context.obtainStyledAttributes(attrs, R.styleable.SessionLoaderView, defStyleAttr, 0)
        style = Style.entries[attributes.getInt(R.styleable.SessionLoaderView_sessionLoaderStyle, 0)]
        attributes.recycle()
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        if (Build.VERSION.SDK_INT >= 33) {
            unregisterScaleListener = observeAnimatorScale()
        } else {
            context.contentResolver.registerContentObserver(
                Settings.Global.getUriFor(Settings.Global.ANIMATOR_DURATION_SCALE), false, durationObserver,
            )
        }
        updateAnimation()
    }

    override fun onDetachedFromWindow() {
        if (Build.VERSION.SDK_INT >= 33) {
            unregisterScaleListener?.invoke()
            unregisterScaleListener = null
        } else {
            context.contentResolver.unregisterContentObserver(durationObserver)
        }
        removeCallbacks(syncAnimation)
        stopAnimation()
        super.onDetachedFromWindow()
    }

    @TargetApi(33)
    private fun observeAnimatorScale(): () -> Unit {
        val listener = ValueAnimator.DurationScaleChangeListener { post(syncAnimation) }
        ValueAnimator.registerDurationScaleChangeListener(listener)
        return { ValueAnimator.unregisterDurationScaleChangeListener(listener) }
    }

    override fun onVisibilityChanged(changedView: View, visibility: Int) {
        super.onVisibilityChanged(changedView, visibility)
        if (isAttachedToWindow) updateAnimation()
    }

    override fun onWindowVisibilityChanged(visibility: Int) {
        super.onWindowVisibilityChanged(visibility)
        if (isAttachedToWindow) updateAnimation()
    }

    private fun updateAnimation() {
        if (isAttachedToWindow && isShown && windowVisibility == VISIBLE && ValueAnimator.areAnimatorsEnabled()) {
            if (!animator.isStarted) animator.start()
        } else {
            stopAnimation()
        }
    }

    private fun stopAnimation() {
        animator.cancel()
        if (phase != 0f) {
            phase = 0f
            invalidate()
        }
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val scale = minOf(width, height) / 88f
        val rotation = phase * 360f
        val breath = (1f - cos(phase * PI * 4).toFloat()) * 0.5f
        val napcat = style == Style.NAPCAT
        val accent = if (napcat) relay else direct
        canvas.save()
        canvas.translate(width * 0.5f, height * 0.5f)
        canvas.scale(scale, scale)

        drawHalo(canvas, breath)

        stroke.color = tint
        stroke.strokeWidth = 1.25f
        canvas.drawOval(primaryOrbit, stroke)
        canvas.drawOval(secondaryOrbit, stroke)
        stroke.color = primary
        stroke.strokeWidth = 2.4f
        canvas.drawArc(primaryOrbit, -118f + rotation, 96f + 20f * breath, false, stroke)
        val nodeAngle = 31f - rotation
        stroke.color = accent
        stroke.alpha = 165
        stroke.strokeWidth = 1.65f
        canvas.drawArc(secondaryOrbit, nodeAngle, 68f, false, stroke)
        drawNode(canvas, nodeAngle, accent, if (napcat) napcatGlow else xclawGlow)

        drawBadge(canvas, breath, napcat)
        canvas.restore()
    }

    private fun drawHalo(canvas: Canvas, breath: Float) {
        canvas.save()
        val haloScale = 0.91f + breath * 0.09f
        canvas.scale(haloScale, haloScale)
        fill.color = Color.WHITE
        fill.shader = halo
        canvas.drawCircle(0f, 0f, 43f, fill)
        fill.shader = null
        stroke.color = tint
        stroke.alpha = (110 + breath * 85).toInt()
        stroke.strokeWidth = 0.9f
        canvas.drawCircle(0f, 0f, 41f, stroke)
        canvas.restore()
    }

    private fun drawNode(canvas: Canvas, angle: Float, color: Int, glow: RadialGradient) {
        val radians = angle * PI / 180.0
        canvas.save()
        canvas.translate(secondaryOrbit.right * cos(radians).toFloat(), secondaryOrbit.bottom * sin(radians).toFloat())
        fill.color = Color.WHITE
        fill.shader = glow
        canvas.drawCircle(0f, 0f, 6f, fill)
        fill.shader = null
        fill.color = surface
        canvas.drawCircle(0f, 0f, 3.25f, fill)
        fill.color = color
        canvas.drawCircle(0f, 0f, 2.4f, fill)
        canvas.restore()
    }

    private fun drawBadge(canvas: Canvas, breath: Float, napcat: Boolean) {
        canvas.save()
        val badgeScale = 1f + 0.045f * breath
        canvas.scale(badgeScale, badgeScale)
        fill.color = Color.WHITE
        fill.shader = badgeGradient
        canvas.drawPath(badge, fill)
        fill.shader = null
        stroke.color = line
        stroke.strokeWidth = 1f
        canvas.drawPath(badge, stroke)
        if (napcat) {
            stroke.color = primary
            stroke.strokeWidth = 1.65f
            canvas.drawPath(catMark, stroke)
            fill.color = direct
            canvas.drawCircle(-3f, 1f, 1.25f, fill)
            fill.color = relay
            canvas.drawCircle(3f, 1f, 1.25f, fill)
        } else {
            fill.color = primary
            canvas.drawPath(xMark, fill)
        }
        canvas.restore()
    }

    private fun nodeGlow(color: Int): RadialGradient = RadialGradient(
        0f, 0f, 6f, (color and 0x00FFFFFF) or 0x66000000, color and 0x00FFFFFF, Shader.TileMode.CLAMP,
    )
}
