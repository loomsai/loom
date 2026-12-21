package loom

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"time"
)

func fileReceipt(data []byte) map[string]any {
	digest := sha256.Sum256(data)
	return map[string]any{
		"upload_id": "upload-1", "namespace": "resolved-docs", "sha256": hex.EncodeToString(digest[:]),
		"size": len(data), "filename": "normalized.sql", "format": "sql", "expires_at": "2030-01-01T00:00:00Z",
	}
}

func fileClient(server *httptest.Server) *Client {
	return New(Config{BaseURL: server.URL, APIKey: "token", Org: "org & 中文", Namespace: "docs ?#", DisablePacing: true})
}

func uploadTestFile(t *testing.T, name string, data []byte) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestKnowledgeUploadPathValidation(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		t.Error("invalid local file sent a request")
	}))
	defer server.Close()
	client := fileClient(server)
	file := uploadTestFile(t, "input.sql", []byte("xx"))
	empty := uploadTestFile(t, "empty.sql", nil)
	oversized := uploadTestFile(t, "large.sql", nil)
	if err := os.Truncate(oversized, defaultFileMaxBytes+1); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		name string
		path string
		opts []Option[KnowledgeUploadOptions]
		want error
	}{
		{name: "blank", path: " "},
		{name: "missing", path: filepath.Join(t.TempDir(), "missing.sql"), want: os.ErrNotExist},
		{name: "directory", path: t.TempDir()},
		{name: "empty", path: empty},
		{name: "negative-limit", path: file, opts: []Option[KnowledgeUploadOptions]{WithUploadMaxBytes(-1)}},
		{name: "over-limit", path: file, opts: []Option[KnowledgeUploadOptions]{WithUploadMaxBytes(1)}},
		{name: "default-limit", path: oversized},
	} {
		t.Run(test.name, func(t *testing.T) {
			ctx, capture := WithResponseMetadata(context.Background())
			capture.store(&ResponseMetadata{Status: 201})
			up, err := client.Knowledge.Upload(ctx, test.path, test.opts...)
			if up != nil || err == nil || capture.Snapshot() != nil {
				t.Fatalf("invalid file: %+v err=%v metadata=%+v", up, err, capture.Snapshot())
			}
			if test.want != nil && !errors.Is(err, test.want) {
				t.Fatalf("error %v does not wrap %v", err, test.want)
			}
			if test.name == "over-limit" || test.name == "default-limit" {
				var e *Error
				if !errors.As(err, &e) || e.Code != "PAYLOAD_TOO_LARGE" || e.Status != 0 {
					t.Fatalf("size error: %v", err)
				}
			}
		})
	}
	for _, cfg := range []Config{{Org: " ", Namespace: "docs"}, {Org: "org", Namespace: ""}} {
		cfg.BaseURL = server.URL
		if up, err := New(cfg).Knowledge.Upload(context.Background(), file); up != nil || err == nil {
			t.Fatalf("empty scope: %+v %v", up, err)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if up, err := client.Knowledge.Upload(ctx, file); up != nil || !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled: %+v %v", up, err)
	}
	if calls.Load() != 0 {
		t.Fatalf("invalid inputs sent %d requests", calls.Load())
	}
}

func TestKnowledgeUploadPathMaximumLimit(t *testing.T) {
	data := []byte("select 1")
	path := uploadTestFile(t, "input.sql", data)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, err := io.ReadAll(r.Body)
		if err != nil || !bytes.Equal(raw, data) || r.URL.Query().Get("filename") != "input.sql" {
			t.Errorf("path upload: body=%q err=%v query=%v", raw, err, r.URL.Query())
		}
		w.WriteHeader(201)
		_ = json.NewEncoder(w).Encode(fileReceipt(data))
	}))
	defer server.Close()
	up, err := fileClient(server).Knowledge.Upload(context.Background(), path, WithUploadMaxBytes(math.MaxInt64))
	if err != nil || up == nil || up.Size != int64(len(data)) {
		t.Fatalf("maximum limit: %+v %v", up, err)
	}
}

func TestKnowledgeUploadPathOptionsEvaluatedOnce(t *testing.T) {
	data := []byte("xx")
	path := uploadTestFile(t, "input.sql", data)
	var calls, evaluations int
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		w.WriteHeader(201)
		_ = json.NewEncoder(w).Encode(fileReceipt(data))
	}))
	defer server.Close()
	option := func(o *KnowledgeUploadOptions) {
		evaluations++
		o.MaxBytes = int64(len(data) / evaluations)
	}
	up, err := fileClient(server).Knowledge.Upload(context.Background(), path, option)
	if err != nil || up == nil || evaluations != 1 || calls != 1 {
		t.Fatalf("options: upload=%+v err=%v evaluations=%d requests=%d", up, err, evaluations, calls)
	}
}

