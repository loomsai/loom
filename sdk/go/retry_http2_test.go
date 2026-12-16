package loom

import (
	"context"
	"crypto/tls"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"sync"
	"testing"
	"time"
)

// A frame peer can send REFUSED_STREAM and GOAWAY, unlike net/http handlers.
// Request headers are captured at RoundTrip; bodies are captured from the wire.
type retryHTTP2Peer struct {
	mu      sync.Mutex
	conns   []net.Conn
	headers []http.Header
	bodies  []string
	wg      sync.WaitGroup
	failure string
	always  bool
}

func (p *retryHTTP2Peer) client(t *testing.T) *http.Client {
	t.Helper()
	certServer := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	cert := certServer.TLS.Certificates[0]
	certServer.Close()
	tr := &http.Transport{
		ForceAttemptHTTP2: true,
		TLSClientConfig:   &tls.Config{InsecureSkipVerify: true}, // Test peer certificate.
		DialTLSContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			rawClient, rawServer := net.Pipe()
			client := tls.Client(rawClient, &tls.Config{InsecureSkipVerify: true, NextProtos: []string{"h2"}})
			server := tls.Server(rawServer, &tls.Config{Certificates: []tls.Certificate{cert}, NextProtos: []string{"h2"}})
			p.mu.Lock()
			p.conns = append(p.conns, client, server)
			p.mu.Unlock()
			p.wg.Add(1)
			go func() {
				defer p.wg.Done()
				p.serve(t, server)
			}()
			if err := client.HandshakeContext(ctx); err != nil {
				_ = client.Close()
				return nil, err
			}
			return client, nil
		},
	}
	t.Cleanup(func() {
		tr.CloseIdleConnections()
		p.mu.Lock()
		conns := slices.Clone(p.conns)
		p.mu.Unlock()
		for _, conn := range conns {
			_ = conn.Close()
		}
		p.wg.Wait()
	})
	return &http.Client{Transport: retryRoundTripper(func(r *http.Request) (*http.Response, error) {
		p.mu.Lock()
		p.headers = append(p.headers, r.Header.Clone())
		p.mu.Unlock()
		return tr.RoundTrip(r)
	})}
}

func retryHTTP2Frame(kind, flags byte, id uint32, body []byte) []byte {
	raw := make([]byte, 9+len(body))
	raw[0], raw[1], raw[2] = byte(len(body)>>16), byte(len(body)>>8), byte(len(body))
	raw[3], raw[4] = kind, flags
	binary.BigEndian.PutUint32(raw[5:], id)
	copy(raw[9:], body)
	return raw
}

func (p *retryHTTP2Peer) serve(t *testing.T, server net.Conn) {
	// Reads and writes must proceed independently over the synchronous pipe.
	out := make(chan []byte, 16)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for frame := range out {
			if _, err := server.Write(frame); err != nil {
				return
			}
		}
	}()
	defer func() { close(out); _ = server.Close(); <-done }()
	preface := make([]byte, 24)
	if _, err := io.ReadFull(server, preface); err != nil {
		return
	}
	if string(preface) != "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" {
		t.Error("peer did not negotiate HTTP/2")
		return
	}
	out <- retryHTTP2Frame(4, 0, 0, nil) // SETTINGS.
	bodies := make(map[uint32][]byte)
	for {
		header := make([]byte, 9)
		if _, err := io.ReadFull(server, header); err != nil {
			return
		}
		length := int(header[0])<<16 | int(header[1])<<8 | int(header[2])
		if length > 1<<20 {
			t.Error("unexpected large frame")
			return
		}
		body := make([]byte, length)
		if _, err := io.ReadFull(server, body); err != nil {
			return
		}
		kind, flags := header[3], header[4]
		id := binary.BigEndian.Uint32(header[5:]) & 0x7fffffff
		if kind == 4 && flags == 0 {
			out <- retryHTTP2Frame(4, 1, 0, nil)
		}
		if kind == 0 {
			bodies[id] = append(bodies[id], body...)
		}
		if id == 0 || (kind != 0 && kind != 1) || flags&1 == 0 {
			continue
		}
		p.mu.Lock()
		p.bodies = append(p.bodies, string(bodies[id]))
		fail := p.always || len(p.bodies) == 1
		p.mu.Unlock()
		delete(bodies, id)
		if fail {
			if p.failure == "REFUSED_STREAM" {
				out <- retryHTTP2Frame(3, 0, id, []byte{0, 0, 0, 7})
			} else if p.failure == "PROTOCOL_ERROR" {
				out <- retryHTTP2Frame(3, 0, id, []byte{0, 0, 0, 1})
			} else {
				out <- retryHTTP2Frame(7, 0, 0, make([]byte, 8))
			}
		} else {
			out <- retryHTTP2Frame(1, 4, id, []byte{0x88}) // HPACK :status 200.
			out <- retryHTTP2Frame(0, 1, id, []byte(`{}`))
		}
	}
}

