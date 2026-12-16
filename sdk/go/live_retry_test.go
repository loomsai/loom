package loom_test

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	loom "github.com/ClickHouse/loom/sdk/go"
)

// These tests forward every operation to Loom. A completed response is lost or
// corrupted; the server's writes, replay cache, and rate-limit refusals are real.
type liveProxy struct {
	mu       sync.Mutex
	headers  []http.Header
	bodies   [][]byte
	answers  [][]byte
	statuses []int
	replayed bool
}

func liveConfig(t *testing.T) loom.Config {
	t.Helper()
	url := os.Getenv("LOOM_GO_INTEGRATION_URL")
	if url == "" {
		t.Skip("LOOM_GO_INTEGRATION_URL is not set")
	}
	p := loom.DefaultRetryPolicy()
	p.BackoffJitter = 0
	return loom.Config{
		BaseURL: url, APIKey: os.Getenv("LOOM_GO_INTEGRATION_TOKEN"),
		Org: os.Getenv("LOOM_GO_INTEGRATION_ORG"), Namespace: "go-retry",
		Agent: "go-retry-tests", Retry: &p,
	}
}

func proxyLoom(t *testing.T, cfg loom.Config, dropOp, failureMode string) (loom.Config, *liveProxy) {
	t.Helper()
	record := &liveProxy{}
	baseURL := cfg.BaseURL
	transport := http.DefaultTransport.(*http.Transport).Clone()
	t.Cleanup(transport.CloseIdleConnections)
	backend := &http.Client{Transport: transport, Timeout: 20 * time.Second}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			return
		}
		req, err := http.NewRequestWithContext(r.Context(), r.Method, baseURL+r.URL.RequestURI(), bytes.NewReader(body))
		if err != nil {
			t.Error(err)
			return
		}
		req.Header = r.Header.Clone()
		resp, err := backend.Do(req)
		if err != nil {
			t.Error(err)
			http.Error(w, err.Error(), 502)
			return
		}
		answer, err := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if err != nil {
			t.Error(err)
			return
		}
		record.mu.Lock()
		record.headers = append(record.headers, r.Header.Clone())
		record.bodies = append(record.bodies, body)
		record.answers = append(record.answers, answer)
		record.statuses = append(record.statuses, resp.StatusCode)
		record.replayed = record.replayed || resp.Header.Get("X-Idempotent-Replay") == "true"
		drop := len(record.headers) == 1 && r.URL.Path == "/v1/"+dropOp && resp.StatusCode == 200
		record.mu.Unlock()
		if drop {
			if failureMode == "gzip" {
				var compressed bytes.Buffer
				writer := gzip.NewWriter(&compressed)
				if _, err := writer.Write(answer); err != nil {
					t.Error(err)
					return
				}
				if err := writer.Close(); err != nil {
					t.Error(err)
					return
				}
				raw := compressed.Bytes()
				raw[len(raw)-8] ^= 1
				w.Header().Set("Content-Encoding", "gzip")
				_, _ = w.Write(raw)
				return
			}
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			_ = conn.Close()
			return
		}
		for k, values := range resp.Header {
			for _, v := range values {
				w.Header().Add(k, v)
			}
		}
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(answer)
	}))
	t.Cleanup(srv.Close)
	cfg.BaseURL = srv.URL
	return cfg, record
}

