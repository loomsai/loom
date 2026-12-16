package loom

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestSingleOrdinaryAttemptStillWaitsForRateLimit(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) == 1 {
			w.Header().Set("Retry-After", "0.001")
			w.WriteHeader(429)
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	p := fastRetry()
	p.MaxAttempts = 1
	_, err := New(Config{BaseURL: srv.URL, Retry: p}).Get(context.Background(), "k")
	if err != nil || calls.Load() != 2 {
		t.Fatalf("429 must have a separate budget: calls=%d error=%v", calls.Load(), err)
	}
}

func TestRetryPolicyOverridesAreCopiedAndConcurrent(t *testing.T) {
	var mu sync.Mutex
	counts := map[string]int{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := r.Header.Get("Idempotency-Key")
		mu.Lock()
		counts[key]++
		mu.Unlock()
		w.WriteHeader(503)
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	defaults := fastRetry()
	defaults.RetryStatuses = []int{503}
	client := New(Config{BaseURL: srv.URL, Retry: defaults})
	defaults.RetryStatuses[0] = 409
	var wg sync.WaitGroup
	for i := 1; i <= 16; i++ {
		p := *fastRetry()
		p.MaxAttempts = i%3 + 1
		p.RetryStatuses = []int{503}
		ctx := WithIdempotencyKey(context.Background(), strconv.Itoa(i))
		ctx = WithRetryPolicy(ctx, p)
		p.RetryStatuses[0] = 409
		p.MaxAttempts = 1
		wg.Add(1)
		go func(ctx context.Context) {
			defer wg.Done()
			_, _ = client.Set(context.WithValue(ctx, struct{}{}, true), "k", "v", nil)
		}(ctx)
	}
	wg.Wait()
	parent := WithIdempotencyKey(context.Background(), "parent")
	p := *fastRetry()
	p.MaxAttempts = 1
	_, _ = client.Set(WithRetryPolicy(parent, p), "k", "v", nil)
	_, _ = client.Set(parent, "k", "v", nil)
	if counts["parent"] != 4 {
		t.Fatalf("override changed default: %v", counts)
	}
	for i := 1; i <= 16; i++ {
		if counts[strconv.Itoa(i)] != i%3+1 {
			t.Fatalf("policies leaked or were mutated: %v", counts)
		}
	}
}

func TestCustomRetryStatusesKeepOperationGuards(t *testing.T) {
	for _, tc := range []struct {
		name, op, code string
		status         int
		statuses       []int
		want           int32
	}{
		{"selected", "memory.set", "", 409, []int{409}, 3},
		{"excluded", "memory.set", "", 503, []int{409}, 1},
		{"empty", "memory.set", "", 503, []int{}, 1},
		{"append", "working_memory.append", "", 409, []int{409}, 1},
		{"permanent", "memory.set", "TENANCY_REFUSED", 503, []int{503}, 1},
		{"configuration", "memory.set", "MODEL_NOT_CONFIGURED", 503, []int{503}, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.WriteHeader(tc.status)
				category := ""
				if tc.name == "configuration" {
					category = "configuration"
				}
				_, _ = io.WriteString(w, `{"detail":{"code":"`+tc.code+`","category":"`+category+`"}}`)
			}))
			defer srv.Close()
			p := *fastRetry()
			p.RetryStatuses = tc.statuses
			c := New(Config{BaseURL: srv.URL, Retry: &p})
			err := c.call(context.Background(), tc.op, map[string]any{}, &map[string]any{})
			if err == nil || calls.Load() != tc.want {
				t.Fatalf("calls=%d want=%d error=%v", calls.Load(), tc.want, err)
			}
		})
	}
}

func TestRetryAfterSwitchOnlyAffectsOrdinaryRetries(t *testing.T) {
	for _, respect := range []bool{true, false} {
		for _, status := range []int{503, 429} {
			t.Run(strconv.Itoa(status)+"/"+strconv.FormatBool(respect), func(t *testing.T) {
				var calls atomic.Int32
				srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if calls.Add(1) == 1 {
						w.Header().Set("Retry-After", "0.001")
						w.WriteHeader(status)
					}
					_, _ = io.WriteString(w, `{}`)
				}))
				defer srv.Close()
				p := *fastRetry()
				p.RespectRetryAfter = respect
				p.Backoff = time.Second
				p.BackoffMax = time.Second
				p.TotalBackoffBudget = 2 * time.Millisecond
				p.RateLimitMaxWait = 2 * time.Millisecond
				_, err := New(Config{BaseURL: srv.URL, Retry: &p}).Set(context.Background(), "k", "v", nil)
				want := int32(2)
				if status == 503 && !respect {
					want = 1
				}
				if calls.Load() != want || (err == nil) != (want == 2) {
					t.Fatalf("hint switch: calls=%d error=%v", calls.Load(), err)
				}
			})
		}
	}
}

