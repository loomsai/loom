package loom

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"
)

func TestCredentialReadsFractionalExpiryFromOtherSDKs(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "https://example.org", 3600)
	data, err := readCredentialFile(path, "")
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]json.RawMessage
	_ = json.Unmarshal(data.profiles["work"], &fields)
	now := time.Now()
	expiry := float64(now.UnixNano())/1e9 + 60.25
	fields["expires_at"], _ = json.Marshal(expiry)
	data.profiles["work"], _ = json.Marshal(fields)
	data.fields["profiles"], _ = json.Marshal(data.profiles)
	raw, _ := json.Marshal(data.fields)
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	client := New(Config{Profile: "work"})
	if client.authErr != nil || client.auth == nil {
		t.Fatalf("fractional expiry rejected: %v", client.authErr)
	}
	_, entry, err := client.auth.read()
	client.auth.now = func() time.Time { return now }
	if err != nil || !client.auth.usable(entry, "") {
		t.Fatalf("fractional margin lost: entry=%+v err=%v", entry, err)
	}
	client.auth.now = func() time.Time { return now.Add(500 * time.Millisecond) }
	if client.auth.usable(entry, "") {
		t.Fatal("subsecond clock advance did not enter refresh margin")
	}
}

func TestCredentialRefreshMarginAndFallbackRechecksExpiry(t *testing.T) {
	for _, seconds := range []int64{61, 60, 1} {
		t.Run(time.Duration(seconds*time.Second.Nanoseconds()).String(), func(t *testing.T) {
			path := credentialHome(t)
			var discoveries, exchanges, operations atomic.Int32
			var now atomic.Int64
			now.Store(time.Now().Unix())
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/.well-known/oauth-authorization-server":
					discoveries.Add(1)
					now.Add(1)
					w.WriteHeader(503)
					_, _ = io.WriteString(w, `{}`)
				case "/oauth/token":
					exchanges.Add(1)
				default:
					operations.Add(1)
					if r.Header.Get("Authorization") != "Bearer old-access" {
						t.Error("fallback changed token")
					}
					_, _ = io.WriteString(w, `{}`)
				}
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, seconds)
			data, _ := readCredentialFile(path, "")
			entry, _, _ := data.entry("work", "")
			now.Store(int64(entry.ExpiresAt) - seconds)
			retry := DefaultRetryPolicy()
			retry.MaxAttempts = 1
			client := New(Config{Profile: "work", Retry: &retry})
			client.auth.now = func() time.Time { return time.Unix(now.Load(), 0) }
			_, err := client.Get(context.Background(), "key")
			if seconds == 1 {
				var failure *Error
				if !errors.As(err, &failure) || failure.Code != "AUTH_UNAVAILABLE" || operations.Load() != 0 {
					t.Fatalf("expired fallback: err=%v operations=%d", err, operations.Load())
				}
			} else if err != nil || operations.Load() != 1 {
				t.Fatalf("live fallback: err=%v operations=%d", err, operations.Load())
			}
			wantDiscovery := int32(1)
			if seconds == 61 {
				wantDiscovery = 0
			}
			if discoveries.Load() != wantDiscovery || exchanges.Load() != 0 {
				t.Fatalf("discoveries=%d exchanges=%d", discoveries.Load(), exchanges.Load())
			}
		})
	}
}

func TestCredentialReservationTimeoutUsesLiveToken(t *testing.T) {
	path := credentialHome(t)
	var operations atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		operations.Add(1)
		if r.URL.Path != "/v1/memory.get" || r.Header.Get("Authorization") != "Bearer old-access" {
			t.Error("reservation timeout sent refresh or wrong token")
		}
		_, _ = io.WriteString(w, `{}`)
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 30)
	claim, err := acquireCredentialClaim(context.Background(), filepath.Join(filepath.Dir(path), ".credentials.lock.d.breaking"), "write", false)
	if err != nil {
		t.Fatal(err)
	}
	defer claim.close()
	if _, err := New(Config{Profile: "work"}).Get(context.Background(), "key"); err != nil || operations.Load() != 1 {
		t.Fatalf("operations=%d err=%v", operations.Load(), err)
	}
}

