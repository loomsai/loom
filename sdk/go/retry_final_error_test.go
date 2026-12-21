package loom

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

func truncatedRefusal(w http.ResponseWriter, status int, body string) {
	w.Header().Set("Content-Length", fmt.Sprint(len(body)+100))
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

func finalErrorCall(c *Client, ctx context.Context, op string) error {
	switch op {
	case "memory.get":
		_, err := c.Memory.Get(ctx, "key")
		return err
	case "working_memory.append":
		_, err := c.WorkingMemory.Append(ctx, "addition")
		return err
	default:
		_, err := c.Set(ctx, "key", "value", nil)
		return err
	}
}

func TestFinalAmbiguousWriteRequiresCallerOwnedKey(t *testing.T) {
	for _, boundary := range []string{"attempts", "one-attempt", "budget", "never"} {
		for _, supplied := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/supplied=%v", boundary, supplied), func(t *testing.T) {
				var mu sync.Mutex
				calls, commits := 0, 0
				seen := map[string]bool{}
				var headers []http.Header
				var bodies []string
				p := fastRetry()
				wantCalls := p.MaxAttempts
				switch boundary {
				case "one-attempt":
					p.MaxAttempts = 1
					wantCalls = 1
				case "budget":
					p.TotalBackoffBudget = 0
					wantCalls = 1
				case "never":
					p.RetryTimeouts = RetryTimeoutNever
					wantCalls = 1
				}
				srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					body, _ := io.ReadAll(r.Body)
					mu.Lock()
					defer mu.Unlock()
					calls++
					headers = append(headers, r.Header.Clone())
					bodies = append(bodies, string(body))
					key := r.Header.Get("Idempotency-Key")
					if !seen[key] {
						seen[key] = true
						commits++
					}
					if calls <= wantCalls {
						truncatedRefusal(w, 200, `{"memory_id":`)
						return
					}
					_, _ = io.WriteString(w, `{"memory_id":"one","version":1}`)
				}))
				defer srv.Close()
				c := New(Config{BaseURL: srv.URL, Retry: p})
				ctx := context.Background()
				if supplied {
					ctx = WithIdempotencyKey(ctx, "caller-owned-key")
				}
				err := finalErrorCall(c, ctx, "memory.set")
				var e *Error
				if !errors.As(err, &e) || e.Code != "NETWORK" || !errors.Is(err, io.ErrUnexpectedEOF) ||
					e.Retryable != supplied {
					t.Fatalf("final error: %+v", err)
				}
				// An outer retry loop must not turn the committed write into a new one.
				if e.Retryable {
					if err := finalErrorCall(c, ctx, "memory.set"); err != nil {
						t.Fatal(err)
					}
				}
				mu.Lock()
				defer mu.Unlock()
				if supplied {
					wantCalls++
				}
				if calls != wantCalls || commits != 1 {
					t.Fatalf("calls=%d want=%d commits=%d", calls, wantCalls, commits)
				}
				for i, header := range headers {
					for _, name := range []string{"Idempotency-Key", "X-Request-Id"} {
						if header.Get(name) == "" {
							t.Fatal("missing", name)
						}
						if name == "Idempotency-Key" || i < wantCalls-1 || !supplied {
							if header.Get(name) != headers[0].Get(name) {
								t.Fatal("changed", name)
							}
						}
					}
					if bodies[i] != bodies[0] {
						t.Fatal("changed body")
					}
				}
			})
		}
	}
}