func TestKnowledgeFileWireAndMetadata(t *testing.T) {
	data := []byte{0, 1, 255, '\n'}
	var calls int
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.URL.Query().Get("org") != "org & 中文" || r.URL.Query().Get("namespace") != "docs ?#" {
			t.Errorf("scope: %v", r.URL.Query())
		}
		for key, value := range map[string]string{
			"Authorization": "Bearer token", "X-Request-Id": "files-test", "X-Loom-Run-Id": "files-run",
			"X-Loom-SDK": sdkIdent, "User-Agent": sdkIdent, "X-Loom-Retry-Count": "0",
		} {
			if r.Header.Get(key) != value {
				t.Errorf("%s = %q", key, r.Header.Get(key))
			}
		}
		if r.Header.Get("Idempotency-Key") != "" {
			t.Error("automatic key on file request")
		}
		w.Header().Set("X-Request-Id", "echoed")
		w.Header().Set("X-Schema-Version", "v1")
		w.Header().Set("Server-Timing", "app;dur=12.5")
		w.Header().Set("X-Loom-Hint", "hint")
		w.Header().Set("X-Loom-Hint-Code", "hint-code")
		w.Header().Set("X-RateLimit-Limit", "10")
		w.Header().Set("X-RateLimit-Remaining", "9")
		w.Header().Set("X-RateLimit-Reset", "2")
		switch r.URL.Path {
		case "/v1/knowledge.upload":
			raw, _ := io.ReadAll(r.Body)
			digest := sha256.Sum256(data)
			if r.Method != http.MethodPost || !bytes.Equal(raw, data) ||
				r.Header.Get("Content-Type") != "application/octet-stream" ||
				r.Header.Get("Accept") != "application/json" ||
				r.URL.Query().Get("filename") != "手册 &?#.sql" ||
				r.URL.Query().Get("content_type") != "application/sql" ||
				r.URL.Query().Get("sha256") != hex.EncodeToString(digest[:]) {
				t.Errorf("upload wire: %s %v %q", r.Method, r.URL.Query(), raw)
			}
			w.WriteHeader(http.StatusCreated)
			receipt := fileReceipt(data)
			receipt["future_field"] = true
			_ = json.NewEncoder(w).Encode(receipt)
		case "/v1/knowledge.download":
			if r.Method != http.MethodGet || r.URL.Query().Get("source_uri") != "repo://手册 &?#.sql" ||
				r.Header.Get("Accept") != "application/octet-stream" || r.Header.Get("Content-Type") != "" {
				t.Errorf("download wire: %s %v", r.Method, r.URL.Query())
			}
			_, _ = w.Write(data)
		default:
			t.Errorf("path %s", r.URL.Path)
		}
	}))
	defer server.Close()
	client := fileClient(server).WithRun("files-run")
	ctx, capture := WithResponseMetadata(WithRequestID(context.Background(), "files-test"))
	path := uploadTestFile(t, "手册 &?#.sql", data)
	up, err := client.Knowledge.Upload(ctx, path, WithUploadContentType("application/sql"),
		WithUploadMaxBytes(int64(len(data))))
	if err != nil || up.UploadID != "upload-1" || up.Namespace != "resolved-docs" ||
		up.Size != int64(len(data)) || up.Filename != "normalized.sql" || up.Format != "sql" || up.ExpiresAt == "" {
		t.Fatalf("upload: %+v %v", up, err)
	}
	meta := capture.Snapshot()
	if meta == nil || meta.Status != 201 || meta.RequestID != "echoed" || meta.Attempts != 1 ||
		meta.SchemaVersion != "v1" || *meta.ServerTimingMS != 12.5 || meta.RateLimit.Remaining != 9 ||
		meta.Hint != "hint" || meta.HintCode != "hint-code" {
		t.Fatalf("metadata: %+v", meta)
	}
	raw, err := client.Knowledge.DownloadBytes(ctx, "repo://手册 &?#.sql", WithDownloadMaxBytes(int64(len(data))))
	if err != nil || !bytes.Equal(raw, data) || calls != 2 || capture.Snapshot().Status != 200 {
		t.Fatalf("download: %q %v calls=%d", raw, err, calls)
	}
	if rate := client.RateLimit("knowledge.upload"); rate == nil || rate.Limit != 10 {
		t.Fatalf("rate: %+v", rate)
	}
	_, err = client.Knowledge.Upload(ctx, uploadTestFile(t, "empty.sql", nil))
	if err == nil || capture.Snapshot() != nil || calls != 2 {
		t.Fatal("validation retained capture or sent request")
	}
}

func TestKnowledgeFileInputValidation(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		_, _ = w.Write([]byte("ok"))
	}))
	defer server.Close()
	for _, cfg := range []Config{
		{Org: " ", Namespace: "docs"}, {Org: "org", Namespace: "\t"},
	} {
		cfg.BaseURL = server.URL
		client := New(cfg)
		if _, err := client.Knowledge.UploadBytes(context.Background(), []byte("x"), "x"); err == nil {
			t.Error("empty upload scope accepted")
		}
		if _, err := client.Knowledge.DownloadBytes(context.Background(), "uri"); err == nil {
			t.Error("empty download scope accepted")
		}
	}
	client := fileClient(server)
	for _, test := range []struct {
		name string
		call func(context.Context) error
	}{
		{"empty-data", func(ctx context.Context) error { _, e := client.Knowledge.UploadBytes(ctx, nil, "x"); return e }},
		{"blank-name", func(ctx context.Context) error { _, e := client.Knowledge.UploadBytes(ctx, []byte("x"), " "); return e }},
		{"negative-upload", func(ctx context.Context) error {
			_, e := client.Knowledge.UploadBytes(ctx, []byte("x"), "x", WithUploadMaxBytes(-1))
			return e
		}},
		{"negative-download", func(ctx context.Context) error {
			_, e := client.Knowledge.DownloadBytes(ctx, "uri", WithDownloadMaxBytes(-1))
			return e
		}},
		{"blank-uri", func(ctx context.Context) error { _, e := client.Knowledge.DownloadBytes(ctx, " "); return e }},
	} {
		t.Run(test.name, func(t *testing.T) {
			if err := test.call(context.Background()); err == nil {
				t.Fatal("accepted invalid input")
			}
		})
	}
	for _, key := range []string{"", " key", "key\n", "中文"} {
		ctx := WithIdempotencyKey(context.Background(), key)
		if _, err := client.Knowledge.UploadBytes(ctx, []byte("x"), "x"); err == nil {
			t.Errorf("key %q accepted", key)
		}
		if _, err := client.Knowledge.DownloadBytes(ctx, "uri"); err == nil {
			t.Errorf("download key %q accepted", key)
		}
	}
	badPolicy := DefaultRetryPolicy()
	badPolicy.MaxAttempts = 0
	if _, err := client.Knowledge.DownloadBytes(WithRetryPolicy(context.Background(), badPolicy), "uri"); err == nil {
		t.Error("invalid policy accepted")
	}
	_, err := client.Knowledge.UploadBytes(context.Background(), []byte("xx"), "x", WithUploadMaxBytes(1))
	var e *Error
	if !errors.As(err, &e) || e.Code != "PAYLOAD_TOO_LARGE" || e.Category != CategoryInput || e.Status != 0 {
		t.Fatalf("size error: %v", err)
	}
	if calls.Load() != 0 {
		t.Fatalf("invalid input sent %d requests", calls.Load())
	}
}

