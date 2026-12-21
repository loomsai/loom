package loom

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func fastRetry() *RetryPolicy {
	p := DefaultRetryPolicy()
	p.Backoff = time.Millisecond
	p.BackoffMax = time.Millisecond
	p.BackoffJitter = 0
	return &p
}

func TestRetryKeepsLogicalRequestAndSerializedBody(t *testing.T) {
	var headers []http.Header
	var bodies []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		headers = append(headers, r.Header.Clone())
		bodies = append(bodies, string(b))
		if len(headers) == 1 {
			w.WriteHeader(503)
			_, _ = io.WriteString(w, `{"detail":{"code":"BACKEND_UNAVAILABLE"}}`)
			return
		}
		_, _ = io.WriteString(w, `{"memory_id":"one","version":1}`)
	}))
	defer srv.Close()
	c := New(Config{BaseURL: srv.URL, Retry: fastRetry()})
	for i := 0; i < 2; i++ {
		out, err := c.Set(context.Background(), "key", map[string]any{"n": 1}, nil)
		if err != nil || out.MemoryID != "one" {
			t.Fatalf("set: %v, %v", out, err)
		}
	}
	if len(headers) != 3 || bodies[0] != bodies[1] {
		t.Fatalf("attempts/body: %v %v", headers, bodies)
	}
	for _, name := range []string{"Idempotency-Key", "X-Request-Id"} {
		if headers[0].Get(name) == "" || headers[0].Get(name) != headers[1].Get(name) ||
			headers[1].Get(name) == headers[2].Get(name) {
			t.Errorf("%s not scoped to the logical call: %v", name, headers)
		}
	}
	if headers[0].Get("X-Loom-Retry-Count") != "0" || headers[1].Get("X-Loom-Retry-Count") != "1" {
		t.Fatalf("retry counts: %v", headers)
	}
}

func TestRetryStatusDecisionUsesOperationMetadata(t *testing.T) {
	cases := []struct {
		op     string
		status int
		code   string
		class  string
		want   int
	}{
		{"memory.set", 503, "BACKEND_UNAVAILABLE", "dependency", 3},
		{"memory.get", 500, "INTERNAL_ERROR", "internal", 3},
		{"working_memory.append", 503, "BACKEND_UNAVAILABLE", "dependency", 1},
		{"knowledge.ingest", 500, "INTERNAL_ERROR", "internal", 1},
		{"working_memory.append", 503, "AUTH_UNAVAILABLE", "dependency", 3},
		{"knowledge.ingest", 408, "", "capacity", 3},
		{"memory.set", 503, "SCHEMA_PENDING", "configuration", 1},
		{"memory.set", 503, "PUBLICATION_PENDING", "dependency", 1},
		{"memory.set", 503, "RETRY_BUDGET_EXHAUSTED", "dependency", 1},
		{"memory.set", 500, "MODEL_CALL_UNATTRIBUTED", "internal", 1},
		{"memory.set", 403, "AUTH_INSUFFICIENT", "auth", 1},
		{"memory.set", 409, "PRECONDITION_FAILED", "input", 1},
		{"memory.set", 302, "", "", 1},
		{"unknown.op", 503, "BACKEND_UNAVAILABLE", "dependency", 1},
	}
	for _, tc := range cases {
		t.Run(fmt.Sprintf("%s/%d/%s", tc.op, tc.status, tc.code), func(t *testing.T) {
			var calls atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				wantKey := operationPolicies[tc.op].idempotent && !operationPolicies[tc.op].readOnly
				if (r.Header.Get("Idempotency-Key") != "") != wantKey {
					t.Errorf("unexpected idempotency key for %s", tc.op)
				}
				w.WriteHeader(tc.status)
				_, _ = fmt.Fprintf(w, `{"detail":{"code":%q,"category":%q,"retryable":false}}`, tc.code, tc.class)
			}))
			defer srv.Close()
			c := New(Config{BaseURL: srv.URL, Retry: fastRetry()})
			var out any
			err := c.call(context.Background(), tc.op, struct{}{}, &out)
			var e *Error
			if !errors.As(err, &e) || e.Code != tc.code || int(calls.Load()) != tc.want {
				t.Fatalf("calls=%d want=%d error=%v", calls.Load(), tc.want, err)
			}
		})
	}
}

