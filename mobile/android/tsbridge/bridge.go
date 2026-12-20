// Package xclawts runs a userspace Tailscale node and an authenticated loopback proxy.
package xclawts

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"path"
	"runtime/debug"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"tailscale.com/client/local"
	"tailscale.com/ipn/ipnstate"
	"tailscale.com/tsnet"
	"tailscale.com/types/logger"
)

func init() {
	configureMobileRuntimeMemory()
}

func configureMobileRuntimeMemory() {
	if _, ok := os.LookupEnv("GOGC"); !ok {
		debug.SetGCPercent(50)
	}
	if _, ok := os.LookupEnv("GOMEMLIMIT"); !ok {
		debug.SetMemoryLimit(48 << 20)
	}
}

// StatusListener receives connection events on a background goroutine.
type StatusListener interface {
	OnStateChanged(state string, message string)
	OnAuthURL(url string)
	OnPeerInfo(tailscaleIP string, peerSummary string)
}

// Bridge owns a tsnet instance and its authenticated loopback proxies.
type Bridge struct {
	lifecycle sync.Mutex
	mu        sync.RWMutex
	active    *bridgeSession
	state     string
	ip        string
	peer      string
}

type bridgeSession struct {
	ctx         context.Context
	cancel      context.CancelFunc
	server      *tsnet.Server
	local       *local.Client
	client      *http.Client
	transport   *http.Transport
	proxy       *proxySession
	http        *http.Server
	napcat      atomic.Pointer[napcatProxy]
	napcatLogMu sync.Mutex
	napcatLog   *napcatLogStream
}

// NewBridge creates a stopped bridge.
func NewBridge() *Bridge { return &Bridge{state: "stopped"} }

// TrimMemory releases idle connections and returns unused heap pages to the OS.
func (b *Bridge) TrimMemory() {
	if session := b.current(); session != nil {
		session.transport.CloseIdleConnections()
		if proxy := session.napcat.Load(); proxy != nil {
			if proxy.transport != nil {
				proxy.transport.CloseIdleConnections()
			}
			if proxy.websocket != nil {
				proxy.websocket.CloseIdleConnections()
			}
		}
	}
	debug.FreeOSMemory()
}

// Start opens the loopback proxy, starts tsnet, and monitors its status.
func (b *Bridge) Start(stateDir, hostname, targetURL, authKey, dashboardToken, dnsServersCSV string, listener StatusListener) error {
	b.lifecycle.Lock()
	defer b.lifecycle.Unlock()
	if b.current() != nil {
		return errors.New("连接已启动")
	}
	target, err := parseTargetURL(targetURL)
	if err != nil {
		return err
	}
	if strings.TrimSpace(stateDir) == "" {
		return errors.New("缺少 Tailscale 状态目录")
	}
	if err := preparePlatform(stateDir); err != nil {
		return errors.New("无法初始化 Tailscale 私有存储")
	}

	socket, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return errors.New("无法启动本地代理")
	}
	proxy, err := newProxySession(socket.Addr().String(), sessionCookie, &proxyConfig{target, dashboardToken})
	if err != nil {
		_ = socket.Close()
		return err
	}
	b.UpdateDNSServers(dnsServersCSV)
	server := &tsnet.Server{
		Dir: stateDir, Hostname: sanitizeHostname(hostname), AuthKey: authKey,
		UserLogf: logger.Discard,
	}
	if err := server.Start(); err != nil {
		_ = socket.Close()
		_ = server.Close()
		return errors.New("无法启动 Tailscale")
	}
	lc, err := server.LocalClient()
	if err != nil {
		_ = socket.Close()
		_ = server.Close()
		return errors.New("无法读取 Tailscale 状态")
	}

	client := server.HTTPClient()
	transport := client.Transport.(*http.Transport)
	transport.DisableCompression = false
	// Prevent a diagnostic request from following redirects to another host.
	client.CheckRedirect = rejectRedirect
	ctx, cancel := context.WithCancel(context.Background())
	session := &bridgeSession{
		ctx: ctx, cancel: cancel, server: server, local: lc, client: client, transport: transport, proxy: proxy,
		http: newLoopbackServer(ctx, newProxyHandler(proxy, transport)),
	}
	b.mu.Lock()
	b.active, b.state, b.ip, b.peer = session, "connecting", "", ""
	b.mu.Unlock()
	go func() { _ = session.http.Serve(socket) }()
	go b.watchStatus(session, listener)
	return nil
}