func TestKnowledgeUploadReceiptValidation(t *testing.T) {
	data := []byte("x")
	for _, field := range []string{"upload_id", "namespace", "sha256", "size", "filename", "format", "expires_at"} {
		t.Run("missing-"+field, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("X-Request-Id", "receipt")
				w.WriteHeader(201)
				out := fileReceipt(data)
				delete(out, field)
				_ = json.NewEncoder(w).Encode(out)
			}))
			defer server.Close()
			ctx, capture := WithResponseMetadata(context.Background())
			up, err := fileClient(server).Knowledge.UploadBytes(ctx, data, "x")
			var e *Error
			if up != nil || !errors.As(err, &e) || e.Code != CodeInvalidResponse ||
				e.Status != 201 || e.RequestID != "receipt" || e.Retryable || capture.Snapshot() != nil {
				t.Fatalf("invalid receipt accepted: %+v %v", up, err)
			}
		})
	}
	for _, raw := range []string{"null", "[]", "{", `{"size":2}`, ""} {
		t.Run("invalid-"+raw, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(201)
				_, _ = io.WriteString(w, raw)
			}))
			defer server.Close()
			if up, err := fileClient(server).Knowledge.UploadBytes(context.Background(), data, "x"); up != nil || err == nil {
				t.Fatalf("receipt %q accepted", raw)
			}
		})
	}
}

func TestKnowledgeDownloadStatusesAndLimits(t *testing.T) {
	for _, status := range []int{200, 206, 401, 403, 404, 410, 503} {
		for _, chunked := range []bool{false, true} {
			t.Run(strconv.Itoa(status)+"/chunked="+strconv.FormatBool(chunked), func(t *testing.T) {
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					w.Header().Set("X-Request-Id", "status-test")
					w.WriteHeader(status)
					if chunked {
						w.(http.Flusher).Flush()
					}
					_, _ = io.WriteString(w, "abc")
				}))
				defer server.Close()
				client := fileClient(server)
				ctx, capture := WithResponseMetadata(context.Background())
				raw, err := client.Knowledge.DownloadBytes(ctx, "uri", WithDownloadMaxBytes(3))
				if status == 200 {
					if err != nil || string(raw) != "abc" || capture.Snapshot() == nil {
						t.Fatalf("success: %q %v", raw, err)
					}
					raw, err = client.Knowledge.DownloadBytes(ctx, "uri", WithDownloadMaxBytes(2))
					var e *Error
					if raw != nil || !errors.As(err, &e) || e.Code != "PAYLOAD_TOO_LARGE" ||
						e.Status != 200 || e.RequestID != "status-test" || capture.Snapshot() != nil {
						t.Fatalf("limit: %q %v", raw, err)
					}
				} else {
					var e *Error
					if raw != nil || !errors.As(err, &e) || e.Status != status ||
						e.RequestID != "status-test" || capture.Snapshot() != nil {
						t.Fatalf("refusal: %q %v", raw, err)
					}
				}
			})
		}
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
	defer server.Close()
	raw, err := fileClient(server).Knowledge.DownloadBytes(context.Background(), "empty", WithDownloadMaxBytes(math.MaxInt64))
	if err != nil || len(raw) != 0 {
		t.Fatalf("empty body or overflow: %q %v", raw, err)
	}
}

func assertNoDownloadTemps(t *testing.T, directory string) {
	t.Helper()
	entries, err := os.ReadDir(directory)
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), ".loom-download-") {
			t.Errorf("temporary download left behind: %s", entry.Name())
		}
	}
}

func TestKnowledgeDownloadPath(t *testing.T) {
	for _, existing := range []bool{false, true} {
		for _, data := range [][]byte{nil, {0, 1, 255, '\n'}} {
			t.Run(strconv.FormatBool(existing)+"/"+strconv.Itoa(len(data)), func(t *testing.T) {
				dir := t.TempDir()
				path := filepath.Join(dir, "手册 &?#.pdf")
				if existing {
					if err := os.WriteFile(path, []byte("old"), 0644); err != nil {
						t.Fatal(err)
					}
				}
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.URL.Query().Get("source_uri") != "repo://manual.pdf" {
						t.Errorf("source URI: %v", r.URL.Query())
					}
					before, err := os.ReadFile(path)
					if existing && (err != nil || string(before) != "old") ||
						!existing && !errors.Is(err, os.ErrNotExist) {
						t.Errorf("target changed before success: %q %v", before, err)
					}
					w.Header().Set("X-Request-Id", "saved-file")
					_, _ = w.Write(data)
				}))
				defer server.Close()
				ctx, capture := WithResponseMetadata(context.Background())
				var evaluations int
				err := fileClient(server).Knowledge.Download(ctx, "repo://manual.pdf", path,
					func(o *KnowledgeDownloadOptions) { evaluations++; o.MaxBytes = 4 })
				if err != nil || evaluations != 1 || capture.Snapshot() == nil || capture.Snapshot().RequestID != "saved-file" {
					t.Fatalf("download: err=%v evaluations=%d metadata=%+v", err, evaluations, capture.Snapshot())
				}
				got, err := os.ReadFile(path)
				if err != nil || !bytes.Equal(got, data) {
					t.Fatalf("saved bytes: %q err=%v", got, err)
				}
				info, err := os.Stat(path)
				if err != nil || info.Mode().Perm() != 0600 {
					t.Fatalf("saved permissions: %v err=%v", info, err)
				}
				assertNoDownloadTemps(t, dir)
			})
		}
	}
}

