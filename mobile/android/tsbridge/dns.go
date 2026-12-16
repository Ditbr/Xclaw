package xclawts

import (
	"context"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"net/netip"
	"slices"
	"strings"
	"sync/atomic"
	"time"

	"golang.org/x/net/dns/dnsmessage"
)

var androidDNSServers atomic.Pointer[[]string]

func parseDNSServers(csv string) []string {
	var servers []string
	for _, item := range strings.Split(csv, ",") {
		item = strings.TrimSpace(item)
		if ip, err := netip.ParseAddr(item); err == nil {
			item = netip.AddrPortFrom(ip.Unmap(), 53).String()
		} else if endpoint, err := netip.ParseAddrPort(item); err == nil && endpoint.Port() != 0 {
			item = netip.AddrPortFrom(endpoint.Addr().Unmap(), endpoint.Port()).String()
		} else {
			continue
		}
		if !slices.Contains(servers, item) {
			servers = append(servers, item)
		}
	}
	return servers
}

func newDNSResolver(servers func() []string) *net.Resolver {
	return &net.Resolver{
		PreferGo: true,
		Dial: func(ctx context.Context, network, _ string) (net.Conn, error) {
			current := servers()
			if len(current) == 0 {
				return nil, errors.New("当前网络没有可用的 DNS 服务器")
			}
			// Present one framed DNS exchange to Go. A UDP socket can connect even
			// when the server silently drops packets, so retry the exchange itself.
			client, pipe := net.Pipe()
			go func() {
				defer pipe.Close()
				query, err := readDNSFrame(pipe)
				if err != nil {
					return
				}
				if response := resolveDNS(ctx, current, network, query); response != nil {
					_, _ = pipe.Write(response)
				}
			}()
			return client, nil
		},
	}
}

func readDNSFrame(r io.Reader) ([]byte, error) {
	var size [2]byte
	if _, err := io.ReadFull(r, size[:]); err != nil {
		return nil, err
	}
	reply := make([]byte, int(binary.BigEndian.Uint16(size[:])))
	_, err := io.ReadFull(r, reply)
	return reply, err
}

func dnsFrame(packet []byte) []byte {
	var size [2]byte
	binary.BigEndian.PutUint16(size[:], uint16(len(packet)))
	return append(size[:], packet...)
}

func resolveDNS(ctx context.Context, servers []string, network string, query []byte) []byte {
	var parser dnsmessage.Parser
	header, err := parser.Start(query)
	if err != nil {
		return nil
	}
	question, err := parser.Question()
	if err != nil {
		return nil
	}
	for i, server := range servers {
		budget := time.Second
		if deadline, ok := ctx.Deadline(); ok {
			budget = min(budget, time.Until(deadline)/time.Duration(len(servers)-i))
		}
		attempt, cancel := context.WithTimeout(ctx, budget)
		reply, response, ok := exchangeDNS(attempt, network, server, query, header.ID, question)
		if network == "udp" && ok && response.Truncated {
			reply, response, ok = exchangeDNS(attempt, "tcp", server, query, header.ID, question)
		}
		cancel()
		if ok && !response.Truncated && (response.RCode == dnsmessage.RCodeSuccess || response.RCode == dnsmessage.RCodeNameError) {
			return dnsFrame(reply)
		}
		if ctx.Err() != nil {
			break
		}
	}
	return nil
}

func exchangeDNS(ctx context.Context, network, server string, query []byte, id uint16, question dnsmessage.Question) ([]byte, dnsmessage.Header, bool) {
	conn, err := (&net.Dialer{}).DialContext(ctx, network, server)
	if err != nil {
		return nil, dnsmessage.Header{}, false
	}
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	deadline, _ := ctx.Deadline()
	_ = conn.SetDeadline(deadline)

	if network == "tcp" {
		query = dnsFrame(query)
	}
	if _, err := conn.Write(query); err != nil {
		return nil, dnsmessage.Header{}, false
	}
	var reply []byte
	if network == "tcp" {
		reply, err = readDNSFrame(conn)
	} else {
		buf := make([]byte, 4096)
		var n int
		n, err = conn.Read(buf)
		reply = buf[:n]
	}
	if err != nil {
		return nil, dnsmessage.Header{}, false
	}

	var parser dnsmessage.Parser
	header, err := parser.Start(reply)
	if err != nil || !header.Response || header.ID != id {
		return nil, dnsmessage.Header{}, false
	}
	got, err := parser.Question()
	ok := err == nil && got.Type == question.Type && got.Class == question.Class &&
		strings.EqualFold(got.Name.String(), question.Name.String())
	return reply, header, ok
}
