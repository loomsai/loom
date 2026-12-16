package loom

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type slowQuotaBody struct {
	io.Reader
	beforeRead func()
}

func (b *slowQuotaBody) Read(p []byte) (int, error) {
	b.beforeRead()
	return b.Reader.Read(p)
}
func (*slowQuotaBody) Close() error { return nil }

func TestExpiredQuotaDoesNotBlockAfterCanceledWaits(t *testing.T) {
	var calls atomic.Int32
	h := &http.Client{Transport: retryRoundTripper(func(r *http.Request) (*http.Response, error) {
		resp := boundaryResponse(r, 200, `{}`)
		if calls.Add(1) == 1 {
			resp.Header.Set("X-RateLimit-Limit", "1")
			resp.Header.Set("X-RateLimit-Remaining", "0")
			resp.Header.Set("X-RateLimit-Reset", "1")
		}
		return resp, nil
	})}
	c := New(Config{HTTPClient: h})
	now := time.Now()
	c.now = func() time.Time { return now }
	if _, err := c.Get(context.Background(), "k"); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 2; i++ {
		ctx, cancel := context.WithTimeout(context.Background(), time.Millisecond)
		_, err := c.Get(ctx, "k")
		cancel()
		if !errors.Is(err, context.DeadlineExceeded) || calls.Load() != 1 {
			t.Fatalf("exhausted quota bypassed wait: %v sends=%d", err, calls.Load())
		}
	}
	now = now.Add(1100 * time.Millisecond)
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if _, err := c.Get(ctx, "k"); err != nil || calls.Load() != 2 {
		t.Fatalf("expired quota blocked: %v sends=%d", err, calls.Load())
	}
	if got := c.RateLimit("memory.get"); got == nil || *got != (RateLimit{1, 0, 1}) {
		t.Fatalf("last quota snapshot lost: %+v", got)
	}
}

func TestQuotaAgesWhileResponseBodyIsRead(t *testing.T) {
	var calls atomic.Int32
	now := time.Now()
	h := &http.Client{Transport: retryRoundTripper(func(r *http.Request) (*http.Response, error) {
		resp := boundaryResponse(r, 200, `{}`)
		if calls.Add(1) == 1 {
			resp.Header.Set("X-RateLimit-Limit", "1")
			resp.Header.Set("X-RateLimit-Remaining", "0")
			resp.Header.Set("X-RateLimit-Reset", "1")
			var waited atomic.Bool
			resp.Body = &slowQuotaBody{Reader: strings.NewReader(`{}`), beforeRead: func() {
				if waited.CompareAndSwap(false, true) {
					now = now.Add(1100 * time.Millisecond)
				}
			}}
		}
		return resp, nil
	})}
	c := New(Config{HTTPClient: h})
	c.now = func() time.Time { return now }
	if _, err := c.Get(context.Background(), "k"); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if _, err := c.Get(ctx, "k"); err != nil || calls.Load() != 2 {
		t.Fatalf("body duration did not age quota: %v sends=%d", err, calls.Load())
	}
}

func TestQuotaRecordingAgeAndLongIntervals(t *testing.T) {
	c := New(Config{})
	now := time.Now()
	c.now = func() time.Time { return now }
	headers := http.Header{
		"X-Ratelimit-Limit": {"1"}, "X-Ratelimit-Remaining": {"0"}, "X-Ratelimit-Reset": {"1"},
	}
	c.recordRate("memory.get", headers)
	now = now.Add(2 * time.Second)
	headers.Set("X-RateLimit-Limit", "invalid")
	c.recordRate("memory.get", headers)
	ctx, cancel := context.WithTimeout(context.Background(), time.Millisecond)
	err := c.pace(ctx, "memory.get")
	cancel()
	if err != nil {
		t.Fatal(err)
	}
	for _, reset := range []string{"1", "10", "9223372036854775807"} {
		headers.Set("X-RateLimit-Limit", "1")
		headers.Set("X-RateLimit-Reset", reset)
		c.recordRate("memory.get", headers)
		if reset == "10" {
			now = now.Add(6 * time.Second)
		}
		ctx, cancel := context.WithTimeout(context.Background(), time.Millisecond)
		err := c.pace(ctx, "memory.get")
		cancel()
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("new or partially aged interval did not pace: reset=%s err=%v", reset, err)
		}
	}
}