func TestKnowledgeDownloadPathFailuresPreserveTarget(t *testing.T) {
	for _, outcome := range []string{"503", "over-limit", "truncated", "cancelled", "rename"} {
		t.Run(outcome, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, "saved.pdf")
			if outcome == "rename" {
				if err := os.Mkdir(path, 0700); err != nil {
					t.Fatal(err)
				}
			} else if err := os.WriteFile(path, []byte("old"), 0600); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("X-Request-Id", "failed-save")
				switch outcome {
				case "503":
					w.WriteHeader(503)
				case "truncated":
					w.Header().Set("Content-Length", "100")
				case "cancelled":
					cancel()
				}
				_, _ = io.WriteString(w, "new")
			}))
			defer server.Close()
			ctx, capture := WithResponseMetadata(ctx)
			capture.store(&ResponseMetadata{Status: 201})
			limit := int64(3)
			if outcome == "over-limit" {
				limit = 2
			}
			err := fileClient(server).Knowledge.Download(ctx, "repo://manual.pdf", path, WithDownloadMaxBytes(limit))
			if err == nil || capture.Snapshot() != nil {
				t.Fatalf("failed save: %v metadata=%+v", err, capture.Snapshot())
			}
			if outcome == "cancelled" && !errors.Is(err, context.Canceled) {
				t.Fatalf("cancelled: %v", err)
			}
			if outcome == "rename" {
				if info, err := os.Stat(path); err != nil || !info.IsDir() {
					t.Fatalf("target directory changed: %v %v", info, err)
				}
			} else if data, err := os.ReadFile(path); err != nil || string(data) != "old" {
				t.Fatalf("original file changed: %q %v", data, err)
			}
			assertNoDownloadTemps(t, dir)
		})
	}
}

func TestKnowledgeDownloadPathInputValidation(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
	}))
	defer server.Close()
	dir := t.TempDir()
	path := filepath.Join(dir, "saved.pdf")
	client := fileClient(server)
	for _, test := range []struct {
		name string
		uri  string
		path string
		opts []Option[KnowledgeDownloadOptions]
	}{
		{name: "blank-path", uri: "uri", path: " "},
		{name: "missing-parent", uri: "uri", path: filepath.Join(dir, "missing", "out.pdf")},
		{name: "blank-uri", uri: " ", path: path},
		{name: "negative-limit", uri: "uri", path: path, opts: []Option[KnowledgeDownloadOptions]{WithDownloadMaxBytes(-1)}},
	} {
		t.Run(test.name, func(t *testing.T) {
			ctx, capture := WithResponseMetadata(context.Background())
			capture.store(&ResponseMetadata{Status: 201})
			if err := client.Knowledge.Download(ctx, test.uri, test.path, test.opts...); err == nil || capture.Snapshot() != nil {
				t.Fatalf("invalid destination accepted: err=%v metadata=%+v", err, capture.Snapshot())
			}
			assertNoDownloadTemps(t, dir)
		})
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := client.Knowledge.Download(ctx, "uri", path); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled: %v", err)
	}
	if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("failed download created target: %v", err)
	}
	if calls.Load() != 0 {
		t.Fatalf("invalid input sent %d requests", calls.Load())
	}
	assertNoDownloadTemps(t, dir)
}

func TestKnowledgeUploadDoesNotReplayUnknownOutcomes(t *testing.T) {
	for _, key := range []string{"", "explicit-key"} {
		for _, outcome := range []string{"503", "malformed", "lost", "truncated", "oversized"} {
			t.Run(key+"/"+outcome, func(t *testing.T) {
				var calls atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					_, _ = io.ReadAll(r.Body)
					w.Header().Set("X-Request-Id", "upload-result")
					switch outcome {
					case "503":
						w.WriteHeader(503)
						_, _ = io.WriteString(w, `{"detail":{"code":"TEMPORARY","category":"dependency","retryable":true}}`)
					case "malformed":
						w.WriteHeader(201)
						_, _ = io.WriteString(w, "{")
					case "lost":
						conn, _, _ := w.(http.Hijacker).Hijack()
						_ = conn.Close()
					case "truncated":
						w.Header().Set("Content-Length", "100")
						w.WriteHeader(201)
						_, _ = io.WriteString(w, "{")
					case "oversized":
						w.WriteHeader(201)
						_, _ = io.WriteString(w, strings.Repeat("x", int(fileResponseMaxBytes)+1))
					}
				}))
				defer server.Close()
				policy := DefaultRetryPolicy()
				policy.RetryTimeouts = RetryTimeoutAlways
				client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs", Retry: &policy})
				ctx, capture := WithResponseMetadata(context.Background())
				if key != "" {
					ctx = WithIdempotencyKey(ctx, key)
				}
				up, err := client.Knowledge.UploadBytes(ctx, []byte("stored"), "x")
				var e *Error
				if up != nil || !errors.As(err, &e) || e.Retryable || calls.Load() != 1 || capture.Snapshot() != nil {
					t.Fatalf("uncertain upload: %+v %v calls=%d", up, err, calls.Load())
				}
				if outcome != "lost" && e.RequestID != "upload-result" {
					t.Errorf("request ID lost: %+v", e)
				}
			})
		}
	}
}

