package loom

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"sync/atomic"
	"testing"
)

// addressParts are the made-up user information, query and fragment the test addresses carry.
var addressParts = []string{"ci:", "ci@", "made-up", "key=word", "#frag"}

// addressPartIn returns the first of addressParts and extra that text holds, or "".
func addressPartIn(text string, extra ...string) string {
	for _, part := range append(append([]string{}, addressParts...), extra...) {
		if strings.Contains(text, part) {
			return part
		}
	}
	return ""
}

// assertNoAddressPart walks err's chain and fails when the text of an error in it, the
// Message of an *Error or the URL of a *url.Error holds one of addressParts or extra.
func assertNoAddressPart(t *testing.T, err error, extra ...string) {
	t.Helper()
	var walk func(error)
	walk = func(err error) {
		if err == nil {
			return
		}
		texts := []string{err.Error()}
		switch e := err.(type) {
		case *Error:
			texts = append(texts, e.Message)
		case *url.Error:
			texts = append(texts, e.URL)
		}
		for _, text := range texts {
			if part := addressPartIn(text, extra...); part != "" {
				t.Errorf("%T holds %q: %s", err, part, text)
			}
		}
		switch e := err.(type) {
		case interface{ Unwrap() error }:
			walk(e.Unwrap())
		case interface{ Unwrap() []error }:
			for _, inner := range e.Unwrap() {
				walk(inner)
			}
		}
	}
	walk(err)
}

// deadHost returns the host and port of a closed listener: a dial to it is refused.
func deadHost(t *testing.T) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	host := listener.Addr().String()
	if err := listener.Close(); err != nil {
		t.Fatal(err)
	}
	return host
}

// directHTTPClient dials the request's host itself, whatever proxy the environment names.
func directHTTPClient(t *testing.T) *http.Client {
	t.Helper()
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	t.Cleanup(transport.CloseIdleConnections)
	return &http.Client{Transport: transport}
}

// addressClient is a client on baseURL that makes one attempt per call through h.
func addressClient(baseURL string, h *http.Client) *Client {
	retry := DefaultRetryPolicy()
	retry.MaxAttempts = 1
	return New(Config{BaseURL: baseURL, APIKey: "tok", Org: "acme", Namespace: "support", HTTPClient: h, Retry: &retry})
}

// countingHTTPClient answers no request and counts in sent the ones it is handed.
func countingHTTPClient(sent *atomic.Int32) *http.Client {
	return &http.Client{Transport: retryRoundTripper(func(*http.Request) (*http.Response, error) {
		sent.Add(1)
		return nil, errors.New("no answer")
	})}
}

// redirectedGet calls Get on a server that answers 307 with location, through a client
// whose CheckRedirect is policy. It returns the server's address and the call's error.
func redirectedGet(t *testing.T, location string, policy func(*http.Request, []*http.Request) error) (string, error) {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Location", location)
		w.WriteHeader(http.StatusTemporaryRedirect)
	}))
	defer server.Close()
	h := directHTTPClient(t)
	h.CheckRedirect = policy
	_, err := addressClient(server.URL, h).Get(context.Background(), "release_window")
	return server.URL, err
}

type timeoutCause struct{}

func (timeoutCause) Error() string { return "no answer in time" }
func (timeoutCause) Timeout() bool { return true }

func TestAnUnansweredCallNamesItsServerByHostAndPath(t *testing.T) {
	host := deadHost(t)
	for i, tc := range []struct{ baseURL, shown string }{
		{"http://" + host, "http://" + host + "/v1/memory.get"},
		{"http://" + host + "/base?key=word", "http://" + host + "/base"},
		{"http://" + host + "/base#frag", "http://" + host + "/base"},
		{"http://" + host + "/base?key=word#frag", "http://" + host + "/base"},
	} {
		_, err := addressClient(tc.baseURL, directHTTPClient(t)).Get(context.Background(), "release_window")
		var e *Error
		if !errors.As(err, &e) || e.Op != "memory.get" || e.Status != 0 || e.Code != "NETWORK" || !e.Retryable {
			t.Errorf("row %d: error = %#v", i, err)
			continue
		}
		var dial *net.OpError
		if !errors.As(err, &dial) || dial.Op != "dial" {
			t.Errorf("row %d: no failed dial under %v", i, err)
		}
		var request *url.Error
		if !errors.As(err, &request) || request.Op != "Post" || request.URL != tc.shown {
			t.Errorf("row %d: request error = %#v, want Post on %s", i, request, tc.shown)
		} else if e.Message != request.Error() {
			t.Errorf("row %d: Message = %q, want %q", i, e.Message, request.Error())
		}
		assertNoAddressPart(t, err)
	}
}