func TestRetryDoesNotReplayReadTimeoutOrInvalidJSON(t *testing.T) {
	for _, op := range []string{"memory.get", "memory.set", "working_memory.append"} {
		t.Run(op, func(t *testing.T) {
			var calls atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				n := calls.Add(1)
				if n == 1 {
					conn, _, err := w.(http.Hijacker).Hijack()
					if err != nil {
						t.Error(err)
						return
					}
					_ = conn.Close()
					return
				}
				_, _ = io.WriteString(w, `{}`)
			}))
			defer srv.Close()
			c := New(Config{BaseURL: srv.URL, Retry: fastRetry()})
			var out any
			err := c.call(context.Background(), op, struct{}{}, &out)
			if op == "memory.set" {
				if err != nil || calls.Load() != 2 {
					t.Fatalf("replayable write: calls=%d error=%v", calls.Load(), err)
				}
			} else {
				var e *Error
				if !errors.As(err, &e) || e.RequestID == "" || e.Unwrap() == nil || calls.Load() != 1 {
					t.Fatalf("ambiguous read/write: calls=%d error=%v", calls.Load(), err)
				}
			}
		})
	}
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		_, _ = io.WriteString(w, `not JSON`)
	}))
	defer srv.Close()
	c := New(Config{BaseURL: srv.URL, Retry: fastRetry()})
	_, err := c.Set(context.Background(), "k", "v", nil)
	var e *Error
	if !errors.As(err, &e) || e.Code != CodeInvalidResponse || calls.Load() != 1 {
		t.Fatalf("invalid response: %v, calls=%d", err, calls.Load())
	}
}

func TestRetryHintsAndPolicyBounds(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	for _, tc := range []struct {
		value string
		want  time.Duration
		ok    bool
	}{
		{"0", 0, true}, {"0.25", 250 * time.Millisecond, true},
		{now.Add(3 * time.Second).Format(http.TimeFormat), 3 * time.Second, true},
		{now.Add(-time.Second).Format(http.TimeFormat), 0, true},
		{"NaN", 0, false}, {"+Inf", 0, false}, {"1e100", 0, false}, {"garbage", 0, false},
	} {
		d, ok := parseRetryAfter(tc.value, now)
		if d != tc.want || ok != tc.ok {
			t.Errorf("%q: %v,%v want %v,%v", tc.value, d, ok, tc.want, tc.ok)
		}
	}
	e := errorFromResponse("memory.set", 503, []byte(`{"detail":{"retry_after_s":5}}`), "", "0")
	if e.RetryAfter != 0 || e.retryHint == nil || *e.retryHint != 0 {
		t.Fatalf("header must precede body: %+v", e)
	}
	p := DefaultRetryPolicy()
	p.BackoffJitter = 0
	large := p.MaxRetryAfter + time.Second
	if d, ok := p.delay(1, 0, &large); !ok || d != p.Backoff {
		t.Fatalf("over-cap hint: %v %v", d, ok)
	}
	if _, ok := p.delay(p.MaxAttempts, 0, nil); ok {
		t.Fatal("attempt budget ignored")
	}
	if _, ok := p.delay(1, p.TotalBackoffBudget, nil); ok {
		t.Fatal("wait budget ignored")
	}
}

func TestRetryCancellationAndDisabledRetries(t *testing.T) {
	entered := make(chan struct{}, 1)
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		w.Header().Set("Retry-After", "10")
		w.WriteHeader(429)
		_, _ = io.WriteString(w, `{"detail":{"code":"RATE_LIMITED"}}`)
		entered <- struct{}{}
	}))
	defer srv.Close()
	c := New(Config{BaseURL: srv.URL, Retry: fastRetry()})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { _, err := c.Get(ctx, "k"); done <- err }()
	<-entered
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) || calls.Load() != 1 {
			t.Fatalf("cancel: %v, calls=%d", err, calls.Load())
		}
	case <-time.After(time.Second):
		t.Fatal("retry wait did not cancel")
	}
	p := DefaultRetryPolicy()
	p.MaxAttempts = 1
	p.RateLimitMaxWait = 0
	c = New(Config{BaseURL: srv.URL, Retry: &p})
	_, err := c.Get(context.Background(), "k")
	var e *Error
	if !errors.As(err, &e) || e.Code != "RATE_LIMITED" || calls.Load() != 2 {
		t.Fatalf("disabled retry: %v, calls=%d", err, calls.Load())
	}
}