func TestKnowledgeFileRateWait(t *testing.T) {
	for _, upload := range []bool{true, false} {
		t.Run(strconv.FormatBool(upload), func(t *testing.T) {
			var calls int
			path := uploadTestFile(t, "input.sql", []byte("x"))
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				raw, _ := io.ReadAll(r.Body)
				if r.Header.Get("X-Request-Id") != "rate-id" || r.Header.Get("X-Loom-Retry-Count") != strconv.Itoa(calls) ||
					r.Header.Get("Idempotency-Key") != "explicit" || upload && string(raw) != "x" {
					t.Errorf("retry changed input: %v %q", r.Header, raw)
				}
				calls++
				if calls == 1 {
					if upload {
						// A rate-limit retry must resend the original bytes, even if the file changes.
						if err := os.WriteFile(path, []byte("changed"), 0600); err != nil {
							t.Error(err)
						}
					}
					w.Header().Set("Retry-After", "0.001")
					w.WriteHeader(429)
					_, _ = io.WriteString(w, `{"detail":{"code":"RATE_LIMITED"}}`)
					return
				}
				if upload {
					w.WriteHeader(201)
					_ = json.NewEncoder(w).Encode(fileReceipt([]byte("x")))
				} else {
					_, _ = io.WriteString(w, "x")
				}
			}))
			defer server.Close()
			client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs"})
			ctx, capture := WithResponseMetadata(WithIdempotencyKey(WithRequestID(context.Background(), "rate-id"), "explicit"))
			var err error
			if upload {
				_, err = client.Knowledge.Upload(ctx, path)
			} else {
				_, err = client.Knowledge.DownloadBytes(ctx, "uri")
			}
			if err != nil || calls != 2 || capture.Snapshot().Attempts != 2 {
				t.Fatalf("rate retry: %v calls=%d metadata=%+v", err, calls, capture.Snapshot())
			}
		})
	}
}

func TestKnowledgeFileTruncatedErrors(t *testing.T) {
	for _, status := range []int{429, 503} {
		for _, raw := range []string{`{"detail":{"co`, `{"detail":{"code":"RATE_LIMITED"`, `{"detail":{"code":"RATE_LIMITED"}}`} {
			t.Run(strconv.Itoa(status)+raw, func(t *testing.T) {
				var calls atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					w.Header().Set("X-Request-Id", "error-id")
					w.Header().Set("Content-Length", strconv.Itoa(len(raw)+1))
					w.Header().Set("Retry-After", "0.001")
					w.WriteHeader(status)
					_, _ = io.WriteString(w, raw)
				}))
				defer server.Close()
				client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs"})
				ctx, capture := WithResponseMetadata(context.Background())
				_, err := client.Knowledge.UploadBytes(ctx, []byte("x"), "x")
				var e *Error
				if !errors.As(err, &e) || e.Status != status || e.RequestID != "error-id" ||
					e.Code == "RATE_LIMITED" || !errors.Is(err, io.ErrUnexpectedEOF) ||
					e.Retryable || calls.Load() != 1 || capture.Snapshot() != nil {
					t.Fatalf("truncated error: %+v calls=%d", e, calls.Load())
				}
			})
		}
	}
}

func TestKnowledgeFileRedirects(t *testing.T) {
	for _, status := range []int{303, 307, 308} {
		for _, follow := range []bool{false, true} {
			t.Run(strconv.Itoa(status)+strconv.FormatBool(follow), func(t *testing.T) {
				var uploads, receipts atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.URL.Path == "/receipt" {
						receipts.Add(1)
						w.Header().Set("Retry-After", "0.001")
						w.WriteHeader(429)
						_, _ = io.WriteString(w, `{"detail":{"code":"RATE_LIMITED","retryable":true}}`)
						return
					}
					uploads.Add(1)
					http.Redirect(w, r, "/receipt", status)
				}))
				defer server.Close()
				httpClient := &http.Client{}
				if follow {
					httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return nil }
				}
				client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs", HTTPClient: httpClient})
				_, err := client.Knowledge.UploadBytes(context.Background(), []byte("x"), "x")
				var e *Error
				if !errors.As(err, &e) || e.Retryable || uploads.Load() != 1 ||
					follow && (receipts.Load() != 1 || e.Status != 429) ||
					!follow && (receipts.Load() != 0 || e.Status != status) {
					t.Fatalf("redirect: %v uploads=%d receipts=%d", err, uploads.Load(), receipts.Load())
				}
			})
		}
	}
}

type fileRoundTripper func(*http.Request) (*http.Response, error)