func TestCredentialWaitErrorDistinguishesCallerDeadline(t *testing.T) {
	err := credentialWaitError(context.Background(), context.DeadlineExceeded)
	var failure *Error
	if !errors.As(err, &failure) || failure.Code != "AUTH_UNAVAILABLE" || !failure.Retryable ||
		!errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("internal timeout=%v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := credentialWaitError(ctx, context.DeadlineExceeded); !errors.Is(err, context.Canceled) {
		t.Fatalf("caller cancellation=%v", err)
	}
}

func TestCredentialNoHomeDoesNotReadRelativeFiles(t *testing.T) {
	credentialHome(t)
	t.Setenv("HOME", "")
	t.Setenv("USERPROFILE", "")
	if client := New(Config{}); client.authErr != nil || client.auth != nil {
		t.Fatal("missing home selected credentials")
	}
	if client := New(Config{APIKey: "static"}); client.authErr != nil || client.apiKey != "static" {
		t.Fatal("missing home broke static credentials")
	}
}

func TestCredentialAllDiscoveryEndpointsMustHaveSameOrigin(t *testing.T) {
	for _, field := range []string{"device_authorization_endpoint", "revocation_endpoint"} {
		t.Run(field, func(t *testing.T) {
			path := credentialHome(t)
			var exchanges atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/.well-known/oauth-authorization-server" {
					origin := "http://" + r.Host
					body := `{"device_authorization_endpoint":"` + origin + `/device","token_endpoint":"` + origin +
						`/oauth/token","revocation_endpoint":"` + origin + `/revoke"}`
					if field == "device_authorization_endpoint" {
						body = `{"device_authorization_endpoint":"https://elsewhere/device","token_endpoint":"` + origin +
							`/oauth/token","revocation_endpoint":"` + origin + `/revoke"}`
					} else {
						body = `{"device_authorization_endpoint":"` + origin + `/device","token_endpoint":"` + origin +
							`/oauth/token","revocation_endpoint":"https://elsewhere/revoke"}`
					}
					_, _ = io.WriteString(w, body)
					return
				}
				exchanges.Add(1)
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, 0)
			_, err := New(Config{Profile: "work"}).Get(context.Background(), "key")
			var failure *Error
			if !errors.As(err, &failure) || failure.Code != "AUTH_INVALID" || exchanges.Load() != 0 {
				t.Fatalf("err=%v exchanges=%d", err, exchanges.Load())
			}
		})
	}
}

func TestCredentialDefaultDialFailureRetriesButCustomTransportDoesNot(t *testing.T) {
	for _, standard := range []bool{true, false} {
		t.Run(map[bool]string{true: "standard", false: "custom"}[standard], func(t *testing.T) {
			var calls atomic.Int32
			dialErr := &net.OpError{Op: "dial", Net: "tcp", Err: errors.New("dial refused")}
			var transport http.RoundTripper = retryRoundTripper(func(*http.Request) (*http.Response, error) {
				calls.Add(1)
				return nil, dialErr
			})
			if standard {
				transport = &http.Transport{DialContext: func(context.Context, string, string) (net.Conn, error) {
					calls.Add(1)
					return nil, dialErr
				}}
			}
			session := storedSession{http: &http.Client{Transport: singleAttemptTransport{transport}}, standardTransport: standard}
			_, _, err := session.exchange(context.Background(), "http://example.invalid/oauth/token", sessionEntry{RefreshToken: "refresh"})
			var failure *Error
			want := int32(1)
			if standard {
				want = 2
			}
			if !errors.As(err, &failure) || failure.Retryable != standard || calls.Load() != want {
				t.Fatalf("calls=%d err=%v", calls.Load(), err)
			}
		})
	}
}

