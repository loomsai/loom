package loom

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func callCredentialRoute(ctx context.Context, client *Client, route string) error {
	switch route {
	case "upload":
		_, err := client.Knowledge.UploadBytes(ctx, []byte("document"), "input.sql")
		return err
	case "download":
		_, err := client.Knowledge.DownloadBytes(ctx, "source")
		return err
	default:
		_, err := client.Get(ctx, "key")
		return err
	}
}

func TestCredentialCancelledSendPreservesNetworkError(t *testing.T) {
	for _, cause := range []error{context.Canceled, context.DeadlineExceeded} {
		t.Run(cause.Error(), func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			cancel()
			if cause == context.DeadlineExceeded {
				var deadlineCancel context.CancelFunc
				ctx, deadlineCancel = context.WithDeadline(context.Background(), time.Time{})
				defer deadlineCancel()
			}
			var calls atomic.Int32
			client := New(Config{APIKey: "token", HTTPClient: &http.Client{
				Transport: fileRoundTripper(func(*http.Request) (*http.Response, error) {
					calls.Add(1)
					return nil, errors.New("unexpected send")
				}),
			}})
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://localhost/v1/memory.get", nil)
			if err != nil {
				t.Fatal(err)
			}
			requestID := "cancelled-send"
			resp, err := client.sendRequest(req, "memory.get", &requestID, &redirectState{})
			var failure *Error
			if resp != nil || !errors.As(err, &failure) || !errors.Is(err, cause) ||
				failure.Code != "NETWORK" || failure.Op != "memory.get" ||
				failure.RequestID != requestID || calls.Load() != 0 {
				t.Fatalf("response=%v error=%v calls=%d", resp, err, calls.Load())
			}
		})
	}
}

func TestCredentialExchange503RequiresProtocolRefusal(t *testing.T) {
	for _, test := range []struct {
		name, body string
		marked     bool
		retryable  bool
	}{
		{"proxy page", "upstream reset", false, false},
		{"unmarked OAuth error", `{"error":"temporarily_unavailable"}`, false, false},
		{"marked proxy page", "upstream reset", true, false},
		{"marked other error", `{"error":"upstream_unavailable"}`, true, false},
		{"marked null error", `{"error":null}`, true, false},
		{"Loom refusal", `{"error":"temporarily_unavailable"}`, true, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			header := make(http.Header)
			if test.marked {
				header.Set("Loom-Sessions", "1")
			}
			resp := &http.Response{StatusCode: 503, Header: header, Body: io.NopCloser(strings.NewReader(test.body))}
			_, _, err := (&storedSession{}).exchangeResponse(resp, sessionEntry{Marked: true})
			var failure *Error
			if !errors.As(err, &failure) || failure.Code != "AUTH_UNAVAILABLE" ||
				failure.Retryable != test.retryable || failure.authTerminal == test.retryable {
				t.Fatalf("error=%v retryable=%v", err, test.retryable)
			}
		})
	}
}

func TestCredentialProxy503DoesNotReplayRotation(t *testing.T) {
	for _, route := range []string{"json", "upload", "download"} {
		for _, mode := range []string{"expired", "live margin", "after 401", "Loom refusal"} {
			t.Run(route+"/"+mode, func(t *testing.T) {
				path := credentialHome(t)
				var exchanges, operations atomic.Int32
				backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					switch r.URL.Path {
					case "/.well-known/oauth-authorization-server":
						serveDiscovery(w, r)
					case "/oauth/token":
						n := exchanges.Add(1)
						if mode == "Loom refusal" && n == 1 {
							w.Header().Set("Loom-Sessions", "1")
							w.WriteHeader(503)
							_, _ = io.WriteString(w, `{"error":"temporarily_unavailable"}`)
						} else if mode != "Loom refusal" && n > 1 {
							w.Header().Set("Loom-Sessions", "1")
							w.WriteHeader(400)
							_, _ = io.WriteString(w, `{"error":"invalid_grant"}`)
						} else {
							serveRefresh(t, w, r)
						}
					default:
						n := operations.Add(1)
						if mode == "after 401" && n == 1 {
							w.WriteHeader(401)
							return
						}
						if r.Header.Get("Authorization") != "Bearer new-access" {
							t.Error("operation used the old token after exchange")
						}
						if route == "upload" {
							w.WriteHeader(201)
							_ = json.NewEncoder(w).Encode(fileReceipt([]byte("document")))
						} else if route == "download" {
							_, _ = io.WriteString(w, "document")
						} else {
							_, _ = io.WriteString(w, `{}`)
						}
					}
				}))
				defer backend.Close()
				target, _ := url.Parse(backend.URL)
				proxy := httputil.NewSingleHostReverseProxy(target)
				proxy.ModifyResponse = func(resp *http.Response) error {
					if mode != "Loom refusal" && resp.Request.URL.Path == "/oauth/token" && resp.StatusCode == 200 {
						_ = resp.Body.Close()
						resp.StatusCode = 503
						resp.Header = make(http.Header)
						resp.Body = io.NopCloser(strings.NewReader("upstream reset"))
						resp.ContentLength = int64(len("upstream reset"))
					}
					return nil
				}
				server := httptest.NewServer(proxy)
				defer server.Close()
				seconds := int64(-1)
				if mode == "live margin" {
					seconds = 30
				} else if mode == "after 401" {
					seconds = 3600
				}
				saveTestSession(t, path, server.URL, seconds)
				before, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				retry := DefaultRetryPolicy()
				retry.MaxAttempts, retry.Backoff = 2, 0
				client := New(Config{Profile: "work", Org: "org", Namespace: "docs", Retry: &retry})
				ctx := WithIdempotencyKey(context.Background(), "caller-key")
				err = callCredentialRoute(ctx, client, route)
				var failure *Error
				if mode == "Loom refusal" {
					if route != "json" {
						if !errors.As(err, &failure) || !failure.Retryable || exchanges.Load() != 1 {
							t.Fatalf("file refusal: exchanges=%d error=%v", exchanges.Load(), err)
						}
						err = callCredentialRoute(ctx, client, route)
					}
					if err != nil || exchanges.Load() != 2 || operations.Load() != 1 {
						t.Fatalf("Loom refusal: exchanges=%d operations=%d error=%v", exchanges.Load(), operations.Load(), err)
					}
					return
				}
				after, readErr := os.ReadFile(path)
				wantOperations := int32(0)
				if mode == "after 401" {
					wantOperations = 1
				}
				if readErr != nil || exchanges.Load() != 1 ||
					operations.Load() != wantOperations || !errors.As(err, &failure) ||
					failure.Code != "AUTH_UNAVAILABLE" || failure.Retryable {
					t.Fatalf("proxy refusal: exchanges=%d operations=%d unchanged=%v error=%v read=%v",
						exchanges.Load(), operations.Load(), string(after) == string(before), err, readErr)
				}
				assertSpentCredentialFile(t, before, after)
				for _, next := range []*Client{client, client.WithRun("run"), New(Config{Profile: "work", Org: "org", Namespace: "docs"})} {
					err := callCredentialRoute(ctx, next, route)
					if !errors.As(err, &failure) || failure.Code != "AUTH_INVALID" ||
						exchanges.Load() != 1 || operations.Load() != wantOperations {
						t.Fatalf("spent token reused: exchanges=%d operations=%d error=%v", exchanges.Load(), operations.Load(), err)
					}
				}
			})
		}
	}
}

