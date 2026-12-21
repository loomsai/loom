package loom

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// writeCredentials replaces the credentials file at path with raw.
func writeCredentials(t *testing.T, path, raw string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(raw), 0600); err != nil {
		t.Fatal(err)
	}
}

// signInClient is a client on cfg that makes one attempt per call through h.
func signInClient(cfg Config, h *http.Client) *Client {
	retry := DefaultRetryPolicy()
	retry.MaxAttempts = 1
	cfg.HTTPClient, cfg.Retry = h, &retry
	return New(cfg)
}

// assertCredentialError fails unless err is an *Error of status, code and message.
func assertCredentialError(t *testing.T, err error, status int, code, message string) {
	t.Helper()
	var e *Error
	if !errors.As(err, &e) {
		t.Errorf("error = %v, want an *Error", err)
		return
	}
	if e.Status != status || e.Code != code || e.Message != message {
		t.Errorf("error = %d %s: %s\n want %d %s: %s", e.Status, e.Code, e.Message, status, code, message)
	}
}

func TestACredentialErrorAtNewNamesTheSignInOfItsProfileAndServer(t *testing.T) {
	const (
		notJSON    = "not JSON"
		workAlone  = `{"profiles":{"work":{"server":"https://loom.work.example"}}}`
		defaultRow = `{"profiles":{"default":{"server":"https://loom.work.example"}}}`
		// A file that holds a session of the profile work and none of absent.
		workSession = ""
	)
	for _, tc := range []struct {
		name, file          string
		cfg                 Config
		profileEnv, baseEnv string
		message             string
		absent              []string
	}{
		{
			"no option, a file that is no JSON", notJSON, Config{}, "", "",
			"invalid credentials file; run `loom login --server http://localhost:7777 --profile default` again", nil,
		},
		{
			"a profile, a file that is no JSON", notJSON, Config{Profile: "work"}, "", "",
			"invalid credentials file; run `loom login --profile work` again", nil,
		},
		{
			"the environment's profile and server, a file that is no JSON", notJSON, Config{}, "staging", "https://loom.staging.example",
			"invalid credentials file; run `loom login --server https://loom.staging.example --profile staging` again", nil,
		},
		{
			"a server, a file that is no JSON", notJSON, Config{BaseURL: "https://loom.work.example"}, "", "",
			"invalid credentials file; run `loom login --server https://loom.work.example --profile default` again", nil,
		},
		{
			"a profile whose entry holds a server alone", workAlone, Config{Profile: "work"}, "", "",
			"invalid session credentials; run `loom login --profile work` again", nil,
		},
		{
			"a server, the default entry holds a server alone", defaultRow, Config{BaseURL: "https://loom.work.example"}, "", "",
			"invalid session credentials; run `loom login --server https://loom.work.example --profile default` again", nil,
		},
		{
			"a profile that is not signed in", workSession, Config{Profile: "absent"}, "", "",
			"profile is not signed in; run `loom login --profile absent`", nil,
		},
		{
			"a profile that is not signed in, a server", workSession,
			Config{Profile: "absent", BaseURL: "https://loom.staging.example"}, "", "",
			"profile is not signed in; run `loom login --server https://loom.staging.example --profile absent`", nil,
		},
		{
			"a profile that is not signed in, the environment's server", workSession,
			Config{Profile: "absent"}, "", "https://loom.env.example",
			"profile is not signed in; run `loom login --profile absent`", nil,
		},
		{
			"a profile that is not signed in, a server with user information, a query and a fragment", workSession,
			Config{Profile: "absent", BaseURL: "https://ci:made-up@loom.example/base?key=word#frag"}, "", "",
			"profile is not signed in; run `loom login --server https://loom.example/base --profile absent`", nil,
		},
		{
			// No call can be sent to this address, and no error holds a part of it.
			"an address that is no http or https URL, a file that is no JSON", notJSON,
			Config{BaseURL: "ftp://ci:made-up@loom.example/base?key=word#frag"}, "", "",
			"invalid credentials file; run `loom login --server '<server-url>' --profile default` again",
			[]string{"loom.example", "/base", "ftp"},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := credentialHome(t)
			t.Setenv("LOOM_PROFILE", tc.profileEnv)
			t.Setenv("LOOM_BASE_URL", tc.baseEnv)
			if tc.file == workSession {
				saveTestSession(t, path, "https://loom.work.example", 3600)
			} else {
				writeCredentials(t, path, tc.file)
			}
			var sent atomic.Int32
			_, err := signInClient(tc.cfg, countingHTTPClient(&sent)).Get(context.Background(), "release_window")
			assertCredentialError(t, err, 401, "AUTH_INVALID", tc.message)
			if n := sent.Load(); n != 0 {
				t.Errorf("the HTTP client was called %d times", n)
			}
			assertNoAddressPart(t, err, tc.absent...)
		})
	}
}