func TestAnUnansweredFileCallNamesItsServerWithoutTheQuery(t *testing.T) {
	host := deadHost(t)
	client := addressClient("http://"+host, directHTTPClient(t))
	ctx := context.Background()
	for _, tc := range []struct {
		op, method string
		call       func() error
	}{
		{"knowledge.download", "Get", func() error {
			raw, err := client.Knowledge.DownloadBytes(ctx, "s3://bucket/doc")
			if raw != nil {
				t.Errorf("download returned %q", raw)
			}
			return err
		}},
		{"knowledge.upload", "Post", func() error {
			receipt, err := client.Knowledge.UploadBytes(ctx, []byte("x"), "doc.txt")
			if receipt != nil {
				t.Errorf("upload returned %#v", receipt)
			}
			return err
		}},
	} {
		err := tc.call()
		var e *Error
		if !errors.As(err, &e) || e.Op != tc.op || e.Status != 0 || e.Code != "NETWORK" {
			t.Errorf("%s: error = %#v", tc.op, err)
			continue
		}
		var request *url.Error
		if shown := "http://" + host + "/v1/" + tc.op; !errors.As(err, &request) || request.Op != tc.method || request.URL != shown {
			t.Errorf("%s: request error = %#v, want %s on %s", tc.op, request, tc.method, shown)
		} else if e.Message != request.Error() {
			t.Errorf("%s: Message = %q, want %q", tc.op, e.Message, request.Error())
		}
		assertNoAddressPart(t, err, "source_uri", "filename", "content_type", "sha256", "doc.txt")
	}
}

func TestACallOnAnAddressThatIsNoHTTPURLWithAHostFailsBeforeARequestIsSent(t *testing.T) {
	const refusal = "loom: Config.BaseURL (or LOOM_BASE_URL) must be an http(s) URL with a host"
	var sent atomic.Int32
	h := countingHTTPClient(&sent)
	ctx := context.Background()
	for i, baseURL := range []string{
		"http://ci:made-up@loom.example:port",
		"http://ci:made/up@loom.example",
		"http://ci:made%zzup@loom.example",
		"http://ci:made-up@loom.example/a\nb",
		"ci:made-up@loom.example",
		"ftp://ci:made-up@loom.example/base?key=word#frag",
		"loom.example/base?key=word#frag",
		"localhost:7777",
		"http://",
	} {
		client := addressClient(baseURL, h)
		calls := []struct {
			op   string
			call func() error
		}{
			{"memory.get", func() error {
				_, err := client.Get(ctx, "release_window")
				return err
			}},
			{"knowledge.download", func() error {
				_, err := client.Knowledge.DownloadBytes(ctx, "s3://bucket/doc")
				return err
			}},
		}
		for _, c := range calls {
			sent.Store(0)
			err := c.call()
			if err == nil || err.Error() != c.op+": "+refusal {
				t.Errorf("row %d %s: error = %v", i, c.op, err)
			}
			var request *url.Error
			var e *Error
			if errors.As(err, &request) || errors.As(err, &e) {
				t.Errorf("row %d %s: the chain holds %T or %T", i, c.op, request, e)
			}
			if n := sent.Load(); n != 0 {
				t.Errorf("row %d %s: the HTTP client was called %d times", i, c.op, n)
			}
			assertNoAddressPart(t, err, "source_uri")
		}
	}

	// A declaration without a store is refused first.
	retry := DefaultRetryPolicy()
	retry.MaxAttempts = 1
	declared := New(Config{
		BaseURL: "ftp://ci:made-up@loom.example/base?key=word#frag", APIKey: "tok", Org: "acme", Namespace: "support",
		HTTPClient: h, Retry: &retry, DeclareSessionProtection: true,
	})
	if _, err := declared.Get(ctx, "release_window"); !errors.Is(err, errDeclareNeedsStore) {
		t.Errorf("declaration without a store: error = %v", err)
	}
}

func TestACallOnAnUpperCaseSchemeAnIPv6HostOrAPortAloneIsHandedToTheHTTPClient(t *testing.T) {
	var sent atomic.Int32
	h := countingHTTPClient(&sent)
	for i, baseURL := range []string{"HTTP://loom.example", "https://[::1]:7777", "http://:7777"} {
		sent.Store(0)
		_, err := addressClient(baseURL, h).Get(context.Background(), "release_window")
		var e *Error
		if !errors.As(err, &e) || e.Op != "memory.get" || e.Code != "NETWORK" {
			t.Errorf("row %d: error = %v", i, err)
		}
		if n := sent.Load(); n != 1 {
			t.Errorf("row %d: the HTTP client was called %d times, want 1", i, n)
		}
	}
}

