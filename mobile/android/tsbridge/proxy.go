package xclawts

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"crypto/tls"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	bootstrapPath       = "/__xclaw_app/bootstrap"
	sessionCookie       = "xclaw_app_session"
	napcatSessionCookie = "xclaw_napcat_session"
	proxyAuth           = "X-Xclaw-Proxy-Auth"
	ticketTTL           = time.Minute
	maxTickets          = 16
)

type proxyConfig struct {
	target *url.URL
	token  string
}

// ValidateTargetURL checks whether the dashboard can serve as an HTTP upstream.
func ValidateTargetURL(raw string) error {
	_, err := parseTargetURL(raw)
	return err
}

func parseTargetURL(raw string) (*url.URL, error) {
	invalid := errors.New("请输入有效的 HTTP 或 HTTPS 看板地址")
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.User != nil || u.Host == "" {
		return nil, invalid
	}
	host := u.Hostname()
	switch {
	case strings.HasPrefix(u.Host, "["):
		if net.ParseIP(host) == nil || !strings.Contains(host, ":") {
			return nil, invalid
		}
	case !validDNSName(host):
		return nil, invalid
	}
	if strings.HasSuffix(u.Host, ":") {
		return nil, invalid
	}
	if port := u.Port(); port != "" {
		n, err := strconv.Atoi(port)
		if err != nil || n < 1 || n > 65535 {
			return nil, invalid
		}
	}
	return u, nil
}

func parseNapCatTargetURL(raw string) (*url.URL, error) {
	target, err := parseTargetURL(raw)
	if err != nil {
		return nil, err
	}
	path := strings.TrimRight(target.EscapedPath(), "/")
	if i := strings.LastIndexByte(path, '/'); i >= 0 {
		segment, _ := url.PathUnescape(path[i+1:])
		if segment == "webui" {
			target.RawPath = path[:i]
			target.Path, _ = url.PathUnescape(target.RawPath)
		}
	}
	return target, nil
}

func validDNSName(host string) bool {
	name := strings.TrimSuffix(host, ".")
	if len(name) == 0 || len(name) > 253 {
		return false
	}
	labels := strings.Split(name, ".")
	for _, label := range labels {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for _, ch := range label {
			if !(ch >= 'a' && ch <= 'z' || ch >= 'A' && ch <= 'Z' || ch >= '0' && ch <= '9' || ch == '-') {
				return false
			}
		}
	}
	last := labels[len(labels)-1]
	return len(labels) == 1 || (last[0] < '0' || last[0] > '9') || net.ParseIP(name) != nil
}

type proxySession struct {
	host       string
	cookieName string
	secret     string
	storageID  string
	config     atomic.Pointer[proxyConfig]

	mu      sync.Mutex
	tickets map[string]time.Time
}

func newProxySession(host, cookieName string, cfg *proxyConfig) (*proxySession, error) {
	secret, err := randomSecret()
	if err != nil {
		return nil, err
	}
	storageID, err := randomSecret()
	if err != nil {
		return nil, err
	}
	p := &proxySession{
		host: host, cookieName: cookieName, secret: secret, storageID: storageID,
		tickets: make(map[string]time.Time),
	}
	p.config.Store(cfg)
	return p, nil
}

func randomSecret() (string, error) {
	var bytes [32]byte
	if _, err := rand.Read(bytes[:]); err != nil {
		return "", errors.New("无法生成安全会话")
	}
	return hex.EncodeToString(bytes[:]), nil
}

func (p *proxySession) bootstrapURL() (string, error) {
	ticket, err := randomSecret()
	if err != nil {
		return "", err
	}
	p.mu.Lock()
	now := time.Now()
	var oldest string
	for pending, deadline := range p.tickets {
		if !now.Before(deadline) {
			delete(p.tickets, pending)
		} else if oldest == "" || deadline.Before(p.tickets[oldest]) {
			oldest = pending
		}
	}
	if len(p.tickets) >= maxTickets {
		delete(p.tickets, oldest)
	}
	p.tickets[ticket] = now.Add(ticketTTL)
	p.mu.Unlock()
	return "http://" + p.host + bootstrapPath + "?ticket=" + ticket, nil
}

func (p *proxySession) consumeTicket(ticket string) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := time.Now()
	for pending, deadline := range p.tickets {
		if !now.Before(deadline) {
			delete(p.tickets, pending)
		} else if subtle.ConstantTimeCompare([]byte(ticket), []byte(pending)) == 1 {
			delete(p.tickets, pending)
			return true
		}
	}
	return false
}