func TestACredentialErrorOfASessionNamesTheSignInOfItsProfileAndServer(t *testing.T) {
	// No row sends a request: each fails when the client reads its session.
	server := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		t.Errorf("a request was sent: %s %s", r.Method, r.URL.Path)
	}))
	defer server.Close()
	base := server.URL + "/base"
	entry := func(fields map[string]any) string {
		raw, err := json.Marshal(map[string]any{"profiles": map[string]any{"work": fields}})
		if err != nil {
			t.Fatal(err)
		}
		return string(raw)
	}
	for _, tc := range []struct {
		name       string
		cfg        Config
		profileEnv string
		change     func(t *testing.T, path string)
		message    string
	}{
		{
			"the file removed", Config{Profile: "work"}, "",
			func(t *testing.T, path string) {
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			},
			"profile is missing or changed server; run `loom login --server " + base + " --profile work`",
		},
		{
			"the profile signed in at another server", Config{Profile: "work"}, "",
			func(t *testing.T, path string) { saveTestSession(t, path, "https://loom.other.example", 3600) },
			"profile is missing or changed server; run `loom login --server " + base + " --profile work`",
		},
		{
			"the file replaced by one that is no JSON", Config{Profile: "work"}, "",
			func(t *testing.T, path string) { writeCredentials(t, path, "bad") },
			"invalid credentials file; run `loom login --server " + base + " --profile work` again",
		},
		{
			"the entry replaced by one that holds a server alone", Config{Profile: "work"}, "",
			func(t *testing.T, path string) { writeCredentials(t, path, entry(map[string]any{"server": base})) },
			"invalid session credentials; run `loom login --server " + base + " --profile work` again",
		},
		{
			"an empty refresh token and an expired access token", Config{Profile: "work"}, "",
			func(t *testing.T, path string) {
				writeCredentials(t, path, entry(map[string]any{
					"server": base, "access_token": "old-access", "refresh_token": "",
					"expires_at": time.Now().Unix() - 60, "session": "session-1",
				}))
			},
			"session has no usable refresh token; run `loom login --server " + base + " --profile work`",
		},
		{
			// The session holds the address the client was given, without its query.
			"a session found through the environment's profile, the file removed",
			Config{BaseURL: base + "/?key=word"}, "work",
			func(t *testing.T, path string) {
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			},
			"profile is missing or changed server; run `loom login --server " + base + "/ --profile work`",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := credentialHome(t)
			t.Setenv("LOOM_PROFILE", tc.profileEnv)
			saveTestSession(t, path, base, 3600)
			client := signInClient(tc.cfg, directHTTPClient(t))
			tc.change(t, path)
			_, err := client.Get(context.Background(), "release_window")
			assertCredentialError(t, err, 401, "AUTH_INVALID", tc.message)
			assertNoAddressPart(t, err)
		})
	}
}

