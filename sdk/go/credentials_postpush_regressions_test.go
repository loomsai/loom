package loom

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestCredentialLookupCancellationPreservesError(t *testing.T) {
	for _, stored := range []bool{false, true} {
		for _, route := range []string{"json", "upload", "download"} {
			name := route + "/static"
			if stored {
				name = route + "/stored"
			}
			t.Run(name, func(t *testing.T) {
				path := credentialHome(t)
				saveTestSession(t, path, "http://example.invalid", 3600)
				var calls atomic.Int32
				cfg := Config{APIKey: "static", BaseURL: "http://example.invalid", Org: "org", Namespace: "ns",
					HTTPClient: &http.Client{Transport: retryRoundTripper(func(*http.Request) (*http.Response, error) {
						calls.Add(1)
						return nil, errors.New("unexpected request")
					})}}
				if stored {
					cfg.APIKey, cfg.Profile = "", "work"
				}
				ctx, cancel := context.WithCancel(WithRequestID(context.Background(), "lookup-cancel"))
				cancel()
				err := callCredentialRoute(ctx, New(cfg), route)
				var failure *Error
				if !errors.Is(err, context.Canceled) || calls.Load() != 0 {
					t.Fatalf("error=%v calls=%d", err, calls.Load())
				}
				if route != "json" && (!errors.As(err, &failure) || failure.Code != "NETWORK" ||
					failure.RequestID != "lookup-cancel" || failure.Op == "" || failure.Retryable) {
					t.Fatalf("error=%v", err)
				}
			})
		}
	}
}

func TestCredentialDiscoveryFailurePreservesRetryability(t *testing.T) {
	for _, route := range []string{"json", "upload", "download"} {
		for _, refused := range []bool{false, true} {
			name := route + "/initial"
			if refused {
				name = route + "/after-401"
			}
			t.Run(name, func(t *testing.T) {
				path := credentialHome(t)
				expiry := int64(-1)
				if refused {
					expiry = 3600
				}
				saveTestSession(t, path, "http://example.invalid", expiry)
				var discoveries, operations atomic.Int32
				rt := retryRoundTripper(func(req *http.Request) (*http.Response, error) {
					if strings.Contains(req.URL.Path, ".well-known") {
						discoveries.Add(1)
						return nil, context.DeadlineExceeded
					}
					operations.Add(1)
					if refused {
						return &http.Response{StatusCode: 401, Header: make(http.Header),
							Body: io.NopCloser(strings.NewReader(`{}`))}, nil
					}
					return nil, errors.New("unexpected operation")
				})
				retry := DefaultRetryPolicy()
				retry.MaxAttempts = 1
				client := New(Config{Profile: "work", Org: "org", Namespace: "ns", Retry: &retry,
					HTTPClient: &http.Client{Transport: rt}})
				before, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				for attempt := 1; attempt <= 2; attempt++ {
					err = callCredentialRoute(context.Background(), client, route)
					var failure *Error
					wantOperations := int32(0)
					if refused {
						wantOperations = int32(attempt)
					}
					if !errors.As(err, &failure) || failure.Code != "AUTH_UNAVAILABLE" ||
						!failure.Retryable || discoveries.Load() != int32(attempt) || operations.Load() != wantOperations {
						t.Fatalf("error=%v discoveries=%d operations=%d", err, discoveries.Load(), operations.Load())
					}
				}
				after, err := os.ReadFile(path)
				if err != nil || string(after) != string(before) {
					t.Fatalf("credentials changed: %v", err)
				}
			})
		}
	}
}

