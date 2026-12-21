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
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func credentialHome(t *testing.T) string {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("USERPROFILE", home)
	t.Setenv("LOOM_API_KEY", "")
	t.Setenv("LOOM_BASE_URL", "")
	t.Setenv("LOOM_PROFILE", "")
	if err := os.Mkdir(filepath.Join(home, ".loom"), 0700); err != nil {
		t.Fatal(err)
	}
	return filepath.Join(home, ".loom", "credentials")
}

func saveTestSession(t *testing.T, path, server string, seconds int64) {
	t.Helper()
	data := map[string]any{
		"unknown": map[string]any{"keep": true},
		"profiles": map[string]any{
			"work": map[string]any{
				"server": server, "access_token": "old-access", "refresh_token": "old-refresh",
				"expires_at": time.Now().Unix() + seconds, "session": "session-1", "marked": true, "extra": 7,
			},
			"other": map[string]any{"untouched": "yes"},
		},
	}
	raw, err := json.Marshal(data)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
}

func serveDiscovery(w http.ResponseWriter, r *http.Request) {
	origin := "http://" + r.Host
	_ = json.NewEncoder(w).Encode(map[string]string{
		"device_authorization_endpoint": origin + "/oauth/device",
		"token_endpoint":                origin + "/oauth/token", "revocation_endpoint": origin + "/oauth/revoke",
	})
}

func serveRefresh(t *testing.T, w http.ResponseWriter, r *http.Request) {
	t.Helper()
	if err := r.ParseForm(); err != nil {
		t.Error(err)
	}
	if r.Form.Get("grant_type") != "refresh_token" || r.Form.Get("client_id") != "loom-cli" ||
		r.Form.Get("refresh_token") != "old-refresh" {
		t.Errorf("unexpected refresh form: %v", r.Form)
	}
	w.Header().Set("Loom-Sessions", "1")
	_, _ = io.WriteString(w, `{"access_token":"new-access","refresh_token":"new-refresh","expires_in":3600}`)
}

func TestCredentialSelection(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "https://example.org/base", 3600)
	for _, test := range []struct {
		name                        string
		cfg                         Config
		apiEnv, baseEnv, profileEnv string
		wantServer, wantKey         string
		wantSession, wantError      bool
	}{
		{"explicit profile beats env", Config{Profile: "work"}, "env-key", "https://elsewhere", "", "https://example.org/base", "", true, false},
		{"explicit key conflict", Config{Profile: "work", APIKey: "key"}, "", "", "", "", "", false, true},
		{"base conflict", Config{Profile: "work", BaseURL: "https://elsewhere"}, "", "", "", "", "", false, true},
		{"matching base", Config{Profile: "work", BaseURL: "https://EXAMPLE.org:443/base/"}, "", "", "", "https://example.org/base", "", true, false},
		{"missing explicit", Config{Profile: "absent"}, "", "", "", "", "", false, true},
		{"static config", Config{APIKey: "key", BaseURL: "https://example.org/base"}, "env", "", "work", "https://example.org/base", "key", false, false},
		{"static env", Config{BaseURL: "https://example.org/base"}, "env", "", "work", "https://example.org/base", "env", false, false},
		{"automatic match", Config{BaseURL: "https://example.org/base"}, "", "", "work", "https://example.org/base", "", true, false},
		{"automatic mismatch", Config{BaseURL: "https://elsewhere"}, "", "", "work", "https://elsewhere", "", false, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			t.Setenv("LOOM_API_KEY", test.apiEnv)
			t.Setenv("LOOM_BASE_URL", test.baseEnv)
			t.Setenv("LOOM_PROFILE", test.profileEnv)
			client := New(test.cfg)
			if (client.authErr != nil) != test.wantError {
				t.Fatalf("authErr=%v", client.authErr)
			}
			if test.wantError {
				return
			}
			if client.baseURL != test.wantServer || client.apiKey != test.wantKey || (client.auth != nil) != test.wantSession {
				t.Fatalf("server=%s key=%s session=%v", client.baseURL, client.apiKey, client.auth != nil)
			}
		})
	}
}