func (f fileRoundTripper) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestKnowledgeFileReadCancellationClosesBody(t *testing.T) {
	for _, upload := range []bool{false, true} {
		t.Run(strconv.FormatBool(upload), func(t *testing.T) {
			var closed atomic.Bool
			httpClient := &http.Client{Transport: fileRoundTripper(func(r *http.Request) (*http.Response, error) {
				status := 200
				if upload {
					status = 201
				}
				return &http.Response{StatusCode: status, ContentLength: -1,
					Header: http.Header{"X-Request-Id": {"cancel-id"}},
					Body:   &fileBlockingBody{ctx: r.Context(), closed: &closed}}, nil
			})}
			client := New(Config{HTTPClient: httpClient, Org: "org", Namespace: "docs"})
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
			defer cancel()
			ctx, capture := WithResponseMetadata(ctx)
			var err error
			if upload {
				_, err = client.Knowledge.UploadBytes(ctx, []byte("x"), "x")
			} else {
				raw, e := client.Knowledge.DownloadBytes(ctx, "uri")
				err = e
				if raw != nil {
					t.Fatal("partial download")
				}
			}
			var e *Error
			if !errors.As(err, &e) || !errors.Is(err, context.DeadlineExceeded) ||
				e.RequestID != "cancel-id" || e.Status == 0 || e.Category != CategoryDependency ||
				!closed.Load() || capture.Snapshot() != nil {
				t.Fatalf("cancellation: %v closed=%v", err, closed.Load())
			}
		})
	}
}

type fileBlockingBody struct {
	ctx    context.Context
	closed *atomic.Bool
}

func (b *fileBlockingBody) Read([]byte) (int, error) { <-b.ctx.Done(); return 0, b.ctx.Err() }
func (b *fileBlockingBody) Close() error             { b.closed.Store(true); return nil }

func TestKnowledgeFileFailedDialHasNoAutomaticRetry(t *testing.T) {
	var calls atomic.Int32
	httpClient := &http.Client{Transport: fileRoundTripper(func(r *http.Request) (*http.Response, error) {
		calls.Add(1)
		return nil, &net.OpError{Op: "dial", Net: "tcp", Err: errors.New("refused")}
	})}
	client := New(Config{HTTPClient: httpClient, Org: "org", Namespace: "docs"})
	_, err := client.Knowledge.UploadBytes(context.Background(), []byte("x"), "x")
	var e *Error
	if !errors.As(err, &e) || !e.Retryable || calls.Load() != 1 {
		t.Fatalf("failed dial: %v calls=%d", err, calls.Load())
	}
}

func TestKnowledgeDownloadRetryableFailures(t *testing.T) {
	timeout := &net.OpError{Op: "read", Net: "tcp", Err: context.DeadlineExceeded}
	for _, test := range []struct {
		name       string
		requestErr error
		readErr    error
		status     int
		cancel     bool
		tooLarge   bool
		retryable  bool
	}{
		{name: "truncated-body", readErr: io.ErrUnexpectedEOF, retryable: true},
		{name: "body-timeout", readErr: timeout, retryable: true},
		{name: "connection-lost", requestErr: io.EOF, retryable: true},
		{name: "request-timeout", requestErr: timeout, retryable: true},
		{name: "cancelled-body", readErr: context.Canceled, cancel: true},
		{name: "cancelled-request", requestErr: timeout, cancel: true},
		{name: "size-limit", tooLarge: true},
		{name: "permanent-request-error", requestErr: errors.New("invalid transport configuration")},
		{name: "truncated-401", status: 401, readErr: io.ErrUnexpectedEOF},
		{name: "truncated-403", status: 403, readErr: io.ErrUnexpectedEOF},
		{name: "truncated-404", status: 404, readErr: io.ErrUnexpectedEOF},
		{name: "truncated-410", status: 410, readErr: io.ErrUnexpectedEOF},
		{name: "truncated-413", status: 413, readErr: io.ErrUnexpectedEOF},
		{name: "truncated-415", status: 415, readErr: io.ErrUnexpectedEOF},
		{name: "truncated-422", status: 422, readErr: io.ErrUnexpectedEOF},
		{name: "truncated-503", status: 503, readErr: io.ErrUnexpectedEOF, retryable: true},
	} {
		for _, pathAPI := range []bool{false, true} {
			name := "bytes"
			if pathAPI {
				name = "path"
			}
			t.Run(test.name+"/"+name, func(t *testing.T) {
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				var calls atomic.Int32
				httpClient := &http.Client{Transport: fileRoundTripper(func(r *http.Request) (*http.Response, error) {
					calls.Add(1)
					if test.cancel {
						cancel()
					}
					if test.requestErr != nil {
						return nil, test.requestErr
					}
					status := test.status
					if status == 0 {
						status = 200
					}
					resp := &http.Response{StatusCode: status, Header: make(http.Header),
						Body: io.NopCloser(iotest.ErrReader(test.readErr)), ContentLength: -1}
					if test.tooLarge {
						resp.ContentLength = defaultFileMaxBytes + 1
					}
					return resp, nil
				})}
				client := New(Config{HTTPClient: httpClient, Org: "org", Namespace: "docs", DisablePacing: true})
				path := uploadTestFile(t, "saved.pdf", []byte("old"))
				var err error
				if pathAPI {
					err = client.Knowledge.Download(ctx, "repo://manual.pdf", path)
					data, readErr := os.ReadFile(path)
					if readErr != nil || string(data) != "old" {
						t.Fatalf("destination changed: %q err=%v", data, readErr)
					}
					assertNoDownloadTemps(t, filepath.Dir(path))
				} else {
					var data []byte
					data, err = client.Knowledge.DownloadBytes(ctx, "repo://manual.pdf")
					if data != nil {
						t.Fatalf("failed download returned bytes: %q", data)
					}
				}
				var e *Error
				if !errors.As(err, &e) || e.Retryable != test.retryable || calls.Load() != 1 {
					t.Fatalf("download: %v retryable=%v calls=%d", err, e, calls.Load())
				}
			})
		}
	}
}

