package xclawts

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha1"
	"encoding/base64"
	"encoding/hex"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"path"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/net/dns/dnsmessage"
	"tailscale.com/ipn/ipnstate"
	"tailscale.com/tsnet"
	"tailscale.com/types/key"
)

const testProxyHost = "127.0.0.1:9876"

func testTarget(t *testing.T, raw string) *url.URL {
	t.Helper()
	target, err := parseTargetURL(raw)
	if err != nil {
		t.Fatal(err)
	}
	return target
}

func testSession(t *testing.T, target *url.URL, token string) *proxySession {
	t.Helper()
	session, err := newProxySession(testProxyHost, sessionCookie, &proxyConfig{target, token})
	if err != nil {
		t.Fatal(err)
	}
	return session
}

func TestProxySession(t *testing.T) {
	session := testSession(t, testTarget(t, "http://dashboard.invalid"), "")
	var forwarded atomic.Int32
	handler := newProxyHandler(session, roundTripperFunc(func(_ *http.Request) (*http.Response, error) {
		forwarded.Add(1)
		return nil, io.ErrUnexpectedEOF
	}))

	for _, path := range []string{"/", "/api/snapshot", bootstrapPath} {
		req := httptest.NewRequest(http.MethodGet, path, nil)
		req.Host = testProxyHost
		res := httptest.NewRecorder()
		handler.ServeHTTP(res, req)
		if res.Code != http.StatusForbidden {
			t.Errorf("%s: got %d, want 403", path, res.Code)
		}
	}

	first, err := session.bootstrapURL()
	if err != nil {
		t.Fatal(err)
	}
	second, err := session.bootstrapURL()
	if err != nil || second == first || len(strings.Split(second, "ticket=")[1]) != 64 {
		t.Fatal("expected two distinct 32-byte tickets")
	}
	path := strings.TrimPrefix(first, "http://"+testProxyHost)
	var wg sync.WaitGroup
	var accepted atomic.Int32
	for range 10 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			req := httptest.NewRequest(http.MethodGet, path, nil)
			req.Host = testProxyHost
			res := httptest.NewRecorder()
			handler.ServeHTTP(res, req)
			switch res.Code {
			case http.StatusFound:
				accepted.Add(1)
				cookies := res.Result().Cookies()
				if len(cookies) != 1 || cookies[0].Name != sessionCookie || cookies[0].Value != session.secret ||
					!cookies[0].HttpOnly || cookies[0].SameSite != http.SameSiteStrictMode || cookies[0].Path != "/" ||
					res.Header().Get("Location") != "/" || res.Header().Get("Cache-Control") != "no-store" {
					t.Error("incorrect bootstrap response")
				}
			case http.StatusForbidden:
			default:
				t.Errorf("unexpected bootstrap status: %d", res.Code)
			}
		}()
	}
	wg.Wait()
	if accepted.Load() != 1 || forwarded.Load() != 0 {
		t.Fatalf("accepted %d tickets, forwarded %d requests", accepted.Load(), forwarded.Load())
	}
}

