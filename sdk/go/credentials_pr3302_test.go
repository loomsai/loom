package loom

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestCredentialPreviousBuildPreservesSessionForLaterRefresh(t *testing.T) {
	for _, status := range []int{400, 401, 403, 404} {
		for _, route := range []string{"json", "upload", "download"} {
			t.Run(strconv.Itoa(status)+"/"+route, func(t *testing.T) {
				path := credentialHome(t)
				var exchanges, operations atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					switch r.URL.Path {
					case "/.well-known/oauth-authorization-server":
						serveDiscovery(w, r)
					case "/oauth/token":
						if exchanges.Add(1) == 1 {
							w.WriteHeader(status)
							_, _ = io.WriteString(w, `{"error":"invalid_grant"}`)
							return
						}
						serveRefresh(t, w, r)
					default:
						operations.Add(1)
						if r.Header.Get("Authorization") != "Bearer new-access" {
							t.Error("operation used the previous access token")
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
				defer server.Close()
				saveTestSession(t, path, server.URL, -1)
				before, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				retry := DefaultRetryPolicy()
				retry.MaxAttempts = 1
				cfg := Config{Profile: "work", Org: "org", Namespace: "docs", Retry: &retry}
				client := New(cfg)
				err = callCredentialRoute(WithRequestID(context.Background(), "old-build-request"), client, route)
				var failure *Error
				if !errors.As(err, &failure) || failure.Code != "AUTH_UNAVAILABLE" ||
					!failure.Retryable || failure.authTerminal || failure.RequestID != "old-build-request" {
					t.Fatalf("previous build refusal: %v", err)
				}
				if exchanges.Load() != 1 || operations.Load() != 0 {
					t.Fatalf("exchange=%d operation=%d", exchanges.Load(), operations.Load())
				}
				after, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				var original, restored map[string]any
				if json.Unmarshal(before, &original) != nil || json.Unmarshal(after, &restored) != nil ||
					!reflect.DeepEqual(original, restored) {
					t.Fatal("previous build refusal changed the saved session or other fields")
				}
				for _, later := range []*Client{New(cfg), client.WithRun("run-1"), client} {
					if err := callCredentialRoute(context.Background(), later, route); err != nil {
						t.Fatalf("later session-aware request: %v", err)
					}
				}
				data, err := readCredentialFile(path, "")
				if err != nil {
					t.Fatal(err)
				}
				entry, _, err := data.entry("work", "")
				if err != nil || entry.AccessToken != "new-access" ||
					entry.RefreshToken != "new-refresh" || !entry.Marked ||
					exchanges.Load() != 2 || operations.Load() != 3 {
					t.Fatalf("entry=%+v exchanges=%d operations=%d error=%v", entry,
						exchanges.Load(), operations.Load(), err)
				}
			})
		}
	}
}

func TestCredentialInvalidGrantRequiresKnownPreviousBuildToPreserve(t *testing.T) {
	for _, test := range []struct {
		name          string
		known, marked bool
	}{
		{"unknown session", false, false},
		{"marked refusal", true, true},
		{"first marked refusal", false, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			header := make(http.Header)
			if test.marked {
				header.Set("Loom-Sessions", "1")
			}
			resp := &http.Response{StatusCode: 400, Header: header,
				Body: io.NopCloser(strings.NewReader(`{"error":"invalid_grant"}`))}
			_, _, err := (&storedSession{}).exchangeResponse(resp, sessionEntry{Marked: test.known})
			var failure *Error
			if !errors.As(err, &failure) || failure.Code != "AUTH_INVALID" || failure.Retryable ||
				!failure.authForget || failure.authUnspent {
				t.Fatalf("invalid grant=%v", err)
			}
		})
	}
}

func TestCredentialRenewalIgnoresAPITimeout(t *testing.T) {
	for _, phase := range []string{"discovery", "exchange", "cancel exchange"} {
		for _, route := range []string{"json", "upload", "download"} {
			t.Run(phase+"/"+route, func(t *testing.T) {
				path := credentialHome(t)
				started, release := make(chan struct{}), make(chan struct{})
				defer close(release)
				var exchanges, operations atomic.Int32
				var slowAPI, followup atomic.Bool
				server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if (phase == "discovery" && strings.HasPrefix(r.URL.Path, "/.well-known/")) ||
						(phase != "discovery" && r.URL.Path == "/token") {
						close(started)
						select {
						case <-release:
						case <-time.After(100 * time.Millisecond):
						}
					}
					switch r.URL.Path {
					case "/.well-known/oauth-authorization-server":
						origin := "https://" + r.Host
						_ = json.NewEncoder(w).Encode(map[string]string{
							"device_authorization_endpoint": origin + "/device",
							"token_endpoint":                origin + "/token", "revocation_endpoint": origin + "/revoke",
						})
					case "/token":
						exchanges.Add(1)
						_, _ = io.WriteString(w, `{"access_token":"rotated-access","refresh_token":"rotated-refresh","expires_in":3600}`)
					default:
						operations.Add(1)
						if r.Header.Get("Authorization") != "Bearer rotated-access" {
							t.Error("API request did not use rotated credentials")
						}
						if slowAPI.Load() {
							select {
							case <-r.Context().Done():
							case <-time.After(100 * time.Millisecond):
							}
							return
						}
						if followup.Load() {
							select {
							case <-r.Context().Done():
								return
							case <-time.After(100 * time.Millisecond):
							}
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
				defer server.Close()
				saveTestSession(t, path, server.URL, -1)
				httpClient := server.Client()
				httpClient.Timeout = 20 * time.Millisecond
				retry := DefaultRetryPolicy()
				retry.MaxAttempts = 1
				client := New(Config{Profile: "work", Org: "org", Namespace: "docs",
					HTTPClient: httpClient, Retry: &retry})
				if client.http.Timeout != httpClient.Timeout {
					t.Fatal("API timeout was not retained at construction")
				}
				// Successful API calls have a separate budget from renewal.
				client.http.Timeout = 3 * time.Second
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				done := make(chan error, 1)
				go func() { done <- callCredentialRoute(ctx, client, route) }()
				if phase == "cancel exchange" {
					select {
					case <-started:
						cancel()
					case <-time.After(3 * time.Second):
						t.Fatal("exchange did not start")
					}
				}
				err := <-done
				if phase == "cancel exchange" {
					if !errors.Is(err, context.Canceled) {
						t.Fatalf("cancelled request: %v", err)
					}
				} else if err != nil {
					t.Fatalf("slow %s ended the saved session: %v", phase, err)
				}
				// A later request waits for any cancelled caller's exchange and
				// uses the persisted pair without another token submission.
				followup.Store(true)
				if err := callCredentialRoute(context.Background(), client, route); err != nil {
					t.Fatal(err)
				}
				data, err := readCredentialFile(path, "")
				if err != nil {
					t.Fatal(err)
				}
				entry, _, err := data.entry("work", "")
				if err != nil || entry.AccessToken != "rotated-access" ||
					entry.RefreshToken != "rotated-refresh" || exchanges.Load() != 1 {
					t.Fatalf("persisted entry=%+v exchanges=%d error=%v", entry, exchanges.Load(), err)
				}
				slowAPI.Store(true)
				client.http.Timeout = httpClient.Timeout
				if err := callCredentialRoute(context.Background(), client, route); !errors.Is(err, context.DeadlineExceeded) {
					t.Fatalf("API timeout was not retained: %v", err)
				}
				if httpClient.Timeout != 20*time.Millisecond || operations.Load() < 2 {
					t.Fatal("caller client changed or later API calls were not sent")
				}
			})
		}
	}
}

func TestCredentialWaitTimeoutPreservesRetryabilityDuringRefresh(t *testing.T) {
	for _, test := range []struct{ route, state string }{
		{"json", "in progress"}, {"upload", "in progress"}, {"download", "in progress"},
		{"json", "malformed"}, {"json", "missing"}, {"json", "invalid refresh"},
	} {
		t.Run(test.route+"/"+test.state, func(t *testing.T) {
			path := credentialHome(t)
			var operations atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				operations.Add(1)
				if r.Header.Get("Authorization") != "Bearer rotated-access" {
					t.Error("request did not use the completed refresh")
				}
				if test.route == "upload" {
					w.WriteHeader(201)
					_ = json.NewEncoder(w).Encode(fileReceipt([]byte("document")))
				} else if test.route == "download" {
					_, _ = io.WriteString(w, "document")
				} else {
					_, _ = io.WriteString(w, `{}`)
				}
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, 30)
			data, err := readCredentialFile(path, "")
			if err != nil {
				t.Fatal(err)
			}
			var fields map[string]json.RawMessage
			if err := json.Unmarshal(data.profiles["work"], &fields); err != nil {
				t.Fatal(err)
			}
			fields["refresh_token"] = json.RawMessage(`""`)
			if test.state == "invalid refresh" {
				fields["refresh_token"] = json.RawMessage(`"invalid\nrefresh"`)
			}
			data.profiles["work"], _ = json.Marshal(fields)
			if test.state == "missing" {
				delete(data.profiles, "work")
			}
			data.fields["profiles"], _ = json.Marshal(data.profiles)
			pending, _ := json.Marshal(data.fields)
			if test.state == "malformed" {
				pending = []byte(`{`)
			}
			claim, err := acquireCredentialClaim(context.Background(),
				filepath.Join(filepath.Dir(path), ".credentials.lock.d.breaking"), "write", false)
			if err != nil {
				t.Fatal(err)
			}
			defer claim.close()
			retry := DefaultRetryPolicy()
			retry.MaxAttempts = 1
			client := New(Config{Profile: "work", Org: "org", Namespace: "docs", Retry: &retry})
			var reads atomic.Int32
			// Publish the peer's pending credentials after the locked reread.
			// The existing two-second reservation timeout reaches the same
			// fallback as the ninety-second credentials-lock timeout.
			client.auth.now = func() time.Time {
				if reads.Add(1) == 2 {
					if err := os.WriteFile(path, pending, 0600); err != nil {
						t.Error(err)
					}
				}
				return time.Now()
			}
			err = callCredentialRoute(WithRequestID(context.Background(), "waiting-request"), client, test.route)
			var failure *Error
			if !errors.As(err, &failure) || operations.Load() != 0 {
				t.Fatalf("operations=%d error=%v", operations.Load(), err)
			}
			if test.state != "in progress" {
				if failure.Code != "AUTH_INVALID" || failure.Retryable {
					t.Fatalf("invalid profile error=%v", err)
				}
				return
			}
			if failure.Code != "AUTH_UNAVAILABLE" || !failure.Retryable || failure.authTerminal ||
				!errors.Is(err, context.DeadlineExceeded) || failure.RequestID != "waiting-request" {
				t.Errorf("wait timeout error=%v", err)
			}
			claim.close()
			saveTestSession(t, path, server.URL, 3600)
			completed, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			completed = []byte(strings.ReplaceAll(strings.ReplaceAll(string(completed),
				"old-access", "rotated-access"), "old-refresh", "rotated-refresh"))
			if err := os.WriteFile(path, completed, 0600); err != nil {
				t.Fatal(err)
			}
			client.auth.now = time.Now
			if err := callCredentialRoute(context.Background(), client, test.route); err != nil || operations.Load() != 1 {
				t.Fatalf("completed refresh: operations=%d error=%v", operations.Load(), err)
			}
		})
	}
}

func TestCredentialRefreshLatencyDoesNotExtendExpiry(t *testing.T) {
	for _, route := range []string{"json", "upload", "download"} {
		t.Run(route, func(t *testing.T) {
			path := credentialHome(t)
			saveTestSession(t, path, "http://example.invalid", -1)
			base := time.Now().Truncate(time.Second)
			var elapsed atomic.Int64
			var discoveries, operations atomic.Int32
			transport := retryRoundTripper(func(req *http.Request) (*http.Response, error) {
				status, body := 200, `{}`
				switch req.URL.Path {
				case "/.well-known/oauth-authorization-server":
					if discoveries.Add(1) > 1 {
						status = 503
					} else {
						body = `{"device_authorization_endpoint":"http://example.invalid/device","token_endpoint":"http://example.invalid/token","revocation_endpoint":"http://example.invalid/revoke"}`
					}
				case "/token":
					elapsed.Store(20)
					body = `{"access_token":"new-access","refresh_token":"new-refresh","expires_in":60}`
				default:
					operations.Add(1)
					if elapsed.Load() >= 60 {
						t.Error("request sent an expired access token")
					}
					if route == "upload" {
						status = 201
						raw, _ := json.Marshal(fileReceipt([]byte("document")))
						body = string(raw)
					} else if route == "download" {
						body = "document"
					}
				}
				return &http.Response{StatusCode: status, Header: make(http.Header),
					Body: io.NopCloser(strings.NewReader(body))}, nil
			})
			retry := DefaultRetryPolicy()
			retry.MaxAttempts = 1
			client := New(Config{Profile: "work", Org: "org", Namespace: "docs", Retry: &retry,
				HTTPClient: &http.Client{Transport: transport}})
			client.auth.now = func() time.Time { return base.Add(time.Duration(elapsed.Load()) * time.Second) }
			if err := callCredentialRoute(context.Background(), client, route); err != nil {
				t.Fatal(err)
			}
			elapsed.Store(70)
			err := callCredentialRoute(context.Background(), client, route)
			var failure *Error
			if !errors.As(err, &failure) || failure.Code != "AUTH_UNAVAILABLE" || operations.Load() != 1 {
				t.Fatalf("operations=%d error=%v", operations.Load(), err)
			}
		})
	}
}

func assertSpentCredentialFile(t *testing.T, before, after []byte) {
	t.Helper()
	var expected, actual map[string]any
	if err := json.Unmarshal(before, &expected); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(after, &actual); err != nil {
		t.Fatal(err)
	}
	expected["profiles"].(map[string]any)["work"].(map[string]any)["refresh_token"] = ""
	if !reflect.DeepEqual(expected, actual) {
		t.Fatal("spent credentials changed fields other than the refresh token")
	}
}

func TestCredentialPreExchangePersistenceFailureSendsNothing(t *testing.T) {
	path := credentialHome(t)
	var exchanges atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/.well-known/oauth-authorization-server" {
			if err := os.Rename(path, path+".saved"); err != nil {
				t.Error(err)
			}
			if err := os.Mkdir(path, 0700); err != nil {
				t.Error(err)
			}
			serveDiscovery(w, r)
		} else {
			exchanges.Add(1)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, -1)
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	_, err = New(Config{Profile: "work"}).Get(context.Background(), "key")
	var failure *Error
	if !errors.As(err, &failure) || failure.Retryable || exchanges.Load() != 0 {
		t.Fatalf("error=%v exchanges=%d", err, exchanges.Load())
	}
	after, err := os.ReadFile(path + ".saved")
	if err != nil || string(before) != string(after) {
		t.Fatalf("original credentials changed: %v", err)
	}
}

func TestCredentialLockWaiterRejectsSpentSession(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "http://example.invalid", 30)
	lock, err := acquireCredentialLock(context.Background(), filepath.Dir(path))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if lock != nil {
			lock.close()
		}
	}()
	client := New(Config{Profile: "work", HTTPClient: &http.Client{Transport: retryRoundTripper(
		func(*http.Request) (*http.Response, error) {
			t.Error("waiter sent an HTTP request")
			return nil, errors.New("unexpected request")
		})}})
	initialRead := make(chan struct{})
	client.auth.now = func() time.Time {
		close(initialRead)
		return time.Now()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { _, err := client.Get(ctx, "key"); done <- err }()
	<-initialRead
	if err := lock.reserve(ctx); err != nil {
		t.Fatal(err)
	}
	data, err := readCredentialFile(path, "")
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data.profiles["work"], &fields); err != nil {
		t.Fatal(err)
	}
	fields["refresh_token"] = json.RawMessage(`""`)
	data.profiles["work"], _ = json.Marshal(fields)
	if err := client.auth.write(data, lock); err != nil {
		t.Fatal(err)
	}
	// Release before waiting for the blocked worker, but keep deferred cleanup
	// for every earlier failure.
	lock.close()
	lock = nil
	var failure *Error
	if err := <-done; !errors.As(err, &failure) || failure.Code != "AUTH_INVALID" {
		t.Fatalf("waiter error=%v", err)
	}
}

