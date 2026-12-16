package loom

import (
	"context"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestCredentialExchangeTimeoutPreservesCause(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "http://example.invalid", 0)
	exchanges := 0
	transport := retryRoundTripper(func(req *http.Request) (*http.Response, error) {
		if req.URL.Path == "/.well-known/oauth-authorization-server" {
			return &http.Response{StatusCode: 200, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(
				`{"device_authorization_endpoint":"http://example.invalid/device","token_endpoint":"http://example.invalid/token","revocation_endpoint":"http://example.invalid/revoke"}`))}, nil
		}
		exchanges++
		<-req.Context().Done()
		return nil, req.Context().Err()
	})
	client := New(Config{Profile: "work", HTTPClient: &http.Client{Transport: transport, Timeout: 10 * time.Millisecond}})
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	_, _, err := client.auth.exchange(ctx, "http://example.invalid/token", sessionEntry{RefreshToken: "old-refresh"})
	var failure *Error
	if !errors.As(err, &failure) || failure.Retryable || exchanges != 1 || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("exchanges=%d err=%v unwrap=%v", exchanges, err, errors.Unwrap(err))
	}
}

func TestCredentialRefusedTokenSurvivesTemporaryDiscoveryFailure(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "http://example.invalid", 3600)
	var operations, discoveries, exchanges int
	var tokens []string
	transport := retryRoundTripper(func(req *http.Request) (*http.Response, error) {
		status, body := 200, `{}`
		switch req.URL.Path {
		case "/.well-known/oauth-authorization-server":
			discoveries++
			if discoveries == 1 {
				status = 503
			} else {
				body = `{"device_authorization_endpoint":"http://example.invalid/device","token_endpoint":"http://example.invalid/token","revocation_endpoint":"http://example.invalid/revoke"}`
			}
		case "/token":
			exchanges++
			body = `{"access_token":"new-access","refresh_token":"new-refresh","expires_in":3600}`
		default:
			operations++
			tokens = append(tokens, req.Header.Get("Authorization"))
			if req.Header.Get("Authorization") != "Bearer new-access" {
				status = 401
			}
		}
		return &http.Response{StatusCode: status, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body))}, nil
	})
	retry := DefaultRetryPolicy()
	retry.Backoff = 0
	client := New(Config{Profile: "work", Retry: &retry, HTTPClient: &http.Client{Transport: transport}})
	_, err := client.Get(context.Background(), "key")
	if err != nil || operations != 2 || discoveries != 2 || exchanges != 1 || tokens[1] != "Bearer new-access" {
		t.Fatalf("operations=%d discoveries=%d exchanges=%d tokens=%v err=%v", operations, discoveries, exchanges, tokens, err)
	}
}

func TestCredentialDirectoryHandoffWithDirectoryOnlyPeer(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, ".credentials.lock.d")
	stop := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			select {
			case <-stop:
				return
			default:
			}
			tmp, err := os.MkdirTemp(dir, "foreign-")
			if err != nil {
				t.Error(err)
				return
			}
			if err := os.WriteFile(filepath.Join(tmp, "owner"), []byte("foreign-owner"), 0600); err != nil {
				t.Error(err)
				return
			}
			if os.Rename(tmp, path) == nil {
				runtime.Gosched()
				if err := os.Rename(path, tmp); err != nil {
					t.Error(err)
				}
			}
			_ = os.RemoveAll(tmp)
		}
	}()
	defer func() { close(stop); wg.Wait() }()
	for i := 0; i < 3000; i++ {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		lock, err := acquireCredentialLock(ctx, dir)
		cancel()
		if err != nil {
			t.Fatalf("directory handoff failed at iteration %d: %v", i, err)
		}
		lock.close()
	}
}

type credentialDeadlineBody struct{}

func (credentialDeadlineBody) Read([]byte) (int, error) { return 0, context.DeadlineExceeded }
func (credentialDeadlineBody) Close() error             { return nil }

func TestCredentialDiscoveryAndResponseReadPreserveDeadline(t *testing.T) {
	for _, phase := range []string{"discovery-send", "discovery-read", "exchange-read"} {
		t.Run(phase, func(t *testing.T) {
			transport := retryRoundTripper(func(*http.Request) (*http.Response, error) {
				if phase == "discovery-send" {
					return nil, context.DeadlineExceeded
				}
				return &http.Response{StatusCode: 200, Header: make(http.Header), Body: credentialDeadlineBody{}}, nil
			})
			session := storedSession{server: "http://example.invalid", http: &http.Client{Transport: transport}, now: time.Now}
			var err error
			if phase == "exchange-read" {
				_, _, err = session.exchange(context.Background(), session.server+"/token", sessionEntry{RefreshToken: "refresh"})
			} else {
				_, err = session.discover(context.Background())
			}
			var failure *Error
			if !errors.As(err, &failure) || !errors.Is(err, context.DeadlineExceeded) || failure.Retryable == (phase == "exchange-read") {
				t.Fatalf("phase=%s err=%v", phase, err)
			}
		})
	}
}

func TestCredentialRelativeHomeCannotSelectWorkingDirectory(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "http://example.invalid", 3600)
	before, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chdir(filepath.Dir(filepath.Dir(path))); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := os.Chdir(before); err != nil {
			t.Error(err)
		}
	}()
	t.Setenv("HOME", ".")
	t.Setenv("USERPROFILE", ".")
	client := New(Config{Profile: "work"})
	if client.authErr == nil || client.auth != nil {
		t.Fatalf("relative home selected credentials: auth=%v error=%v", client.auth != nil, client.authErr)
	}
	if static := New(Config{APIKey: "static"}); static.authErr != nil || static.apiKey != "static" {
		t.Fatal("relative home broke static credentials")
	}
}

func TestCredentialFallbackUsesLatestSessionAfterLockWait(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "http://example.invalid", 30)
	peer, err := acquireCredentialLock(context.Background(), filepath.Dir(path))
	if err != nil {
		t.Fatal(err)
	}
	var got string
	transport := retryRoundTripper(func(req *http.Request) (*http.Response, error) {
		status := 200
		if req.URL.Path == "/.well-known/oauth-authorization-server" {
			status = 503
		} else {
			got = req.Header.Get("Authorization")
		}
		return &http.Response{StatusCode: status, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(`{}`))}, nil
	})
	client := New(Config{Profile: "work", HTTPClient: &http.Client{Transport: transport}})
	initialRead := make(chan struct{})
	var once sync.Once
	client.auth.now = func() time.Time {
		once.Do(func() { close(initialRead) })
		return time.Now()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { _, err := client.Get(ctx, "key"); done <- err }()
	<-initialRead
	raw, err := os.ReadFile(path)
	if err != nil {
		peer.close()
		t.Fatal(err)
	}
	raw = []byte(strings.ReplaceAll(strings.ReplaceAll(string(raw), "old-access", "peer-access"), "old-refresh", "peer-refresh"))
	if err := os.WriteFile(path, raw, 0600); err != nil {
		peer.close()
		t.Fatal(err)
	}
	peer.close()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got != "Bearer peer-access" {
		t.Fatalf("sent pre-lock token after peer replacement: %q", got)
	}
}