func TestProxyCompressionAndConditionalRequests(t *testing.T) {
	var compressed bytes.Buffer
	zip := gzip.NewWriter(&compressed)
	_, _ = zip.Write([]byte("dashboard"))
	if err := zip.Close(); err != nil {
		t.Fatal(err)
	}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.Header.Get("Accept-Encoding") != "gzip" || req.Header.Get("Authorization") != "" ||
			req.Header.Get("Cookie") != "theme=light" || req.URL.Path != "/" {
			t.Errorf("unexpected upstream headers or path: %v %v", req.Header, req.URL)
		}
		w.Header().Set("ETag", `"version-1"`)
		w.Header().Set("Cache-Control", "private, max-age=0")
		w.Header().Set("Content-Security-Policy", "default-src 'self'")
		w.Header().Set(proxyAuth, "upstream-value")
		if req.Header.Get("If-None-Match") == `"version-1"` {
			w.WriteHeader(http.StatusNotModified)
			return
		}
		w.Header().Set("Content-Encoding", "gzip")
		_, _ = w.Write(compressed.Bytes())
	}))
	defer upstream.Close()
	session := testSession(t, testTarget(t, upstream.URL), "fixture")
	handler := newProxyHandler(session, upstream.Client().Transport)
	for _, etag := range []string{"", `"version-1"`} {
		req := httptest.NewRequest(http.MethodGet, "/", nil)
		req.Host = testProxyHost
		req.Header.Set("Accept-Encoding", "gzip")
		req.Header.Set("If-None-Match", etag)
		req.Header.Set("Authorization", "Basic fixture")
		req.AddCookie(&http.Cookie{Name: sessionCookie, Value: session.secret})
		req.AddCookie(&http.Cookie{Name: "theme", Value: "light"})
		res := httptest.NewRecorder()
		handler.ServeHTTP(res, req)
		if res.Header().Get("ETag") != `"version-1"` || res.Header().Get(proxyAuth) != "" ||
			res.Header().Get("Cache-Control") != "private, max-age=0" ||
			res.Header().Get("Content-Security-Policy") != "default-src 'self'" {
			t.Errorf("unexpected response headers: %v", res.Header())
		}
		if etag == "" && (res.Code != http.StatusOK || res.Header().Get("Content-Encoding") != "gzip" || !bytes.Equal(res.Body.Bytes(), compressed.Bytes())) {
			t.Error("gzip response was modified")
		}
		if etag != "" && (res.Code != http.StatusNotModified || res.Body.Len() != 0) {
			t.Error("304 response was modified")
		}
	}
}

func TestProxyUpdateConfig(t *testing.T) {
	initial := "https://first.invalid/prefix"
	updated := "http://second.invalid"
	session := testSession(t, testTarget(t, initial), "fixture-one")
	b := NewBridge()
	b.active = &bridgeSession{proxy: session, transport: &http.Transport{}}
	var host, scheme, endpoint, authorization string
	handler := newProxyHandler(session, roundTripperFunc(func(req *http.Request) (*http.Response, error) {
		if req.Host != req.URL.Host || req.Header.Get("Cookie") != "" {
			t.Errorf("upstream host or cookie incorrect: %q %q", req.Host, req.Header.Get("Cookie"))
		}
		host, scheme, endpoint, authorization = req.Host, req.URL.Scheme, req.URL.Path, req.Header.Get("Authorization")
		header := make(http.Header)
		header.Add("Set-Cookie", sessionCookie+"=blocked; Path=/")
		header.Add("Set-Cookie", "theme=light; Path=/")
		header.Set(proxyAuth, "untrusted")
		header.Set("Location", req.URL.Scheme+"://"+req.Host+endpoint+"?page=2")
		return &http.Response{StatusCode: http.StatusFound, Header: header, Body: http.NoBody}, nil
	}))
	check := func(requestPath, wantHost, wantScheme, wantPath, wantAuth, wantMarker string) {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, requestPath, nil)
		req.Host = testProxyHost
		req.AddCookie(&http.Cookie{Name: sessionCookie, Value: session.secret})
		res := httptest.NewRecorder()
		handler.ServeHTTP(res, req)
		if host != wantHost || scheme != wantScheme || endpoint != wantPath || authorization != wantAuth {
			t.Errorf("unexpected upstream: %s %s %s %q", host, scheme, endpoint, authorization)
		}
		if res.Header().Get(proxyAuth) != wantMarker || res.Header().Get("Location") != path.Clean(requestPath)+"?page=2" ||
			!reflect.DeepEqual(res.Header().Values("Set-Cookie"), []string{"theme=light; Path=/"}) {
			t.Errorf("unexpected proxy response: %v", res.Header())
		}
	}
	check("/api/snapshot", "first.invalid", "https", "/prefix/api/snapshot", "Bearer fixture-one", "1")
	if err := b.UpdateConfig(updated, "fixture-two"); err != nil {
		t.Fatal(err)
	}
	check("/api/snapshot", "second.invalid", "http", "/api/snapshot", "Bearer fixture-two", "1")
	check("/api/../outside", "second.invalid", "http", "/api/../outside", "", "")
	if err := b.UpdateConfig(updated, ""); err != nil {
		t.Fatal(err)
	}
	check("/api/snapshot", "second.invalid", "http", "/api/snapshot", "", "")
	// When no app-managed token is configured, manual Authorization on /api/* passes through.
	manualReq := httptest.NewRequest(http.MethodGet, "/api/snapshot", nil)
	manualReq.Host = testProxyHost
	manualReq.Header.Set("Authorization", "Bearer manual-token")
	manualReq.AddCookie(&http.Cookie{Name: sessionCookie, Value: session.secret})
	manualRes := httptest.NewRecorder()
	handler.ServeHTTP(manualRes, manualReq)
	if authorization != "Bearer manual-token" || manualRes.Header().Get(proxyAuth) != "" {
		t.Errorf("manual /api authorization not preserved: auth=%q marker=%q", authorization, manualRes.Header().Get(proxyAuth))
	}
}

