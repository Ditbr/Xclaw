package xclawts

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"
)

const (
	maxUpdateManifestBytes = 256 * 1024
	maxUpdateAPKBytes      = 120 * 1024 * 1024
	maxNetworkPolicyBytes  = 64 * 1024
)

// DownloadProgressListener receives APK download progress as a percentage.
type DownloadProgressListener interface {
	OnProgress(percent int)
}

// FetchDashboardUpdateManifest retrieves the current release through the userspace bridge.
func (b *Bridge) FetchDashboardUpdateManifest(refresh bool) (string, error) {
	query := url.Values{}
	if refresh {
		query.Set("refresh", "1")
	}
	ctx, cancel, res, err := b.requestDashboardAPI("api/app-update/manifest", query, 20*time.Second)
	if err != nil {
		return "", err
	}
	defer cancel()
	defer res.Body.Close()
	if res.ContentLength > maxUpdateManifestBytes {
		return "", errors.New("更新清单超过 256 KiB")
	}
	body, err := io.ReadAll(io.LimitReader(res.Body, maxUpdateManifestBytes+1))
	if err != nil || ctx.Err() != nil {
		return "", errors.New("无法读取看板更新清单")
	}
	if len(body) > maxUpdateManifestBytes {
		return "", errors.New("更新清单超过 256 KiB")
	}
	return string(body), nil
}

// FetchDashboardNetworkPolicy retrieves the shared Xclaw outbound route.
func (b *Bridge) FetchDashboardNetworkPolicy() (string, error) {
	return b.requestDashboardNetworkPolicy(http.MethodGet, nil)
}

// UpdateDashboardNetworkPolicy selects a validated runtime proxy pool.
func (b *Bridge) UpdateDashboardNetworkPolicy(pool string) (string, error) {
	if pool != "direct" && pool != "ldy" && pool != "claw" {
		return "", errors.New("未知外网代理池")
	}
	payload, err := json.Marshal(struct {
		Pool string `json:"pool"`
	}{Pool: pool})
	if err != nil {
		return "", errors.New("无法编码外网访问策略")
	}
	return b.requestDashboardNetworkPolicy(http.MethodPut, strings.NewReader(string(payload)))
}

// ResetDashboardNetworkPolicy restores the process launch configuration.
func (b *Bridge) ResetDashboardNetworkPolicy() (string, error) {
	return b.requestDashboardNetworkPolicy(http.MethodDelete, nil)
}

// ControlDashboardProxyRuntime changes the state of the built-in proxy module.
func (b *Bridge) ControlDashboardProxyRuntime(action string) (string, error) {
	switch action {
	case "reload", "restart", "start", "stop":
	default:
		return "", errors.New("未知代理模块操作")
	}
	return readDashboardNetworkPolicy(b.requestDashboardAPIWithMethod(
		http.MethodPost, "api/network-policy/runtime/"+action, nil, nil, 30*time.Second,
	))
}

func (b *Bridge) requestDashboardNetworkPolicy(method string, body io.Reader) (string, error) {
	return readDashboardNetworkPolicy(b.requestDashboardAPIWithMethod(
		method, "api/network-policy", nil, body, 20*time.Second,
	))
}

func readDashboardNetworkPolicy(ctx context.Context, cancel context.CancelFunc, res *http.Response, err error) (string, error) {
	if err != nil {
		return "", err
	}
	defer cancel()
	defer res.Body.Close()
	if res.ContentLength > maxNetworkPolicyBytes {
		return "", errors.New("外网访问策略响应过大")
	}
	payload, err := io.ReadAll(io.LimitReader(res.Body, maxNetworkPolicyBytes+1))
	if err != nil || ctx.Err() != nil {
		return "", errors.New("无法读取外网访问策略")
	}
	if len(payload) > maxNetworkPolicyBytes {
		return "", errors.New("外网访问策略响应过大")
	}
	return string(payload), nil
}