// SetNapCatTarget enables, updates, or disables the NapCat WebUI proxy.
func (b *Bridge) SetNapCatTarget(napcatURL string) error {
	b.lifecycle.Lock()
	defer b.lifecycle.Unlock()
	session := b.current()
	if strings.TrimSpace(napcatURL) == "" {
		if session != nil {
			session.napcatLogMu.Lock()
			proxy := session.napcat.Swap(nil)
			session.stopNapCatLogLocked()
			session.napcatLogMu.Unlock()
			if proxy != nil {
				proxy.close()
			}
		}
		return nil
	}
	target, err := parseNapCatTargetURL(napcatURL)
	if err != nil {
		return errors.New("请输入有效的 HTTP 或 HTTPS NapCat 地址")
	}
	if session == nil {
		return errors.New("连接尚未启动")
	}
	session.napcatLogMu.Lock()
	defer session.napcatLogMu.Unlock()
	if proxy := session.napcat.Load(); proxy != nil {
		previous := proxy.route.Load()
		if err := proxy.updateTarget(target); err != nil {
			return err
		}
		if proxy.route.Load() != previous {
			session.stopNapCatLogLocked()
		}
		return nil
	}
	proxy, err := startNapCatProxy(session.ctx, target, session.transport)
	if err == nil {
		session.napcat.Store(proxy)
	}
	return err
}

// GetNapCatBootstrapURL creates a single-use ticket for the NapCat proxy.
func (b *Bridge) GetNapCatBootstrapURL() (string, error) {
	if proxy := b.currentNapCat(); proxy != nil {
		return proxy.route.Load().session.bootstrapURL()
	}
	return "", errors.New("NapCat 本地代理尚未启动")
}

// GetNapCatProxyOrigin returns the NapCat loopback origin if enabled.
func (b *Bridge) GetNapCatProxyOrigin() string {
	if proxy := b.currentNapCat(); proxy != nil {
		return "http://" + proxy.host
	}
	return ""
}

func (b *Bridge) currentNapCat() *napcatProxy {
	if session := b.current(); session != nil {
		return session.napcat.Load()
	}
	return nil
}

// UpdateConfig changes the dashboard and its credentials for new proxy requests.
func (b *Bridge) UpdateConfig(targetURL, dashboardToken string) error {
	target, err := parseTargetURL(targetURL)
	if err != nil {
		return err
	}
	b.lifecycle.Lock()
	defer b.lifecycle.Unlock()
	session := b.current()
	if session == nil {
		return errors.New("连接尚未启动")
	}
	session.proxy.config.Store(&proxyConfig{target, dashboardToken})
	session.transport.CloseIdleConnections()
	return nil
}

// UpdateDNSServers replaces the ordered DNS list used for new lookups.
func (b *Bridge) UpdateDNSServers(dnsServersCSV string) {
	servers := parseDNSServers(dnsServersCSV)
	androidDNSServers.Store(&servers)
}

// GetBootstrapURL creates an expiring, single-use WebView session ticket.
func (b *Bridge) GetBootstrapURL() (string, error) {
	if session := b.current(); session != nil {
		return session.proxy.bootstrapURL()
	}
	return "", errors.New("本地代理尚未启动")
}

// GetProxyOrigin returns the current loopback origin.
func (b *Bridge) GetProxyOrigin() string {
	if session := b.current(); session != nil {
		return "http://" + session.proxy.host
	}
	return ""
}

// GetState returns the bridge connection state.
func (b *Bridge) GetState() string {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.state
}

// GetTailscaleIP returns the first Tailscale address of the local node.
func (b *Bridge) GetTailscaleIP() string {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.ip
}

// GetPeerSummary returns the most recent dashboard peer diagnosis.
func (b *Bridge) GetPeerSummary() string {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.peer
}

// TestTargetConnection checks the dashboard root through the userspace node.
func (b *Bridge) TestTargetConnection() (string, error) {
	session := b.current()
	if session == nil || b.GetState() != "running" {
		return "", errors.New("请先连接 Tailscale")
	}
	return testConnection(session.ctx, session.client, session.proxy.config.Load().target.JoinPath("/"), "看板")
}

// TestNapCatConnection checks the NapCat WebUI through the userspace node.
func (b *Bridge) TestNapCatConnection() (string, error) {
	session := b.current()
	if session == nil || b.GetState() != "running" {
		return "", errors.New("请先连接 Tailscale")
	}
	proxy := session.napcat.Load()
	if proxy == nil {
		return "", errors.New("请先配置 NapCat WebUI 地址")
	}
	return testConnection(proxy.ctx, session.client, proxy.route.Load().session.config.Load().target.JoinPath("webui/"), "NapCat")
}

func testConnection(parent context.Context, client *http.Client, target *url.URL, name string) (string, error) {
	ctx, cancel := context.WithTimeout(parent, 10*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target.String(), nil)
	if err != nil {
		return "", fmt.Errorf("无法创建%s请求", name)
	}
	req.Header.Set("Accept-Encoding", "gzip")
	started := time.Now()
	res, err := client.Do(req)
	if err != nil {
		return "", fmt.Errorf("无法访问%s，请检查地址、网络和 Tailnet 访问权限", name)
	}
	defer res.Body.Close()
	return fmt.Sprintf("HTTP %d · %dms", res.StatusCode, time.Since(started).Milliseconds()), nil
}

// Logout terminates the current Tailnet login.
func (b *Bridge) Logout() error {
	b.lifecycle.Lock()
	defer b.lifecycle.Unlock()
	session := b.current()
	if session == nil {
		return errors.New("连接尚未启动")
	}
	ctx, cancel := context.WithTimeout(session.ctx, 10*time.Second)
	defer cancel()
	if err := session.local.Logout(ctx); err != nil {
		return errors.New("无法退出 Tailscale 登录")
	}
	return nil
}