func TestNapCatProxy(t *testing.T) {
	dashboard := testSession(t, testTarget(t, "http://dashboard.invalid"), "dashboard-fixture")
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/":
			http.Redirect(w, r, "/webui", http.StatusMovedPermanently)
		case "/absolute":
			http.Redirect(w, r, "http://"+r.Host+"/webui", http.StatusMovedPermanently)
		case "/webui/":
			if r.Header.Get("Accept-Encoding") != "gzip" || r.Header.Get("Authorization") != "" {
				t.Error("NapCat diagnostic sent unexpected headers")
			}
		case "/api/login", "/webui/assets/main.js":
			if r.Header.Get("Authorization") != "Bearer napcat-jwt" ||
				r.Header.Get("Cookie") != "theme=light" || r.Header.Get(proxyAuth) != "" {
				t.Error("NapCat upstream authentication headers were modified or proxy credentials leaked")
			}
			w.Header().Add("Set-Cookie", napcatSessionCookie+"=blocked; Path=/")
			w.Header().Add("Set-Cookie", sessionCookie+"=blocked; Path=/")
			w.Header().Add("Set-Cookie", "theme=light; Path=/")
			w.Header().Set(proxyAuth, "untrusted")
		default:
			t.Error("unexpected NapCat upstream path")
		}
	}))
	t.Cleanup(upstream.Close)

	b := newNapCatTestBridge(t, upstream.Client())
	b.active.proxy = dashboard
	if err := b.SetNapCatTarget(upstream.URL + "/webui/"); err != nil {
		t.Fatal(err)
	}
	session := b.currentNapCat().route.Load().session
	origin := b.GetNapCatProxyOrigin()
	if !strings.HasPrefix(origin, "http://127.0.0.1:") {
		t.Fatal("NapCat proxy did not bind to loopback")
	}
	client := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}
	request := func(rawURL string, cookies []*http.Cookie, originHeader, fetchSite string) *http.Response {
		t.Helper()
		req, err := http.NewRequest(http.MethodGet, rawURL, nil)
		if err != nil {
			t.Fatal(err)
		}
		for _, cookie := range cookies {
			req.AddCookie(cookie)
		}
		req.Header.Set("Authorization", "Bearer napcat-jwt")
		req.Header.Set(proxyAuth, "untrusted")
		if originHeader != "" {
			req.Header.Set("Origin", originHeader)
		}
		if fetchSite != "" {
			req.Header.Set("Sec-Fetch-Site", fetchSite)
		}
		res, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { res.Body.Close() })
		return res
	}
	dashboardCookie := &http.Cookie{Name: sessionCookie, Value: dashboard.secret}
	for _, cookies := range [][]*http.Cookie{nil, {dashboardCookie}} {
		if res := request(origin+"/", cookies, "", ""); res.StatusCode != http.StatusForbidden {
			t.Errorf("NapCat accepted a request without its cookie: %d", res.StatusCode)
		}
	}
	dashboardTicket, err := b.GetBootstrapURL()
	if err != nil {
		t.Fatal(err)
	}
	if path := strings.TrimPrefix(dashboardTicket, "http://"+dashboard.host); request(origin+path, nil, "", "").StatusCode != http.StatusForbidden {
		t.Error("NapCat accepted a dashboard bootstrap ticket")
	}
	if id, err := hex.DecodeString(session.storageID); err != nil || len(id) != 32 || session.storageID == session.secret {
		t.Fatal("NapCat storage ID must be a separate 32-byte random value")
	}
	bootstrap := func() ([]*http.Cookie, string) {
		t.Helper()
		ticket, err := b.GetNapCatBootstrapURL()
		if err != nil {
			t.Fatal(err)
		}
		parsed, err := url.Parse(ticket)
		if err != nil || len(parsed.Query().Get("ticket")) != 64 {
			t.Fatal("NapCat bootstrap ticket was not 32 bytes")
		}
		res := request(ticket, nil, "", "")
		cookies := res.Cookies()
		if res.StatusCode != http.StatusOK || res.Header.Get("Content-Type") != "text/html; charset=utf-8" ||
			res.Header.Get("Cache-Control") != "no-store" || res.Header.Get("Referrer-Policy") != "no-referrer" ||
			len(cookies) != 1 || cookies[0].Name != napcatSessionCookie || !cookies[0].HttpOnly ||
			cookies[0].SameSite != http.SameSiteStrictMode || cookies[0].Path != "/" || cookies[0].Value != session.secret {
			t.Fatal("incorrect NapCat bootstrap response")
		}
		const cspPrefix = "default-src 'none'; script-src 'nonce-"
		csp := res.Header.Get("Content-Security-Policy")
		nonce := strings.TrimSuffix(strings.TrimPrefix(csp, cspPrefix), "'")
		if decoded, err := hex.DecodeString(nonce); err != nil || len(decoded) != 32 || csp != cspPrefix+nonce+"'" {
			t.Fatal("invalid NapCat bootstrap CSP nonce")
		}
		body, err := io.ReadAll(res.Body)
		if err != nil {
			t.Fatal(err)
		}
		html := string(body)
		for _, fragment := range []string{
			`<script nonce="` + nonce + `">`,
			"var key = '__xclawNapCatStorageRevision';",
			"localStorage.getItem(key) !== '" + session.storageID + "'",
			"localStorage.clear();",
			"sessionStorage.clear();",
			"localStorage.setItem(key, '" + session.storageID + "');",
			"location.replace('/');",
		} {
			if !strings.Contains(html, fragment) {
				t.Fatal("NapCat bootstrap HTML is missing a required script fragment")
			}
		}
		if strings.Contains(html, session.secret) || strings.Contains(html, parsed.Query().Get("ticket")) {
			t.Error("NapCat bootstrap HTML exposed a session credential")
		}
		if replay := request(ticket, nil, "", ""); replay.StatusCode != http.StatusForbidden {
			t.Error("NapCat accepted a used bootstrap ticket")
		}
		return cookies, nonce
	}
	cookies, firstNonce := bootstrap()
	if _, secondNonce := bootstrap(); firstNonce == secondNonce {
		t.Error("NapCat reused a CSP nonce across bootstrap responses")
	}
	cookies = append(cookies, dashboardCookie, &http.Cookie{Name: "theme", Value: "light"})
	if res := request(origin+"/", cookies, "http://"+dashboard.host, ""); res.StatusCode != http.StatusForbidden {
		t.Error("NapCat accepted a Dashboard-origin request with both cookies")
	}
	if res := request(origin+"/", cookies, "", "same-site"); res.StatusCode != http.StatusForbidden {
		t.Error("NapCat accepted a same-site request from another origin")
	}
	for _, path := range []string{"/", "/absolute"} {
		res := request(origin+path, cookies, "", "")
		location, err := res.Location()
		if res.StatusCode != http.StatusMovedPermanently || err != nil || location.String() != origin+"/webui" {
			t.Fatalf("unexpected NapCat redirect: status %d, location %v", res.StatusCode, location)
		}
	}
	for _, path := range []string{"/api/login", "/webui/assets/main.js"} {
		res := request(origin+path, cookies, origin, "same-origin")
		if res.StatusCode != http.StatusOK || res.Header.Get(proxyAuth) != "" ||
			!reflect.DeepEqual(res.Header.Values("Set-Cookie"), []string{"theme=light; Path=/"}) {
			t.Error("NapCat response contained reserved authentication headers or cookies")
		}
	}
	diagnostic, err := b.TestNapCatConnection()
	if err != nil || !strings.HasPrefix(diagnostic, "HTTP 200 · ") || !strings.HasSuffix(diagnostic, "ms") {
		t.Fatalf("unexpected NapCat diagnostic: %q %v", diagnostic, err)
	}
}