func TestARefusedOrUnansweredRenewalNamesTheSignInOfItsSession(t *testing.T) {
	for _, tc := range []struct {
		name   string
		answer func(w http.ResponseWriter)
		status int
		code   string
		// message holds %s where the text names the session's server.
		message string
		dropped bool
	}{
		{
			"the exchange got no answer",
			func(w http.ResponseWriter) {
				if conn, _, err := w.(http.Hijacker).Hijack(); err == nil {
					_ = conn.Close()
				}
			},
			503, "AUTH_UNAVAILABLE", "session exchange failed; run `loom login --server %s --profile work` if it persists", false,
		},
		{
			"a refusal of a build that predates the session",
			func(w http.ResponseWriter) { w.WriteHeader(http.StatusBadRequest) },
			503, "AUTH_UNAVAILABLE",
			"server build predates this session; retry or run `loom login --server %s --profile work` if it persists", false,
		},
		{
			// The entry is dropped before the error returns: only the text says where it signed in.
			"the session ended",
			func(w http.ResponseWriter) {
				w.Header().Set("Loom-Sessions", "1")
				w.WriteHeader(http.StatusBadRequest)
				_, _ = w.Write([]byte(`{"error":"invalid_grant"}`))
			},
			401, "AUTH_INVALID", "session ended; run `loom login --server %s --profile work`", true,
		},
		{
			"the renewal was refused",
			func(w http.ResponseWriter) {
				w.Header().Set("Loom-Sessions", "1")
				w.WriteHeader(http.StatusUnauthorized)
			},
			401, "AUTH_INVALID", "session was refused; run `loom login --server %s --profile work`", false,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := credentialHome(t)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/.well-known/oauth-authorization-server":
					serveDiscovery(w, r)
				case "/oauth/token":
					tc.answer(w)
				default:
					t.Errorf("a request was sent: %s %s", r.Method, r.URL.Path)
				}
			}))
			defer server.Close()
			// The stored access token has expired, so the call renews the session first.
			saveTestSession(t, path, server.URL, -60)
			_, err := signInClient(Config{Profile: "work"}, directHTTPClient(t)).Get(context.Background(), "release_window")
			assertCredentialError(t, err, tc.status, tc.code, fmt.Sprintf(tc.message, server.URL))
			raw, readErr := os.ReadFile(path)
			var file struct {
				Profiles map[string]json.RawMessage `json:"profiles"`
			}
			if readErr != nil || json.Unmarshal(raw, &file) != nil {
				t.Fatalf("the credentials file: %v: %s", readErr, raw)
			}
			if _, kept := file.Profiles["work"]; kept == tc.dropped {
				t.Errorf("the file holds the entry = %t: %s", kept, raw)
			}
		})
	}
}