func TestKnowledgeDownloadReadErrorsOmitContent(t *testing.T) {
	const marker = "private document contents"
	for _, status := range []int{200, 201, 206, 299} {
		for _, truncated := range []bool{false, true} {
			if status == 200 && !truncated {
				continue
			}
			for _, content := range []string{marker, `{"message":"` + marker + `","code":"PRIVATE"}`} {
				t.Run(fmt.Sprintf("%d/truncated=%t/json=%t", status, truncated, strings.HasPrefix(content, "{")), func(t *testing.T) {
					for _, pathAPI := range []bool{false, true} {
						name := "bytes"
						if pathAPI {
							name = "path"
						}
						t.Run(name, func(t *testing.T) {
							server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
								length := len(content)
								if truncated {
									length++
								}
								w.Header().Set("Content-Length", strconv.Itoa(length))
								w.Header().Set("X-Request-Id", "partial-source")
								w.WriteHeader(status)
								_, _ = io.WriteString(w, content)
							}))
							defer server.Close()
							ctx, capture := WithResponseMetadata(context.Background())
							client := fileClient(server)
							var err error
							if pathAPI {
								path := uploadTestFile(t, "saved.pdf", []byte("old"))
								err = client.Knowledge.Download(ctx, "repo://manual.pdf", path)
								data, readErr := os.ReadFile(path)
								if readErr != nil || string(data) != "old" {
									t.Fatalf("destination changed: %q err=%v", data, readErr)
								}
								assertNoDownloadTemps(t, filepath.Dir(path))
							} else {
								var data []byte
								data, err = client.Knowledge.DownloadBytes(ctx, "repo://manual.pdf")
								if data != nil {
									t.Fatalf("partial download returned bytes: %q", data)
								}
							}
							var e *Error
							if !errors.As(err, &e) || e.Status != status || e.RequestID != "partial-source" ||
								capture.Snapshot() != nil {
								t.Fatalf("partial download: %v metadata=%+v", err, capture.Snapshot())
							}
							if truncated && (!errors.Is(err, io.ErrUnexpectedEOF) || e.Code != "NETWORK" ||
								e.Retryable != (status == 200)) {
								t.Fatalf("read failure classification: %v", err)
							}
							if strings.Contains(e.Message, marker) || strings.Contains(err.Error(), marker) ||
								e.Code == "PRIVATE" {
								t.Fatalf("download contents exposed in error: %v", err)
							}
						})
					}
				})
			}
		}
	}
}

func TestKnowledgeFileRateWaitingBoundaries(t *testing.T) {
	for _, mode := range []string{"disabled", "no-budget", "bounded", "cancelled", "zero-hint"} {
		t.Run(mode, func(t *testing.T) {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("X-Request-Id", "refusal-id")
				hint := "0.001"
				if mode == "zero-hint" {
					hint = "0"
				}
				w.Header().Set("Retry-After", hint)
				w.WriteHeader(429)
				_, _ = io.WriteString(w, `{"detail":{"code":"RATE_LIMITED","category":"capacity","message":"quota"}}`)
			}))
			defer server.Close()
			policy := DefaultRetryPolicy()
			policy.RateLimitMaxWait = 3 * time.Millisecond
			if mode == "no-budget" {
				policy.RateLimitMaxWait = 0
			}
			client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs",
				Retry: &policy, DisablePacing: mode == "disabled"})
			ctx := context.Background()
			if mode == "cancelled" {
				var cancel context.CancelFunc
				ctx, cancel = context.WithTimeout(ctx, 2*time.Millisecond)
				defer cancel()
				policy.RateLimitMaxWait = time.Second
				ctx = WithRetryPolicy(ctx, policy)
			}
			_, err := client.Knowledge.UploadBytes(ctx, []byte("x"), "x")
			var e *Error
			if !errors.As(err, &e) {
				t.Fatalf("error: %v", err)
			}
			if mode != "cancelled" && (e.Code != "RATE_LIMITED" || e.Category != CategoryCapacity ||
				e.Message != "quota" || e.RequestID != "refusal-id") {
				t.Fatalf("complete error: %+v", e)
			}
			if mode == "bounded" && calls.Load() < 2 {
				t.Fatal("bounded rate waiting never retried")
			}
			if (mode == "disabled" || mode == "no-budget" || mode == "zero-hint") && calls.Load() != 1 {
				t.Fatalf("unexpected retry: %d", calls.Load())
			}
			if mode == "cancelled" && !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("lost cancellation: %v", err)
			}
		})
	}
}

func TestKnowledgeFileCancelledRateWaitIsNotRetryable(t *testing.T) {
	for _, upload := range []bool{false, true} {
		t.Run(strconv.FormatBool(upload), func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var calls atomic.Int32
			httpClient := &http.Client{Transport: fileRoundTripper(func(r *http.Request) (*http.Response, error) {
				calls.Add(1)
				cancel()
				return &http.Response{StatusCode: 429, Header: http.Header{
					"Retry-After": {"1"}, "X-Request-Id": {"cancelled-refusal"},
				}, Body: io.NopCloser(strings.NewReader(`{"detail":{"code":"RATE_LIMITED","message":"quota"}}`))}, nil
			})}
			policy := DefaultRetryPolicy()
			policy.RateLimitMaxWait = time.Second
			client := New(Config{HTTPClient: httpClient, Org: "org", Namespace: "docs", Retry: &policy})
			var err error
			if upload {
				_, err = client.Knowledge.UploadBytes(ctx, []byte("x"), "x")
			} else {
				_, err = client.Knowledge.DownloadBytes(ctx, "repo://manual.pdf")
			}
			var e *Error
			if !errors.As(err, &e) || !errors.Is(err, context.Canceled) || e.Retryable ||
				e.Status != 429 || e.Code != "RATE_LIMITED" || e.RequestID != "cancelled-refusal" ||
				e.Message != "quota" || calls.Load() != 1 {
				t.Fatalf("cancelled refusal: %v calls=%d", err, calls.Load())
			}
		})
	}
}