func TestRetryConcurrentCallsHaveIndependentKeys(t *testing.T) {
	var mu sync.Mutex
	keys := map[string]int{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := r.Header.Get("Idempotency-Key")
		mu.Lock()
		keys[key]++
		n := keys[key]
		mu.Unlock()
		if n == 1 {
			w.WriteHeader(503)
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	p := fastRetry()
	c := New(Config{BaseURL: srv.URL, Retry: p})
	p.MaxAttempts = 1 // Client must own a copy.
	var wg sync.WaitGroup
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func(n int) {
			defer wg.Done()
			if _, err := c.Set(context.Background(), strconv.Itoa(n), "v", nil); err != nil {
				t.Error(err)
			}
		}(i)
	}
	wg.Wait()
	if len(keys) != 16 || keys[""] != 0 {
		t.Fatalf("logical keys: %v", keys)
	}
	for k, count := range keys {
		if count != 2 {
			t.Fatalf("key %q: %d attempts", k, count)
		}
	}
}

type retryRoundTripper func(*http.Request) (*http.Response, error)

func (send retryRoundTripper) RoundTrip(r *http.Request) (*http.Response, error) { return send(r) }

func TestRetryNetworkFailureClassification(t *testing.T) {
	for _, tc := range []struct {
		name  string
		cause error
		op    string
		want  int32
	}{
		{"dial before dispatch", &net.OpError{Op: "dial", Err: errors.New("connection refused")}, "working_memory.append", 3},
		{"read on write", &net.OpError{Op: "read", Err: errors.New("reset")}, "memory.set", 3},
		{"read on non-idempotent", &net.OpError{Op: "read", Err: errors.New("reset")}, "working_memory.append", 1},
		{"read-only cutoff", io.ErrUnexpectedEOF, "memory.get", 1},
		{"write cutoff", io.ErrUnexpectedEOF, "memory.set", 3},
		{"request refused locally", errors.New("bad request"), "memory.set", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			httpClient := &http.Client{Transport: retryRoundTripper(func(*http.Request) (*http.Response, error) {
				calls.Add(1)
				return nil, tc.cause
			})}
			c := New(Config{HTTPClient: httpClient, Retry: fastRetry()})
			var out any
			err := c.call(context.Background(), tc.op, struct{}{}, &out)
			var e *Error
			if !errors.As(err, &e) || !errors.Is(err, tc.cause) || calls.Load() != tc.want {
				t.Fatalf("calls=%d want=%d error=%v", calls.Load(), tc.want, err)
			}
		})
	}
}

func TestRetryTimeoutOnlyReplaysWrites(t *testing.T) {
	for _, op := range []string{"memory.set", "memory.get", "knowledge.ingest"} {
		t.Run(op, func(t *testing.T) {
			var calls atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				if calls.Add(1) == 1 {
					<-r.Context().Done()
					return
				}
				_, _ = io.WriteString(w, `{}`)
			}))
			defer srv.Close()
			c := New(Config{BaseURL: srv.URL, Retry: fastRetry(), HTTPClient: &http.Client{Timeout: 50 * time.Millisecond}})
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			var out any
			err := c.call(ctx, op, struct{}{}, &out)
			if op == "memory.set" {
				if err != nil || calls.Load() != 2 {
					t.Fatalf("write timeout: calls=%d error=%v", calls.Load(), err)
				}
			} else if err == nil || calls.Load() != 1 {
				t.Fatalf("ambiguous timeout repeated: calls=%d error=%v", calls.Load(), err)
			}
		})
	}
}

func TestRetryDefaultAttemptsAndInvalidPolicy(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		w.WriteHeader(503)
		_, _ = io.WriteString(w, `{"detail":{"code":"BACKEND_UNAVAILABLE"}}`)
	}))
	defer srv.Close()
	_, err := New(Config{BaseURL: srv.URL}).Set(context.Background(), "k", "v", nil)
	if err == nil || calls.Load() != 3 {
		t.Fatalf("default attempts=%d err=%v", calls.Load(), err)
	}
	p := DefaultRetryPolicy()
	p.MaxAttempts = 0
	_, err = New(Config{BaseURL: srv.URL, Retry: &p}).Set(context.Background(), "k", "v", nil)
	if err == nil || calls.Load() != 3 {
		t.Fatalf("invalid policy dispatched: %d %v", calls.Load(), err)
	}
	for _, body := range []string{"null", "[]", `"text"`} {
		t.Run(body, func(t *testing.T) {
			var n atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				n.Add(1)
				_, _ = io.WriteString(w, body)
			}))
			defer srv.Close()
			_, err := New(Config{BaseURL: srv.URL, Retry: fastRetry()}).Set(context.Background(), "k", "v", nil)
			var e *Error
			if !errors.As(err, &e) || e.Code != CodeInvalidResponse || n.Load() != 1 {
				t.Fatalf("invalid object: calls=%d error=%v", n.Load(), err)
			}
		})
	}
}

func TestRetryPolicyControlsReusedConnection(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if calls.Add(1) == 2 {
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			_ = conn.Close()
			return
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	transport := http.DefaultTransport.(*http.Transport).Clone()
	defer transport.CloseIdleConnections()
	p := DefaultRetryPolicy()
	p.MaxAttempts = 1
	c := New(Config{BaseURL: srv.URL, Retry: &p, HTTPClient: &http.Client{Transport: transport}})
	if _, err := c.Set(context.Background(), "warm", "v", nil); err != nil {
		t.Fatal(err)
	}
	_, err := c.Set(context.Background(), "lost", "v", nil)
	if err == nil || calls.Load() != 2 {
		t.Fatalf("MaxAttempts=1 was bypassed: calls=%d error=%v", calls.Load(), err)
	}
}
