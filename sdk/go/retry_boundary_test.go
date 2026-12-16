package loom

import (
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

type refusedBody struct{}

func (refusedBody) Read([]byte) (int, error) { return 0, io.ErrUnexpectedEOF }
func (refusedBody) Close() error             { return nil }

func boundaryResponse(r *http.Request, status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Header: make(http.Header),
		Body: io.NopCloser(strings.NewReader(body)), Request: r}
}

func TestTruncated429KeepsRefusalAndWaitPolicy(t *testing.T) {
	for _, op := range []string{"memory.set", "memory.get", "working_memory.append"} {
		for _, mode := range []string{"enabled", "zero-budget", "disabled"} {
			t.Run(op+"/"+mode, func(t *testing.T) {
				p := fastRetry()
				p.RateLimitMaxWait = 20 * time.Millisecond
				if mode == "zero-budget" {
					p.RateLimitMaxWait = 0
				}
				var calls atomic.Int32
				start := time.Now()
				h := &http.Client{Transport: retryRoundTripper(func(r *http.Request) (*http.Response, error) {
					if calls.Add(1) == 1 {
						resp := boundaryResponse(r, 429, "")
						resp.Header.Set("Retry-After", "0.002")
						resp.Header.Set("X-Request-Id", "refused")
						resp.Body = refusedBody{}
						return resp, nil
					}
					if time.Since(start) < 2*time.Millisecond {
						t.Error("received refusal hint was ignored")
					}
					return boundaryResponse(r, 200, `{}`), nil
				})}
				c := New(Config{HTTPClient: h, Retry: p, DisablePacing: mode == "disabled"})
				var err error
				switch op {
				case "memory.set":
					_, err = c.Set(context.Background(), "k", "v", nil)
				case "memory.get":
					_, err = c.Get(context.Background(), "k")
				default:
					_, err = c.WorkingMemory.Append(context.Background(), "once")
				}
				if mode == "enabled" {
					if err != nil || calls.Load() != 2 {
						t.Fatalf("safe refusal retry: %v sends=%d", err, calls.Load())
					}
				} else {
					var e *Error
					if !errors.As(err, &e) || e.Status != 429 || e.RequestID != "refused" ||
						e.RetryAfter != 2*time.Millisecond || !errors.Is(err, io.ErrUnexpectedEOF) || calls.Load() != 1 {
						t.Fatalf("refusal lost: %v sends=%d", err, calls.Load())
					}
				}
			})
		}
	}
}

func TestTiny429HintsBoundSends(t *testing.T) {
	for _, hint := range []string{"0", "0.000000001", "0.0005", "0.002"} {
		t.Run(hint, func(t *testing.T) {
			p := fastRetry()
			p.MaxAttempts = 1
			p.RateLimitMaxWait = 3 * time.Millisecond
			var calls atomic.Int32
			h := &http.Client{Transport: retryRoundTripper(func(r *http.Request) (*http.Response, error) {
				calls.Add(1)
				resp := boundaryResponse(r, 429, `{"detail":{"code":"RATE_LIMITED"}}`)
				resp.Header.Set("Retry-After", hint)
				return resp, nil
			})}
			_, err := New(Config{HTTPClient: h, Retry: p}).Get(context.Background(), "k")
			var e *Error
			if !errors.As(err, &e) || e.Status != 429 || calls.Load() > 3 ||
				hint != "0.002" && calls.Load() > 2 {
				t.Fatalf("unbounded refusal loop: %v sends=%d", err, calls.Load())
			}
		})
	}
}

type legacyRedirectTransport struct {
	bodies []string
}

func (l *legacyRedirectTransport) CancelRequest(*http.Request) {}

func (l *legacyRedirectTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if len(l.bodies) == 0 && req.GetBody == nil {
		return nil, errors.New("body factory lost")
	}
	body, err := io.ReadAll(req.Body)
	if err != nil {
		return nil, err
	}
	_ = req.Body.Close()
	l.bodies = append(l.bodies, string(body))
	if len(l.bodies) == 1 {
		resp := boundaryResponse(req, http.StatusTemporaryRedirect, "")
		resp.Header.Set("Location", "/redirected")
		return resp, nil
	}
	return boundaryResponse(req, http.StatusOK, `{}`), nil
}