func TestCredentialDeadClaimRecovery(t *testing.T) {
	if !credentialPIDDead(2147483647) {
		t.Skip("local process liveness checks are unavailable")
	}
	host, err := os.Hostname()
	if err != nil {
		t.Fatal(err)
	}
	for _, kind := range []string{"breaker", "write", "release"} {
		t.Run(kind, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, ".credentials.lock.d")
			raw, err := json.Marshal(map[string]any{"pid": 2147483647, "host": host, "kind": kind})
			if err != nil {
				t.Fatal(err)
			}
			for _, p := range []string{path, path + ".breaking"} {
				if err := os.Mkdir(p, 0700); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(p, "owner"), raw, 0600); err != nil {
					t.Fatal(err)
				}
				old := time.Now().Add(-time.Hour)
				if err := os.Chtimes(p, old, old); err != nil {
					t.Fatal(err)
				}
			}
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			lock, err := acquireCredentialLock(ctx, dir)
			if err != nil {
				t.Fatal(err)
			}
			if err := lock.reserve(ctx); err != nil {
				lock.close()
				t.Fatal(err)
			}
			lock.close()
			for _, p := range []string{path, path + ".breaking"} {
				if _, err := os.Stat(p); !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("lock residue: %s %v", p, err)
				}
			}
		})
	}
}

func TestCredentialCancelledExchangePreservesErrorAndTokens(t *testing.T) {
	for _, success := range []bool{false, true} {
		for _, route := range []string{"json", "upload", "download"} {
			name := route + "/failed"
			if success {
				name = route + "/refreshed"
			}
			t.Run(name, func(t *testing.T) {
				path := credentialHome(t)
				saveTestSession(t, path, "http://example.invalid", -1)
				started, release, completed := make(chan struct{}), make(chan struct{}), make(chan struct{})
				var operations atomic.Int32
				rt := retryRoundTripper(func(req *http.Request) (*http.Response, error) {
					status, body := 200, "{}"
					switch req.URL.Path {
					case "/.well-known/oauth-authorization-server":
						body = `{"device_authorization_endpoint":"http://example.invalid/device","token_endpoint":"http://example.invalid/token","revocation_endpoint":"http://example.invalid/revoke"}`
					case "/token":
						close(started)
						<-release
						if req.Context().Err() != nil {
							t.Error("exchange inherited caller cancellation")
						}
						if success {
							body = `{"access_token":"new-access","refresh_token":"new-refresh","expires_in":3600}`
						} else {
							status = 503
						}
						close(completed)
					default:
						operations.Add(1)
					}
					return &http.Response{StatusCode: status, Header: make(http.Header),
						Body: io.NopCloser(strings.NewReader(body))}, nil
				})
				client := New(Config{Profile: "work", Org: "org", Namespace: "ns",
					HTTPClient: &http.Client{Transport: rt}})
				ctx, cancel := context.WithCancel(WithRequestID(context.Background(), "exchange-cancel"))
				defer cancel()
				done := make(chan error, 1)
				go func() { done <- callCredentialRoute(ctx, client, route) }()
				<-started
				cancel()
				err := <-done
				var failure *Error
				if !errors.Is(err, context.Canceled) {
					t.Errorf("error=%v", err)
				}
				if route != "json" && (!errors.As(err, &failure) || failure.Code != "NETWORK" ||
					failure.RequestID != "exchange-cancel" || failure.Op == "" || failure.Retryable) {
					t.Errorf("error=%v", err)
				}
				close(release)
				<-completed
				lock, lockErr := acquireCredentialLock(context.Background(), filepath.Dir(path))
				if lockErr != nil {
					t.Fatal(lockErr)
				}
				lock.close()
				data, readErr := readCredentialFile(path, "")
				if readErr != nil {
					t.Fatal(readErr)
				}
				entry, _, entryErr := data.entry("work", "")
				want := ""
				if success {
					want = "new-refresh"
				}
				if entryErr != nil || entry.RefreshToken != want || operations.Load() != 0 {
					t.Fatalf("token=%s operations=%d error=%v", entry.RefreshToken, operations.Load(), entryErr)
				}
			})
		}
	}
}