func TestLoomRetryReplaysCompletedWrite(t *testing.T) {
	cfg := liveConfig(t)
	direct := loom.New(cfg)
	cfg, record := proxyLoom(t, cfg, "memory.set", "gzip")
	client := loom.New(cfg)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	key := fmt.Sprintf("go-retry/%d", time.Now().UnixNano())
	ctx = loom.WithRequestID(ctx, "go-replay-observation")
	ctx, capture := loom.WithResponseMetadata(ctx)
	value := map[string]any{"policy": "deploy after checks", "sequence": 1}
	out, err := client.Memory.Set(ctx, loom.MemorySetInput{MemoryKey: key, Value: mustJSON(t, value)})
	if err != nil {
		t.Fatal(err)
	}
	meta := capture.Snapshot()
	if meta == nil || meta.RequestID != "go-replay-observation" || meta.Attempts != 2 ||
		meta.Status != 200 || meta.SchemaVersion == "" || meta.RateLimit == nil {
		t.Fatalf("live replay metadata: %+v", meta)
	}
	// Replay returns the stored body and schema header without running a handler.
	if meta.ServerTimingMS != nil {
		t.Fatalf("replay fabricated handler timing: %+v", meta)
	}
	record.mu.Lock()
	defer record.mu.Unlock()
	var original loom.MemorySetOutput
	if err := json.Unmarshal(record.answers[0], &original); err != nil {
		t.Fatal(err)
	}
	if len(record.headers) != 2 || !record.replayed || out.MemoryID == nil ||
		!reflect.DeepEqual(original, *out) {
		t.Fatalf("expected original write replay: original=%+v result=%+v statuses=%v replay=%v",
			original, out, record.statuses, record.replayed)
	}
	for _, name := range []string{"Idempotency-Key", "X-Request-Id"} {
		if record.headers[0].Get(name) == "" || record.headers[0].Get(name) != record.headers[1].Get(name) {
			t.Fatalf("changed %s", name)
		}
	}
	if !bytes.Equal(record.bodies[0], record.bodies[1]) {
		t.Fatal("retry body differs")
	}
	got, err := direct.Memory.Get(ctx, key)
	if err != nil {
		t.Fatal(err)
	}
	readMeta := capture.Snapshot()
	if readMeta == nil || readMeta.ServerTimingMS == nil || *readMeta.ServerTimingMS < 0 ||
		readMeta.Attempts != 1 || readMeta.RequestID != "go-replay-observation" {
		t.Fatalf("live handler metadata: %+v", readMeta)
	}
	version, present := got.Version.Get()
	if got.Found == nil || !*got.Found || !present || version != out.Version {
		t.Fatalf("read-back: %+v %v", got, err)
	}
	var stored map[string]any
	raw := got.Value
	if json.Unmarshal(raw, &stored) != nil || stored["policy"] != value["policy"] ||
		stored["sequence"] != float64(1) {
		t.Fatalf("stored value: %s", raw)
	}
	t.Logf("two HTTP attempts; replayed memory_id=%s version=%d", *out.MemoryID, out.Version)
}

func TestLoomRetryCallerKeyReplaysAcrossCalls(t *testing.T) {
	cfg := liveConfig(t)
	direct := loom.New(cfg)
	singleAttempt := *cfg.Retry
	singleAttempt.MaxAttempts = 1
	singleAttempt.RateLimitMaxWait = 0
	cfg, record := proxyLoom(t, cfg, "memory.set", "disconnect")
	parent, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	memoryKey := fmt.Sprintf("go-retry/%d", time.Now().UnixNano())
	explicitKey := "caller \tkey/" + memoryKey
	ctx := loom.WithIdempotencyKey(parent, explicitKey)
	ctx = loom.WithRetryPolicy(ctx, singleAttempt)
	input := loom.MemorySetInput{MemoryKey: memoryKey, Value: mustJSON(t, map[string]any{"sequence": 1})}
	_, err := loom.New(cfg).Memory.Set(ctx, input)
	var e *loom.Error
	if !errors.As(err, &e) || e.Code != "NETWORK" {
		t.Fatalf("lost first response: %v", err)
	}
	out, err := loom.New(cfg).Memory.Set(ctx, input)
	if err != nil {
		t.Fatal(err)
	}
	input.Value = mustJSON(t, map[string]any{"sequence": 2})
	_, err = loom.New(cfg).Memory.Set(ctx, input)
	if !errors.As(err, &e) || e.Status != 409 || e.Code != "IDEMPOTENT_CONFLICT" {
		t.Fatalf("changed input should conflict: %v", err)
	}
	record.mu.Lock()
	defer record.mu.Unlock()
	var original loom.MemorySetOutput
	if err := json.Unmarshal(record.answers[0], &original); err != nil {
		t.Fatal(err)
	}
	if len(record.headers) != 3 || !record.replayed || !reflect.DeepEqual(original, *out) {
		t.Fatalf("cross-call replay: original=%+v out=%+v statuses=%v", original, out, record.statuses)
	}
	for _, header := range record.headers {
		if header.Get("Idempotency-Key") != explicitKey {
			t.Fatalf("caller key changed: %v", header)
		}
	}
	got, err := direct.Memory.Get(ctx, memoryKey)
	if err != nil {
		t.Fatal(err)
	}
	version, present := got.Version.Get()
	var stored map[string]any
	if err := json.Unmarshal(got.Value, &stored); err != nil {
		t.Fatal(err)
	}
	if got.Found == nil || !*got.Found || !present || version != out.Version ||
		!reflect.DeepEqual(stored, map[string]any{"sequence": float64(1)}) {
		t.Fatalf("conflict changed stored value: %+v", got)
	}
	t.Logf("cross-client replay retained version=%d; changed input returned 409", out.Version)
}

