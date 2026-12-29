package io.xclaw.mobile

import android.content.Context
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.util.concurrent.locks.ReentrantReadWriteLock
import kotlin.concurrent.read
import kotlin.concurrent.write

internal data class BridgeUiState(
    val state: String = "unconfigured",
    val message: String = "",
    val authUrl: String = "",
    val tailscaleIp: String = "",
    val peerSummary: String = "",
    val proxyOrigin: String = "",
    val dashboardRevision: Long = 0,
    val napcatProxyOrigin: String = "",
    val napcatRevision: Long = 0,
    val napcatConfigured: Boolean = false,
    val networkEvent: Long = 0,
    val isNetworkOnline: Boolean = false,
    val profileId: String = "default",
)

internal interface BridgeEvents {
    fun onStateChanged(state: String, message: String)
    fun onAuthURL(url: String)
    fun onPeerInfo(tailscaleIP: String, peerSummary: String)
}

internal interface DashboardDiagnosticsClient {
    fun isRunning(): Boolean
    fun fetchDashboardDiagnostics(probe: Boolean): String
}

internal data class NetworkPolicyOption(val id: String, val available: Boolean)

internal data class ProxyRuntimePool(
    val label: String?,
    val configured: Boolean,
    val nodeCount: Int,
    val urltestCount: Int,
    val listening: Boolean,
    val sourceFormat: String?,
    val sourceUpdatedAt: String?,
) {
    companion object {
        fun parse(json: JSONObject) = ProxyRuntimePool(
            label = json.optionalText("label"),
            configured = json.optBoolean("configured"),
            nodeCount = json.optInt("node_count"),
            urltestCount = json.optInt("urltest_count"),
            listening = json.optBoolean("listening"),
            sourceFormat = json.optionalText("source_format"),
            sourceUpdatedAt = json.optionalText("source_updated_at"),
        )
    }
}

internal data class ProxyRuntimeStatus(
    val enabled: Boolean,
    val managed: Boolean,
    val state: String,
    val uptimeSeconds: Double,
    val restartCount: Int,
    val lastReloadAt: String?,
    val lastError: String?,
    val pools: Map<String, ProxyRuntimePool>,
) {
    companion object {
        fun parse(json: JSONObject) = ProxyRuntimeStatus(
            enabled = json.optBoolean("enabled"),
            managed = json.optBoolean("managed"),
            state = json.optionalText("state").orEmpty(),
            uptimeSeconds = json.optDouble("uptime_seconds", 0.0).takeIf { it.isFinite() && it >= 0 } ?: 0.0,
            restartCount = json.optInt("restart_count"),
            lastReloadAt = json.optionalText("last_reload_at"),
            lastError = json.optionalText("last_error"),
            pools = buildMap {
                val pools = json.optJSONObject("pools")
                pools?.keys()?.forEach { id ->
                    pools.optJSONObject(id)?.let { put(id, ProxyRuntimePool.parse(it)) }
                }
            },
        )
    }
}

internal data class NetworkPolicy(
    val pool: String?,
    val usingLegacyDefaults: Boolean,
    val options: List<NetworkPolicyOption>,
    val available: Boolean,
    val disabledReason: String,
    val poolLabels: Map<String, String> = defaultPoolLabels,
    val llmUsesDedicatedProxy: Boolean = false,
    val runtime: ProxyRuntimeStatus? = null,
    val summary: String? = null,
) {
    val selectedPool get() = if (usingLegacyDefaults) null else pool

    fun labelFor(poolId: String): String = poolLabels[poolId] ?: defaultPoolLabels[poolId] ?: poolId

    fun shortLabelFor(poolId: String?): String = when (poolId) {
        null -> "默认"
        "direct" -> "直连"
        else -> labelFor(poolId).removeSuffix("代理池").trim().ifEmpty { labelFor(poolId) }
    }

    companion object {
        val defaultPoolLabels = mapOf(
            "direct" to "不使用代理（直连）",
            "ldy" to "灵动云代理池",
            "claw" to "独角兽代理池",
        )

        fun parse(raw: String): NetworkPolicy {
            val json = JSONObject(raw)
            val pool = if (json.isNull("pool")) null else json.getString("pool").also {
                require(it in defaultPoolLabels) { "未知外网代理池" }
            }
            val options = json.getJSONArray("options")
            val labels = json.optJSONObject("pool_labels")
            return NetworkPolicy(
                pool = pool,
                usingLegacyDefaults = json.getBoolean("using_legacy_defaults"),
                options = List(options.length()) { index ->
                    val option = options.getJSONObject(index)
                    val id = option.getString("id")
                    require(id in defaultPoolLabels) { "未知外网代理池" }
                    NetworkPolicyOption(id, option.getBoolean("available"))
                },
                available = json.getBoolean("available"),
                disabledReason = json.optionalText("disabled_reason").orEmpty(),
                poolLabels = defaultPoolLabels.mapValues { (id, fallback) -> labels?.optionalText(id) ?: fallback },
                llmUsesDedicatedProxy = json.optBoolean("llm_uses_dedicated_proxy"),
                runtime = json.optJSONObject("runtime")?.let(ProxyRuntimeStatus::parse),
                summary = json.optionalText("summary"),
            )
        }
    }
}