func TestCredentialClaimRecoveryPreservesUnverifiedOwners(t *testing.T) {
	host, err := os.Hostname()
	if err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		name, owner string
		fresh       bool
		changed     bool
	}{
		{"live local", `{"host":"` + host + `","pid":` + strconv.Itoa(os.Getpid()) + `}`, false, false},
		{"foreign", `{"host":"other-host","pid":2147483647}`, false, false},
		{"missing", "", false, false},
		{"malformed", "{", false, false},
		{"invalid PID", `{"host":"` + host + `","pid":0}`, false, false},
		{"fresh dead", `{"host":"` + host + `","pid":2147483647}`, true, false},
		{"changed owner", `{"host":"` + host + `","pid":2147483647}`, false, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "claim")
			if err := os.Mkdir(path, 0700); err != nil {
				t.Fatal(err)
			}
			current := test.owner
			if test.changed {
				current = "successor"
			}
			if err := os.WriteFile(filepath.Join(path, "owner"), []byte(current), 0600); err != nil {
				t.Fatal(err)
			}
			if !test.fresh {
				old := time.Now().Add(-time.Hour)
				if err := os.Chtimes(path, old, old); err != nil {
					t.Fatal(err)
				}
			}
			if reclaimCredentialClaim(path, test.owner) || readCredentialOwner(path) != current {
				t.Fatal("unverified or successor owner reclaimed")
			}
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
			defer cancel()
			if claim, err := acquireCredentialClaim(ctx, path, "write", true); err == nil {
				claim.close()
				t.Fatal("existing claim replaced")
			}
			if readCredentialOwner(path) != current {
				t.Fatal("waiting removed claim")
			}
		})
	}
}

func TestCredentialStructuredTransportErrorPreservesUploadUncertainty(t *testing.T) {
	for _, stored := range []bool{false, true} {
		for _, mode := range []string{"direct", "wrapped", "receipt"} {
			t.Run(fmt.Sprintf("stored=%v/%s", stored, mode), func(t *testing.T) {
				path := credentialHome(t)
				saveTestSession(t, path, "http://example.invalid", 3600)
				var operations, authCalls, consumed int
				original := &Error{Status: 503, Code: "CUSTOM_UPSTREAM_FAILURE",
					Category: CategoryDependency, Retryable: true, Message: "upload receipt lost"}
				rt := retryRoundTripper(func(req *http.Request) (*http.Response, error) {
					if strings.Contains(req.URL.Path, ".well-known") || req.URL.Path == "/token" {
						authCalls++
						return nil, errors.New("unexpected authentication")
					}
					operations++
					if req.Body != nil {
						raw, _ := io.ReadAll(req.Body)
						consumed += len(raw)
					}
					if mode == "receipt" && req.URL.Path != "/receipt" {
						header := make(http.Header)
						header.Set("Location", "/receipt")
						return &http.Response{StatusCode: 303, Header: header,
							Body: io.NopCloser(strings.NewReader(""))}, nil
					}
					if mode == "wrapped" {
						return nil, fmt.Errorf("custom transport: %w", original)
					}
					return nil, original
				})
				cfg := Config{APIKey: "static", BaseURL: "http://example.invalid", Org: "org", Namespace: "ns",
					HTTPClient: &http.Client{Transport: rt, CheckRedirect: func(*http.Request, []*http.Request) error {
						return nil
					}}}
				if stored {
					cfg.APIKey, cfg.Profile = "", "work"
				}
				_, err := New(cfg).Knowledge.UploadBytes(
					WithRequestID(WithIdempotencyKey(context.Background(), "caller-key"), "transport-error"),
					[]byte("document"), "input.sql")
				want := 1
				if mode == "receipt" {
					want = 2
				}
				var failure *Error
				if !errors.As(err, &failure) || failure.Retryable || failure.authFailure ||
					failure.Op != "knowledge.upload" || failure.RequestID != "transport-error" ||
					operations != want || authCalls != 0 || consumed != 8 || !original.Retryable || original.Op != "" {
					t.Fatalf("error=%v operations=%d auth=%d consumed=%d original=%+v",
						err, operations, authCalls, consumed, original)
				}
			})
		}
	}
}
