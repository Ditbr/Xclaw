package xclawts

import (
	"errors"
	"io"
	"net/url"
	"time"
)

const maxDiagnosticsBytes = 512 * 1024

// FetchDashboardDiagnostics retrieves system health through the active proxy session.
func (b *Bridge) FetchDashboardDiagnostics(probe bool) (string, error) {
	// A passive request must omit probe even if the configured base URL includes it.
	query := url.Values{"probe": nil}
	if probe {
		query.Set("probe", "1")
	}
	ctx, cancel, res, err := b.requestDashboardAPI("api/diagnostics", query, 20*time.Second)
	if err != nil {
		return "", err
	}
	defer cancel()
	defer res.Body.Close()
	if res.ContentLength > maxDiagnosticsBytes {
		return "", errors.New("诊断响应超过 512 KiB")
	}
	body, err := io.ReadAll(io.LimitReader(res.Body, maxDiagnosticsBytes+1))
	if err != nil || ctx.Err() != nil {
		return "", errors.New("无法读取看板诊断")
	}
	if len(body) > maxDiagnosticsBytes {
		return "", errors.New("诊断响应超过 512 KiB")
	}
	return string(body), nil
}