type upstreamRequest struct {
	config   *proxyConfig
	withAuth bool
}

type upstreamRequestKey struct{}

type roundTripperFunc func(*http.Request) (*http.Response, error)

func (fn roundTripperFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return fn(req)
}

type napcatRoute struct {
	session *proxySession
	handler http.Handler
}

type napcatProxy struct {
	host      string
	ctx       context.Context
	cancel    context.CancelFunc
	listener  net.Listener
	http      *http.Server
	transport *http.Transport
	websocket *http.Transport
	route     atomic.Pointer[napcatRoute]
}

func startNapCatProxy(parent context.Context, target *url.URL, baseTransport *http.Transport) (*napcatProxy, error) {
	socket, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return nil, errors.New("无法启动 NapCat 本地代理")
	}
	websocket := baseTransport.Clone()
	websocket.ForceAttemptHTTP2 = false
	websocket.TLSNextProto = map[string]func(string, *tls.Conn) http.RoundTripper{}
	websocket.Protocols = new(http.Protocols)
	websocket.Protocols.SetHTTP1(true)
	if websocket.TLSClientConfig != nil {
		websocket.TLSClientConfig.NextProtos = []string{"http/1.1"}
	}
	ctx, cancel := context.WithCancel(parent)
	proxy := &napcatProxy{
		host: socket.Addr().String(), ctx: ctx, cancel: cancel, listener: socket,
		transport: baseTransport.Clone(), websocket: websocket,
	}
	if err := proxy.updateTarget(target); err != nil {
		cancel()
		_ = socket.Close()
		return nil, err
	}
	proxy.http = newLoopbackServer(ctx, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		proxy.route.Load().handler.ServeHTTP(w, r)
	}))
	go func() { _ = proxy.http.Serve(socket) }()
	return proxy, nil
}

func (p *napcatProxy) updateTarget(target *url.URL) error {
	if route := p.route.Load(); route != nil && route.session.config.Load().target.String() == target.String() {
		return nil
	}
	// Bind the cookie, tickets, and WebView storage revision to this target.
	session, err := newProxySession(p.host, napcatSessionCookie, &proxyConfig{target: target})
	if err != nil {
		return err
	}
	handler := newProxyHandler(session, roundTripperFunc(func(r *http.Request) (*http.Response, error) {
		for _, header := range r.Header.Values("Upgrade") {
			for protocol := range strings.SplitSeq(header, ",") {
				if strings.EqualFold(strings.TrimSpace(protocol), "websocket") {
					return p.websocket.RoundTrip(r)
				}
			}
		}
		return p.transport.RoundTrip(r)
	}))
	p.route.Store(&napcatRoute{session: session, handler: handler})
	p.transport.CloseIdleConnections()
	p.websocket.CloseIdleConnections()
	return nil
}

func (p *napcatProxy) close() {
	p.cancel()
	shutdownLoopback(p.http)
	_ = p.listener.Close()
	p.transport.CloseIdleConnections()
	p.websocket.CloseIdleConnections()
}