func TestTimeoutRetryModes(t *testing.T) {
	for _, mode := range []TimeoutRetryMode{RetryTimeoutNever, RetryTimeoutReplayable, RetryTimeoutAlways} {
		for _, op := range []string{"memory.set", "memory.get", "working_memory.append", "knowledge.ingest"} {
			t.Run(string(mode)+"/"+op, func(t *testing.T) {
				var calls atomic.Int32
				srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if calls.Add(1) == 1 {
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
				p := *fastRetry()
				p.RetryTimeouts = mode
				c := New(Config{BaseURL: srv.URL, Retry: &p})
				err := c.call(context.Background(), op, map[string]any{}, &map[string]any{})
				retry := mode == RetryTimeoutAlways || mode == RetryTimeoutReplayable && op == "memory.set"
				want := int32(1)
				if retry {
					want = 2
				}
				if calls.Load() != want || (err == nil) != retry {
					t.Fatalf("mode=%s calls=%d error=%v", mode, calls.Load(), err)
				}
			})
		}
	}
}

func TestRateLimitDoesNotResetOrdinaryBudgets(t *testing.T) {
	for _, budget := range []time.Duration{time.Second, time.Millisecond} {
		t.Run(budget.String(), func(t *testing.T) {
			var calls atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				n := calls.Add(1)
				w.Header().Set("Retry-After", "0.001")
				if n%2 == 0 {
					w.WriteHeader(429)
				} else {
					w.WriteHeader(503)
				}
				_, _ = io.WriteString(w, `{}`)
			}))
			defer srv.Close()
			p := *fastRetry()
			p.TotalBackoffBudget = budget
			_, err := New(Config{BaseURL: srv.URL, Retry: &p}).Set(context.Background(), "k", "v", nil)
			want := int32(5)
			if budget == time.Millisecond {
				want = 3
			}
			if err == nil || calls.Load() != want {
				t.Fatalf("ordinary budget reset: calls=%d want=%d error=%v", calls.Load(), want, err)
			}
		})
	}
}

func TestInvalidCallRetryPolicySendsNothing(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL})
	for _, change := range []func(*RetryPolicy){
		func(p *RetryPolicy) { p.MaxAttempts = 0 },
		func(p *RetryPolicy) { p.RetryStatuses = []int{600} },
		func(p *RetryPolicy) { p.RetryTimeouts = "unknown" },
	} {
		p := DefaultRetryPolicy()
		change(&p)
		_, err := client.Get(WithRetryPolicy(context.Background(), p), "k")
		if err == nil {
			t.Fatal("invalid override accepted")
		}
	}
	if calls.Load() != 0 {
		t.Fatal("invalid override reached HTTP")
	}
	p := *fastRetry()
	p.MaxAttempts = 1
	p.RateLimitMaxWait = 0
	p.RetryStatuses = []int{429}
	rateServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Retry-After", "0.001")
		w.WriteHeader(429)
		_, _ = io.WriteString(w, `{}`)
	}))
	defer rateServer.Close()
	_, err := New(Config{BaseURL: rateServer.URL}).Get(WithRetryPolicy(context.Background(), p), "k")
	var e *Error
	if !errors.As(err, &e) || e.Status != 429 || calls.Load() != 1 {
		t.Fatalf("both budgets disabled: calls=%d error=%v", calls.Load(), err)
	}
}

func TestCallerKeyPreservesInternalTabs(t *testing.T) {
	const key = "order \t\t123:write"
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if got := r.Header.Get("Idempotency-Key"); got != key {
			t.Errorf("key changed: %q", got)
		}
		if calls.Add(1) == 1 {
			w.WriteHeader(503)
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	ctx := WithIdempotencyKey(context.Background(), key)
	_, err := New(Config{BaseURL: srv.URL, Retry: fastRetry()}).Set(ctx, "k", "v", nil)
	if err != nil || calls.Load() != 2 {
		t.Fatalf("tab key retry: calls=%d error=%v", calls.Load(), err)
	}
}