private fun JSONObject.optionalText(key: String): String? =
    (opt(key) as? String)?.trim()?.takeIf { it.isNotEmpty() }

internal data class NetworkPolicyTarget(val profileId: String, val origin: String, val revision: Long)

internal fun BridgeUiState.networkPolicyTarget(profileId: String): NetworkPolicyTarget? =
    if (state == "running" && proxyOrigin.isNotEmpty() && this.profileId == profileId) {
        NetworkPolicyTarget(profileId, proxyOrigin, dashboardRevision)
    } else null

internal class BridgeManager(context: Context) : DashboardUpdateRelay, DashboardDiagnosticsClient, NapCatTransport {
    private val memoryTrimScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val ioLock = Mutex()
    private val eventLock = Any()
    private val napCatTargetLock = ReentrantReadWriteLock()
    private val stateRoot = context.noBackupFilesDir
    private val mutableState = MutableStateFlow(BridgeUiState())
    val state = mutableState.asStateFlow()

    private var generation = 0L
    private var napcatRevision = 0L
    private var bridge: NativeBridge? = null
    private var activeConfig: MobileConfig? = null
    private var network = NetworkSnapshot()
    private var fallbackDns = ""
    private val networkMonitor = NetworkDnsMonitor(context, ::updateDns).also { it.start() }

    suspend fun applyConfig(config: MobileConfig, forceRestart: Boolean = false, requireCurrent: (() -> Boolean)? = null): Result<Unit> = withContext(Dispatchers.IO) {
        ioLock.withLock {
            if (requireCurrent?.invoke() == false) return@withLock Result.failure(IllegalStateException("服务器配置已切换"))
            val napcatConfigured = config.napcatUrl.isNotBlank()
            if (config.targetUrl.isBlank()) {
                stopLocked(BridgeUiState(napcatConfigured = napcatConfigured, profileId = config.profileId))
                return@withLock Result.success(Unit)
            }
            val current = synchronized(eventLock) { bridge }
            val previous = activeConfig
            if (!forceRestart && current != null && previous != null && previous.profileId == config.profileId &&
                mutableState.value.state !in listOf("error", "stopped") && previous.hostname == config.hostname &&
                previous.tailscaleAuthKey == config.tailscaleAuthKey
            ) {
                val changed = previous.targetUrl != config.targetUrl ||
                    previous.dashboardToken != config.dashboardToken
                val updated = runCatching {
                    if (changed) current.updateConfig(config.targetUrl, config.dashboardToken)
                    activeConfig = config
                    synchronized(eventLock) {
                        fallbackDns = config.fallbackDnsServers
                        current.updateDns(combinedDns())
                        if (changed) {
                            val ui = mutableState.value
                            mutableState.value = ui.copy(dashboardRevision = ui.dashboardRevision + 1)
                        }
                    }
                }
                return@withLock updated.fold(
                    onSuccess = { applyNapCat(current, config, previous.napcatUrl) },
                    onFailure = { Result.failure(it) },
                )
            }

            stopLocked(BridgeUiState("connecting", "正在启动 Tailscale", napcatConfigured = napcatConfigured, profileId = config.profileId))
            val result = runCatching {
                val node = NativeBridge()
                val id: Long
                val dns: String
                synchronized(eventLock) {
                    id = generation
                    fallbackDns = config.fallbackDnsServers
                    dns = combinedDns()
                    node.updateNetwork(network)
                }
                val stateDir = File(stateRoot, profileStateDirectoryName(config.profileId))
                node.start(stateDir.absolutePath, config, dns, events(id))
                synchronized(eventLock) {
                    bridge = node
                    node.updateDns(combinedDns())
                    node.updateNetwork(network)
                    mutableState.value = mutableState.value.copy(proxyOrigin = node.proxyOrigin())
                }
                activeConfig = config
                node
            }
            if (result.isFailure) {
                val message = if (NativeBridge.available) "无法启动 Tailscale，请重试"
                else "此构建缺少 Tailscale 桥接库，请安装完整 APK"
                stopLocked(BridgeUiState("error", message, napcatConfigured = napcatConfigured, profileId = config.profileId))
            }
            result.fold(
                onSuccess = { node -> applyNapCat(node, config, "") },
                onFailure = { Result.failure(it) },
            )
        }
    }