func TestCredentialImplicitSelectionNeverReadsLegacyToken(t *testing.T) {
	path := credentialHome(t)
	if err := os.WriteFile(filepath.Join(filepath.Dir(path), "token"), []byte("private-cli-token"), 0600); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if got := r.Header.Get("Authorization"); got != "" {
			t.Errorf("anonymous request sent credentials: %q", got)
		}
		_, _ = io.WriteString(w, `{"found":false}`)
	}))
	defer server.Close()
	for _, saved := range []bool{false, true} {
		if saved {
			saveTestSession(t, path, "https://another.example", 3600)
			t.Setenv("LOOM_PROFILE", "work")
		}
		if _, err := New(Config{BaseURL: server.URL}).Get(context.Background(), "key"); err != nil {
			t.Fatal(err)
		}
	}
}

func TestCredentialLostRefreshStopsSubsequentCallers(t *testing.T) {
	for _, route := range []string{"json", "upload", "download"} {
		for _, mode := range []string{"expired", "live margin", "after 401"} {
			t.Run(route+"/"+mode, func(t *testing.T) {
				path := credentialHome(t)
				var exchanges, operations atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					switch r.URL.Path {
					case "/.well-known/oauth-authorization-server":
						serveDiscovery(w, r)
					case "/oauth/token":
						exchanges.Add(1)
						conn, _, err := w.(http.Hijacker).Hijack()
						if err != nil {
							t.Error(err)
							return
						}
						_ = conn.Close()
					default:
						operations.Add(1)
						w.WriteHeader(401)
					}
				}))
				defer server.Close()
				seconds := int64(-1)
				if mode == "live margin" {
					seconds = 30
				} else if mode == "after 401" {
					seconds = 3600
				}
				saveTestSession(t, path, server.URL, seconds)
				cfg := Config{Profile: "work", Org: "org", Namespace: "docs"}
				client := New(cfg)
				if err := callCredentialRoute(context.Background(), client, route); err == nil {
					t.Fatal("lost refresh succeeded")
				}
				for _, next := range []*Client{client, client.WithRun("run"), New(cfg)} {
					var failure *Error
					err := callCredentialRoute(context.Background(), next, route)
					if !errors.As(err, &failure) || failure.Code != "AUTH_INVALID" {
						t.Errorf("subsequent caller error=%v", err)
					}
				}
				wantOps := int32(0)
				if mode == "after 401" {
					wantOps = 1
				}
				if exchanges.Load() != 1 || operations.Load() != wantOps {
					t.Fatalf("exchanges=%d operations=%d", exchanges.Load(), operations.Load())
				}
			})
		}
	}
}