// newProxyHandler creates the loopback-only HTTP handler independently of tsnet.
func newProxyHandler(session *proxySession, transport http.RoundTripper) http.Handler {
	napcat := session.cookieName == napcatSessionCookie
	origin := "http://" + session.host
	upstreamName := "看板"
	if napcat {
		upstreamName = " NapCat"
	}
	proxy := &httputil.ReverseProxy{
		Transport: roundTripperFunc(func(req *http.Request) (*http.Response, error) {
			res, err := transport.RoundTrip(req)
			if res != nil {
				res.Request = req
			}
			return res, err
		}),
		FlushInterval: -1,
		Rewrite: func(pr *httputil.ProxyRequest) {
			upstream := pr.In.Context().Value(upstreamRequestKey{}).(upstreamRequest)
			pr.SetURL(upstream.config.target)
			pr.Out.Host = upstream.config.target.Host
			switch {
			case napcat:
				pr.Out.Header.Del(proxyAuth)
				if pr.Out.Header.Get("Origin") == origin {
					target := upstream.config.target
					pr.Out.Header.Set("Origin", target.Scheme+"://"+target.Host)
				}
			case !isAPIPath(pr.In.URL.Path):
				pr.Out.Header.Del("Authorization")
			case upstream.withAuth:
				pr.Out.Header.Set("Authorization", "Bearer "+upstream.config.token)
			}
			pr.Out.Header.Del("Cookie")
			for _, cookie := range pr.In.Cookies() {
				if !isReservedCookie(cookie.Name) {
					pr.Out.AddCookie(cookie)
				}
			}
		},
		ModifyResponse: func(res *http.Response) error {
			upstream := res.Request.Context().Value(upstreamRequestKey{}).(upstreamRequest)
			res.Header.Del(proxyAuth)
			if upstream.withAuth {
				res.Header.Set(proxyAuth, "1")
			}
			if napcat {
				res.Header.Set("Cache-Control", "no-store")
			}
			removeReservedCookies(res.Header)
			rewriteLocation(res, upstream.config.target)
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, _ error) {
			http.Error(w, "无法访问"+upstreamName, http.StatusBadGateway)
		},
	}

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Browsers share cookies across ports on the same host. Reject cross-origin requests
		// even when the browser also sends the correct session cookie for this port.
		requestOrigin := r.Header.Get("Origin")
		fetchSite := r.Header.Get("Sec-Fetch-Site")
		if r.Host != session.host || r.URL.IsAbs() || (requestOrigin != "" && requestOrigin != origin) ||
			fetchSite == "same-site" || fetchSite == "cross-site" {
			http.Error(w, "Forbidden", http.StatusForbidden)
			return
		}
		if r.URL.Path == bootstrapPath {
			w.Header().Set("Cache-Control", "no-store")
			w.Header().Set("Referrer-Policy", "no-referrer")
			tickets := r.URL.Query()["ticket"]
			if r.Method != http.MethodGet || len(tickets) != 1 || !session.consumeTicket(tickets[0]) {
				http.Error(w, "Forbidden", http.StatusForbidden)
				return
			}
			var nonce string
			if napcat {
				var err error
				nonce, err = randomSecret()
				if err != nil {
					http.Error(w, "Internal Server Error", http.StatusInternalServerError)
					return
				}
			}
			http.SetCookie(w, &http.Cookie{
				Name: session.cookieName, Value: session.secret, Path: "/",
				HttpOnly: true, SameSite: http.SameSiteStrictMode,
			})
			if napcat {
				w.Header().Set("Content-Type", "text/html; charset=utf-8")
				w.Header().Set("Content-Security-Policy", "default-src 'none'; script-src 'nonce-"+nonce+"'")
				// Both interpolated values are hex generated by randomSecret.
				_, _ = fmt.Fprintf(w, `<!doctype html>
<meta charset="utf-8">
<title></title>
<script nonce="%s">
try {
  var key = '__xclawNapCatStorageRevision';
  if (localStorage.getItem(key) !== '%s') {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem(key, '%s');
  }
} catch (e) {}
location.replace('/');
</script>
`, nonce, session.storageID, session.storageID)
			} else {
				http.Redirect(w, r, "/", http.StatusFound)
			}
			return
		}
		cookie, err := r.Cookie(session.cookieName)
		if err != nil || subtle.ConstantTimeCompare([]byte(cookie.Value), []byte(session.secret)) != 1 {
			http.Error(w, "Forbidden", http.StatusForbidden)
			return
		}
		cfg := session.config.Load()
		upstream := upstreamRequest{cfg, !napcat && isAPIPath(r.URL.Path) && cfg.token != ""}
		proxy.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), upstreamRequestKey{}, upstream)))
	})
}

func isReservedCookie(name string) bool {
	return name == sessionCookie || name == napcatSessionCookie
}

func removeReservedCookies(header http.Header) {
	values := header.Values("Set-Cookie")
	header.Del("Set-Cookie")
	for _, value := range values {
		name, _, _ := strings.Cut(value, "=")
		if !isReservedCookie(strings.TrimSpace(name)) {
			header.Add("Set-Cookie", value)
		}
	}
}

func rewriteLocation(res *http.Response, target *url.URL) {
	value := res.Header.Get("Location")
	if value == "" {
		return
	}
	location, err := res.Request.URL.Parse(value)
	if err != nil || !strings.EqualFold(location.Host, target.Host) || location.Scheme != target.Scheme {
		return
	}
	path := location.EscapedPath()
	if base := strings.TrimSuffix(target.EscapedPath(), "/"); base != "" {
		switch {
		case path == base:
			path = "/"
		case strings.HasPrefix(path, base+"/"):
			path = strings.TrimPrefix(path, base)
		default:
			return
		}
	}
	// A path starting with two slashes would be interpreted as a new host.
	if strings.HasPrefix(path, "//") {
		return
	}
	location.RawPath = ""
	location.Path = ""
	location.Host = ""
	location.Scheme = ""
	location.User = nil
	res.Header.Set("Location", path+location.String())
}