func TestNapCatTargetLifecycle(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, r.URL.Path)
	}))
	t.Cleanup(upstream.Close)
	b := NewBridge()
	if err := b.SetNapCatTarget(" "); err != nil {
		t.Fatal(err)
	}
	if err := b.SetNapCatTarget(upstream.URL); err == nil {
		t.Fatal("accepted a NapCat target before starting the bridge")
	}
	b = newNapCatTestBridge(t, upstream.Client())
	if err := b.SetNapCatTarget(upstream.URL); err != nil {
		t.Fatal(err)
	}
	first := b.currentNapCat()
	origin := b.GetNapCatProxyOrigin()
	oldSession := first.route.Load().session
	if err := b.SetNapCatTarget(upstream.URL + "/webui"); err != nil {
		t.Fatal(err)
	}
	if first.route.Load().session != oldSession {
		t.Fatal("saving the same target replaced the NapCat session")
	}
	ticket, err := b.GetNapCatBootstrapURL()
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}
	res, err := client.Get(ticket)
	if err != nil {
		t.Fatal(err)
	}
	res.Body.Close()
	oldCookie := res.Cookies()[0]

	if err := b.SetNapCatTarget(upstream.URL + "/next"); err != nil {
		t.Fatal(err)
	}
	if b.GetNapCatProxyOrigin() != origin || b.currentNapCat() != first {
		t.Fatal("updating the target replaced the listening socket")
	}
	req, err := http.NewRequest(http.MethodGet, origin+"/webui", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.AddCookie(oldCookie)
	res, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	res.Body.Close()
	if res.StatusCode != http.StatusForbidden {
		t.Fatal("old session survived a target change")
	}
	newSession := first.route.Load().session
	if newSession.storageID == oldSession.storageID {
		t.Fatal("NapCat storage ID survived a target change")
	}
	req.Header.Del("Cookie")
	req.AddCookie(&http.Cookie{Name: napcatSessionCookie, Value: newSession.secret})
	res, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, readErr := io.ReadAll(res.Body)
	res.Body.Close()
	if readErr != nil || res.StatusCode != http.StatusOK || string(body) != "/next/webui" {
		t.Fatalf("updated target was not used: status %d, path %q, error %v", res.StatusCode, body, readErr)
	}
	if err := b.SetNapCatTarget(""); err != nil {
		t.Fatal(err)
	}
	if b.GetNapCatProxyOrigin() != "" || first.ctx.Err() == nil {
		t.Fatal("NapCat proxy was not cleared and canceled")
	}
	if _, err := b.GetNapCatBootstrapURL(); err == nil {
		t.Fatal("disabled NapCat proxy issued a ticket")
	}
	if res, err := client.Get(origin); err == nil {
		res.Body.Close()
		t.Fatal("disabled NapCat socket still accepts requests")
	}
	if err := b.SetNapCatTarget(upstream.URL); err != nil {
		t.Fatal(err)
	}
	if current := b.currentNapCat(); current == nil || current == first || current.route.Load().session.secret == oldCookie.Value {
		t.Fatal("NapCat proxy did not start a fresh session")
	}
}