// DownloadDashboardUpdateAPK streams a release to a private file for Android to verify.
func (b *Bridge) DownloadDashboardUpdateAPK(expectedSha256 string, expectedSize int64, destPath string, listener DownloadProgressListener) error {
	if _, err := hex.DecodeString(expectedSha256); len(expectedSha256) != 64 || err != nil {
		return errors.New("更新清单中的 SHA-256 无效")
	}
	if expectedSize < 1 || expectedSize > maxUpdateAPKBytes {
		return errors.New("安装包大小超出 120 MiB 下载限制")
	}
	if strings.TrimSpace(destPath) == "" {
		return errors.New("缺少安装包保存位置")
	}
	query := url.Values{"sha256": {strings.ToLower(expectedSha256)}}
	ctx, cancel, res, err := b.requestDashboardAPI("api/app-update/apk", query, 5*time.Minute)
	if err != nil {
		return err
	}
	defer cancel()
	defer res.Body.Close()
	if res.ContentLength >= 0 && res.ContentLength != expectedSize {
		return errors.New("安装包大小与更新清单不符")
	}
	file, err := os.OpenFile(destPath, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return errors.New("无法保存安装包")
	}
	complete := false
	defer func() {
		if !complete {
			_ = file.Close()
			_ = os.Remove(destPath)
		}
	}()
	if err := file.Chmod(0o600); err != nil {
		return errors.New("无法设置安装包的文件权限")
	}

	var downloaded int64
	percent := 0
	if listener != nil {
		listener.OnProgress(percent)
	}
	buffer := make([]byte, 64*1024)
	for {
		n, readErr := res.Body.Read(buffer)
		if n > 0 {
			downloaded += int64(n)
			if downloaded > expectedSize {
				return errors.New("安装包超出更新清单中的大小")
			}
			if _, err := file.Write(buffer[:n]); err != nil {
				return errors.New("无法写入安装包")
			}
			next := int(downloaded * 100 / expectedSize)
			if listener != nil && next != percent && next < 100 {
				percent = next
				listener.OnProgress(percent)
			}
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil || ctx.Err() != nil {
			return errors.New("安装包下载中断")
		}
	}
	if ctx.Err() != nil || downloaded != expectedSize {
		return errors.New("未收到完整的安装包")
	}
	if err := file.Close(); err != nil {
		return errors.New("无法保存安装包")
	}
	complete = true
	if listener != nil {
		listener.OnProgress(100)
	}
	return nil
}

func (b *Bridge) requestDashboardAPI(path string, query url.Values, timeout time.Duration) (context.Context, context.CancelFunc, *http.Response, error) {
	return b.requestDashboardAPIWithMethod(http.MethodGet, path, query, nil, timeout)
}

func (b *Bridge) requestDashboardAPIWithMethod(method, path string, query url.Values, body io.Reader, timeout time.Duration) (context.Context, context.CancelFunc, *http.Response, error) {
	session := b.current()
	if session == nil || b.GetState() != "running" {
		return nil, nil, nil, errors.New("请先连接 Tailscale")
	}
	cfg := session.proxy.config.Load()
	target := cfg.target.JoinPath(path)
	params := target.Query()
	for key, values := range query {
		if values == nil {
			delete(params, key)
		} else {
			params[key] = values
		}
	}
	target.RawQuery = params.Encode()
	ctx, cancel := context.WithTimeout(session.ctx, timeout)
	req, err := http.NewRequestWithContext(ctx, method, target.String(), body)
	if err != nil {
		cancel()
		return nil, nil, nil, errors.New("无法创建看板 API 请求")
	}
	if cfg.token != "" {
		req.Header.Set("Authorization", "Bearer "+cfg.token)
	}
	req.Header.Set("Accept-Encoding", "identity")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	res, err := session.client.Do(req)
	if err != nil {
		cancel()
		return nil, nil, nil, errors.New("无法连接看板 API")
	}
	if res.StatusCode != http.StatusOK || (res.Header.Get("Content-Encoding") != "" && res.Header.Get("Content-Encoding") != "identity") {
		_ = res.Body.Close()
		cancel()
		return nil, nil, nil, fmt.Errorf("看板 API 请求失败（HTTP %d）", res.StatusCode)
	}
	return ctx, cancel, res, nil
}