// Stop cancels monitoring and gracefully shuts down the proxy and tsnet.
func (b *Bridge) Stop() {
	b.lifecycle.Lock()
	defer b.lifecycle.Unlock()
	b.mu.Lock()
	session := b.active
	b.active, b.state, b.ip, b.peer = nil, "stopped", "", ""
	b.mu.Unlock()
	if session == nil {
		return
	}
	session.cancel()
	session.stopNapCatLog()
	if proxy := session.napcat.Swap(nil); proxy != nil {
		proxy.close()
	}
	shutdownLoopback(session.http)
	session.transport.CloseIdleConnections()
	_ = session.server.Close()
}

func newLoopbackServer(ctx context.Context, handler http.Handler) *http.Server {
	return &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		IdleTimeout:       time.Minute,
		BaseContext:       func(net.Listener) context.Context { return ctx },
		ErrorLog:          log.New(io.Discard, "", 0),
	}
}

func shutdownLoopback(server *http.Server) {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if err := server.Shutdown(ctx); err != nil {
		_ = server.Close()
	}
}

func (b *Bridge) current() *bridgeSession {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.active
}

func (b *Bridge) watchStatus(session *bridgeSession, listener StatusListener) {
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	var previousState, previousMessage, previousURL string
	for session.ctx.Err() == nil {
		ctx, cancel := context.WithTimeout(session.ctx, 4*time.Second)
		status, err := session.local.Status(ctx)
		cancel()
		state, message, authURL, ip, peer := "connecting", "正在连接 Tailscale", "", "", ""
		if err == nil {
			switch {
			case status.BackendState == "Running":
				state, message = "running", "已接入 Tailscale 私网"
				if len(status.TailscaleIPs) != 0 {
					ip = status.TailscaleIPs[0].String()
				}
				peer = peerSummary(status, session.proxy.config.Load().target.Hostname())
			case status.AuthURL != "":
				state, message, authURL = "needs_login", "请完成 Tailscale 授权登录", status.AuthURL
			case status.BackendState == "NeedsMachineAuth":
				message = "请在 Tailscale 管理后台批准此节点"
			case status.BackendState == "NeedsLogin":
				message = "正在等待 Tailscale 授权链接"
			}
		}
		b.mu.Lock()
		if b.active != session {
			b.mu.Unlock()
			return
		}
		b.state, b.ip, b.peer = state, ip, peer
		b.mu.Unlock()

		if listener != nil {
			if state != previousState || message != previousMessage || (authURL != "" && authURL != previousURL) {
				listener.OnStateChanged(state, message)
			}
			if authURL != "" && authURL != previousURL && session.ctx.Err() == nil {
				listener.OnAuthURL(authURL)
			}
			if state == "running" && session.ctx.Err() == nil {
				listener.OnPeerInfo(ip, peer)
			}
		}
		previousState, previousMessage, previousURL = state, message, authURL
		select {
		case <-session.ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func sanitizeHostname(raw string) string {
	name := strings.Map(func(ch rune) rune {
		if ch >= 'a' && ch <= 'z' || ch >= '0' && ch <= '9' || ch == '-' {
			return ch
		}
		return '-'
	}, strings.ToLower(strings.TrimSpace(raw)))
	name = strings.Trim(name, "-")
	if len(name) > 63 {
		name = strings.TrimRight(name[:63], "-")
	}
	if name == "" {
		return "xclaw-mobile"
	}
	return name
}

func peerSummary(status *ipnstate.Status, host string) string {
	host = strings.TrimSuffix(strings.ToLower(host), ".")
	var match, shortMatch *ipnstate.PeerStatus
	for _, peer := range status.Peer {
		if host == strings.TrimSuffix(strings.ToLower(peer.DNSName), ".") {
			match = peer
			break
		}
		for _, ip := range peer.TailscaleIPs {
			if host == ip.String() {
				match = peer
				break
			}
		}
		if match != nil {
			break
		}
		// Short MagicDNS names are also valid. Prefer an exact address or FQDN.
		if !strings.Contains(host, ".") {
			shortName, _, _ := strings.Cut(peer.DNSName, ".")
			if strings.EqualFold(host, shortName) {
				shortMatch = peer
			}
		}
	}
	if match == nil {
		match = shortMatch
	}
	switch {
	case match == nil:
		return "已就绪（等待目标节点）"
	case match.CurAddr != "":
		return "直连 (" + match.CurAddr + ")"
	case match.Relay != "" && (match.Active || match.RxBytes > 0 || match.TxBytes > 0):
		return "中继 DERP(" + match.Relay + ")"
	default:
		return "已就绪（等待首次流量）"
	}
}

func isAPIPath(requestPath string) bool {
	return strings.HasPrefix(requestPath, "/api/") &&
		strings.HasPrefix(path.Clean(requestPath)+"/", "/api/")
}
