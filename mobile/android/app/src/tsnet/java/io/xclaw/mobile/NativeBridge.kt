package io.xclaw.mobile

import xclawts.StatusListener
import xclawts.Xclawts

internal class NativeBridge {
    private val bridge = Xclawts.newBridge()

    fun start(dir: String, config: MobileConfig, dns: String, events: BridgeEvents) {
        bridge.start(
            dir, config.hostname, config.targetUrl, config.tailscaleAuthKey, config.dashboardToken, dns,
            object : StatusListener {
                override fun onStateChanged(state: String, message: String) = events.onStateChanged(state, message)
                override fun onAuthURL(url: String) = events.onAuthURL(url)
                override fun onPeerInfo(tailscaleIP: String, peerSummary: String) =
                    events.onPeerInfo(tailscaleIP, peerSummary)
            },
        )
    }

    fun updateConfig(url: String, token: String) = bridge.updateConfig(url, token)
    fun updateDns(dns: String) = bridge.updateDNSServers(dns)
    fun updateNetwork(snapshot: NetworkSnapshot) =
        bridge.updateNetworkInterfaces(snapshot.interfaceName, snapshot.prefixes)
    fun proxyOrigin(): String = bridge.getProxyOrigin()
    fun bootstrapUrl(): String = bridge.getBootstrapURL()
    fun testConnection(): String = bridge.testTargetConnection()
    fun setNapCatTarget(url: String): Unit = bridge.setNapCatTarget(url)
    fun napCatProxyOrigin(): String = bridge.getNapCatProxyOrigin()
    fun napCatBootstrapUrl(): String = bridge.getNapCatBootstrapURL()
    fun testNapCatConnection(): String = bridge.testNapCatConnection()
    fun logout() = bridge.logout()
    fun stop() = bridge.stop()

    companion object {
        const val available = true
    }
}
