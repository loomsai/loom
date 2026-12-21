package loom

import (
	"bytes"
	"compress/flate"
	"compress/gzip"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"sync"
	"testing"
	"time"
)

func corruptGzip(t *testing.T, kind string) []byte {
	t.Helper()
	var buf bytes.Buffer
	writer := gzip.NewWriter(&buf)
	if _, err := writer.Write([]byte(`{"memory_id":"one","version":1}`)); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	raw := bytes.Clone(buf.Bytes())
	switch kind {
	case "header":
		raw[0] = 0
	case "checksum":
		raw[len(raw)-8] ^= 1
	case "stream":
		raw[10] = 7 // Final DEFLATE block with the reserved block type.
	case "truncated":
		raw = raw[:len(raw)-5]
	default:
		t.Fatalf("unknown corruption: %s", kind)
	}
	return raw
}

func TestDamagedGzipRespectsReplayPolicy(t *testing.T) {
	for _, kind := range []string{"header", "checksum", "stream", "truncated"} {
		for _, op := range []string{"memory.set", "memory.get", "working_memory.append"} {
			for _, mode := range []TimeoutRetryMode{RetryTimeoutReplayable, RetryTimeoutNever, RetryTimeoutAlways} {
				t.Run(kind+"/"+op+"/"+string(mode), func(t *testing.T) {
					raw := corruptGzip(t, kind)
					var mu sync.Mutex
					var headers []http.Header
					var bodies [][]byte
					srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						body, _ := io.ReadAll(r.Body)
						mu.Lock()
						headers = append(headers, r.Header.Clone())
						bodies = append(bodies, body)
						n := len(headers)
						mu.Unlock()
						if n == 1 {
							w.Header().Set("Content-Encoding", "gzip")
							_, _ = w.Write(raw)
							return
						}
						_, _ = io.WriteString(w, `{"memory_id":"one","version":1}`)
					}))
					defer srv.Close()
					p := fastRetry()
					p.RetryTimeouts = mode
					client := New(Config{BaseURL: srv.URL, Retry: p})
					ctx := WithRequestID(context.Background(), "gzip-recovery")
					ctx = WithIdempotencyKey(ctx, "gzip-fixed-key")
					ctx, capture := WithResponseMetadata(ctx)
					var out map[string]any
					err := client.call(ctx, op, map[string]any{"memory_key": "k", "value": "v"}, &out)
					wantRetry := mode == RetryTimeoutAlways || mode == RetryTimeoutReplayable && op == "memory.set"
					mu.Lock()
					defer mu.Unlock()
					if wantRetry {
						if err != nil || len(headers) != 2 || out["memory_id"] != "one" ||
							capture.Snapshot() == nil || capture.Snapshot().Attempts != 2 {
							t.Fatalf("damaged gzip did not recover: calls=%d out=%v error=%v", len(headers), out, err)
						}
						if !bytes.Equal(bodies[0], bodies[1]) {
							t.Fatal("retry changed body")
						}
						for _, name := range []string{"Idempotency-Key", "X-Request-Id"} {
							if headers[0].Get(name) == "" || headers[0].Get(name) != headers[1].Get(name) {
								t.Fatalf("retry changed %s", name)
							}
						}
						if headers[1].Get("X-Loom-Retry-Count") != "1" {
							t.Fatal("retry count was not incremented")
						}
					} else {
						var failure *Error
						wantRetryable := op == "memory.set"
						if !errors.As(err, &failure) || failure.Code != "NETWORK" || failure.Retryable != wantRetryable ||
							len(headers) != 1 || capture.Snapshot() != nil {
							t.Fatalf("unsafe retry: calls=%d error=%+v", len(headers), err)
						}
					}
				})
			}
		}
	}
}

