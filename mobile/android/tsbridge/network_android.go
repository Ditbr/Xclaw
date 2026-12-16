package xclawts

import (
	"net"
	"os"
	"path/filepath"

	"tailscale.com/logtail"

	"tailscale.com/net/netmon"
)

func init() {
	preparePlatform = func(stateDir string) error {
		// Android app processes have no writable system log or home directory.
		logDir := filepath.Join(stateDir, "logs")
		if err := os.MkdirAll(logDir, 0700); err != nil {
			return err
		}
		return os.Setenv("TS_LOGS_DIR", logDir)
	}
	// tsnet's default login loop includes the authorization URL in logtail.
	logtail.Disable()

	// Android API 30+ restricts net.Interfaces to privileged processes.
	// LinkProperties provides the default link and its addresses to tsnet.
	netmon.RegisterInterfaceGetter(func() ([]netmon.Interface, error) {
		if link := androidInterface.Load(); link != nil {
			return []netmon.Interface{*link}, nil
		}
		return nil, nil
	})
	setAndroidDefaultRoute = netmon.UpdateLastKnownDefaultRouteInterface

	// Network changes replace its immutable server snapshot instead of racing
	// on net.DefaultResolver.
	net.DefaultResolver = newDNSResolver(func() []string {
		if servers := androidDNSServers.Load(); servers != nil {
			return *servers
		}
		return nil
	})
}