func TestCredentialFallbackAndMalformedFiles(t *testing.T) {
	path := credentialHome(t)
	tokenPath := filepath.Join(filepath.Dir(path), "token")
	if err := os.WriteFile(tokenPath, []byte(" cli-key \nignored"), 0600); err != nil {
		t.Fatal(err)
	}
	if got := New(Config{}).apiKey; got != "" {
		t.Fatalf("key=%q", got)
	}
	if err := os.WriteFile(path, []byte("not JSON"), 0600); err != nil {
		t.Fatal(err)
	}
	if client := New(Config{}); client.authErr == nil || client.apiKey != "" {
		t.Fatal("malformed credentials fell back")
	}
	if client := New(Config{APIKey: "explicit"}); client.authErr != nil || client.apiKey != "explicit" {
		t.Fatal("static key read malformed file")
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(tokenPath); err != nil {
		t.Fatal(err)
	}
	if client := New(Config{}); client.authErr != nil || client.apiKey != "" || client.auth != nil {
		t.Fatal("missing files are not anonymous")
	}
}

func TestCredentialServerMatching(t *testing.T) {
	for _, test := range []struct {
		a, b string
		same bool
	}{
		{"https://BÜCHER.example/base/", "https://xn--bcher-kva.example:443/base", true},
		{"http://[::1]", "http://[::1]:80/", true},
		{"https://example/a%2Fb", "https://example/a/b", false},
		{"http://example", "https://example", false},
		{"https://example/a", "https://example/b", false},
		{"https://user@example", "https://example", false},
		{"https://example/?x=1", "https://example", true},
	} {
		if got := sameCredentialServer(test.a, test.b); got != test.same {
			t.Errorf("%s vs %s=%v", test.a, test.b, got)
		}
	}
}

func TestCredentialRefreshWritesRotationAndPreservesFields(t *testing.T) {
	path := credentialHome(t)
	var refreshes atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			serveDiscovery(w, r)
		case "/oauth/token":
			refreshes.Add(1)
			serveRefresh(t, w, r)
		case "/v1/memory.get":
			if r.Header.Get("Authorization") != "Bearer new-access" {
				t.Error("operation used stale access token")
			}
			_, _ = io.WriteString(w, `{}`)
		default:
			t.Errorf("unexpected path %s", r.URL.Path)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 10)
	client := New(Config{Profile: "work"})
	if _, err := client.Get(context.Background(), "key"); err != nil {
		t.Fatal(err)
	}
	if _, err := client.Get(context.Background(), "key"); err != nil {
		t.Fatal(err)
	}
	data, err := readCredentialFile(path, "")
	if err != nil {
		t.Fatal(err)
	}
	entry, _, err := data.entry("work", "")
	if err != nil || entry.AccessToken != "new-access" || entry.RefreshToken != "new-refresh" || entry.Session != "session-1" || !entry.Marked {
		t.Fatalf("entry=%+v err=%v", entry, err)
	}
	var fields map[string]json.RawMessage
	_ = json.Unmarshal(data.profiles["work"], &fields)
	var other map[string]string
	_ = json.Unmarshal(data.profiles["other"], &other)
	if string(fields["extra"]) != "7" || other["untouched"] != "yes" || len(data.fields["unknown"]) == 0 || refreshes.Load() != 1 {
		t.Fatalf("fields lost or duplicate refresh: %v", data)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm()&0077 != 0 {
		t.Fatal("credentials permissions widened")
	}
}

func TestCredentialProfileMutationFailsClosed(t *testing.T) {
	for _, change := range []string{"missing", "moved", "malformed", "same-server-login"} {
		t.Run(change, func(t *testing.T) {
			path := credentialHome(t)
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				if r.Header.Get("Authorization") != "Bearer replacement" {
					t.Error("did not reread login")
				}
				_, _ = io.WriteString(w, `{}`)
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, 3600)
			client := New(Config{Profile: "work"})
			switch change {
			case "missing":
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			case "moved":
				saveTestSession(t, path, "https://elsewhere", 3600)
			case "malformed":
				if err := os.WriteFile(path, []byte("bad"), 0600); err != nil {
					t.Fatal(err)
				}
			default:
				raw, _ := os.ReadFile(path)
				if err := os.WriteFile(path, []byte(strings.ReplaceAll(string(raw), "old-access", "replacement")), 0600); err != nil {
					t.Fatal(err)
				}
			}
			_, err := client.Get(context.Background(), "key")
			if change == "same-server-login" {
				if err != nil || calls.Load() != 1 {
					t.Fatalf("calls=%d err=%v", calls.Load(), err)
				}
			} else if err == nil || calls.Load() != 0 {
				t.Fatalf("calls=%d err=%v", calls.Load(), err)
			}
		})
	}
}

