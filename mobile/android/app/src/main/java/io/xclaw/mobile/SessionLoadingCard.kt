package io.xclaw.mobile

import android.animation.ValueAnimator
import android.view.View
import android.view.ViewGroup
import androidx.core.view.isVisible

internal class SessionLoadingCard(private val card: View) {
    private val loader = card.findViewById<View>(R.id.session_loader)
    private val progress = card.findViewById<View>(R.id.session_progress)
    private val steps = card.findViewById<ViewGroup>(R.id.session_steps)
    private var fading = false

    val isShowing: Boolean get() = card.isVisible && !fading

    init {
        selectStep(0)
    }

    fun show(activeStep: Int?) {
        card.animate().cancel()
        fading = false
        card.alpha = 1f
        val loading = activeStep != null
        loader.isVisible = loading
        progress.isVisible = loading
        steps.isVisible = loading
        if (activeStep != null) selectStep(activeStep)
        card.isVisible = true
    }

    fun selectStep(activeStep: Int) {
        for (index in 0 until steps.childCount) {
            val step = steps.getChildAt(index)
            step.isSelected = index == activeStep
            step.isActivated = index < activeStep
        }
    }

    fun hide() {
        if (!isShowing) return
        if (!ValueAnimator.areAnimatorsEnabled()) {
            card.isVisible = false
            return
        }
        fading = true
        card.animate()
            .alpha(0f)
            .setDuration(220L)
            .withEndAction {
                card.isVisible = false
                card.alpha = 1f
                fading = false
            }
            .start()
    }
}
