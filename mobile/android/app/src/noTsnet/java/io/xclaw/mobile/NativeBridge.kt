package io.xclaw.mobile

@Suppress("UNUSED_PARAMETER")
internal class NativeBridge {
    fun start(dir: String, config: MobileConfig, dns: String, events: BridgeEvents): Unit = missing()
    fun updateConfig(url: String, token: String): Unit = missing()
    fun updateDns(dns: String): Unit = missing()
    fun updateNetwork(snapshot: NetworkSnapshot): Unit = Unit
    fun proxyOrigin(): String = missing()
    fun bootstrapUrl(): String = missing()
    fun testConnection(): String = missing()
    fun fetchDashboardDiagnostics(probe: Boolean): String = missing()
    fun fetchDashboardNetworkPolicy(): String = missing()
    fun updateDashboardNetworkPolicy(pool: String): String = missing()
    fun resetDashboardNetworkPolicy(): String = missing()
    fun controlDashboardProxyRuntime(action: String): String = missing()
    fun fetchDashboardUpdateManifest(refresh: Boolean): String = missing()
    fun downloadDashboardUpdateApk(
        expectedSha256: String, expectedSize: Long, destPath: String, onProgress: (Int) -> Unit,
    ): Unit = missing()
    fun setNapCatTarget(url: String): Unit = missing()
    fun napCatProxyOrigin(): String = missing()
    fun napCatBootstrapUrl(): String = missing()
    fun testNapCatConnection(): String = missing()
    fun napCatApiRequest(method: String, apiPath: String, bearerToken: String, bodyJSON: String): String = missing()
    fun startNapCatLogStream(bearerToken: String, listener: NapCatLogListener): Unit = missing()
    fun stopNapCatLogStream(): Unit = Unit
    fun logout(): Unit = missing()
    fun stop(): Unit = missing()
    fun trimMemory(): Unit = Unit

    private fun missing(): Nothing = error("此构建缺少 Tailscale 桥接库")

    companion object {
        const val available = false
    }
}