func TestCredential401PreservesBodyAndCountsMixedRetries(t *testing.T) {
	path := credentialHome(t)
	var counts []string
	var bodies [][]byte
	var keys, ids, runs []string
	var refreshes int
	statuses := []int{401, 503, 429, 200}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			serveDiscovery(w, r)
		case "/oauth/token":
			refreshes++
			serveRefresh(t, w, r)
		default:
			counts = append(counts, r.Header.Get("X-Loom-Retry-Count"))
			raw, _ := io.ReadAll(r.Body)
			bodies = append(bodies, raw)
			keys = append(keys, r.Header.Get("Idempotency-Key"))
			ids = append(ids, r.Header.Get("X-Request-Id"))
			runs = append(runs, r.Header.Get("X-Loom-Run-Id"))
			wantToken := "Bearer new-access"
			if len(counts) == 1 {
				wantToken = "Bearer old-access"
			}
			if r.Header.Get("Authorization") != wantToken {
				t.Error("unexpected attempt token")
			}
			w.Header().Set("Retry-After", "0.001")
			w.WriteHeader(statuses[len(counts)-1])
			_, _ = io.WriteString(w, `{}`)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 3600)
	retry := DefaultRetryPolicy()
	retry.MaxAttempts = 2
	retry.Backoff = 0
	client := New(Config{Profile: "work", Retry: &retry}).WithRun("run-1")
	ctx, metadata := WithResponseMetadata(WithRequestID(WithIdempotencyKey(context.Background(), "stable-key"), "request-1"))
	if _, err := client.Get(ctx, "key"); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(counts, []string{"0", "1", "2", "3"}) || metadata.Snapshot().Attempts != 4 || refreshes != 1 {
		t.Fatalf("counts=%v metadata=%+v refreshes=%d", counts, metadata.Snapshot(), refreshes)
	}
	for i := range bodies {
		if string(bodies[i]) != string(bodies[0]) || keys[i] != "stable-key" || ids[i] != "request-1" || runs[i] != "run-1" {
			t.Fatal("authentication replay changed request")
		}
	}
}

func TestCredentialSecond401IsTerminalWithSelectedStatus(t *testing.T) {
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
			calls.Add(1)
			w.WriteHeader(401)
			_, _ = io.WriteString(w, `{"detail":{"code":"AUTH_INVALID","retryable":true}}`)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 3600)
	retry := DefaultRetryPolicy()
	retry.RetryStatuses = []int{401}
	_, err := New(Config{Profile: "work", Retry: &retry}).Get(context.Background(), "key")
	var failure *Error
	if !errors.As(err, &failure) || failure.Retryable || calls.Load() != 2 || refreshes.Load() != 1 {
		t.Fatalf("calls=%d refresh=%d err=%v", calls.Load(), refreshes.Load(), err)
	}
}