func TestCredentialAnonymousRequestWithoutHome(t *testing.T) {
	credentialHome(t)
	t.Setenv("HOME", "")
	t.Setenv("USERPROFILE", "")
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Error("anonymous request carried authorization")
		}
		_, _ = io.WriteString(w, `{"found":false}`)
	}))
	defer server.Close()
	if _, err := New(Config{BaseURL: server.URL}).Get(context.Background(), "key"); err != nil {
		t.Fatal(err)
	}
	if client := New(Config{Profile: "work"}); client.authErr == nil {
		t.Fatal("explicit profile without home succeeded")
	}
}

func TestCredentialStoredQueryUsesServerPath(t *testing.T) {
	path := credentialHome(t)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/proxy/v1/memory.get" || r.URL.RawQuery != "" {
			t.Errorf("operation URL=%s", r.URL)
		}
		if r.Header.Get("Authorization") != "Bearer old-access" {
			t.Error("stored token was not selected")
		}
		_, _ = io.WriteString(w, `{"found":false}`)
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL+"/proxy?login=1", 3600)
	t.Setenv("LOOM_PROFILE", "work")
	for _, cfg := range []Config{{Profile: "work"}, {BaseURL: server.URL + "/proxy"}} {
		if _, err := New(cfg).Get(context.Background(), "key"); err != nil {
			t.Fatal(err)
		}
	}
}

func TestCredential401PreservesCallerIDAndResponseMetadata(t *testing.T) {
	path := credentialHome(t)
	var ids []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			serveDiscovery(w, r)
		case "/oauth/token":
			serveRefresh(t, w, r)
		default:
			ids = append(ids, r.Header.Get("X-Request-Id"))
			if len(ids) == 1 {
				w.Header().Set("X-Request-Id", "refusal-id")
				w.WriteHeader(401)
				return
			}
			w.Header().Set("X-Request-Id", "success-id")
			_, _ = io.WriteString(w, `{"found":false}`)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 3600)
	ctx, capture := WithResponseMetadata(WithRequestID(context.Background(), "caller-id"))
	if _, err := New(Config{Profile: "work"}).Get(ctx, "key"); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(ids, []string{"caller-id", "caller-id"}) || capture.Snapshot().RequestID != "success-id" {
		t.Fatalf("request IDs=%v response metadata=%+v", ids, capture.Snapshot())
	}
}