func TestKnowledgeFileOversizedErrorBody(t *testing.T) {
	for _, chunked := range []bool{false, true} {
		t.Run(strconv.FormatBool(chunked), func(t *testing.T) {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("X-Request-Id", "large-error")
				raw := `{"detail":{"code":"RATE_LIMITED","message":"` + strings.Repeat("x", int(fileResponseMaxBytes)) + `"}}`
				if !chunked {
					w.Header().Set("Content-Length", strconv.Itoa(len(raw)))
				}
				w.WriteHeader(429)
				if chunked {
					w.(http.Flusher).Flush()
				}
				_, _ = io.WriteString(w, raw)
			}))
			defer server.Close()
			client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs"})
			ctx, capture := WithResponseMetadata(context.Background())
			raw, err := client.Knowledge.DownloadBytes(ctx, "uri")
			var e *Error
			if raw != nil || !errors.As(err, &e) || e.Code != "PAYLOAD_TOO_LARGE" || e.Status != 429 ||
				e.RequestID != "large-error" || calls.Load() != 1 || capture.Snapshot() != nil {
				t.Fatalf("oversized error: %v calls=%d", err, calls.Load())
			}
		})
	}
}

func TestKnowledgeFileWholeResponseTimeout(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Request-Id", "slow")
		w.WriteHeader(200)
		w.(http.Flusher).Flush()
		ticker := time.NewTicker(5 * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case <-r.Context().Done():
				return
			case <-ticker.C:
				_, _ = io.WriteString(w, "x")
				w.(http.Flusher).Flush()
			}
		}
	}))
	defer server.Close()
	client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs",
		HTTPClient: &http.Client{Timeout: 25 * time.Millisecond}})
	start := time.Now()
	raw, err := client.Knowledge.DownloadBytes(context.Background(), "uri")
	var e *Error
	var timeout net.Error
	// Go 1.22 exposes Client.Timeout as net.Error without wrapping the context sentinel.
	if raw != nil || !errors.As(err, &e) || !errors.As(err, &timeout) || !timeout.Timeout() ||
		e.Status != 200 || e.RequestID != "slow" || time.Since(start) > time.Second {
		t.Fatalf("chunk timeout: %v elapsed=%s", err, time.Since(start))
	}
}

func TestKnowledgeFilePacingCanBeCancelled(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("X-RateLimit-Limit", "1")
		w.Header().Set("X-RateLimit-Remaining", "0")
		w.Header().Set("X-RateLimit-Reset", "5")
		_, _ = io.WriteString(w, "x")
	}))
	defer server.Close()
	client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs"})
	if _, err := client.Knowledge.DownloadBytes(context.Background(), "uri"); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	if _, err := client.Knowledge.DownloadBytes(ctx, "uri"); !errors.Is(err, context.DeadlineExceeded) || calls.Load() != 1 {
		t.Fatalf("pacing cancellation: %v calls=%d", err, calls.Load())
	}
}

func TestKnowledgeFileMalformedDetailDoesNotLeakPartialFields(t *testing.T) {
	for _, key := range []string{"", "explicit"} {
		for _, raw := range []string{
			`{"detail":{"code":"AUTH_UNAVAILABLE","message":{},"retryable":true}}`,
			`{"detail":{"code":"PARTIAL","retryable":"invalid"}}`,
			`{"code":"PARTIAL","category":3}`,
		} {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("X-Request-Id", "malformed")
				w.WriteHeader(503)
				_, _ = io.WriteString(w, raw)
			}))
			ctx, capture := WithResponseMetadata(context.Background())
			if key != "" {
				ctx = WithIdempotencyKey(ctx, key)
			}
			_, err := fileClient(server).Knowledge.UploadBytes(ctx, []byte("x"), "x")
			server.Close()
			var e *Error
			if !errors.As(err, &e) || e.Code != "" || e.Retryable || e.Message != raw ||
				e.Status != 503 || e.RequestID != "malformed" || calls.Load() != 1 || capture.Snapshot() != nil {
				t.Fatalf("partial fields: %+v", e)
			}
		}
	}
}

func TestKnowledgeUploadReturnedRedirectIsUncertain(t *testing.T) {
	for _, status := range []int{303, 307, 308, 408} {
		for _, explicit := range []bool{false, true} {
			t.Run(strconv.Itoa(status)+strconv.FormatBool(explicit), func(t *testing.T) {
				var calls atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					w.Header().Set("Location", "/receipt")
					w.Header().Set("X-Request-Id", "uncertain")
					w.WriteHeader(status)
					_, _ = io.WriteString(w, `{"detail":{"code":"TEMPORARY","retryable":true}}`)
				}))
				defer server.Close()
				httpClient := &http.Client{}
				if explicit {
					httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
				}
				client := New(Config{BaseURL: server.URL, Org: "org", Namespace: "docs", HTTPClient: httpClient})
				_, err := client.Knowledge.UploadBytes(context.Background(), []byte("stored"), "x")
				// The body's code is read for the timeout alone: a redirect's body is not read.
				code := "TEMPORARY"
				if status != http.StatusRequestTimeout {
					code = ""
				}
				var e *Error
				if !errors.As(err, &e) || e.Status != status || e.Code != code || e.Retryable ||
					e.RequestID != "uncertain" || calls.Load() != 1 {
					t.Fatalf("returned redirect/timeout: %v calls=%d", err, calls.Load())
				}
			})
		}
	}
}
