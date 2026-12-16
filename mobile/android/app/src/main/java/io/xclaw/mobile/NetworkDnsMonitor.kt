package io.xclaw.mobile

import android.content.Context
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network

internal data class NetworkSnapshot(
    val dns: String = "",
    val interfaceName: String = "",
    val prefixes: String = "",
)

internal class NetworkDnsMonitor(context: Context, private val onLinkChanged: (NetworkSnapshot) -> Unit) {
    private val connectivity = context.getSystemService(ConnectivityManager::class.java)

    private val callback = object : ConnectivityManager.NetworkCallback() {
        private var current: Network? = null

        override fun onAvailable(network: Network) {
            current = network
        }

        override fun onLinkPropertiesChanged(network: Network, properties: LinkProperties) {
            if (current == network) onLinkChanged(snapshot(properties))
        }

        override fun onLost(network: Network) {
            if (current == network) {
                current = null
                onLinkChanged(NetworkSnapshot())
            }
        }
    }

    fun start() {
        onLinkChanged(snapshot(connectivity.getLinkProperties(connectivity.activeNetwork)))
        connectivity.registerDefaultNetworkCallback(callback)
    }

    private fun snapshot(properties: LinkProperties?): NetworkSnapshot = NetworkSnapshot(
        dns = properties?.dnsServers.orEmpty().mapNotNull { it.hostAddress }.distinct().joinToString(","),
        interfaceName = properties?.interfaceName.orEmpty(),
        prefixes = properties?.linkAddresses.orEmpty().mapNotNull { link ->
            link.address.hostAddress?.substringBefore('%')?.let { "$it/${link.prefixLength}" }
        }.joinToString(","),
    )
}