func TestSetNapCatTargetNormalizesWebUIPath(t *testing.T) {
	b := newNapCatTestBridge(t, &http.Client{Transport: &http.Transport{}})
	const host = "https://napcat.invalid:6099"
	for _, tc := range []struct {
		input string
		want  string
	}{
		{"/webui", ""},
		{"/webui/", ""},
		{"/prefix/webui", "/prefix"},
		{"/prefix/webui/", "/prefix"},
		{"/space%20name/%77ebui/?mode=light#page", "/space%20name?mode=light#page"},
		{"/prefix%2Fpart/webui/", "/prefix%2Fpart"},
		{"/prefix%2Fwebui", "/prefix%2Fwebui"},
		{"/next", "/next"},
		{"/webui/next", "/webui/next"},
	} {
		if err := b.SetNapCatTarget(host + tc.input); err != nil {
			t.Fatal(err)
		}
		target := b.currentNapCat().route.Load().session.config.Load().target
		if got := target.String(); got != host+tc.want {
			t.Errorf("target for %q = %q, want %q", tc.input, got, host+tc.want)
		}
	}
}

func TestNapCatHTTPSWebSocket(t *testing.T) {
	key := base64.StdEncoding.EncodeToString([]byte("test-websocket-1"))
	digest := sha1.Sum([]byte(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
	accept := base64.StdEncoding.EncodeToString(digest[:])
	upstream := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
			if r.ProtoMajor != 2 {
				t.Error("ordinary HTTPS request did not use HTTP/2")
			}
			return
		}
		if r.ProtoMajor != 1 || r.ProtoMinor != 1 || r.Header.Get("Origin") != "https://"+r.Host ||
			r.Header.Get("Sec-WebSocket-Key") != key || r.Header.Get("Sec-WebSocket-Version") != "13" {
			t.Error("WebSocket did not use HTTP/1.1 with the upstream origin")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		socket, buf, err := w.(http.Hijacker).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		defer socket.Close()
		_, _ = buf.WriteString("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n" +
			"Sec-WebSocket-Accept: " + accept + "\r\n\r\n")
		_, _ = buf.Write([]byte{0x81, 2, 'o', 'k'})
		_ = buf.Flush()
	}))
	upstream.EnableHTTP2 = true
	upstream.StartTLS()
	t.Cleanup(upstream.Close)
	b := newNapCatTestBridge(t, upstream.Client())
	if err := b.SetNapCatTarget(upstream.URL); err != nil {
		t.Fatal(err)
	}
	proxy := b.currentNapCat()
	session := proxy.route.Load().session
	cookie := &http.Cookie{Name: napcatSessionCookie, Value: session.secret}
	origin := b.GetNapCatProxyOrigin()
	get, err := http.NewRequest(http.MethodGet, origin+"/webui/", nil)
	if err != nil {
		t.Fatal(err)
	}
	get.AddCookie(cookie)
	client := &http.Client{Timeout: 5 * time.Second}
	page, err := client.Do(get)
	if err != nil {
		t.Fatal(err)
	}
	page.Body.Close()
	if page.StatusCode != http.StatusOK {
		t.Fatalf("normal HTTPS proxy request returned HTTP %d", page.StatusCode)
	}
	conn, err := net.DialTimeout("tcp4", proxy.host, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))
	req, err := http.NewRequest(http.MethodGet, origin+"/ws", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Connection", "Upgrade")
	req.Header.Set("Upgrade", "WebSocket")
	req.Header.Set("Origin", origin)
	req.Header.Set("Sec-WebSocket-Key", key)
	req.Header.Set("Sec-WebSocket-Version", "13")
	req.AddCookie(cookie)
	if err := req.Write(conn); err != nil {
		t.Fatal(err)
	}
	buf := bufio.NewReader(conn)
	res, err := http.ReadResponse(buf, req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusSwitchingProtocols || res.Header.Get("Sec-WebSocket-Accept") != accept {
		t.Fatalf("unexpected WebSocket handshake, HTTP %d", res.StatusCode)
	}
	frame := make([]byte, 4)
	if _, err := io.ReadFull(buf, frame); err != nil || !bytes.Equal(frame, []byte{0x81, 2, 'o', 'k'}) {
		t.Fatalf("WebSocket frame did not pass through: %v %v", frame, err)
	}
}

func TestStopClosesBothProxies(t *testing.T) {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	client := &http.Client{Transport: &http.Transport{}, Timeout: time.Second}
	b := newNapCatTestBridge(t, client)
	session := b.active
	session.server = new(tsnet.Server)
	dashboardHost := listener.Addr().String()
	session.proxy, err = newProxySession(dashboardHost, sessionCookie, &proxyConfig{target: testTarget(t, "http://dashboard.invalid")})
	if err != nil {
		t.Fatal(err)
	}
	session.http = newLoopbackServer(session.ctx, newProxyHandler(session.proxy, session.transport))
	go func() { _ = session.http.Serve(listener) }()
	t.Cleanup(b.Stop)
	if err := b.SetNapCatTarget("http://napcat.invalid:6099"); err != nil {
		t.Fatal(err)
	}
	dashboardOrigin, napcatOrigin := b.GetProxyOrigin(), b.GetNapCatProxyOrigin()
	for _, origin := range []string{dashboardOrigin, napcatOrigin} {
		res, err := client.Get(origin)
		if err != nil {
			t.Fatal(err)
		}
		res.Body.Close()
		if res.StatusCode != http.StatusForbidden {
			t.Fatalf("unauthenticated proxy returned HTTP %d", res.StatusCode)
		}
	}
	b.Stop()
	if b.GetProxyOrigin() != "" || b.GetNapCatProxyOrigin() != "" || b.GetState() != "stopped" {
		t.Fatal("bridge retained proxy state after stopping")
	}
	for _, origin := range []string{dashboardOrigin, napcatOrigin} {
		if res, err := client.Get(origin); err == nil {
			res.Body.Close()
			t.Fatal("proxy socket still accepts requests after stopping the bridge")
		}
	}
}

func newNapCatTestBridge(t *testing.T, upstreamClient *http.Client) *Bridge {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	b := NewBridge()
	b.active = &bridgeSession{
		ctx: ctx, cancel: cancel, client: upstreamClient, transport: upstreamClient.Transport.(*http.Transport),
	}
	b.state = "running"
	t.Cleanup(func() {
		_ = b.SetNapCatTarget("")
		cancel()
	})
	return b
}

func TestValidateTargetURL(t *testing.T) {
	for _, raw := range []string{"javascript:alert(1)", "file:///tmp/data", "https://", "http:///path",
		"http://user@host.invalid", "http://unexpected:99999", "http://host.invalid:", "http://[not-ip]",
		"http://-dash.invalid", "http://127.0.0.999", "http://host..invalid", "http://unbracketed::1"} {
		if err := ValidateTargetURL(raw); err == nil {
			t.Errorf("accepted %q", raw)
		}
	}
	for _, raw := range []string{" https://Dashboard.invalid/path ", "http://local:8000", "http://[::1]:8000/", "http://127.0.0.1"} {
		if err := ValidateTargetURL(raw); err != nil {
			t.Errorf("rejected %q", raw)
		}
	}
}

func TestParseDNSServers(t *testing.T) {
	input := " 127.0.0.1, ::1, [::1]:53, 127.0.0.1:54, fe80::1%wlan, , bad.invalid, 127.0.0.1:0"
	want := []string{"127.0.0.1:53", "[::1]:53", "127.0.0.1:54", "[fe80::1%wlan]:53"}
	if got := parseDNSServers(input); !reflect.DeepEqual(got, want) {
		t.Errorf("parse DNS = %v, want %v", got, want)
	}
}

func TestDNSFallbackAndLiveUpdate(t *testing.T) {
	refusing := serveDNS(t, dnsmessage.RCodeServerFailure)
	working := serveDNS(t, dnsmessage.RCodeSuccess)
	silent, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer silent.Close()
	var servers atomic.Pointer[[]string]
	unusable := []string{refusing}
	servers.Store(&unusable)
	resolver := newDNSResolver(func() []string { return *servers.Load() })
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	if _, err := resolver.LookupNetIP(ctx, "ip4", "dashboard.invalid."); err == nil {
		t.Fatal("lookup succeeded without a working resolver")
	}
	updated := []string{refusing, silent.LocalAddr().String(), working}
	servers.Store(&updated)
	got, err := resolver.LookupNetIP(ctx, "ip4", "dashboard.invalid.")
	want := []netip.Addr{netip.MustParseAddr("192.0.2.10")}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("fallback lookup = %v, %v, want %v", got, err, want)
	}
}