func TestTruncatedRefusalKeepsStatusPolicy(t *testing.T) {
	cases := []struct {
		op        string
		status    int
		body      string
		truncated bool
		statuses  []int
		mode      TimeoutRetryMode
		wantCalls int
		wantRetry bool
		wantCode  string
	}{
		{"memory.get", 503, "", true, nil, RetryTimeoutReplayable, 3, true, ""},
		{"memory.get", 503, "", false, nil, RetryTimeoutReplayable, 3, true, ""},
		{"memory.get", 503, "", true, []int{}, RetryTimeoutAlways, 1, true, ""},
		{"memory.get", 503, "", true, nil, RetryTimeoutNever, 3, true, ""},
		{"memory.set", 403, "", true, nil, RetryTimeoutAlways, 1, false, ""},
		{"memory.set", 403, "", false, nil, RetryTimeoutReplayable, 1, false, ""},
		{"memory.set", 409, "", true, nil, RetryTimeoutReplayable, 1, false, ""},
		{"memory.set", 409, "", true, []int{409}, RetryTimeoutNever, 3, false, ""},
		{"memory.set", 503, "", true, nil, RetryTimeoutNever, 3, true, ""},
		{"working_memory.append", 503, "", true, nil, RetryTimeoutAlways, 1, false, ""},
		{"working_memory.append", 503, `{"detail":{"code":"AUTH_UNAVAILABLE","retryable":true}}`, true, nil, RetryTimeoutNever, 3, true, "AUTH_UNAVAILABLE"},
		{"memory.set", 503, `{"detail":{"code":"SCHEMA_PENDING"}}`, true, nil, RetryTimeoutAlways, 1, false, "SCHEMA_PENDING"},
		{"memory.set", 503, `{"detail":{"category":"configuration","retryable":false}}`, true, nil, RetryTimeoutAlways, 1, false, ""},
		{"memory.set", 429, `{"detail":{"code":"RATE_LIMITED","retryable":true}}`, true, nil, RetryTimeoutNever, 1, true, "RATE_LIMITED"},
	}
	for i, tc := range cases {
		t.Run(fmt.Sprintf("%d/%s/%d", i, tc.op, tc.status), func(t *testing.T) {
			var mu sync.Mutex
			calls := 0
			body := tc.body
			if body == "" {
				body = `{"detail":{"message":"refusal"}}`
			}
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				calls++
				mu.Unlock()
				w.Header().Set("X-Request-Id", "server-refusal")
				w.Header().Set("Retry-After", "0.001")
				if tc.truncated {
					truncatedRefusal(w, tc.status, body)
				} else {
					w.WriteHeader(tc.status)
					_, _ = io.WriteString(w, body)
				}
			}))
			defer srv.Close()
			p := fastRetry()
			p.RetryStatuses, p.RetryTimeouts, p.RateLimitMaxWait = tc.statuses, tc.mode, 0
			ctx := WithIdempotencyKey(context.Background(), "refusal-key")
			err := finalErrorCall(New(Config{BaseURL: srv.URL, Retry: p}), ctx, tc.op)
			var e *Error
			if !errors.As(err, &e) || e.Status != tc.status || e.Retryable != tc.wantRetry ||
				e.RequestID != "server-refusal" || e.RetryAfter != time.Millisecond || e.Code != tc.wantCode {
				t.Fatalf("final error: %+v", err)
			}
			mu.Lock()
			defer mu.Unlock()
			if calls != tc.wantCalls || tc.truncated && !errors.Is(err, io.ErrUnexpectedEOF) {
				t.Fatalf("calls=%d want=%d cause=%v", calls, tc.wantCalls, err)
			}
		})
	}
}

type finalReadError struct{}

func (finalReadError) Read([]byte) (int, error) { return 0, io.ErrUnexpectedEOF }