func TestLoomRetryDoesNotRepeatCompletedAppend(t *testing.T) {
	cfg := liveConfig(t)
	direct := loom.New(cfg)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	block := fmt.Sprintf("go-retry-%d", time.Now().UnixNano())
	if _, err := direct.WorkingMemory.Set(ctx, "initial", loom.WithWorkingMemorySetBlockKey(block)); err != nil {
		t.Fatal(err)
	}
	cfg, record := proxyLoom(t, cfg, "working_memory.append", "disconnect")
	client := loom.New(cfg)
	explicitKey := "append key/" + block
	keyed := loom.WithIdempotencyKey(ctx, explicitKey)
	_, err := client.WorkingMemory.Append(keyed, "appended once",
		loom.WithInput(loom.WorkingMemoryAppendInput{BlockKey: loom.Ptr(block)}))
	var e *loom.Error
	if !errors.As(err, &e) || e.Code != "NETWORK" || e.RequestID == "" {
		t.Fatalf("lost append response: %v", err)
	}
	record.mu.Lock()
	defer record.mu.Unlock()
	if len(record.headers) != 1 || record.statuses[0] != 200 ||
		record.headers[0].Get("Idempotency-Key") != explicitKey || record.replayed {
		t.Fatalf("append attempts/status/key: %v %v", record.headers, record.statuses)
	}
	got, err := direct.WorkingMemory.Get(keyed, loom.WithWorkingMemoryGetBlockKey(block))
	if err != nil || !got.Found || got.Content == nil ||
		strings.Count(*got.Content, "appended once") != 1 || !strings.Contains(*got.Content, "initial") {
		t.Fatalf("append read-back: %+v %v", got, err)
	}
	t.Logf("one HTTP attempt; stored block=%q", *got.Content)
}

func TestLoomRetryRateLimitWaitIsBounded(t *testing.T) {
	cfg := liveConfig(t)
	if os.Getenv("LOOM_GO_RATE_LIMIT_ORG") == "" {
		t.Skip("LOOM_GO_RATE_LIMIT_ORG is not set")
	}
	cfg.Org = os.Getenv("LOOM_GO_RATE_LIMIT_ORG")
	cfg.APIKey = os.Getenv("LOOM_GO_RATE_LIMIT_TOKEN")
	cfg.Retry.RateLimitMaxWait = 50 * time.Millisecond
	cfg, record := proxyLoom(t, cfg, "", "")
	client := loom.New(cfg)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := client.Get(ctx, "missing"); err != nil {
		t.Fatal(err)
	}
	_, err := client.Get(ctx, "missing")
	var e *loom.Error
	if !errors.As(err, &e) || e.Code != "RATE_LIMITED" {
		t.Fatalf("real rate-limit refusal: %v", err)
	}
	record.mu.Lock()
	defer record.mu.Unlock()
	if len(record.statuses) != 3 || record.statuses[0] != 200 ||
		record.statuses[1] != 429 || record.statuses[2] != 429 {
		t.Fatalf("expected admitted request, refusal, bounded retry: %v", record.statuses)
	}
	t.Logf("actual server statuses=%v", record.statuses)
}

func mustJSON(t *testing.T, value any) json.RawMessage {
	t.Helper()
	body, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return body
}
