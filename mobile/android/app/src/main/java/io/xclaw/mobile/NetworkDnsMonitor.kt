package io.xclaw.mobile

import android.content.Context
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network

internal data class NetworkSnapshot(
    val dns: String = "",
    val interfaceName: String = "",
    val prefixes: String = "",
    val isOnline: Boolean = false,
    val networkId: Long = 0,
) {
    fun connectionChanged(other: NetworkSnapshot): Boolean =
        isOnline != other.isOnline || interfaceName != other.interfaceName || networkId != other.networkId
}

internal class NetworkDnsMonitor(context: Context, private val onLinkChanged: (NetworkSnapshot) -> Unit) {
    private val connectivity = context.getSystemService(ConnectivityManager::class.java)

    @Volatile private var last = NetworkSnapshot()

    private fun publish(snapshot: NetworkSnapshot) {
        last = snapshot
        onLinkChanged(snapshot)
    }

    private val callback = object : ConnectivityManager.NetworkCallback() {
        private var current: Network? = null

        override fun onAvailable(network: Network) {
            current = network
            if (last.networkId != network.networkHandle) publish(snapshot(network, null))
        }

        override fun onLinkPropertiesChanged(network: Network, properties: LinkProperties) {
            if (current == network) publish(snapshot(network, properties))
        }

        override fun onLost(network: Network) {
            if (current == network) {
                current = null
                publish(NetworkSnapshot())
            }
        }
    }

    fun start() {
        val active = connectivity.activeNetwork
        publish(snapshot(active, connectivity.getLinkProperties(active)))
        connectivity.registerDefaultNetworkCallback(callback)
    }

    private fun snapshot(network: Network?, properties: LinkProperties?): NetworkSnapshot = NetworkSnapshot(
        isOnline = network != null,
        networkId = network?.networkHandle ?: 0,
        dns = properties?.dnsServers.orEmpty().mapNotNull { it.hostAddress }.distinct().joinToString(","),
        interfaceName = properties?.interfaceName.orEmpty(),
        prefixes = properties?.linkAddresses.orEmpty().mapNotNull { link ->
            link.address.hostAddress?.substringBefore('%')?.let { "$it/${link.prefixLength}" }
        }.joinToString(","),
    )
}