func TestEarlierAmbiguousAttemptControlsFinalRetryability(t *testing.T) {
	for _, first := range []int{200, 503} {
		for _, last := range []string{"dial", "429", "503"} {
			for _, supplied := range []bool{false, true} {
				t.Run(fmt.Sprintf("%d/%s/supplied=%v", first, last, supplied), func(t *testing.T) {
					calls := 0
					p := fastRetry()
					p.MaxAttempts, p.RateLimitMaxWait = 2, 0
					tr := retryRoundTripper(func(r *http.Request) (*http.Response, error) {
						calls++
						status := first
						body := `{"detail":{"retryable":true}}`
						var reader io.Reader = io.MultiReader(strings.NewReader(body), finalReadError{})
						if calls > 1 {
							if last == "dial" {
								return nil, &net.OpError{Op: "dial", Err: errors.New("connection refused")}
							}
							if last == "429" {
								status = 429
							} else {
								status = 503
							}
							reader = strings.NewReader(body)
						}
						return &http.Response{StatusCode: status, Header: make(http.Header), Body: io.NopCloser(reader)}, nil
					})
					ctx := context.Background()
					if supplied {
						ctx = WithIdempotencyKey(ctx, "mixed-attempt-key")
					}
					err := finalErrorCall(New(Config{HTTPClient: &http.Client{Transport: tr}, Retry: p}), ctx, "memory.set")
					var e *Error
					if !errors.As(err, &e) || e.Retryable != supplied || calls != 2 {
						t.Fatalf("calls=%d error=%+v", calls, err)
					}
				})
			}
		}
	}
}

func TestUnsentWriteRemainsRetryableWithoutCallerKey(t *testing.T) {
	for _, kind := range []string{"dial", "429", "AUTH_UNAVAILABLE"} {
		t.Run(kind, func(t *testing.T) {
			p := fastRetry()
			p.MaxAttempts, p.RateLimitMaxWait = 1, 0
			tr := retryRoundTripper(func(r *http.Request) (*http.Response, error) {
				if kind == "dial" {
					return nil, &net.OpError{Op: "dial", Err: errors.New("connection refused")}
				}
				status := 503
				if kind == "429" {
					status = 429
				}
				return &http.Response{StatusCode: status, Header: make(http.Header),
					Body: io.NopCloser(strings.NewReader(fmt.Sprintf(`{"detail":{"code":%q,"retryable":true}}`, kind)))}, nil
			})
			err := finalErrorCall(New(Config{HTTPClient: &http.Client{Transport: tr}, Retry: p}), context.Background(), "memory.set")
			var e *Error
			if !errors.As(err, &e) || !e.Retryable {
				t.Fatalf("unsent write: %+v", err)
			}
		})
	}
}

// An idempotent operation the server keeps no replay of (`replays: false`) runs again on any
// resend, so its final error keeps the server's Retryable even with a generated key. A write
// the server replays does not: another call would carry another key.
func TestNoReplayOperationKeepsServerRetryable(t *testing.T) {
	for _, op := range []string{"knowledge.source.push_status", "knowledge.source.worker_assign_preview"} {
		if p := operationPolicies[op]; !p.resendable() || p.deduplicated() {
			t.Fatalf("%s policy: %+v", op, p)
		}
	}
	if p := operationPolicies["memory.set"]; !p.deduplicated() {
		t.Fatalf("memory.set policy: %+v", p)
	}
	for _, op := range []string{"knowledge.source.push_status", "memory.set"} {
		t.Run(op, func(t *testing.T) {
			var mu sync.Mutex
			calls := 0
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				calls++
				mu.Unlock()
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(503)
				_, _ = io.WriteString(w, `{"detail":{"code":"OVERLOADED","category":"capacity","retryable":true}}`)
			}))
			defer srv.Close()
			p := fastRetry()
			c := New(Config{BaseURL: srv.URL, Org: "o", Namespace: "docs", Retry: p})
			var err error
			if op == "memory.set" {
				err = finalErrorCall(c, context.Background(), op)
			} else {
				_, err = c.Knowledge.SourcePushStatus(context.Background(), "source")
			}
			var e *Error
			if !errors.As(err, &e) || e.Status != 503 || e.Code != "OVERLOADED" {
				t.Fatalf("final error: %+v", err)
			}
			if want := op != "memory.set"; e.Retryable != want {
				t.Fatalf("Retryable=%v, want %v", e.Retryable, want)
			}
			mu.Lock()
			defer mu.Unlock()
			if calls != p.MaxAttempts {
				t.Fatalf("calls=%d want=%d", calls, p.MaxAttempts)
			}
		})
	}
}