func TestRetryHTTP2RefusalAndShutdown(t *testing.T) {
	for _, failure := range []string{"REFUSED_STREAM", "GOAWAY"} {
		for _, op := range []string{"memory.set", "memory.get", "working_memory.append"} {
			for _, mode := range []TimeoutRetryMode{RetryTimeoutNever, RetryTimeoutReplayable, RetryTimeoutAlways} {
				t.Run(failure+"/"+op+"/"+string(mode), func(t *testing.T) {
					peer := &retryHTTP2Peer{failure: failure}
					policy := fastRetry()
					policy.RetryTimeouts = mode
					client := New(Config{BaseURL: "https://loom.invalid", HTTPClient: peer.client(t), Retry: policy})
					ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
					defer cancel()
					var out any
					err := client.call(ctx, op, map[string]string{"value": "once"}, &out)
					wantRetry := mode == RetryTimeoutAlways || mode == RetryTimeoutReplayable && op == "memory.set"
					want := 1
					if wantRetry {
						want = 2
					}
					peer.mu.Lock()
					defer peer.mu.Unlock()
					if len(peer.bodies) != want || len(peer.headers) != want || (err == nil) != wantRetry {
						t.Fatalf("wire requests=%d SDK attempts=%d want=%d error=%v", len(peer.bodies), len(peer.headers), want, err)
					}
					for i, h := range peer.headers {
						if h.Get("X-Loom-Retry-Count") != strconv.Itoa(i) {
							t.Fatal("request bypassed SDK attempt accounting")
						}
						if h.Get("X-Request-Id") == "" || op == "memory.set" && h.Get("Idempotency-Key") == "" {
							t.Fatal("missing request identity")
						}
						if peer.bodies[i] != `{"value":"once"}` {
							t.Fatalf("unexpected wire body: %q", peer.bodies[i])
						}
						for _, name := range []string{"X-Request-Id", "Idempotency-Key"} {
							if h.Get(name) != peer.headers[0].Get(name) {
								t.Fatalf("retry changed %s", name)
							}
						}
					}
				})
			}
		}
	}
}

func TestRetryHTTP2RefusalBounds(t *testing.T) {
	for _, failure := range []string{"REFUSED_STREAM", "GOAWAY"} {
		for _, limit := range []string{"attempts", "disabled", "budget", "cancel"} {
			t.Run(failure+"/"+limit, func(t *testing.T) {
				peer := &retryHTTP2Peer{failure: failure, always: true}
				h := peer.client(t)
				policy := fastRetry()
				ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
				defer cancel()
				want := policy.MaxAttempts
				switch limit {
				case "disabled":
					policy.MaxAttempts = 1
					want = 1
				case "budget":
					policy.TotalBackoffBudget = 0
					want = 1
				case "cancel":
					// Cancel during the SDK wait after the suppression error.
					policy.Backoff = time.Second
					policy.BackoffMax = time.Second
					policy.TotalBackoffBudget = 2 * time.Second
					base := h.Transport
					h.Transport = retryRoundTripper(func(r *http.Request) (*http.Response, error) {
						resp, err := base.RoundTrip(r)
						timer := time.AfterFunc(10*time.Millisecond, cancel)
						t.Cleanup(func() { timer.Stop() })
						return resp, err
					})
					want = 1
				}
				_, err := New(Config{BaseURL: "https://loom.invalid", HTTPClient: h, Retry: policy}).Set(ctx, "k", "v", nil)
				peer.mu.Lock()
				defer peer.mu.Unlock()
				if err == nil || len(peer.bodies) != want || len(peer.headers) != want {
					t.Fatalf("wire requests=%d SDK attempts=%d want=%d error=%v", len(peer.bodies), len(peer.headers), want, err)
				}
				if limit == "cancel" && !errors.Is(err, context.Canceled) {
					t.Fatalf("cancellation lost: %v", err)
				}
			})
		}
	}
}

func TestRetryHTTP2SuppressionClassification(t *testing.T) {
	wrap := func(inner string) error {
		return fmt.Errorf("outer: %w", errors.New("http2: Transport: cannot retry err ["+inner+
			"] after Request.Body was written; define Request.GetBody to avoid this error"))
	}
	for _, inner := range []string{
		"stream error: stream ID 1; REFUSED_STREAM; received from peer",
		"http2: Transport received Server's graceful shutdown GOAWAY",
	} {
		if !fastRetry().retryNetwork(wrap(inner), operationPolicies["memory.set"]) {
			t.Errorf("retryable suppression missed: %s", inner)
		}
	}
	for _, cause := range []error{
		wrap("stream error: stream ID 1; PROTOCOL_ERROR; received from peer"),
		wrap("stream error: stream ID 1; CANCEL; received from peer"),
		wrap("stream error: stream ID 1; REFUSED_STREAM"),
		wrap("stream error: stream ID 0; REFUSED_STREAM; received from peer"),
		wrap("stream error: stream ID 2147483648; REFUSED_STREAM; received from peer"),
		wrap("stream error: stream ID invalid; REFUSED_STREAM; received from peer"),
		wrap("http2: Transport received Server's graceful shutdown GOAWAY extra"),
		errors.New("http2: Transport: cannot retry err [http2: Transport received Server's graceful shutdown GOAWAY]"),
		errors.New("stream error: stream ID 1; REFUSED_STREAM; received from peer"),
	} {
		policy := fastRetry()
		policy.RetryTimeouts = RetryTimeoutAlways
		if policy.retryNetwork(cause, operationPolicies["memory.set"]) {
			t.Errorf("non-transient or malformed error retried: %v", cause)
		}
	}
}
