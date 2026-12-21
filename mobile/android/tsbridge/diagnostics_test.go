package xclawts

import (
	"io"
	"net/http"
	"strconv"
	"strings"
	"testing"
)

func TestFetchDashboardDiagnostics(t *testing.T) {
	for _, tc := range []struct {
		name, body, wantError string
		probe, streamed       bool
		status                int
	}{
		{name: "probe", probe: true, body: `{"score":100}`},
		{name: "passive", body: `{"issues":[]}`},
		{name: "exact limit", body: strings.Repeat("x", maxDiagnosticsBytes)},
		{name: "length overflow", body: strings.Repeat("x", maxDiagnosticsBytes+1), wantError: "512 KiB"},
		{name: "stream overflow", body: strings.Repeat("x", maxDiagnosticsBytes+1), streamed: true, wantError: "512 KiB"},
		{name: "HTTP error", status: http.StatusBadGateway, wantError: "HTTP 502"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b := newUpdateTestBridge(t, "fixture-token", func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet || r.URL.Path != "/dashboard/api/diagnostics" ||
					tc.probe != (r.URL.Query().Get("probe") == "1") ||
					(!tc.probe && r.URL.Query().Has("probe")) ||
					r.Header.Get("Authorization") != "Bearer fixture-token" {
					t.Error("unexpected diagnostics request")
				}
				if tc.status != 0 {
					w.WriteHeader(tc.status)
					return
				}
				if tc.streamed {
					w.(http.Flusher).Flush()
				} else {
					w.Header().Set("Content-Length", strconv.Itoa(len(tc.body)))
				}
				_, _ = io.WriteString(w, tc.body)
			})
			got, err := b.FetchDashboardDiagnostics(tc.probe)
			if tc.wantError != "" {
				if err == nil || !strings.Contains(err.Error(), tc.wantError) {
					t.Fatalf("expected %q, got %v", tc.wantError, err)
				}
			} else if err != nil || got != tc.body {
				t.Fatalf("unexpected diagnostics response: %d bytes, %v", len(got), err)
			}
		})
	}
	if _, err := NewBridge().FetchDashboardDiagnostics(false); err == nil {
		t.Fatal("stopped bridge accepted diagnostics request")
	}
	b := newUpdateTestBridge(t, "", func(http.ResponseWriter, *http.Request) {
		t.Error("connecting bridge made a diagnostics request")
	})
	b.state = "connecting"
	if _, err := b.FetchDashboardDiagnostics(false); err == nil {
		t.Fatal("connecting bridge accepted diagnostics request")
	}
}

func TestFetchDashboardDiagnosticsClearsProbeFromBaseQuery(t *testing.T) {
	b := newUpdateTestBridge(t, "", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Has("probe") || r.URL.Query().Get("fixture") != "1" {
			t.Error("unexpected passive diagnostics query")
		}
		_, _ = io.WriteString(w, "{}")
	})
	cfg := b.active.proxy.config.Load()
	target := *cfg.target
	target.RawQuery = "probe=1&fixture=1"
	if err := b.UpdateConfig(target.String(), ""); err != nil {
		t.Fatal(err)
	}
	if _, err := b.FetchDashboardDiagnostics(false); err != nil {
		t.Fatal(err)
	}
}