func TestAProfileWhoseStoredServerDoesNotParseIsRefusedBeforeARequestIsSent(t *testing.T) {
	path := credentialHome(t)
	saveTestSession(t, path, "http://ci:made-up@loom.example:port/base?key=word#frag", 3600)
	var sent atomic.Int32
	client := New(Config{Profile: "work", Org: "acme", Namespace: "support", HTTPClient: countingHTTPClient(&sent)})
	ctx := context.Background()
	for _, c := range []struct {
		op   string
		call func() error
	}{
		{"memory.get", func() error {
			_, err := client.Get(ctx, "release_window")
			return err
		}},
		{"knowledge.download", func() error {
			_, err := client.Knowledge.DownloadBytes(ctx, "s3://bucket/doc")
			return err
		}},
	} {
		err := c.call()
		var e *Error
		if !errors.As(err, &e) || e.Op != c.op || e.Code != "AUTH_INVALID" || e.Message != "invalid profile server" {
			t.Errorf("%s: error = %v", c.op, err)
		}
		if n := sent.Load(); n != 0 {
			t.Errorf("%s: the HTTP client was called %d times", c.op, n)
		}
		assertNoAddressPart(t, err, "loom.example", ":port", "/base", "source_uri")
	}
}

func TestASessionRenewalCauseNamesItsAddressByHostAndPath(t *testing.T) {
	const address, shown = "http://ci:made-up@loom.example/oauth/token?key=word#frag", "http://loom.example/oauth/token"
	for i, cause := range []error{errors.New("connection refused"), timeoutCause{}} {
		got := credentialRequestCause(&url.Error{Op: "Post", URL: address, Err: cause})
		var request *url.Error
		if !errors.As(got, &request) || request.Op != "Post" || request.Err != cause || request.URL != shown {
			t.Errorf("row %d: request error = %#v, want Post on %s over the same cause", i, request, shown)
		}
		if timedOut := i == 1; errors.Is(got, context.DeadlineExceeded) != timedOut {
			t.Errorf("row %d: matches context.DeadlineExceeded = %t", i, !timedOut)
		}
		assertNoAddressPart(t, got)
	}
}

func TestASessionRenewalThatGotNoAnswerNamesItsEndpointByHostAndPath(t *testing.T) {
	path := credentialHome(t)
	// Discovery names a token endpoint with a query, and the exchange gets no answer.
	live := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/.well-known/oauth-authorization-server" {
			if conn, _, err := w.(http.Hijacker).Hijack(); err == nil {
				_ = conn.Close()
			}
			return
		}
		origin := "http://" + r.Host
		_ = json.NewEncoder(w).Encode(map[string]string{
			"device_authorization_endpoint": origin + "/oauth/device",
			"token_endpoint":                origin + "/oauth/token?key=word", "revocation_endpoint": origin + "/oauth/revoke",
		})
	}))
	defer live.Close()
	dead := "http://" + deadHost(t)
	for i, tc := range []struct{ server, method, shown, message string }{
		{dead + "/base?key=word", "Get", dead + "/base/.well-known/oauth-authorization-server", "cannot discover session endpoints"},
		{
			live.URL, "Post", live.URL + "/oauth/token",
			"session exchange failed; run `loom login --server " + live.URL + " --profile work` if it persists",
		},
	} {
		// The stored access token has expired, so the call renews the session first.
		saveTestSession(t, path, tc.server, -60)
		retry := DefaultRetryPolicy()
		retry.MaxAttempts = 1
		client := New(Config{Profile: "work", HTTPClient: directHTTPClient(t), Retry: &retry})
		_, err := client.Get(context.Background(), "release_window")
		var e *Error
		if !errors.As(err, &e) || e.Op != "memory.get" || e.Status != 503 || e.Code != "AUTH_UNAVAILABLE" || e.Message != tc.message {
			t.Errorf("row %d: error = %#v", i, err)
			continue
		}
		var request *url.Error
		if !errors.As(err, &request) || request.Op != tc.method || request.URL != tc.shown {
			t.Errorf("row %d: request error = %#v, want %s on %s", i, request, tc.method, tc.shown)
		}
		assertNoAddressPart(t, err)
	}
}

// atRefusal is the error of a call on an address that holds user information, and
// atInPathRefusal the one for an "@" that is no user information.
const (
	atRefusal       = "loom: Config.BaseURL (or LOOM_BASE_URL) must be an http(s) URL without user:password@"
	atInPathRefusal = atRefusal + "; an @ in its path is written %40"
)

