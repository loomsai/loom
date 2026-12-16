package loom

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type legacyStandardTransport struct{ *http.Transport }

func TestLegacyTransportDoesNotReplayConsumedWrite(t *testing.T) {
	for _, legacy := range []bool{false, true} {
		for _, op := range []string{"memory.set", "working_memory.append", "memory.set-retry"} {
			name := "standard/"
			if legacy {
				name = "legacy/"
			}
			t.Run(name+op, func(t *testing.T) {
				var mu sync.Mutex
				var bodies []string
				var headers []http.Header
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					body, err := io.ReadAll(r.Body)
					if err != nil {
						t.Error(err)
						return
					}
					mu.Lock()
					bodies = append(bodies, string(body))
					headers = append(headers, r.Header.Clone())
					n := len(bodies)
					mu.Unlock()
					if n == 2 {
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
				defer server.Close()
				tr := http.DefaultTransport.(*http.Transport).Clone()
				tr.Proxy = nil
				defer tr.CloseIdleConnections()
				var transport http.RoundTripper = tr
				if legacy {
					transport = &legacyStandardTransport{tr}
				}
				p := fastRetry()
				p.MaxAttempts, p.RateLimitMaxWait = 1, 0
				p.RetryTimeouts = RetryTimeoutNever
				if op == "memory.set-retry" {
					p.MaxAttempts, p.RetryTimeouts = 2, RetryTimeoutReplayable
				}
				c := New(Config{BaseURL: server.URL, HTTPClient: &http.Client{Transport: transport}, Retry: p})
				ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
				defer cancel()
				if _, err := c.Set(ctx, "warm", "v", nil); err != nil {
					t.Fatal(err)
				}
				ctx, capture := WithResponseMetadata(ctx)
				var err error
				if op != "working_memory.append" {
					_, err = c.Set(ctx, "k", "once", nil)
				} else {
					_, err = c.WorkingMemory.Append(WithIdempotencyKey(ctx, "caller-append-key"), "once")
				}
				var e *Error
				want := 2
				if op == "memory.set-retry" {
					want = 3
					if err != nil || capture.Snapshot() == nil || capture.Snapshot().Attempts != 2 {
						t.Errorf("SDK recovery: error=%v metadata=%+v", err, capture.Snapshot())
					}
				} else if !errors.As(err, &e) || e.Retryable || capture.Snapshot() != nil {
					t.Errorf("consumed write: error=%v metadata=%+v", err, capture.Snapshot())
				}
				mu.Lock()
				defer mu.Unlock()
				if len(bodies) != want {
					t.Fatalf("received %d requests, want %d; bodies=%v", len(bodies), want, bodies)
				}
				if headers[1].Get("Idempotency-Key") == "" || headers[1].Get("X-Loom-Retry-Count") != "0" {
					t.Fatalf("write identity missing: %v", headers[1])
				}
				if want == 3 && (bodies[1] != bodies[2] ||
					headers[1].Get("Idempotency-Key") != headers[2].Get("Idempotency-Key") ||
					headers[1].Get("X-Request-Id") != headers[2].Get("X-Request-Id") ||
					headers[2].Get("X-Loom-Retry-Count") != "1") {
					t.Fatalf("SDK recovery changed identity or bypassed attempt count: %v", headers)
				}
			})
		}
	}
}

type legacyPendingRequest struct {
	req   *http.Request
	done  chan struct{}
	reply *atomic.Bool
}

type legacyBlockingTransport struct {
	started chan legacyPendingRequest
	headers bool
	mu      sync.Mutex
	pending map[*http.Request]chan struct{}
	cancels atomic.Int32
}

func (l *legacyBlockingTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	_ = req.Body.Close()
	done := make(chan struct{})
	l.mu.Lock()
	l.pending[req] = done
	l.mu.Unlock()
	reply := &atomic.Bool{}
	l.started <- legacyPendingRequest{req: req, done: done, reply: reply}
	body := &legacyBlockingBody{done: done, reply: reply, cleanup: func() {
		l.mu.Lock()
		delete(l.pending, req)
		l.mu.Unlock()
	}}
	if !l.headers {
		_, err := body.Read(nil)
		_ = body.Close()
		return nil, err
	}
	return &http.Response{StatusCode: 200, Header: make(http.Header), Body: body, Request: req}, nil
}

func (l *legacyBlockingTransport) CancelRequest(req *http.Request) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if done, ok := l.pending[req]; ok {
		l.cancels.Add(1)
		close(done)
		delete(l.pending, req)
	}
}

type legacyBlockingBody struct {
	done    <-chan struct{}
	cleanup func()
	reply   *atomic.Bool
	reader  io.Reader
}

func (b *legacyBlockingBody) Read(p []byte) (int, error) {
	select {
	case <-b.done:
		if b.reply.Load() {
			if b.reader == nil {
				b.reader = strings.NewReader(`{}`)
			}
			return b.reader.Read(p)
		}
		return 0, errors.New("legacy transport canceled")
	case <-time.After(3 * time.Second):
		return 0, errors.New("test watchdog")
	}
}

