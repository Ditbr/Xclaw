package xclawts

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"errors"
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
	bootstrapPath = "/__xclaw_app/bootstrap"
	sessionCookie = "xclaw_app_session"
	proxyAuth     = "X-Xclaw-Proxy-Auth"
	ticketTTL     = time.Minute
	maxTickets    = 16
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
	host   string
	secret string
	config atomic.Pointer[proxyConfig]

	mu      sync.Mutex
	tickets map[string]time.Time
}

func newProxySession(host string, cfg *proxyConfig) (*proxySession, error) {
	secret, err := randomSecret()
	if err != nil {
		return nil, err
	}
	p := &proxySession{host: host, secret: secret, tickets: make(map[string]time.Time)}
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

// newProxyHandler creates the loopback-only HTTP handler independently of tsnet.
func newProxyHandler(session *proxySession, transport http.RoundTripper) http.Handler {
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
			if !isAPIPath(pr.In.URL.Path) {
				pr.Out.Header.Del("Authorization")
			} else if upstream.withAuth {
				pr.Out.Header.Set("Authorization", "Bearer "+upstream.config.token)
			}
			pr.Out.Header.Del("Cookie")
			for _, cookie := range pr.In.Cookies() {
				if cookie.Name != sessionCookie {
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
			removeReservedCookies(res.Header)
			rewriteLocation(res, upstream.config.target)
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, _ error) {
			http.Error(w, "无法访问看板", http.StatusBadGateway)
		},
	}

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Host != session.host || r.URL.IsAbs() {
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
			http.SetCookie(w, &http.Cookie{
				Name: sessionCookie, Value: session.secret, Path: "/",
				HttpOnly: true, SameSite: http.SameSiteStrictMode,
			})
			http.Redirect(w, r, "/", http.StatusFound)
			return
		}
		cookie, err := r.Cookie(sessionCookie)
		if err != nil || subtle.ConstantTimeCompare([]byte(cookie.Value), []byte(session.secret)) != 1 {
			http.Error(w, "Forbidden", http.StatusForbidden)
			return
		}
		cfg := session.config.Load()
		upstream := upstreamRequest{cfg, isAPIPath(r.URL.Path) && cfg.token != ""}
		proxy.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), upstreamRequestKey{}, upstream)))
	})
}

func removeReservedCookies(header http.Header) {
	values := header.Values("Set-Cookie")
	header.Del("Set-Cookie")
	for _, value := range values {
		name, _, _ := strings.Cut(value, "=")
		if strings.TrimSpace(name) != sessionCookie {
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
