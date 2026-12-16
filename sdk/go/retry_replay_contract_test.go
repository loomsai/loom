package loom

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestHTTP2ProtocolReplayFollowsTransportDecision(t *testing.T) {
	// Transport versions differ in whether a peer protocol failure asks for
	// a replay. Establish that decision without permitting a second body.
	probe := &retryHTTP2Peer{failure: "PROTOCOL_ERROR"}
	req, _ := http.NewRequest(http.MethodPost, "https://fixture", strings.NewReader("once"))
	req.GetBody = nil
	_, probeErr := probe.client(t).Do(req)
	if probeErr == nil {
		t.Fatal("protocol probe unexpectedly succeeded")
	}
	transportAskedReplay := strings.Contains(probeErr.Error(), "after Request.Body was written; define Request.GetBody")
	for _, op := range []string{"memory.set", "working_memory.append"} {
		for _, mode := range []TimeoutRetryMode{RetryTimeoutNever, RetryTimeoutReplayable, RetryTimeoutAlways} {
			t.Run(op+"/"+string(mode), func(t *testing.T) {
				peer := &retryHTTP2Peer{failure: "PROTOCOL_ERROR"}
				p := fastRetry()
				p.RetryTimeouts = mode
				c := New(Config{BaseURL: "https://fixture", HTTPClient: peer.client(t), Retry: p})
				ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
				defer cancel()
				var out any
				err := c.call(ctx, op, struct{}{}, &out)
				want := 1
				if transportAskedReplay && (mode == RetryTimeoutAlways || mode == RetryTimeoutReplayable && op == "memory.set") {
					want = 2
				}
				peer.mu.Lock()
				defer peer.mu.Unlock()
				if len(peer.bodies) != want || len(peer.headers) != want || (err == nil) != (want == 2) {
					t.Fatalf("wire=%d SDK attempts=%d want=%d error=%v", len(peer.bodies), len(peer.headers), want, err)
				}
				for i, header := range peer.headers {
					if header.Get("X-Request-Id") != peer.headers[0].Get("X-Request-Id") ||
						header.Get("Idempotency-Key") != peer.headers[0].Get("Idempotency-Key") ||
						peer.bodies[i] != peer.bodies[0] {
						t.Fatal("retry changed request identity or body")
					}
				}
			})
		}
	}
}

type peerFailureConn struct {
	net.Conn
	fail  *atomic.Bool
	cause error
}

func (c *peerFailureConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	if err != nil && c.fail.Load() {
		return n, c.cause
	}
	return n, err
}

func TestTransportSuppressionReplacesPeerCause(t *testing.T) {
	failure := &net.OpError{Op: "read", Err: errors.New("peer read failure")}
	var fail atomic.Bool
	var peers sync.WaitGroup
	tr := &http.Transport{DialContext: func(context.Context, string, string) (net.Conn, error) {
		client, server := net.Pipe()
		_ = client.SetDeadline(time.Now().Add(3 * time.Second))
		_ = server.SetDeadline(time.Now().Add(3 * time.Second))
		peers.Add(1)
		go func() {
			defer peers.Done()
			defer server.Close()
			reader := bufio.NewReader(server)
			for i := 0; i < 2; i++ {
				r, err := http.ReadRequest(reader)
				if err != nil {
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				_ = r.Body.Close()
				if i == 1 {
					fail.Store(true)
					return
				}
				_, _ = io.WriteString(server, "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
			}
		}()
		return &peerFailureConn{Conn: client, fail: &fail, cause: failure}, nil
	}}
	defer func() { tr.CloseIdleConnections(); peers.Wait() }()
	p := fastRetry()
	p.MaxAttempts = 1
	c := New(Config{BaseURL: "http://fixture", HTTPClient: &http.Client{Transport: tr}, Retry: p})
	if _, err := c.Set(context.Background(), "warm", "v", nil); err != nil {
		t.Fatal(err)
	}
	_, err := c.Set(context.Background(), "k", "v", nil)
	if !errors.Is(err, errBodyReplaySuppressed) || errors.Is(err, failure) {
		t.Fatalf("suppression error contract: %v", err)
	}
}