    private fun applyNapCat(node: NativeBridge, config: MobileConfig, previousUrl: String): Result<Unit> = napCatTargetLock.write {
        val result = runCatching { node.setNapCatTarget(config.napcatUrl) }
        if (result.isFailure && previousUrl != config.napcatUrl) {
            node.setNapCatTarget("")
        }
        val origin = node.napCatProxyOrigin()
        synchronized(eventLock) {
            val ui = mutableState.value
            if (ui.napcatProxyOrigin != origin || previousUrl != config.napcatUrl) {
                node.stopNapCatLogStream()
                napcatRevision++
            }
            mutableState.value = ui.copy(
                napcatProxyOrigin = origin,
                napcatRevision = napcatRevision,
                napcatConfigured = config.napcatUrl.isNotBlank(),
            )
        }
        result
    }

    fun updateDns(snapshot: NetworkSnapshot) = synchronized(eventLock) {
        if (network != snapshot) {
            val ui = mutableState.value
            val changed = network.connectionChanged(snapshot)
            network = snapshot
            mutableState.value = ui.copy(
                isNetworkOnline = snapshot.isOnline,
                networkEvent = ui.networkEvent + if (changed) 1 else 0,
            )
            bridge?.updateDns(combinedDns())
            bridge?.updateNetwork(snapshot)
        }
    }

    private fun combinedDns(): String = listOf(network.dns, fallbackDns).filter { it.isNotBlank() }.joinToString(",")

    override fun isRunning(): Boolean = mutableState.value.let {
        it.state == "running" && it.proxyOrigin.isNotEmpty()
    }

    fun trimMemory() {
        memoryTrimScope.launch {
            val node = synchronized(eventLock) { bridge }
            try {
                node?.trimMemory()
            } catch (_: Exception) {
                // Trimming is best effort.
            }
        }
    }

    override fun fetchDashboardDiagnostics(probe: Boolean): String = updateBridge().fetchDashboardDiagnostics(probe)

    fun fetchNetworkPolicy(): NetworkPolicy =
        NetworkPolicy.parse(updateBridge().fetchDashboardNetworkPolicy())

    fun updateNetworkPolicy(pool: String): NetworkPolicy =
        NetworkPolicy.parse(updateBridge().updateDashboardNetworkPolicy(pool))

    fun resetNetworkPolicy(): NetworkPolicy =
        NetworkPolicy.parse(updateBridge().resetDashboardNetworkPolicy())

    fun controlProxyRuntime(action: String): NetworkPolicy =
        NetworkPolicy.parse(updateBridge().controlDashboardProxyRuntime(action))

    suspend fun fetchDiagnosticsFor(config: MobileConfig, probe: Boolean): String = withContext(Dispatchers.IO) {
        ioLock.withLock {
            check(activeConfig?.let {
                it.profileId == config.profileId && it.targetUrl == config.targetUrl &&
                    it.dashboardToken == config.dashboardToken
            } == true) { "服务器配置已切换" }
            fetchDashboardDiagnostics(probe)
        }
    }

    override fun fetchDashboardUpdateManifest(refresh: Boolean): String =
        updateBridge().fetchDashboardUpdateManifest(refresh)

    override fun downloadDashboardUpdateApk(
        expectedSha256: String, expectedSize: Long, destPath: String, onProgress: (Int) -> Unit,
    ) = updateBridge().downloadDashboardUpdateApk(expectedSha256, expectedSize, destPath, onProgress)

    private fun updateBridge(): NativeBridge = synchronized(eventLock) {
        bridge?.takeIf { isRunning() } ?: error("请先连接 Tailscale")
    }

    suspend fun bootstrapUrl(origin: String): Result<String> = withContext(Dispatchers.IO) {
        ioLock.withLock {
            runCatching {
                val node = synchronized(eventLock) { bridge } ?: error("本地代理未就绪")
                check(node.proxyOrigin() == origin) { "本地代理已切换" }
                node.bootstrapUrl()
            }
        }
    }

    suspend fun testConnection(): Result<String> = withContext(Dispatchers.IO) {
        val node = synchronized(eventLock) { bridge }
        runCatching { (node ?: error("请先连接 Tailscale")).testConnection() }
    }

    suspend fun napcatBootstrapUrl(origin: String): Result<String> = withContext(Dispatchers.IO) {
        ioLock.withLock {
            runCatching {
                val node = synchronized(eventLock) { bridge } ?: error("NapCat 本地代理未就绪")
                check(origin.isNotEmpty() && node.napCatProxyOrigin() == origin) { "NapCat 本地代理已切换" }
                node.napCatBootstrapUrl()
            }
        }
    }

