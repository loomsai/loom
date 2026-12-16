package loom

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestRetryHTTP2PeerReset(t *testing.T) {
	for _, op := range []string{"memory.set", "memory.get", "working_memory.append"} {
		for _, mode := range []TimeoutRetryMode{RetryTimeoutNever, RetryTimeoutReplayable, RetryTimeoutAlways} {
			t.Run(op+"/"+string(mode), func(t *testing.T) {
				var mu sync.Mutex
				var headers []http.Header
				var bodies []string
				server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					body, err := io.ReadAll(r.Body)
					if err != nil {
						t.Error(err)
						return
					}
					if r.ProtoMajor != 2 {
						t.Errorf("protocol=%s, want HTTP/2", r.Proto)
					}
					mu.Lock()
					headers = append(headers, r.Header.Clone())
					bodies = append(bodies, string(body))
					first := len(headers) == 1
					mu.Unlock()
					if first {
						panic(http.ErrAbortHandler)
					}
					_, _ = io.WriteString(w, `{}`)
				}))
				server.EnableHTTP2 = true
				server.StartTLS()
				defer server.Close()
				h := server.Client()
				defer h.CloseIdleConnections()
				p := fastRetry()
				p.RetryTimeouts = mode
				ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
				defer cancel()
				var out any
				err := New(Config{BaseURL: server.URL, HTTPClient: h, Retry: p}).call(ctx, op, map[string]string{"value": "once"}, &out)
				wantRetry := mode == RetryTimeoutAlways || mode == RetryTimeoutReplayable && op == "memory.set"
				mu.Lock()
				defer mu.Unlock()
				want := 1
				if wantRetry {
					want = 2
				}
				if len(headers) != want || (err == nil) != wantRetry {
					t.Fatalf("requests=%d want=%d error=%v", len(headers), want, err)
				}
				if wantRetry {
					if bodies[0] != bodies[1] {
						t.Fatal("retry changed the body")
					}
					for _, name := range []string{"Idempotency-Key", "X-Request-Id"} {
						if headers[0].Get(name) != headers[1].Get(name) {
							t.Errorf("retry changed %s", name)
						}
					}
					if headers[0].Get("X-Request-Id") == "" ||
						(op == "memory.set" && headers[0].Get("Idempotency-Key") == "") {
						t.Fatal("missing logical request identity")
					}
					if headers[1].Get("X-Loom-Retry-Count") != "1" {
						t.Fatal("transport resent outside SDK retry accounting")
					}
				}
			})
		}
	}
}

func TestRetryHTTP2ResetBounds(t *testing.T) {
	for _, limit := range []string{"attempts", "budget", "cancel"} {
		t.Run(limit, func(t *testing.T) {
			var calls atomic.Int32
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				calls.Add(1)
				if limit == "cancel" {
					cancel()
				}
				panic(http.ErrAbortHandler)
			}))
			server.EnableHTTP2 = true
			server.StartTLS()
			defer server.Close()
			h := server.Client()
			defer h.CloseIdleConnections()
			p := fastRetry()
			want := int32(p.MaxAttempts)
			if limit == "budget" {
				p.TotalBackoffBudget = 0
				want = 1
			} else if limit == "cancel" {
				want = 1
			}
			_, err := New(Config{BaseURL: server.URL, HTTPClient: h, Retry: p}).Set(ctx, "k", "v", nil)
			if err == nil || calls.Load() != want {
				t.Fatalf("requests=%d want=%d error=%v", calls.Load(), want, err)
			}
			if limit == "cancel" && !errors.Is(err, context.Canceled) {
				t.Fatalf("cancellation lost: %v", err)
			}
		})
	}
}

func TestRetryProxyDialRefused(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	proxy, err := url.Parse("http://" + listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	if err := listener.Close(); err != nil {
		t.Fatal(err)
	}
	for _, proxied := range []bool{false, true} {
		for _, enabled := range []bool{false, true} {
			t.Run(fmt.Sprintf("proxy=%t/retry=%t", proxied, enabled), func(t *testing.T) {
				var dials atomic.Int32
				tr := http.DefaultTransport.(*http.Transport).Clone()
				tr.Proxy = nil
				baseURL := proxy.String()
				if proxied {
					tr.Proxy = http.ProxyURL(proxy)
					baseURL = "https://loom.invalid"
				}
				tr.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
					dials.Add(1)
					return (&net.Dialer{}).DialContext(ctx, network, address)
				}
				defer tr.CloseIdleConnections()
				p := fastRetry()
				p.RetryConnectionErrors = enabled
				// Append remains safe to retry here: the proxy never accepted a connection.
				_, err := New(Config{BaseURL: baseURL, HTTPClient: &http.Client{Transport: tr}, Retry: p}).WorkingMemory.Append(context.Background(), "once")
				want := int32(1)
				if enabled {
					want = int32(p.MaxAttempts)
				}
				if err == nil || dials.Load() != want {
					t.Fatalf("dials=%d want=%d error=%v", dials.Load(), want, err)
				}
			})
		}
	}
}

