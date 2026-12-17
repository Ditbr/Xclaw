package xclawts

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const (
	napcatRequestTimeout  = 20 * time.Second
	napcatResponseLimit   = 4 << 20
	napcatLogLineLimit    = 256 << 10
	napcatLogUnauthorized = "NapCat 日志鉴权已过期"
)

// NapCatLogListener receives realtime log lines and one closure notification on a background goroutine.
type NapCatLogListener interface {
	OnLogLine(line string)
	OnClosed(reason string)
}

type napcatLogStream struct {
	cancel context.CancelFunc
}

func rejectRedirect(_ *http.Request, _ []*http.Request) error {
	return http.ErrUseLastResponse
}

func (b *Bridge) runningNapCat() (*bridgeSession, *napcatProxy, error) {
	session := b.current()
	if session == nil || b.GetState() != "running" {
		return nil, nil, errors.New("请先连接 Tailscale")
	}
	proxy := session.napcat.Load()
	if proxy == nil {
		return nil, nil, errors.New("请先配置 NapCat WebUI 地址")
	}
	return session, proxy, nil
}

func napcatAPIPath(raw string) (*url.URL, error) {
	parsed, err := url.Parse(raw)
	invalid := errors.New("NapCat API 路径无效")
	if err != nil || parsed.Scheme != "" || parsed.Host != "" || parsed.User != nil ||
		strings.Contains(raw, "#") || strings.HasPrefix(raw, "//") ||
		!isAPIPath(parsed.Path) || strings.ContainsAny(parsed.Path, "\\%") {
		return nil, invalid
	}
	for segment := range strings.SplitSeq(parsed.Path, "/") {
		if segment == ".." {
			return nil, invalid
		}
	}
	return parsed, nil
}