func TestCredentialPersistenceFailureStopsOrdinaryRetry(t *testing.T) {
	path := credentialHome(t)
	parent := filepath.Dir(path)
	moved := parent + "-moved"
	var exchanges, operations atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			serveDiscovery(w, r)
		case "/oauth/token":
			exchanges.Add(1)
			if err := os.Rename(parent, moved); err != nil {
				t.Error(err)
			}
			serveRefresh(t, w, r)
		default:
			operations.Add(1)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 0)
	before, _ := os.ReadFile(path)
	_, err := New(Config{Profile: "work"}).Get(WithIdempotencyKey(context.Background(), "key"), "key")
	var failure *Error
	if !errors.As(err, &failure) || failure.Retryable || exchanges.Load() != 1 || operations.Load() != 0 {
		t.Fatalf("err=%v exchanges=%d operations=%d", err, exchanges.Load(), operations.Load())
	}
	after, readErr := os.ReadFile(filepath.Join(moved, "credentials"))
	if readErr != nil {
		t.Fatal(readErr)
	}
	assertSpentCredentialFile(t, before, after)
}

func TestCredentialCancellationDuringDiscoverySendsNoExchange(t *testing.T) {
	path := credentialHome(t)
	started, release := make(chan struct{}), make(chan struct{})
	var exchanges, operations atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			close(started)
			<-release
			serveDiscovery(w, r)
		case "/oauth/token":
			exchanges.Add(1)
		default:
			operations.Add(1)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 0)
	ctx, cancel := context.WithCancel(context.Background())
	result := make(chan error, 1)
	go func() { _, err := New(Config{Profile: "work"}).Get(ctx, "key"); result <- err }()
	<-started
	cancel()
	err := <-result
	close(release)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("err=%v", err)
	}
	wait, stop := context.WithTimeout(context.Background(), time.Second)
	defer stop()
	lock, lockErr := acquireCredentialLock(wait, filepath.Dir(path))
	if lockErr != nil {
		t.Fatalf("cancelled discovery retained lock: %v", lockErr)
	}
	lock.close()
	if exchanges.Load() != 0 || operations.Load() != 0 {
		t.Fatalf("exchanges=%d operations=%d", exchanges.Load(), operations.Load())
	}
}

func TestCredentialAuthenticationQuotaSurvivesOrdinaryRetry(t *testing.T) {
	for _, route := range []string{"json", "upload", "download"} {
		t.Run(route, func(t *testing.T) {
			path := credentialHome(t)
			var calls, refreshes atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/.well-known/oauth-authorization-server":
					serveDiscovery(w, r)
				case "/oauth/token":
					refreshes.Add(1)
					serveRefresh(t, w, r)
				default:
					call := calls.Add(1)
					if call > 4 {
						t.Error("authentication quota reset")
						w.WriteHeader(200)
						_, _ = io.WriteString(w, `{}`)
						return
					}
					if r.Header.Get("X-Loom-Retry-Count") != string(rune('0'+call-1)) {
						t.Error("send count reset")
					}
					w.Header().Set("Retry-After", "0.001")
					if call%2 == 1 {
						w.WriteHeader(429)
					} else {
						w.WriteHeader(401)
					}
				}
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, 3600)
			retry := DefaultRetryPolicy()
			retry.RetryStatuses = []int{401}
			client := New(Config{Profile: "work", Org: "org", Namespace: "docs", Retry: &retry})
			var err error
			switch route {
			case "json":
				_, err = client.Get(context.Background(), "key")
			case "upload":
				_, err = client.Knowledge.UploadBytes(context.Background(), []byte("bytes"), "input.sql")
			case "download":
				_, err = client.Knowledge.DownloadBytes(context.Background(), "source")
			}
			var failure *Error
			if !errors.As(err, &failure) || failure.Status != 401 || failure.Retryable || calls.Load() != 4 || refreshes.Load() != 1 {
				t.Fatalf("calls=%d refreshes=%d err=%v", calls.Load(), refreshes.Load(), err)
			}
		})
	}
}