func TestRetryDoesNotBroadenNetworkFailures(t *testing.T) {
	for _, cause := range []error{
		&net.OpError{Op: "proxyconnect", Err: errors.New("proxy authentication refused")},
		&net.OpError{Op: "read", Err: &net.OpError{Op: "dial", Err: errors.New("refused")}},
		errors.New("stream error: stream ID 1; PROTOCOL_ERROR; received from peer"),
		errors.New("stream error: stream ID 1; CANCEL; received from peer"),
		errors.New("stream error: stream ID 1; INTERNAL_ERROR"),
		errors.New("stream error: stream ID invalid; INTERNAL_ERROR; received from peer"),
	} {
		t.Run(cause.Error(), func(t *testing.T) {
			if fastRetry().retryNetwork(cause, operationPolicies["working_memory.append"]) {
				t.Fatal("ambiguous or permanent failure retried an append")
			}
			if _, ok := cause.(*net.OpError); !ok &&
				fastRetry().retryNetwork(cause, operationPolicies["memory.set"]) {
				t.Fatal("non-transient stream failure retried")
			}
		})
	}
}

func TestRetryTLSResetUsesTimeoutPolicy(t *testing.T) {
	for _, proxied := range []bool{false, true} {
		for _, custom := range []bool{false, true} {
			for _, op := range []string{"memory.set", "memory.get", "working_memory.append"} {
				for _, mode := range []TimeoutRetryMode{RetryTimeoutNever, RetryTimeoutReplayable, RetryTimeoutAlways} {
					t.Run(fmt.Sprintf("proxy=%t/custom=%t/%s/%s", proxied, custom, op, mode), func(t *testing.T) {
						listener, err := net.Listen("tcp", "127.0.0.1:0")
						if err != nil {
							t.Fatal(err)
						}
						var accepts atomic.Int32
						done := make(chan struct{})
						go func() {
							defer close(done)
							for {
								conn, err := listener.Accept()
								if err != nil {
									return
								}
								accepts.Add(1)
								_ = conn.SetReadDeadline(time.Now().Add(time.Second))
								// Read the start of ClientHello, then reset the handshake.
								_, _ = io.ReadFull(conn, make([]byte, 1))
								_ = conn.(*net.TCPConn).SetLinger(0)
								_ = conn.Close()
							}
						}()
						defer func() { _ = listener.Close(); <-done }()
						target := "https://" + listener.Addr().String()
						tr := http.DefaultTransport.(*http.Transport).Clone()
						tr.Proxy = nil
						if proxied {
							proxy, err := url.Parse(target)
							if err != nil {
								t.Fatal(err)
							}
							tr.Proxy = http.ProxyURL(proxy)
							target = "http://loom.invalid"
						}
						if custom {
							tr.DialTLSContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
								return (&tls.Dialer{}).DialContext(ctx, network, addr)
							}
						}
						defer tr.CloseIdleConnections()
						p := fastRetry()
						p.RetryTimeouts = mode
						ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
						defer cancel()
						ctx = WithIdempotencyKey(ctx, "tls-reset-recovery")
						var out any
						err = New(Config{BaseURL: target, HTTPClient: &http.Client{Transport: tr}, Retry: p}).call(ctx, op, struct{}{}, &out)
						want := int32(1)
						if mode == RetryTimeoutAlways || mode == RetryTimeoutReplayable && op == "memory.set" {
							want = int32(p.MaxAttempts)
						}
						if err == nil || accepts.Load() != want {
							t.Fatalf("connections=%d want=%d error=%v", accepts.Load(), want, err)
						}
						var e *Error
						if !errors.As(err, &e) {
							t.Fatalf("missing SDK error: %v", err)
						}
						if (mode == RetryTimeoutAlways || op == "memory.set") != e.Retryable {
							t.Fatalf("wrong retry capability: %+v", e)
						}
					})
				}
			}
		}
	}
}