// assertAtRefusal fails unless err is want under op and its chain holds no *Error, no
// *url.Error and no part of the address.
func assertAtRefusal(t *testing.T, err error, op, want string) {
	t.Helper()
	if err == nil || err.Error() != op+": "+want {
		t.Errorf("%s: error = %v", op, err)
	}
	var request *url.Error
	var e *Error
	if errors.As(err, &request) || errors.As(err, &e) {
		t.Errorf("%s: the chain holds %T or %T", op, request, e)
	}
	assertNoAddressPart(t, err, "loom.example", "127.0.0.1", "/base", "source_uri")
}

func TestAClientOnAnAddressWithUserInfoSendsNothing(t *testing.T) {
	credentialHome(t)
	srv, rec := fakeServer(t, 200, `{"found":false,"memory_id":"","value":null,"memory_type":null,"version":null}`, nil)
	address := "http://ci:made-up@" + strings.TrimPrefix(srv.URL, "http://")
	// With a key, and with no key and no session.
	for _, key := range []string{"tok", ""} {
		client := New(Config{BaseURL: address, APIKey: key, Org: "acme", Namespace: "support"})
		_, err := client.Get(context.Background(), "release_window")
		assertAtRefusal(t, err, "memory.get", atRefusal)
		if rec.method != "" || rec.header != nil {
			t.Errorf("key %q: the server saw %s %s with Authorization %q", key, rec.method, rec.path, rec.header.Get("Authorization"))
		}
	}
	// The address alone is sent to, with the same request line and headers.
	client := New(Config{BaseURL: srv.URL, APIKey: "tok", Org: "acme", Namespace: "support"})
	if _, err := client.Get(context.Background(), "release_window"); err != nil {
		t.Fatal(err)
	}
	if rec.method != http.MethodPost || rec.path != "/v1/memory.get" || rec.header.Get("Authorization") != "Bearer tok" {
		t.Errorf("the server saw %s %s with Authorization %q", rec.method, rec.path, rec.header.Get("Authorization"))
	}
}

func TestACallOnAnAddressThatHoldsAnAtFailsBeforeARequestIsSent(t *testing.T) {
	credentialHome(t)
	var sent atomic.Int32
	h := countingHTTPClient(&sent)
	ctx := context.Background()
	for i, tc := range []struct{ baseURL, want string }{
		{"http://ci:made-up@loom.example", atRefusal},
		{"https://made-up@loom.example/base", atRefusal},
		{"http://@loom.example", atRefusal},
		{"http://:@loom.example", atRefusal},
		{"HTTP://ci:made-up@loom.example/base?key=word#frag", atRefusal},
		{"http://ci:made-up@loom.example/base/ci@made-up", atRefusal},
		{"https://loom.example/base/ci@made-up", atInPathRefusal},
		{"https://loom.example/base?key=ci@made-up", atInPathRefusal},
	} {
		client := addressClient(tc.baseURL, h)
		for _, c := range []struct {
			op   string
			call func() error
		}{
			{"memory.get", func() error {
				_, err := client.Get(ctx, "release_window")
				return err
			}},
			{"knowledge.download", func() error {
				_, err := client.Knowledge.DownloadBytes(ctx, "s3://bucket/doc")
				return err
			}},
			{"knowledge.upload", func() error {
				_, err := client.Knowledge.UploadBytes(ctx, []byte("x"), "doc.txt")
				return err
			}},
		} {
			sent.Store(0)
			assertAtRefusal(t, c.call(), c.op, tc.want)
			if n := sent.Load(); n != 0 {
				t.Errorf("row %d %s: the HTTP client was called %d times", i, c.op, n)
			}
		}
	}

	// A declaration without a store is refused first.
	retry := DefaultRetryPolicy()
	retry.MaxAttempts = 1
	declared := New(Config{
		BaseURL: "http://ci:made-up@loom.example", APIKey: "tok", Org: "acme", Namespace: "support",
		HTTPClient: h, Retry: &retry, DeclareSessionProtection: true,
	})
	if _, err := declared.Get(ctx, "release_window"); !errors.Is(err, errDeclareNeedsStore) {
		t.Errorf("declaration without a store: error = %v", err)
	}
}

