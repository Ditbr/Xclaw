package io.xclaw.mobile

import android.view.View
import android.widget.RadioGroup
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.radiobutton.MaterialRadioButton
import io.xclaw.mobile.databinding.DialogNetworkPolicyBinding

internal const val DEDICATED_LLM_PROXY_NOTE = "校园网大模型固定走专用代理，切换外网代理池不影响 LLM 对话"

internal fun NetworkPolicy.routeLabel(): String = selectedPool?.let(::labelFor) ?: "继承启动配置"

internal fun ProxyRuntimeStatus.stateLabel(): String = when (state) {
    "running" -> "运行中"
    "stopped", "disabled" -> "已停止"
    "degraded" -> "降级"
    "error", "failed" -> "异常"
    "starting" -> "启动中"
    "stopping" -> "停止中"
    "restarting" -> "重启中"
    "reloading" -> "重载中"
    else -> "未知"
}

internal fun ProxyRuntimeStatus.canStop(): Boolean =
    state in setOf("running", "degraded", "starting", "restarting", "reloading", "stopping") ||
        pools.values.any { it.listening }

internal fun NetworkPolicy.runtimeSummary(detailed: Boolean): String? {
    val status = runtime?.takeIf { it.enabled } ?: return null
    val pools = status.pools.entries.joinToString(" / ") { (id, pool) ->
        val label = (pool.label ?: labelFor(id)).removeSuffix("代理池").trim().ifEmpty { shortLabelFor(id) }
        val readiness = when {
            pool.listening -> "就绪"
            !pool.configured -> "未配置"
            else -> "端口未就绪"
        }
        "$label ${pool.nodeCount} 节点 · $readiness"
    }
    if (!detailed) return listOf("内置代理模块：${status.stateLabel()}", pools)
        .filter(String::isNotEmpty).joinToString("\n")

    val seconds = status.uptimeSeconds.toLong()
    val uptime = when {
        seconds >= 3_600 -> "${seconds / 3_600} 小时 ${seconds / 60 % 60} 分钟"
        seconds >= 60 -> "${seconds / 60} 分钟 ${seconds % 60} 秒"
        else -> "$seconds 秒"
    }
    return buildString {
        append(status.stateLabel())
        if (pools.isNotEmpty()) append('\n').append(pools)
        append("\n运行 ").append(uptime).append(" · 重启 ").append(status.restartCount).append(" 次")
        status.lastError?.let { append("\n最近错误：").append(it) }
    }
}

internal fun AppCompatActivity.showNetworkPolicyPicker(
    policy: NetworkPolicy?,
    error: String = "",
    neutralLabel: String? = null,
    onNeutral: () -> Unit = {},
    onSelect: (String?) -> Unit,
): AlertDialog {
    val binding = DialogNetworkPolicyBinding.inflate(layoutInflater)
    binding.proxySummary.text = buildList {
        if (policy != null) {
            add("当前路线：${policy.routeLabel()}")
            policy.runtimeSummary(detailed = false)?.let(::add)
            if (policy.llmUsesDedicatedProxy) add(DEDICATED_LLM_PROXY_NOTE)
            if (!policy.available) add(policy.disabledReason.ifEmpty { "当前部署未开放运行时网络策略" })
        }
        if (error.isNotBlank()) add(error)
        if (isEmpty()) add("尚未读取服务端策略")
    }.joinToString("\n")
    val builder = MaterialAlertDialogBuilder(this)
        .setTitle("外网代理池")
        .setView(binding.root)
        .setNegativeButton("关闭", null)
    if (neutralLabel != null) builder.setNeutralButton(neutralLabel) { _, _ -> onNeutral() }
    val dialog = builder.create()
    if (policy != null) {
        val options = listOf(null) + NetworkPolicy.defaultPoolLabels.keys
        for (pool in options) {
            val configured = pool == null || policy.options.any { it.id == pool && it.available }
            binding.proxyChoices.addView(MaterialRadioButton(dialog.context).apply {
                id = View.generateViewId()
                text = (pool?.let(policy::labelFor) ?: "继承启动配置") + if (configured) "" else "（未配置）"
                isChecked = pool == policy.selectedPool
                isEnabled = policy.available && configured
                minHeight = (48 * resources.displayMetrics.density).toInt()
                setOnClickListener {
                    dialog.dismiss()
                    if (pool != policy.selectedPool) onSelect(pool)
                }
            }, RadioGroup.LayoutParams(RadioGroup.LayoutParams.MATCH_PARENT, RadioGroup.LayoutParams.WRAP_CONTENT))
        }
    }
    dialog.showSecure()
    return dialog
}
