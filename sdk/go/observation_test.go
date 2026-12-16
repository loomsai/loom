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

	"github.com/google/uuid"
)

func rateHeaders(w http.ResponseWriter, limit, remaining, reset string) {
	w.Header().Set("X-RateLimit-Limit", limit)
	w.Header().Set("X-RateLimit-Remaining", remaining)
	w.Header().Set("X-RateLimit-Reset", reset)
}

func TestCallerRequestIDs(t *testing.T) {
	for _, id := range []string{"checkout-42._", "", " with-space", "a b", "a\nb", "中文", string(make([]byte, 65))} {
		t.Run(strconv.Quote(id), func(t *testing.T) {
			var seen string
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				seen = r.Header.Get("X-Request-Id")
				w.Header().Set("X-Request-Id", "server-echo")
				_, _ = io.WriteString(w, `{}`)
			}))
			defer srv.Close()
			ctx, capture := WithResponseMetadata(WithRequestID(context.Background(), id))
			_, err := New(Config{BaseURL: srv.URL}).Memory.Get(context.WithValue(ctx, struct{}{}, true), "k")
			if err != nil {
				t.Fatal(err)
			}
			if id == "checkout-42._" {
				if seen != id {
					t.Fatalf("ID changed: %q", seen)
				}
			} else if _, err := uuid.Parse(seen); err != nil {
				t.Fatalf("invalid ID did not fall back: %q", seen)
			}
			if capture.Snapshot().RequestID != "server-echo" {
				t.Fatal("missing response echo")
			}
		})
	}
}

