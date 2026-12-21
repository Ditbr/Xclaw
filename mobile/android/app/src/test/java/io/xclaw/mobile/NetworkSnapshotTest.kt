package io.xclaw.mobile

import org.junit.Assert.*
import org.junit.Test

class NetworkSnapshotTest {
    @Test fun distinguishesNetworkTransitionsFromDnsRefresh() {
        val wifi = NetworkSnapshot(dns = "192.0.2.1", interfaceName = "wlan0", isOnline = true, networkId = 1)
        assertFalse(wifi.connectionChanged(wifi.copy(dns = "192.0.2.2", prefixes = "192.0.2.0/24")))
        assertTrue(wifi.connectionChanged(NetworkSnapshot()))
        assertTrue(wifi.connectionChanged(wifi.copy(interfaceName = "cellular")))
        assertTrue(wifi.connectionChanged(wifi.copy(networkId = 2)))
        assertTrue(NetworkSnapshot().connectionChanged(wifi))
    }
}