    suspend fun testNapCatConnection(): Result<String> = withContext(Dispatchers.IO) {
        val node = synchronized(eventLock) { bridge }
        runCatching { (node ?: error("请先连接 Tailscale")).testNapCatConnection() }
    }

    override fun napCatApiRequest(method: String, apiPath: String, bearerToken: String, bodyJSON: String): String =
        napCatTargetLock.read { napCatBridge().napCatApiRequest(method, apiPath, bearerToken, bodyJSON) }

    override fun startNapCatLogStream(bearerToken: String, listener: NapCatLogListener) =
        startNapCatLogStream(null, bearerToken, listener)

    override fun stopNapCatLogStream() {
        val node = synchronized(eventLock) { bridge }
        node?.stopNapCatLogStream()
    }

    // Keep a page's credentials bound to the target it authenticated against.
    fun napCatTransport(revision: Long): NapCatTransport = object : NapCatTransport {
        override fun napCatApiRequest(method: String, apiPath: String, bearerToken: String, bodyJSON: String): String =
            napCatTargetLock.read {
                napCatBridge(revision).napCatApiRequest(method, apiPath, bearerToken, bodyJSON)
            }

        override fun startNapCatLogStream(bearerToken: String, listener: NapCatLogListener) =
            this@BridgeManager.startNapCatLogStream(revision, bearerToken, listener)

        override fun stopNapCatLogStream() {
            val node = synchronized(eventLock) { bridge?.takeIf { mutableState.value.napcatRevision == revision } }
            node?.stopNapCatLogStream()
        }
    }

    private fun startNapCatLogStream(revision: Long?, bearerToken: String, listener: NapCatLogListener) {
        val lock = napCatTargetLock.readLock()
        check(lock.tryLock()) { "正在更新 NapCat 代理，请稍后重试" }
        try {
            napCatBridge(revision).startNapCatLogStream(bearerToken, listener)
        } finally {
            lock.unlock()
        }
    }

    private fun napCatBridge(revision: Long? = null): NativeBridge = synchronized(eventLock) {
        val ui = mutableState.value
        check(ui.state == "running") { "请先连接 Tailscale" }
        check(ui.napcatProxyOrigin.isNotEmpty()) { "请先配置 NapCat WebUI 地址" }
        check(revision == null || ui.napcatRevision == revision) { "NapCat 本地代理已切换" }
        checkNotNull(bridge) { "NapCat 本地代理未就绪" }
    }

    suspend fun logout(): Result<Unit> = withContext(Dispatchers.IO) {
        ioLock.withLock {
            runCatching {
                val node = synchronized(eventLock) { bridge } ?: error("连接尚未启动")
                node.logout()
                stopLocked(
                    BridgeUiState("stopped", "已退出 Tailscale 登录", napcatConfigured = mutableState.value.napcatConfigured, profileId = mutableState.value.profileId),
                )
            }
        }
    }

    suspend fun stop() = withContext(Dispatchers.IO) {
        ioLock.withLock {
            stopLocked(BridgeUiState("stopped", "连接已停止", napcatConfigured = mutableState.value.napcatConfigured, profileId = mutableState.value.profileId))
        }
    }

    private fun stopLocked(next: BridgeUiState) {
        val old = synchronized(eventLock) {
            generation++
            napcatRevision++
            mutableState.value = next.copy(napcatRevision = napcatRevision,
                dashboardRevision = mutableState.value.dashboardRevision + 1,
                isNetworkOnline = network.isOnline, networkEvent = mutableState.value.networkEvent)
            bridge.also { bridge = null }
        }
        activeConfig = null
        old?.stop()
    }

    private fun events(id: Long) = object : BridgeEvents {
        override fun onStateChanged(state: String, message: String) = publish(id) { ui ->
            ui.copy(
                state = state,
                message = message,
                authUrl = if (state == "needs_login") ui.authUrl else "",
                tailscaleIp = if (state == "running") ui.tailscaleIp else "",
                peerSummary = if (state == "running") ui.peerSummary else "",
            )
        }

        override fun onAuthURL(url: String) = publish(id) { it.copy(authUrl = url) }

        override fun onPeerInfo(tailscaleIP: String, peerSummary: String) = publish(id) {
            it.copy(tailscaleIp = tailscaleIP, peerSummary = peerSummary)
        }
    }

    private fun publish(id: Long, transform: (BridgeUiState) -> BridgeUiState) = synchronized(eventLock) {
        if (id == generation) mutableState.value = transform(mutableState.value)
    }
}
