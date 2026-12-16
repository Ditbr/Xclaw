package xclawts

import (
	"bytes"
	"compress/gzip"
	"context"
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
	session, err := newProxySession(testProxyHost, &proxyConfig{target, token})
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