func TestCredentialLegacyCancellationCoversAllRoutes(t *testing.T) {
	for _, route := range []string{"json", "upload", "download"} {
		for _, stored := range []bool{false, true} {
			for _, headers := range []bool{false, true} {
				name := "static"
				if stored {
					name = "stored"
				}
				if headers {
					name += "/response-read"
				} else {
					name += "/before-headers"
				}
				t.Run(route+"/"+name, func(t *testing.T) {
					path := credentialHome(t)
					saveTestSession(t, path, "http://example.invalid", 3600)
					base := &legacyBlockingTransport{started: make(chan legacyPendingRequest, 1),
						headers: headers, pending: make(map[*http.Request]chan struct{})}
					retry := DefaultRetryPolicy()
					retry.MaxAttempts = 1
					cfg := Config{BaseURL: "http://example.invalid", APIKey: "static", Org: "org", Namespace: "docs",
						HTTPClient: &http.Client{Transport: base}, Retry: &retry}
					if stored {
						cfg.APIKey, cfg.Profile = "", "work"
					}
					ctx, cancel := context.WithCancel(context.Background())
					defer cancel()
					done := make(chan error, 1)
					client := New(cfg)
					go func() { done <- callCredentialRoute(ctx, client, route) }()
					pending := <-base.started
					cancel()
					select {
					case err := <-done:
						if !errors.Is(err, context.Canceled) || base.cancels.Load() != 1 {
							t.Fatalf("cancellation: callbacks=%d error=%v", base.cancels.Load(), err)
						}
					case <-time.After(time.Second):
						base.CancelRequest(pending.req)
						<-done
						t.Fatal("context cancellation did not reach the underlying request")
					}
				})
			}
		}
	}
}

func TestCredentialLegacyCancellationPreservesConcurrentCall(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "http://example.invalid", 3600)
	base := &legacyBlockingTransport{started: make(chan legacyPendingRequest, 2),
		headers: true, pending: make(map[*http.Request]chan struct{})}
	client := New(Config{Profile: "work", HTTPClient: &http.Client{Transport: base}}).WithRun("first")
	peer := client.WithRun("second")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	first, second := make(chan error, 1), make(chan error, 1)
	go func() { _, err := client.Get(ctx, "first"); first <- err }()
	a := <-base.started
	go func() { _, err := peer.Get(context.Background(), "second"); second <- err }()
	b := <-base.started
	cancel()
	select {
	case err := <-first:
		if !errors.Is(err, context.Canceled) {
			t.Errorf("first call: %v", err)
		}
	case <-time.After(time.Second):
		base.CancelRequest(a.req)
		<-first
		t.Error("first call ignored cancellation")
	}
	select {
	case err := <-second:
		t.Fatalf("unrelated call stopped: %v", err)
	default:
	}
	base.mu.Lock()
	delete(base.pending, b.req)
	b.reply.Store(true)
	close(b.done)
	base.mu.Unlock()
	if err := <-second; err != nil {
		t.Fatalf("unrelated call failed: %v", err)
	}
	if base.cancels.Load() != 1 {
		t.Fatalf("wrong request canceled: %d callbacks", base.cancels.Load())
	}
}
