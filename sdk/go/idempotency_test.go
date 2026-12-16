package loom

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestCallerKeySurvivesRetriesAndSeparateCalls(t *testing.T) {
	var headers []http.Header
	var bodies []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		headers = append(headers, r.Header.Clone())
		bodies = append(bodies, string(body))
		if len(headers) == 1 {
			w.WriteHeader(503)
		}
		_, _ = io.WriteString(w, `{"memory_id":"one","version":1}`)
	}))
	defer srv.Close()
	parent := context.Background()
	keyed := WithIdempotencyKey(parent, "order  123:write")
	ctx, cancel := context.WithTimeout(keyed, time.Second)
	defer cancel()
	cfg := Config{BaseURL: srv.URL, Retry: fastRetry()}
	client := New(cfg)
	for i := 0; i < 2; i++ {
		if _, err := client.Set(ctx, "k", "v", nil); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := New(cfg).Memory.Set(ctx, MemorySetInput{
		MemoryKey: "k", Value: json.RawMessage(`"v"`),
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := client.Set(WithIdempotencyKey(ctx, "replacement"), "other", "v", nil); err != nil {
		t.Fatal(err)
	}
	if _, err := client.Set(parent, "unrelated", "v", nil); err != nil {
		t.Fatal(err)
	}
	if len(headers) != 6 || bodies[0] != bodies[1] {
		t.Fatalf("attempts/body: %v %v", headers, bodies)
	}
	for i := 0; i < 4; i++ {
		if headers[i].Get("Idempotency-Key") != "order  123:write" ||
			strings.Contains(bodies[i], "order  123:write") {
			t.Fatalf("key not confined to header: %v %s", headers[i], bodies[i])
		}
	}
	if headers[0].Get("X-Request-Id") != headers[1].Get("X-Request-Id") ||
		headers[1].Get("X-Request-Id") == headers[2].Get("X-Request-Id") {
		t.Fatal("request IDs should persist within retries and change between calls")
	}
	if headers[4].Get("Idempotency-Key") != "replacement" ||
		headers[5].Get("Idempotency-Key") == "" ||
		headers[5].Get("Idempotency-Key") == "order  123:write" {
		t.Fatal("child override changed the parent context")
	}
}

func TestCallerKeyRejectsInvalidKeys(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL})
	for _, key := range []string{"", " ", " leading", "trailing ", "\tleading", "trailing\t", "a\r\nb", "a\x00b", "a\x7fb", "订单"} {
		t.Run("key/"+key, func(t *testing.T) {
			_, err := client.Set(WithIdempotencyKey(context.Background(), key), "k", "v", nil)
			if err == nil || !strings.Contains(err.Error(), "idempotency key") {
				t.Fatalf("invalid key accepted: %v", err)
			}
		})
	}
	if calls.Load() != 0 {
		t.Fatalf("invalid requests reached HTTP: %d", calls.Load())
	}
}

func TestCallerKeyAllowedOnAllOperations(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Header.Get("Idempotency-Key") != "caller key" {
			t.Errorf("caller key changed: %q", r.Header.Get("Idempotency-Key"))
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL})
	for _, op := range []string{"memory.get", "working_memory.append", "knowledge.ingest", "unknown.op"} {
		t.Run(op, func(t *testing.T) {
			var out any
			if err := client.call(WithIdempotencyKey(context.Background(), "caller key"), op, struct{}{}, &out); err != nil {
				t.Fatal(err)
			}
		})
	}
	if calls.Load() != 4 {
		t.Fatalf("operations did not reach HTTP: %d", calls.Load())
	}
}

func TestCallerKeyDoesNotEnableReplay(t *testing.T) {
	for _, op := range []string{"memory.get", "working_memory.append", "knowledge.ingest", "unknown.op"} {
		t.Run(op, func(t *testing.T) {
			for _, failure := range []string{"lost response", "503"} {
				t.Run(failure, func(t *testing.T) {
					var calls atomic.Int32
					srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						calls.Add(1)
						if r.Header.Get("Idempotency-Key") != "caller key" {
							t.Errorf("caller key changed: %q", r.Header.Get("Idempotency-Key"))
						}
						if failure == "lost response" {
							conn, _, err := w.(http.Hijacker).Hijack()
							if err != nil {
								t.Error(err)
								return
							}
							_ = conn.Close()
							return
						}
						w.WriteHeader(503)
						_, _ = io.WriteString(w, `{"detail":{"code":"BACKEND_UNAVAILABLE"}}`)
					}))
					defer srv.Close()
					client := New(Config{BaseURL: srv.URL, Retry: fastRetry()})
					var out any
					err := client.call(WithIdempotencyKey(context.Background(), "caller key"), op, struct{}{}, &out)
					want := int32(1)
					if op == "memory.get" && failure == "503" {
						want = 3
					}
					if err == nil || calls.Load() != want {
						t.Fatalf("caller key changed retry policy: calls=%d want=%d err=%v", calls.Load(), want, err)
					}
				})
			}
		})
	}
}