func serveDNS(t *testing.T, code dnsmessage.RCode) string {
	t.Helper()
	conn, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	go func() {
		buf := make([]byte, 4096)
		for {
			n, peer, err := conn.ReadFrom(buf)
			if err != nil {
				return
			}
			var query dnsmessage.Message
			if query.Unpack(buf[:n]) != nil || len(query.Questions) != 1 {
				continue
			}
			res := dnsmessage.Message{
				Header:    dnsmessage.Header{ID: query.ID, Response: true, RCode: code},
				Questions: query.Questions,
			}
			if code == dnsmessage.RCodeSuccess {
				res.Answers = []dnsmessage.Resource{{
					Header: dnsmessage.ResourceHeader{Name: query.Questions[0].Name, Class: dnsmessage.ClassINET},
					Body:   &dnsmessage.AResource{A: [4]byte{192, 0, 2, 10}},
				}}
			}
			if packet, err := res.Pack(); err == nil {
				_, _ = conn.WriteTo(packet, peer)
			}
		}
	}()
	return conn.LocalAddr().String()
}

func TestPeerSummary(t *testing.T) {
	target := &ipnstate.PeerStatus{DNSName: "dashboard.invalid.", Relay: "fixture", Active: true}
	other := &ipnstate.PeerStatus{DNSName: "other.invalid.", CurAddr: "127.0.0.1:9999"}
	status := &ipnstate.Status{Peer: map[key.NodePublic]*ipnstate.PeerStatus{
		key.NewNode().Public(): target,
		key.NewNode().Public(): other,
	}}
	if got := peerSummary(status, "dashboard"); got != "中继 DERP(fixture)" {
		t.Errorf("relay summary: %s", got)
	}
	target.CurAddr = "127.0.0.1:9998"
	if got := peerSummary(status, "dashboard.invalid"); got != "直连 (127.0.0.1:9998)" {
		t.Errorf("direct summary: %s", got)
	}
}

func TestAndroidLinkPreservesInterfacePrefixes(t *testing.T) {
	link := androidLink("wlan", "192.0.2.10/24,fe80::1/64,invalid")
	addresses, err := link.Addrs()
	if err != nil || !link.IsUp() || link.Name != "wlan" || len(addresses) != 2 {
		t.Fatalf("unexpected link: %v, %v", link, err)
	}
	if addresses[0].String() != "192.0.2.10/24" || addresses[1].String() != "fe80::1/64" ||
		androidLink("", "192.0.2.10/24") != nil {
		t.Fatalf("unexpected link address snapshot: %v", addresses)
	}
}
