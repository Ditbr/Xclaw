package io.xclaw.mobile

import xclawts.DownloadProgressListener
import xclawts.StatusListener
import xclawts.Xclawts

internal class NativeBridge {
    private val bridge = Xclawts.newBridge()

    fun start(dir: String, config: MobileConfig, dns: String, events: BridgeEvents): Unit {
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

    fun updateConfig(url: String, token: String): Unit = bridge.updateConfig(url, token)
    fun updateDns(dns: String): Unit = bridge.updateDNSServers(dns)
    fun updateNetwork(snapshot: NetworkSnapshot): Unit =
        bridge.updateNetworkInterfaces(snapshot.interfaceName, snapshot.prefixes)
    fun proxyOrigin(): String = bridge.getProxyOrigin()
    fun bootstrapUrl(): String = bridge.getBootstrapURL()
    fun testConnection(): String = bridge.testTargetConnection()
    fun fetchDashboardDiagnostics(probe: Boolean): String = bridge.fetchDashboardDiagnostics(probe)
    fun fetchDashboardNetworkPolicy(): String = bridge.fetchDashboardNetworkPolicy()
    fun updateDashboardNetworkPolicy(pool: String): String = bridge.updateDashboardNetworkPolicy(pool)
    fun resetDashboardNetworkPolicy(): String = bridge.resetDashboardNetworkPolicy()
    fun controlDashboardProxyRuntime(action: String): String = bridge.controlDashboardProxyRuntime(action)
    fun fetchDashboardUpdateManifest(refresh: Boolean): String = bridge.fetchDashboardUpdateManifest(refresh)
    fun downloadDashboardUpdateApk(
        expectedSha256: String, expectedSize: Long, destPath: String, onProgress: (Int) -> Unit,
    ): Unit = bridge.downloadDashboardUpdateAPK(
        expectedSha256, expectedSize, destPath,
        object : DownloadProgressListener {
            override fun onProgress(percent: Long) = onProgress.invoke(percent.toInt())
        },
    )
    fun setNapCatTarget(url: String): Unit = bridge.setNapCatTarget(url)
    fun napCatProxyOrigin(): String = bridge.getNapCatProxyOrigin()
    fun napCatBootstrapUrl(): String = bridge.getNapCatBootstrapURL()
    fun testNapCatConnection(): String = bridge.testNapCatConnection()
    fun napCatApiRequest(method: String, apiPath: String, bearerToken: String, bodyJSON: String): String =
        bridge.napCatAPIRequest(method, apiPath, bearerToken, bodyJSON)
    fun startNapCatLogStream(bearerToken: String, listener: NapCatLogListener): Unit =
        bridge.startNapCatLogStream(bearerToken, object : xclawts.NapCatLogListener {
            override fun onLogLine(line: String) = listener.onLogLine(line)
            override fun onClosed(reason: String) = listener.onClosed(reason)
        })
    fun stopNapCatLogStream(): Unit = bridge.stopNapCatLogStream()
    fun logout(): Unit = bridge.logout()
    fun stop(): Unit = bridge.stop()
    fun trimMemory(): Unit = bridge.trimMemory()

    companion object {
        const val available = true
    }
}