func TestDamagedGzipRetriesRemainBounded(t *testing.T) {
	for _, boundary := range []string{"attempts", "budget", "cancel"} {
		t.Run(boundary, func(t *testing.T) {
			raw := corruptGzip(t, "checksum")
			var mu sync.Mutex
			calls := 0
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				calls++
				mu.Unlock()
				w.Header().Set("Content-Encoding", "gzip")
				_, _ = w.Write(raw)
			}))
			defer srv.Close()
			p := fastRetry()
			ctx := context.Background()
			want := 3
			switch boundary {
			case "budget":
				p.TotalBackoffBudget = 0
				want = 1
			case "cancel":
				p.Backoff = time.Second
				p.BackoffMax = time.Second
				var cancel context.CancelFunc
				ctx, cancel = context.WithTimeout(ctx, 50*time.Millisecond)
				defer cancel()
				want = 1
			}
			_, err := New(Config{BaseURL: srv.URL, Retry: p}).Set(ctx, "k", "v", nil)
			mu.Lock()
			defer mu.Unlock()
			if err == nil || calls != want {
				t.Fatalf("boundary %s: calls=%d want=%d error=%v", boundary, calls, want, err)
			}
			if boundary == "cancel" && !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("lost cancellation: %v", err)
			}
		})
	}
}

func TestGzipErrorClassificationUsesTypedErrors(t *testing.T) {
	for _, err := range []error{gzip.ErrHeader, gzip.ErrChecksum, flate.CorruptInputError(11),
		fmt.Errorf("wrapped: %w", gzip.ErrChecksum)} {
		if !ambiguousNetwork(err) {
			t.Fatalf("missing decoding error: %v", err)
		}
	}
	for _, err := range []error{errors.New("gzip: invalid header"), flate.InternalError("bug"),
		errors.New("malformed HTTP response")} {
		if ambiguousNetwork(err) {
			t.Fatalf("unrelated error allowed: %v", err)
		}
	}
}

func TestBodyWriteCutShortIsAmbiguous(t *testing.T) {
	// The transport's error when the server closes or resets while the body is copied in:
	// over plain HTTP through TCPConn.ReadFrom, whose write failure the unwrap classifies;
	// over TLS from tls.Conn once the connection is closed, with no OpError at all.
	readFrom := func(cause error) error {
		return &url.Error{Op: "Post", URL: "http://127.0.0.1/v1/memory.get", Err: &net.OpError{
			Op: "readfrom", Net: "tcp", Err: &net.OpError{Op: "write", Net: "tcp", Err: cause},
		}}
	}
	for _, cut := range []error{
		readFrom(errors.New("connection reset by peer")),
		readFrom(net.ErrClosed),
		&url.Error{Op: "Post", URL: "https://127.0.0.1/v1/memory.get", Err: net.ErrClosed},
	} {
		if !ambiguousNetwork(cut) {
			t.Fatalf("a body write cut short is not ambiguous: %v", cut)
		}
	}
	// The wrapper alone makes nothing ambiguous: what it wraps decides.
	if refused := (&net.OpError{Op: "readfrom", Net: "tcp", Err: errors.New("refused")}); ambiguousNetwork(refused) {
		t.Fatalf("a readfrom around a refusal is ambiguous: %v", refused)
	}
}

func TestRateLimitHintCapIndependentOfOrdinaryPolicy(t *testing.T) {
	for _, cap := range []time.Duration{0, time.Millisecond, 60 * time.Second, 120 * time.Second} {
		t.Run(cap.String(), func(t *testing.T) {
			p := *fastRetry()
			p.MaxRetryAfter = cap
			p.RateLimitMaxWait = 10 * time.Second
			for _, tc := range []struct {
				hint, want time.Duration
			}{{2 * time.Millisecond, 2 * time.Millisecond}, {60 * time.Second, 5 * time.Second},
				{61 * time.Second, time.Second}, {0, 0}} {
				got, allowed := p.rateDelay(0, &tc.hint)
				if got != tc.want || allowed != (tc.want > 0) {
					t.Fatalf("cap=%v hint=%v delay=%v allowed=%v", cap, tc.hint, got, allowed)
				}
			}
			hint := 2 * time.Millisecond
			ordinary, _ := p.delay(1, 0, &hint)
			want := time.Millisecond
			if hint <= cap {
				want = hint
			}
			if ordinary != want {
				t.Fatalf("ordinary cap lost: %v want=%v", ordinary, want)
			}
		})
	}
}