func TestMetadataRetriesAndCopies(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		if r.Header.Get("X-Request-Id") != "caller-42" || r.Header.Get("X-Loom-Retry-Count") != strconv.Itoa(int(n)-1) {
			t.Error("retry changed request identity or count")
		}
		switch n {
		case 1:
			w.WriteHeader(503)
		case 2:
			w.Header().Set("Retry-After", "0.001")
			w.WriteHeader(429)
		default:
			rateHeaders(w, "100", "20", "5")
			w.Header().Set("X-Request-Id", "echo")
			w.Header().Set("X-Schema-Version", "17")
			w.Header().Set("Server-Timing", `db;dur=2, app;desc=handler; dur=12.5`)
			w.Header().Set("X-Loom-Hint", "refine query")
			w.Header().Set("X-Loom-Hint-Code", "REFINE")
		}
		_, _ = io.WriteString(w, `{"found":false}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL, Retry: fastRetry()})
	ctx, capture := WithResponseMetadata(WithRequestID(context.Background(), "caller-42"))
	if capture.Snapshot() != nil {
		t.Fatal("capture starts populated")
	}
	if _, err := client.Get(ctx, "k"); err != nil {
		t.Fatal(err)
	}
	meta := capture.Snapshot()
	if meta.Status != 200 || meta.RequestID != "echo" || meta.SchemaVersion != "17" ||
		meta.Attempts != 3 || meta.Hint != "refine query" || meta.HintCode != "REFINE" ||
		meta.ServerTimingMS == nil || *meta.ServerTimingMS != 12.5 ||
		meta.RateLimit == nil || *meta.RateLimit != (RateLimit{100, 20, 5}) {
		t.Fatalf("wrong metadata: %+v", meta)
	}
	meta.RateLimit.Limit = -1
	*meta.ServerTimingMS = -1
	client.RateLimit("memory.get").Remaining = -1
	if capture.Snapshot().RateLimit.Limit != 100 || *capture.Snapshot().ServerTimingMS != 12.5 ||
		client.RateLimit("memory.get").Remaining != 20 {
		t.Fatal("snapshot mutation leaked")
	}
}

func TestMetadataClearsOnFailures(t *testing.T) {
	var mode atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch mode.Load() {
		case 1:
			w.Header().Set("X-Request-Id", "failure")
			w.WriteHeader(400)
		case 2:
			_, _ = io.WriteString(w, `{"found":`)
			return
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL})
	ctx, capture := WithResponseMetadata(context.Background())
	for _, failure := range []int32{1, 2, 3, 4} {
		mode.Store(0)
		if _, err := client.Get(ctx, "k"); err != nil || capture.Snapshot() == nil {
			t.Fatalf("setup: %v", err)
		}
		mode.Store(failure)
		failedCtx := ctx
		switch failure {
		case 3:
			failedCtx = WithIdempotencyKey(ctx, "")
		case 4:
			var cancel context.CancelFunc
			failedCtx, cancel = context.WithCancel(ctx)
			cancel()
		}
		if _, err := client.Get(failedCtx, "k"); err == nil || capture.Snapshot() != nil {
			t.Fatalf("stale success after failure %d: %v %+v", failure, err, capture.Snapshot())
		}
	}
}

func TestMetadataClearsOnGeneratedNamespaceValidation(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL})
	ctx, capture := WithResponseMetadata(context.Background())
	for _, invalid := range []func() error{
		func() error { _, err := client.Namespace.Delete(ctx, ""); return err },
		func() error {
			_, err := client.ExtractionPolicy.Get(ctx, "namespace")
			return err
		},
	} {
		if _, err := client.Get(ctx, "k"); err != nil {
			t.Fatal(err)
		}
		before := calls.Load()
		if err := invalid(); err == nil || capture.Snapshot() != nil || calls.Load() != before {
			t.Fatalf("validation retained previous success or sent HTTP: %v %+v", err, capture.Snapshot())
		}
	}
}

func TestRateStateHeadersAndOperationIsolation(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch calls.Add(1) {
		case 1:
			rateHeaders(w, "100", "0", "5")
		case 2:
			rateHeaders(w, "garbage", "30", "9")
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL, DisablePacing: true})
	ctx, capture := WithResponseMetadata(context.Background())
	for i := 0; i < 3; i++ {
		if _, err := client.Get(ctx, "k"); err != nil {
			t.Fatal(err)
		}
		if *capture.Snapshot().RateLimit != (RateLimit{100, 0, 5}) {
			t.Fatal("partial headers overwrote complete state")
		}
	}
	if _, err := client.Set(ctx, "k", "v", nil); err != nil || capture.Snapshot().RateLimit != nil {
		t.Fatalf("state leaked across operations: %v", err)
	}
	if New(Config{BaseURL: srv.URL}).RateLimit("memory.get") != nil {
		t.Fatal("state leaked across clients")
	}
}

func TestPacingCancellationAndDisable(t *testing.T) {
	for _, disabled := range []bool{false, true} {
		t.Run(strconv.FormatBool(disabled), func(t *testing.T) {
			var calls atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				rateHeaders(w, "1", "0", "600")
				_, _ = io.WriteString(w, `{}`)
			}))
			defer srv.Close()
			client := New(Config{BaseURL: srv.URL, DisablePacing: disabled})
			if _, err := client.Get(context.Background(), "k"); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
			defer cancel()
			_, err := client.Get(ctx, "k")
			if disabled {
				if err != nil || calls.Load() != 2 {
					t.Fatalf("disabled still paced: %v calls=%d", err, calls.Load())
				}
			} else if !errors.Is(err, context.DeadlineExceeded) || calls.Load() != 1 {
				t.Fatalf("pacing ignored cancellation: %v calls=%d", err, calls.Load())
			}
		})
	}
}

func TestPacingOnlyOnceOutsideRetryBudgets(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		if n == 1 {
			rateHeaders(w, "1", "0", "1")
		} else if n == 2 {
			rateHeaders(w, "1", "0", "600")
			w.Header().Set("Retry-After", "0.001")
			w.WriteHeader(429)
		} else if n == 3 {
			w.WriteHeader(503)
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL, Retry: fastRetry()})
	now := time.Now()
	client.now = func() time.Time { return now }
	if _, err := client.Set(context.Background(), "k", "v", nil); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	ctx, capture := WithResponseMetadata(ctx)
	start := time.Now()
	if _, err := client.Set(ctx, "k", "v", nil); err != nil {
		t.Fatal(err)
	}
	if elapsed := time.Since(start); elapsed < time.Second || capture.Snapshot().Attempts != 3 {
		t.Fatalf("missing proactive wait or wrong retry count: %v %+v", elapsed, capture.Snapshot())
	}
}

func TestDisablePacingSurfaces429ButKeepsOrdinaryRetry(t *testing.T) {
	for _, status := range []int{429, 503} {
		var calls atomic.Int32
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if calls.Add(1) == 1 {
				w.Header().Set("Retry-After", "0.001")
				w.WriteHeader(status)
			}
			_, _ = io.WriteString(w, `{}`)
		}))
		client := New(Config{BaseURL: srv.URL, Retry: fastRetry(), DisablePacing: true})
		_, err := client.Set(context.Background(), "k", "v", nil)
		srv.Close()
		if status == 429 {
			if err == nil || calls.Load() != 1 {
				t.Fatalf("disabled retried 429: %v calls=%d", err, calls.Load())
			}
		} else if err != nil || calls.Load() != 2 {
			t.Fatalf("disabled ordinary retry: %v calls=%d", err, calls.Load())
		}
	}
}

func TestObservationConcurrentCaptures(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Request-Id", r.Header.Get("X-Request-Id"))
		rateHeaders(w, "100", "80", "5")
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL})
	var wg sync.WaitGroup
	for i := 0; i < 32; i++ {
		wg.Add(1)
		go func(id string) {
			defer wg.Done()
			ctx, capture := WithResponseMetadata(WithRequestID(context.Background(), id))
			done := make(chan struct{})
			go func() {
				defer close(done)
				for j := 0; j < 100; j++ {
					_ = capture.Snapshot()
					_ = client.RateLimit("memory.get")
				}
			}()
			if _, err := client.Memory.Get(ctx, "k"); err != nil {
				t.Error(err)
			}
			<-done
			if capture.Snapshot().RequestID != id {
				t.Error("concurrent metadata crossed calls")
			}
		}(strconv.Itoa(i))
	}
	wg.Wait()
}

func TestServerTimingParsing(t *testing.T) {
	for _, header := range []string{"", "db;dur=2", "app;dur=no", "app;dur=NaN", "app;dur=Inf"} {
		if appDurationMS(header) != nil {
			t.Fatalf("invalid duration accepted: %q", header)
		}
	}
	if got := appDurationMS("app;dur=0"); got == nil || *got != 0 {
		t.Fatal("zero duration lost")
	}
}