func TestLegacyCancellationIsolatesCopiedClientCalls(t *testing.T) {
	base := &legacyBlockingTransport{started: make(chan legacyPendingRequest, 2),
		headers: true, pending: make(map[*http.Request]chan struct{})}
	client := New(Config{HTTPClient: &http.Client{Transport: base}})
	copied := *client
	ctxA, cancelA := context.WithCancel(context.Background())
	ctxB, cancelB := context.WithCancel(context.Background())
	defer cancelA()
	defer cancelB()
	resultA, resultB := make(chan error, 1), make(chan error, 1)
	go func() {
		_, err := client.Set(ctxA, "a", "v", nil)
		resultA <- err
	}()
	select {
	case <-base.started:
	case <-time.After(3 * time.Second):
		t.Fatal("first call did not reach transport")
	}
	go func() {
		_, err := copied.Set(ctxB, "b", "v", nil)
		resultB <- err
	}()
	var b legacyPendingRequest
	select {
	case b = <-base.started:
	case <-time.After(3 * time.Second):
		t.Fatal("second call did not reach transport")
	}
	cancelA()
	if err := <-resultA; !errors.Is(err, context.Canceled) {
		t.Fatalf("first cancellation: %v", err)
	}
	select {
	case err := <-resultB:
		t.Fatalf("unrelated call stopped: %v", err)
	default:
	}
	base.mu.Lock()
	delete(base.pending, b.req)
	b.reply.Store(true)
	close(b.done)
	base.mu.Unlock()
	if err := <-resultB; err != nil {
		t.Fatalf("unrelated call failed: %v", err)
	}
	cancelB()
	if base.cancels.Load() != 1 {
		t.Fatalf("completed request canceled: %d", base.cancels.Load())
	}
}

func (b *legacyBlockingBody) Close() error {
	b.cleanup()
	return nil
}

func TestLegacyCancellationCoversResponseBody(t *testing.T) {
	for _, headers := range []bool{false, true} {
		for _, mode := range []string{"client-timeout", "context-cancel", "context-deadline"} {
			stage := "before-headers/"
			if headers {
				stage = "response-body/"
			}
			t.Run(stage+mode, func(t *testing.T) {
				base := &legacyBlockingTransport{started: make(chan legacyPendingRequest, 1),
					headers: headers, pending: make(map[*http.Request]chan struct{})}
				h := &http.Client{Transport: base}
				ctx, cancel := context.WithCancel(context.Background())
				if mode == "client-timeout" {
					h.Timeout = 50 * time.Millisecond
				} else if mode == "context-deadline" {
					cancel()
					ctx, cancel = context.WithTimeout(context.Background(), 50*time.Millisecond)
					h.Timeout = time.Second
				}
				defer cancel()
				p := fastRetry()
				p.MaxAttempts, p.RateLimitMaxWait = 1, 0
				ctx, capture := WithResponseMetadata(ctx)
				finished := make(chan error, 1)
				go func() {
					_, err := New(Config{HTTPClient: h, Retry: p}).Set(ctx, "k", "v", nil)
					finished <- err
				}()
				select {
				case <-base.started:
				case <-time.After(3 * time.Second):
					t.Fatal("transport did not register request")
				}
				if mode == "context-cancel" {
					cancel()
				}
				err := <-finished
				var timeout net.Error
				switch mode {
				case "context-cancel":
					if !errors.Is(err, context.Canceled) {
						t.Errorf("context cancellation lost: %v", err)
					}
				case "context-deadline":
					if !errors.Is(err, context.DeadlineExceeded) {
						t.Errorf("context deadline lost: %v", err)
					}
				default:
					if !errors.As(err, &timeout) || !timeout.Timeout() {
						t.Errorf("client timeout lost: %v", err)
					}
				}
				if base.cancels.Load() != 1 || capture.Snapshot() != nil {
					t.Fatalf("cancels=%d metadata=%+v error=%v", base.cancels.Load(), capture.Snapshot(), err)
				}
				base.mu.Lock()
				defer base.mu.Unlock()
				if len(base.pending) != 0 {
					t.Fatalf("pending requests after cancellation: %d", len(base.pending))
				}
			})
		}
	}
}

func TestConsumedWriteContextErrorsKeepContextIdentity(t *testing.T) {
	for _, deadline := range []bool{false, true} {
		name := "cancel"
		if deadline {
			name = "deadline"
		}
		t.Run(name, func(t *testing.T) {
			consumed := make(chan struct{})
			var key string
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				key = r.Header.Get("Idempotency-Key")
				close(consumed)
				<-r.Context().Done()
			}))
			defer server.Close()
			tr := http.DefaultTransport.(*http.Transport).Clone()
			defer tr.CloseIdleConnections()
			client := New(Config{BaseURL: server.URL, HTTPClient: &http.Client{Transport: tr}})
			ctx, cancel := context.WithCancel(context.Background())
			if deadline {
				cancel()
				ctx, cancel = context.WithTimeout(context.Background(), 100*time.Millisecond)
			}
			defer cancel()
			ctx, capture := WithResponseMetadata(ctx)
			done := make(chan error, 1)
			go func() {
				_, err := client.Set(ctx, "k", "once", nil)
				done <- err
			}()
			select {
			case <-consumed:
			case <-time.After(3 * time.Second):
				cancel()
				t.Fatal("write never reached peer")
			}
			if !deadline {
				cancel()
			}
			err := <-done
			want := context.Canceled
			if deadline {
				want = context.DeadlineExceeded
			}
			var e *Error
			if !errors.Is(err, want) || errors.As(err, &e) || key == "" || capture.Snapshot() != nil {
				t.Fatalf("context identity: error=%v key=%q metadata=%+v", err, key, capture.Snapshot())
			}
		})
	}
}