func TestRateLimitSmallHintRecoversBeforeDeadline(t *testing.T) {
	var mu sync.Mutex
	calls := 0
	var ids []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		calls++
		n := calls
		ids = append(ids, r.Header.Get("X-Request-Id"))
		mu.Unlock()
		if n == 1 {
			w.Header().Set("Retry-After", "0.002")
			w.WriteHeader(429)
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	p := fastRetry()
	p.MaxRetryAfter = time.Millisecond
	p.RateLimitMaxWait = time.Second
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	ctx, capture := WithResponseMetadata(ctx)
	if _, err := New(Config{BaseURL: srv.URL, Retry: p}).Get(ctx, "k"); err != nil {
		t.Fatalf("ordinary cap discarded 429 hint: %v", err)
	}
	mu.Lock()
	defer mu.Unlock()
	if calls != 2 || ids[0] != ids[1] || capture.Snapshot().Attempts != 2 {
		t.Fatalf("wrong recovery: calls=%d ids=%v metadata=%+v", calls, ids, capture.Snapshot())
	}
}

func TestPermanentErrorFallbackAndNamedFields(t *testing.T) {
	expected := map[string]Category{
		"ANALYSIS_UNAVAILABLE": CategoryConfiguration, "ASSISTANT_UNAVAILABLE": CategoryConfiguration,
		"CODED_WIDTH_MISMATCH": CategoryConfiguration, "GATEWAY_REQUIRED": CategoryConfiguration,
		"TENANCY_REFUSED": CategoryConfiguration, "MODEL_CALL_UNATTRIBUTED": CategoryInternal,
		"PUBLICATION_PENDING": CategoryDependency, "RETRY_BUDGET_EXHAUSTED": CategoryDependency,
		"MODEL_ENDPOINT_INSECURE": CategoryConfiguration, "EGRESS_REFUSED": CategoryConfiguration,
	}
	for code, category := range expected {
		for _, status := range []int{500, 503} {
			t.Run(code+"/"+strconv.Itoa(status), func(t *testing.T) {
				for _, tc := range []struct {
					fields        string
					wantCategory  Category
					wantRetryable bool
				}{
					{"", category, false},
					{`,"category":"input"`, CategoryInput, false},
					{`,"retryable":true`, category, true},
					{`,"category":"auth","retryable":true`, CategoryAuth, true},
					{`,"category":"invalid"`, category, false},
				} {
					body := []byte(fmt.Sprintf(`{"detail":{"code":%q%s}}`, code, tc.fields))
					err := errorFromResponse("memory.set", status, body, "id", "")
					if err.Category != tc.wantCategory || err.Retryable != tc.wantRetryable {
						t.Fatalf("wrong fallback for %s: %+v", tc.fields, err)
					}
					if fastRetry().retryStatus(err, operationPolicies["memory.set"]) {
						t.Fatal("permanent code was retried")
					}
				}
			})
		}
	}
	for _, code := range []string{"BACKEND_UNAVAILABLE", "FUTURE_CODE", ""} {
		err := errorFromResponse("memory.set", 503, []byte(fmt.Sprintf(`{"code":%q}`, code)), "id", "")
		if err.Category != CategoryDependency || !err.Retryable {
			t.Fatalf("status fallback changed: %+v", err)
		}
	}
}

func TestPermanentCodeReturnsNonRetryableWithoutResend(t *testing.T) {
	var mu sync.Mutex
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		calls++
		mu.Unlock()
		w.WriteHeader(503)
		_, _ = io.WriteString(w, `{"detail":{"code":"PUBLICATION_PENDING"}}`)
	}))
	defer srv.Close()
	_, err := New(Config{BaseURL: srv.URL, Retry: fastRetry()}).Set(context.Background(), "k", "v", nil)
	var failure *Error
	mu.Lock()
	defer mu.Unlock()
	if !errors.As(err, &failure) || failure.Retryable || failure.Category != CategoryDependency || calls != 1 {
		t.Fatalf("incorrect permanent refusal: calls=%d error=%+v", calls, err)
	}
}