func TestCredentialExchangeFailuresAreTerminalAndPreserveFile(t *testing.T) {
	for _, test := range []struct {
		name, body       string
		status           int
		sessions, forget bool
	}{
		{"bad json", "bad", 200, true, false},
		{"missing refresh", `{"access_token":"new"}`, 200, true, false},
		{"control access token", `{"access_token":"new\naccess","refresh_token":"new"}`, 200, true, false},
		{"control refresh token", `{"access_token":"new","refresh_token":"new\u0000refresh"}`, 200, true, false},
		{"null expiry", `{"access_token":"new","refresh_token":"new","expires_in":null}`, 200, true, false},
		{"zero expiry", `{"access_token":"new","refresh_token":"new","expires_in":0}`, 200, true, false},
		{"expired session", `{"error":"invalid_grant"}`, 400, true, true},
		{"lost response", "", 0, true, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			path := credentialHome(t)
			var exchanges, operations atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/.well-known/oauth-authorization-server":
					serveDiscovery(w, r)
				case "/oauth/token":
					exchanges.Add(1)
					if test.status == 0 {
						conn, _, err := w.(http.Hijacker).Hijack()
						if err != nil {
							t.Error(err)
							return
						}
						_ = conn.Close()
						return
					}
					if test.sessions {
						w.Header().Set("Loom-Sessions", "1")
					}
					w.WriteHeader(test.status)
					_, _ = io.WriteString(w, test.body)
				default:
					operations.Add(1)
					_, _ = io.WriteString(w, `{}`)
				}
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, -1)
			before, _ := os.ReadFile(path)
			retry := DefaultRetryPolicy()
			retry.MaxAttempts = 1
			_, err := New(Config{Profile: "work", Retry: &retry}).Get(WithIdempotencyKey(context.Background(), "user-key"), "key")
			var failure *Error
			if !errors.As(err, &failure) {
				t.Fatalf("err=%v", err)
			}
			if failure.Retryable {
				t.Fatal("uncertain refresh marked retryable")
			}
			if exchanges.Load() != 1 || operations.Load() != 0 {
				t.Fatalf("exchange=%d op=%d", exchanges.Load(), operations.Load())
			}
			after, _ := os.ReadFile(path)
			if test.forget {
				data, err := readCredentialFile(path, "")
				if err != nil {
					t.Fatal(err)
				}
				if _, exists := data.profiles["work"]; exists || len(data.profiles["other"]) == 0 {
					t.Fatal("invalid_grant deleted wrong profiles")
				}
			} else {
				assertSpentCredentialFile(t, before, after)
			}
		})
	}
}

func TestCredentialConcurrentClientsAndWithRunRefreshOnce(t *testing.T) {
	path := credentialHome(t)
	var refreshes atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			serveDiscovery(w, r)
		case "/oauth/token":
			refreshes.Add(1)
			serveRefresh(t, w, r)
		default:
			if r.Header.Get("Authorization") != "Bearer new-access" {
				t.Error("concurrent caller used old token")
			}
			_, _ = io.WriteString(w, `{}`)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 0)
	parent := New(Config{Profile: "work"})
	if parent.auth != parent.WithRun("r").auth {
		t.Fatal("WithRun copied auth state")
	}
	start := make(chan struct{})
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		client := New(Config{Profile: "work"})
		if i%2 == 0 {
			client = parent.WithRun(strconv.Itoa(i))
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			if _, err := client.Get(context.Background(), "key"); err != nil {
				t.Error(err)
			}
		}()
	}
	close(start)
	wg.Wait()
	if refreshes.Load() != 1 {
		t.Fatalf("refreshes=%d", refreshes.Load())
	}
}

func TestCredentialCancellationDuringExchangeStillPersists(t *testing.T) {
	path := credentialHome(t)
	started, release := make(chan struct{}), make(chan struct{})
	var operations atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			serveDiscovery(w, r)
		case "/oauth/token":
			close(started)
			<-release
			serveRefresh(t, w, r)
		default:
			operations.Add(1)
			_, _ = io.WriteString(w, `{}`)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 0)
	client := New(Config{Profile: "work"})
	ctx, cancel := context.WithCancel(context.Background())
	result := make(chan error, 1)
	go func() { _, err := client.Get(ctx, "key"); result <- err }()
	<-started
	cancel()
	select {
	case err := <-result:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("err=%v", err)
		}
	case <-time.After(time.Second):
		close(release)
		t.Fatal("caller cancellation waited for exchange")
	}
	waiter := make(chan error, 1)
	go func() { _, err := client.WithRun("waiter").Get(context.Background(), "key"); waiter <- err }()
	close(release)
	if err := <-waiter; err != nil {
		t.Fatal(err)
	}
	if operations.Load() != 1 {
		t.Fatalf("cancelled caller sent an operation; calls=%d", operations.Load())
	}
	data, err := readCredentialFile(path, "")
	if err != nil {
		t.Fatal(err)
	}
	entry, _, _ := data.entry("work", "")
	if entry.RefreshToken != "new-refresh" {
		t.Fatal("cancelled exchange lost new refresh token")
	}
}
