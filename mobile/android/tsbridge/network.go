package xclawts

import (
	"net"
	"net/netip"
	"strings"
	"sync/atomic"

	"tailscale.com/net/netmon"
)

var androidInterface atomic.Pointer[netmon.Interface]
var setAndroidDefaultRoute = func(string) {}
var preparePlatform = func(string) error { return nil }

// UpdateNetworkInterfaces publishes the default Android link to Tailscale.
func (b *Bridge) UpdateNetworkInterfaces(interfaceName, addressPrefixesCSV string) {
	androidInterface.Store(androidLink(interfaceName, addressPrefixesCSV))
	setAndroidDefaultRoute(interfaceName)
	if session := b.current(); session != nil {
		session.server.Sys().NetMon.Get().InjectEvent()
	}
}

func androidLink(interfaceName, addressPrefixesCSV string) *netmon.Interface {
	if interfaceName == "" {
		return nil
	}
	addresses := make([]net.Addr, 0)
	for _, raw := range strings.Split(addressPrefixesCSV, ",") {
		prefix, err := netip.ParsePrefix(raw)
		if err == nil {
			ip := prefix.Addr()
			addresses = append(addresses, &net.IPNet{
				IP: ip.AsSlice(), Mask: net.CIDRMask(prefix.Bits(), ip.BitLen()),
			})
		}
	}
	return &netmon.Interface{
		Interface: &net.Interface{Name: interfaceName, Flags: net.FlagUp | net.FlagRunning},
		AltAddrs:  addresses,
	}
}