func newNapCatRequest(ctx context.Context, target, apiPath *url.URL, method, token, body string) (*http.Request, error) {
	endpoint := *target
	endpoint.RawPath = strings.TrimRight(target.EscapedPath(), "/") + apiPath.EscapedPath()
	endpoint.Path, _ = url.PathUnescape(endpoint.RawPath)
	endpoint.RawQuery, endpoint.ForceQuery = apiPath.RawQuery, apiPath.ForceQuery
	endpoint.Fragment, endpoint.RawFragment = "", ""
	var payload io.Reader
	if method == http.MethodPost {
		payload = strings.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, endpoint.String(), payload)
	if err != nil {
		return nil, errors.New("无法创建 NapCat 请求")
	}
	req.Header.Set("Accept-Encoding", "identity")
	if method == http.MethodPost {
		req.Header.Set("Content-Type", "application/json")
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	return req, nil
}

func checkNapCatResponse(res *http.Response) error {
	if res.StatusCode != http.StatusOK {
		return fmt.Errorf("NapCat 请求失败（HTTP %d）", res.StatusCode)
	}
	for _, encoding := range res.Header.Values("Content-Encoding") {
		if !strings.EqualFold(strings.TrimSpace(encoding), "identity") {
			return errors.New("NapCat 返回了不支持的内容编码")
		}
	}
	return nil
}

// NapCatAPIRequest sends a bounded JSON API request through the userspace node.
func (b *Bridge) NapCatAPIRequest(method, apiPath, bearerToken, bodyJSON string) (string, error) {
	session, proxy, err := b.runningNapCat()
	if err != nil {
		return "", err
	}
	if method != http.MethodGet && method != http.MethodPost {
		return "", errors.New("NapCat API 仅支持 GET 或 POST")
	}
	parsed, err := napcatAPIPath(apiPath)
	if err != nil {
		return "", err
	}
	ctx, cancel := context.WithTimeout(proxy.ctx, napcatRequestTimeout)
	defer cancel()
	req, err := newNapCatRequest(ctx, proxy.route.Load().session.config.Load().target, parsed, method, bearerToken, bodyJSON)
	if err != nil {
		return "", err
	}
	res, err := session.client.Do(req)
	if err != nil {
		return "", errors.New("无法访问 NapCat，请检查私网连接")
	}
	defer res.Body.Close()
	if err := checkNapCatResponse(res); err != nil {
		return "", err
	}
	body, err := io.ReadAll(io.LimitReader(res.Body, napcatResponseLimit+1))
	if err != nil {
		return "", errors.New("无法读取 NapCat 响应")
	}
	if len(body) > napcatResponseLimit {
		return "", errors.New("NapCat 响应超过 4 MiB")
	}
	return string(body), nil
}

// StartNapCatLogStream replaces the realtime log stream for the current session.
func (b *Bridge) StartNapCatLogStream(bearerToken string, listener NapCatLogListener) error {
	if listener == nil {
		return errors.New("缺少 NapCat 日志监听器")
	}
	session, _, err := b.runningNapCat()
	if err != nil {
		return err
	}
	session.napcatLogMu.Lock()
	defer session.napcatLogMu.Unlock()
	proxy := session.napcat.Load()
	if proxy == nil || session.ctx.Err() != nil {
		return errors.New("NapCat 代理已关闭")
	}
	session.stopNapCatLogLocked()
	ctx, cancel := context.WithCancel(proxy.ctx)
	stream := &napcatLogStream{cancel: cancel}
	session.napcatLog = stream
	target := proxy.route.Load().session.config.Load().target
	go func() {
		reason := session.readNapCatLog(ctx, target, bearerToken, listener)
		session.napcatLogMu.Lock()
		if ctx.Err() != nil {
			reason = ""
		}
		cancel()
		if session.napcatLog == stream {
			session.napcatLog = nil
		}
		session.napcatLogMu.Unlock()
		listener.OnClosed(reason)
	}()
	return nil
}

// StopNapCatLogStream cancels the current realtime log stream.
func (b *Bridge) StopNapCatLogStream() {
	if session := b.current(); session != nil {
		session.stopNapCatLog()
	}
}

func (s *bridgeSession) stopNapCatLog() {
	s.napcatLogMu.Lock()
	defer s.napcatLogMu.Unlock()
	s.stopNapCatLogLocked()
}

func (s *bridgeSession) stopNapCatLogLocked() {
	if s.napcatLog != nil {
		s.napcatLog.cancel()
		s.napcatLog = nil
	}
}

func (s *bridgeSession) readNapCatLog(ctx context.Context, target *url.URL, token string, listener NapCatLogListener) string {
	reqCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	req, err := newNapCatRequest(reqCtx, target, &url.URL{Path: "/api/Log/GetLogRealTime"}, http.MethodGet, token, "")
	if err != nil {
		return err.Error()
	}
	req.Header.Set("Accept", "text/event-stream")
	client := &http.Client{Transport: s.transport, CheckRedirect: rejectRedirect}
	headerTimer := time.AfterFunc(napcatRequestTimeout, cancel)
	res, err := client.Do(req)
	headerTimer.Stop()
	if err != nil {
		return "无法连接 NapCat 实时日志"
	}
	defer res.Body.Close()
	if res.StatusCode == http.StatusUnauthorized {
		return napcatLogUnauthorized
	}
	if err := checkNapCatResponse(res); err != nil {
		return err.Error()
	}
	contentType, _, _ := mime.ParseMediaType(res.Header.Get("Content-Type"))
	if contentType != "text/event-stream" {
		if contentType == "application/json" {
			// Some NapCat versions send auth failures as JSON with HTTP 200.
			bodyTimer := time.AfterFunc(napcatRequestTimeout, cancel)
			var envelope struct {
				Code    int    `json:"code"`
				Message string `json:"message"`
			}
			err := json.NewDecoder(io.LimitReader(res.Body, 4096)).Decode(&envelope)
			bodyTimer.Stop()
			if err == nil && envelope.Code != 0 && strings.Contains(strings.ToLower(envelope.Message), "unauthorized") {
				return napcatLogUnauthorized
			}
		}
		return "NapCat 未返回实时日志流"
	}
	scanner := bufio.NewScanner(res.Body)
	scanner.Buffer(make([]byte, 4096), napcatLogLineLimit)
	for scanner.Scan() {
		if ctx.Err() != nil {
			break
		}
		if line, ok := strings.CutPrefix(scanner.Text(), "data:"); ok {
			listener.OnLogLine(strings.TrimPrefix(line, " "))
		}
	}
	if scanner.Err() != nil {
		return "无法读取 NapCat 实时日志"
	}
	return "NapCat 实时日志已断开"
}
