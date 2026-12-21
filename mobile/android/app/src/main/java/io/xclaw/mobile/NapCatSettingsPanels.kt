package io.xclaw.mobile

import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import androidx.core.view.isVisible
import com.google.android.material.materialswitch.MaterialSwitch
import io.xclaw.mobile.databinding.ActivityNapcatBinding
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch

internal class NapCatSettingsPanels(
    private val activity: NapCatActivity,
    private val binding: ActivityNapcatBinding,
    private val auth: NapCatAuthenticationController,
    private val scope: () -> CoroutineScope?,
    private val isOnline: () -> Boolean,
) {
    private var networkConfig: NapCatOb11Config? = null
    private var networkError = ""
    private var networkBusy = false
    private var runtimeConfig: NapCatRuntimeConfig? = null
    private var runtimeError = ""
    private var runtimeBusy = false
    private var renderingRuntime = false
    private val consoleButtons = listOf(R.id.console_debug, R.id.console_info, R.id.console_error)
    private val consoleLevels get() = NapCatApiClient.consoleLogLevels
    val hasRuntimeConfig get() = runtimeConfig != null

    init {
        binding.consoleLevel.addOnButtonCheckedListener { _, id, checked ->
            if (checked && !renderingRuntime) {
                consoleLevels.getOrNull(consoleButtons.indexOf(id))?.let { level ->
                    scope()?.launch { saveRuntime(consoleLevel = level) }
                }
            }
        }
        binding.fileLogSwitch.setOnCheckedChangeListener { _, enabled ->
            if (!renderingRuntime) scope()?.launch { saveRuntime(fileLog = enabled) }
        }
    }

    fun clear() {
        binding.versionInfo.isVisible = false
        binding.runtimeCard.isVisible = false
        runtimeConfig = null
        runtimeError = ""
        clearNetwork()
    }

    fun clearNetwork() {
        networkConfig = null
        networkError = ""
        renderNetwork()
    }

    suspend fun loadNetwork() {
        renderNetwork()
        networkConfig = auth.request({ networkError = "无法读取 OneBot 连接，请刷新重试。" }) {
            auth.authorized(auth.api::getOb11Config)
        }
        renderNetwork()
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
            val row = LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(activity.dp(12), activity.dp(8), activity.dp(10), activity.dp(8))
                background = activity.rounded(R.color.napcat_offline_tint, 12f)
            }
            val labels = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
            labels.addView(activity.detailText(name, R.color.xclaw_ink).apply {
                setTextAppearance(com.google.android.material.R.style.TextAppearance_Material3_TitleSmall)
            })
            labels.addView(activity.badge(entry.typeLabel, false).apply {
                background = activity.rounded(R.color.napcat_protocol_tint, 20f)
            }, LinearLayout.LayoutParams(-2, -2))
            if (entry.endpoint.isNotBlank()) labels.addView(activity.detailText(entry.endpoint))
            labels.addView(activity.detailText(if (entry.hasToken) "已设 Token" else "无 Token"))
            row.addView(labels, LinearLayout.LayoutParams(0, -2, 1f))
            row.addView(MaterialSwitch(activity).apply {
                minimumHeight = activity.dp(48)
                contentDescription = "$name ${entry.typeLabel} 启停"
                isChecked = if (entry.bucket == pending?.bucket && entry.index == pending.index) pending.enabled else entry.enabled
                isEnabled = !networkBusy
                setOnCheckedChangeListener { _, enabled -> scope()?.launch { saveEndpoint(entry, enabled) } }
            })
            binding.networkEndpoints.addView(row, LinearLayout.LayoutParams(-1, -2).apply { topMargin = activity.dp(8) })
        }
    }

    private suspend fun saveEndpoint(entry: NapCatNetworkEndpoint, enabled: Boolean) {
        if (networkBusy || networkConfig == null || !isOnline()) return
        networkBusy = true
        renderNetwork(entry.copy(enabled = enabled))
        try {
            val updated = auth.request({ activity.toast("保存连接失败：$it") }) {
                auth.authorized { current ->
                    val latest = auth.api.getOb11Config(current)
                    val target = latest.endpoints.find { it.bucket == entry.bucket && it.index == entry.index }
                    if (target == null || target.copy(enabled = entry.enabled) != entry) {
                        return@authorized latest to false
                    }
                    val config = if (target.enabled == enabled) latest
                    else auth.api.setOb11EndpointEnabled(current, latest.rawJson, entry.bucket, entry.index, enabled)
                    config to true
                }
            }
            if (updated != null) {
                networkConfig = updated.first
                activity.toast(if (updated.second) "已保存连接配置" else "连接配置已有变化，请重新选择。")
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
            binding.bypassBadges.addView(activity.badge(name, enabled).apply {
                val color = if (enabled) R.color.xclaw_direct else R.color.xclaw_muted
                val dot = activity.rounded(color, 8f).apply { setBounds(0, 0, activity.dp(7), activity.dp(7)) }
                setCompoundDrawablesRelative(dot, null, null, null)
                compoundDrawablePadding = activity.dp(6)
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
            auth.request({ activity.toast("保存运行配置失败：$it") }) {
                auth.authorized {
                    val latest = auth.api.getNapCatConfig(it)
                    val enabled = fileLog ?: latest.fileLog
                    val level = consoleLevel ?: latest.consoleLogLevel
                    auth.api.updateNapCatConfig(it, enabled, level)
                    latest.copy(fileLog = enabled, consoleLogLevel = level)
                }
            }?.let {
                runtimeConfig = it
                activity.toast("已保存运行配置")
            }
        } finally {
            runtimeBusy = false
            renderRuntime()
        }
    }

    suspend fun loadManagement() {
        binding.runtimeCard.isVisible = true
        renderRuntime()
        runtimeConfig = auth.request({ runtimeError = "无法读取运行配置，请刷新重试。" }) {
            auth.authorized(auth.api::getNapCatConfig)
        }
        renderRuntime()
        if (auth.credential == null) return
        val napCat = auth.request({}) { auth.authorized(auth.api::getNapCatVersion) }
        if (auth.credential == null) return
        val qq = auth.request({}) { auth.authorized(auth.api::getQqVersion) }
        if (auth.credential == null) return
        val versions = listOfNotNull(
            napCat?.takeIf(String::isNotBlank)?.let { "NapCat v${it.removePrefix("v").removePrefix("V")}" },
            qq?.takeIf(String::isNotBlank)?.let { "QQ $it" },
        )
        binding.versionInfo.text = versions.joinToString(" · ")
        binding.versionInfo.isVisible = versions.isNotEmpty()
    }

}