func TestLegacyCustomTransportRetainsExplicitRedirect(t *testing.T) {
	base := &legacyRedirectTransport{}
	h := &http.Client{Transport: base, CheckRedirect: func(*http.Request, []*http.Request) error { return nil }}
	_, err := New(Config{HTTPClient: h}).Set(context.Background(), "k", "v", nil)
	if err != nil || len(base.bodies) != 2 || base.bodies[0] != base.bodies[1] {
		t.Fatalf("explicit body redirect lost: %v bodies=%v", err, base.bodies)
	}
}

func TestCodeOnlyConfigurationRefusalsSendOnce(t *testing.T) {
	for _, code := range []string{"SCHEMA_PENDING", "SESSION_PROTECTION_REQUIRED", "OVERRIDE_NOT_STORED",
		"INTEGRATION_NOT_CONFIGURED", "MODEL_CALLS_DISABLED", "NO_SIGNING_KEY", "NO_CELL",
		"NO_OPERATOR_CREDENTIAL", "ADMINISTRATION_UNPROVISIONED", "CELL_NOT_READY"} {
		t.Run(code, func(t *testing.T) {
			var calls atomic.Int32
			h := &http.Client{Transport: retryRoundTripper(func(r *http.Request) (*http.Response, error) {
				calls.Add(1)
				return boundaryResponse(r, 503, `{"detail":{"code":"`+code+`"}}`), nil
			})}
			_, err := New(Config{HTTPClient: h, Retry: fastRetry()}).Set(context.Background(), "k", "v", nil)
			var e *Error
			if !errors.As(err, &e) || calls.Load() != 1 || e.Category != CategoryConfiguration || e.Retryable {
				t.Fatalf("permanent refusal retried: %v sends=%d", err, calls.Load())
			}
		})
	}
}

type pointerCancelTransport struct {
	mu      sync.Mutex
	pending map[*http.Request]chan struct{}
	cancels atomic.Int32
}

func (l *pointerCancelTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	done := make(chan struct{})
	l.mu.Lock()
	l.pending[req] = done
	l.mu.Unlock()
	defer func() {
		l.mu.Lock()
		delete(l.pending, req)
		l.mu.Unlock()
	}()
	select {
	case <-done:
		return nil, errors.New("transport canceled")
	case <-time.After(100 * time.Millisecond):
		return nil, errors.New("test watchdog")
	}
}

func (l *pointerCancelTransport) CancelRequest(req *http.Request) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if done, ok := l.pending[req]; ok {
		l.cancels.Add(1)
		close(done)
		delete(l.pending, req)
	}
}

func TestCustomTransportTimeoutCancelsSentRequest(t *testing.T) {
	base := &pointerCancelTransport{pending: make(map[*http.Request]chan struct{})}
	p := fastRetry()
	p.MaxAttempts, p.RateLimitMaxWait = 1, 0
	client := New(Config{HTTPClient: &http.Client{Transport: base, Timeout: 5 * time.Millisecond}, Retry: p})
	_, err := client.Get(context.Background(), "k")
	var timeout net.Error
	if !errors.As(err, &timeout) || !timeout.Timeout() || base.cancels.Load() != 1 {
		t.Fatalf("timeout failed to cancel actual request: %v cancels=%d", err, base.cancels.Load())
	}
}

func TestCancellationDuringRefusalReturnsContextError(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var calls atomic.Int32
	h := &http.Client{Transport: retryRoundTripper(func(r *http.Request) (*http.Response, error) {
		calls.Add(1)
		cancel()
		return boundaryResponse(r, 429, `{"detail":{"code":"RATE_LIMITED"}}`), nil
	})}
	_, err := New(Config{HTTPClient: h}).Get(ctx, "k")
	if !errors.Is(err, context.Canceled) || calls.Load() != 1 {
		t.Fatalf("concurrent refusal hid cancellation: %v sends=%d", err, calls.Load())
	}
}