func TestARenewalRefusedWithAccessDeniedGivesTheReasonAndKeepsTheSession(t *testing.T) {
	const (
		reason     = "session renewal was refused: org 'acme' is suspended"
		codeAlone  = "session renewal was refused: access_denied"
		signIn     = "session was refused; run `loom login --server %s --profile work`"
		noRefresh  = "session has no usable refresh token; run `loom login --server %s --profile work`"
		suspension = `{"error":"access_denied","error_description":"org 'acme' is suspended"}`
	)
	for _, tc := range []struct {
		name string
		// marked is the entry's mark before the call, and header says the answer carries
		// Loom-Sessions.
		marked, header bool
		body           string
		// message holds %s where the text names the session's server.
		message string
		// kept says the refusal leaves the stored session as it was.
		kept bool
	}{
		{"the server's reason", true, true, suspension, reason, true},
		{"no description", true, true, `{"error":"access_denied"}`, codeAlone, true},
		{"an empty description", true, true, `{"error":"access_denied","error_description":""}`, codeAlone, true},
		{"a description that is a number", true, true, `{"error":"access_denied","error_description":7}`, codeAlone, true},
		{"another code", true, true, `{"error":"invalid_client"}`, signIn, false},
		// An answer without the header is no Loom build's and proves nothing about the token.
		{"an entry that is not marked, an answer without the header", false, false, suspension, signIn, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := credentialHome(t)
			var lifted atomic.Bool
			var exchanges, operations atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/.well-known/oauth-authorization-server":
					serveDiscovery(w, r)
				case "/oauth/token":
					exchanges.Add(1)
					if !lifted.Load() {
						// The form of every later exchange is checked by serveRefresh.
						if err := r.ParseForm(); err != nil || r.Form.Get("refresh_token") != "old-refresh" {
							t.Errorf("the refused exchange sent %v: %v", r.Form, err)
						}
						if tc.header {
							w.Header().Set("Loom-Sessions", "1")
						}
						w.WriteHeader(http.StatusForbidden)
						_, _ = w.Write([]byte(tc.body))
						return
					}
					serveRefresh(t, w, r)
				default:
					operations.Add(1)
					if got := r.Header.Get("Authorization"); got != "Bearer new-access" {
						t.Errorf("the operation carried %q", got)
					}
					_, _ = w.Write([]byte(`{}`))
				}
			}))
			defer server.Close()
			// The stored access token has expired, so the call renews the session first.
			saveTestSession(t, path, server.URL, -60)
			stored := func() map[string]any {
				t.Helper()
				raw, err := os.ReadFile(path)
				var file map[string]any
				if err != nil || json.Unmarshal(raw, &file) != nil {
					t.Fatalf("the credentials file: %v: %s", err, raw)
				}
				return file
			}
			if !tc.marked {
				file := stored()
				file["profiles"].(map[string]any)["work"].(map[string]any)["marked"] = false
				raw, err := json.Marshal(file)
				if err != nil {
					t.Fatal(err)
				}
				writeCredentials(t, path, string(raw))
			}
			before := stored()
			client := signInClient(Config{Profile: "work"}, directHTTPClient(t))

			_, err := client.Get(context.Background(), "release_window")
			assertCredentialError(t, err, 401, "AUTH_INVALID", strings.ReplaceAll(tc.message, "%s", server.URL))
			var failure *Error
			if errors.As(err, &failure) && (failure.Category != CategoryAuth || failure.Retryable) {
				t.Errorf("category = %s, retryable = %t", failure.Category, failure.Retryable)
			}
			if n, m := exchanges.Load(), operations.Load(); n != 1 || m != 0 {
				t.Errorf("the refused call made %d exchanges and %d operations", n, m)
			}
			after := stored()
			token := after["profiles"].(map[string]any)["work"].(map[string]any)["refresh_token"]
			if tc.kept && !reflect.DeepEqual(before, after) {
				t.Errorf("the refusal changed the file:\n got %v\nwant %v", after, before)
			}
			if !tc.kept && token != "" {
				t.Errorf("the file holds the refresh token %q", token)
			}

			// The server stops refusing: a session that kept its refresh token renews.
			lifted.Store(true)
			_, err = client.Get(context.Background(), "release_window")
			if !tc.kept {
				assertCredentialError(t, err, 401, "AUTH_INVALID", fmt.Sprintf(noRefresh, server.URL))
				if n, m := exchanges.Load(), operations.Load(); n != 1 || m != 0 {
					t.Errorf("the second call left %d exchanges and %d operations", n, m)
				}
				return
			}
			if err != nil {
				t.Errorf("the second call: %v", err)
			}
			if n, m := exchanges.Load(), operations.Load(); n != 2 || m != 1 {
				t.Errorf("the second call left %d exchanges and %d operations", n, m)
			}
		})
	}
}

func TestAWriteThatCannotReplaceTheFileNamesTheSignIn(t *testing.T) {
	path := credentialHome(t)
	// A rename cannot replace a directory that holds a file.
	if err := os.Mkdir(path, 0700); err != nil {
		t.Fatal(err)
	}
	writeCredentials(t, filepath.Join(path, "kept"), "")
	ctx := context.Background()
	lock, err := acquireCredentialLock(ctx, filepath.Dir(path))
	if err != nil {
		t.Fatal(err)
	}
	defer lock.close()
	if err := lock.reserve(ctx); err != nil {
		t.Fatal(err)
	}
	session := &storedSession{path: path, profile: "work", server: "https://loom.work.example", now: time.Now}
	err = session.write(&credentialFile{
		fields: make(map[string]json.RawMessage), profiles: make(map[string]json.RawMessage),
	}, lock)
	assertCredentialError(t, err, 503, "AUTH_UNAVAILABLE",
		"cannot persist refreshed credentials; run `loom login --server https://loom.work.example --profile work`")
}
