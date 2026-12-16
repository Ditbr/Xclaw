package io.xclaw.mobile

@Suppress("UNUSED_PARAMETER")
internal class NativeBridge {
    fun start(dir: String, config: MobileConfig, dns: String, events: BridgeEvents): Unit = missing()
    fun updateConfig(url: String, token: String): Unit = missing()
    fun updateDns(dns: String): Unit = missing()
    fun updateNetwork(snapshot: NetworkSnapshot) = Unit
    fun proxyOrigin(): String = missing()
    fun bootstrapUrl(): String = missing()
    fun testConnection(): String = missing()
    fun setNapCatTarget(url: String): Unit = missing()
    fun napCatProxyOrigin(): String = missing()
    fun napCatBootstrapUrl(): String = missing()
    fun testNapCatConnection(): String = missing()
    fun logout(): Unit = missing()
    fun stop(): Unit = missing()

    private fun missing(): Nothing = error("此构建缺少 Tailscale 桥接库")

    companion object {
        const val available = false
    }
}