func TestNoTokenIsRenewedForAnAddressThatHoldsAnAt(t *testing.T) {
	path := credentialHome(t)
	const inQuery = "https://loom.example/base?key=ci@made-up"
	for i, tc := range []struct {
		stored, profileEnv string
		cfg                Config
	}{
		// The stored server holds the "@".
		{"https://loom.example/base/ci@made-up", "", Config{Profile: "work"}},
		// The address given holds it in a query, which a session's server does not keep.
		{"https://loom.example/base", "", Config{Profile: "work", BaseURL: inQuery}},
		{"https://loom.example/base", "work", Config{BaseURL: inQuery}},
	} {
		t.Setenv("LOOM_PROFILE", tc.profileEnv)
		// The stored access token has expired, so a call on a sendable address renews it first.
		saveTestSession(t, path, tc.stored, -60)
		before, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var sent atomic.Int32
		tc.cfg.Org, tc.cfg.Namespace, tc.cfg.HTTPClient = "acme", "support", countingHTTPClient(&sent)
		_, err = New(tc.cfg).Get(context.Background(), "release_window")
		assertAtRefusal(t, err, "memory.get", atInPathRefusal)
		if n := sent.Load(); n != 0 {
			t.Errorf("row %d: the HTTP client was called %d times", i, n)
		}
		if after, err := os.ReadFile(path); err != nil || string(after) != string(before) {
			t.Errorf("row %d: the credentials file changed: %v", i, err)
		}
	}
}

func TestTheStringFormOfAClientHoldsNoPartOfItsAddress(t *testing.T) {
	c := addressClient("http://ci:made-up@loom.example/base?key=word#frag", nil)
	if part := addressPartIn(fmt.Sprintf("%v %+v %#v", c, c, c)); part != "" {
		t.Errorf("the string form of a client holds %q", part)
	}
}

func TestARejectedRedirectNamesNoQueryOrFragmentOfItsLocation(t *testing.T) {
	for i, tc := range []struct{ location, shown string }{
		{"/next?key=word#frag", "<server-url>"},
		{"http://other.example/next?key=word#frag", "http://other.example/next"},
		{"http://ci:made-up@other.example/next?key=word#frag", "http://other.example/next"},
	} {
		rejected := errors.New("redirect refused")
		_, err := redirectedGet(t, tc.location, func(*http.Request, []*http.Request) error { return rejected })
		var e *Error
		if !errors.As(err, &e) || e.Code != "NETWORK" || e.Retryable || !errors.Is(err, rejected) {
			t.Errorf("row %d: error = %#v", i, err)
			continue
		}
		var request *url.Error
		if !errors.As(err, &request) || request.Op != "Post" || request.URL != tc.shown {
			t.Errorf("row %d: request error = %#v, want Post on %s", i, request, tc.shown)
		} else if e.Message != request.Error() {
			t.Errorf("row %d: Message = %q, want %q", i, e.Message, request.Error())
		}
		assertNoAddressPart(t, err)
	}
}

func TestAFollowedRedirectThatGotNoAnswerNamesItsTargetByHostAndPath(t *testing.T) {
	host := deadHost(t)
	_, err := redirectedGet(t, "http://ci:made-up@"+host+"/next?key=word#frag",
		func(*http.Request, []*http.Request) error { return nil })
	var e *Error
	if !errors.As(err, &e) || e.Op != "memory.get" || e.Status != 0 || e.Code != "NETWORK" {
		t.Fatalf("error = %#v", err)
	}
	var dial *net.OpError
	if !errors.As(err, &dial) || dial.Op != "dial" {
		t.Errorf("no failed dial under %v", err)
	}
	var request *url.Error
	if shown := "http://" + host + "/next"; !errors.As(err, &request) || request.Op != "Post" || request.URL != shown {
		t.Errorf("request error = %#v, want Post on %s", request, shown)
	} else if e.Message != request.Error() {
		t.Errorf("Message = %q, want %q", e.Message, request.Error())
	}
	assertNoAddressPart(t, err)
}

func TestARedirectWhoseLocationDoesNotParseNamesNoPartOfTheHeader(t *testing.T) {
	// No CheckRedirect of the caller: the HTTP client reads the header before it asks one.
	address, err := redirectedGet(t, "http://ci:made-up@other.example:port/next?key=word#frag", nil)
	var e *Error
	if !errors.As(err, &e) || e.Op != "memory.get" || e.Status != 0 || e.Code != "NETWORK" || e.Retryable {
		t.Fatalf("error = %#v", err)
	}
	var request *url.Error
	if shown := address + "/v1/memory.get"; !errors.As(err, &request) || request.Op != "Post" || request.URL != shown {
		t.Errorf("request error = %#v, want Post on %s", request, shown)
	} else if want := `Post "` + shown + `": failed to parse Location header of a redirect`; e.Message != want {
		t.Errorf("Message = %q, want %q", e.Message, want)
	}
	assertNoAddressPart(t, err, "other.example", ":port", "/next")
}
