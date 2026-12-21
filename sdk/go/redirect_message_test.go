package loom

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

const redirectSentence = "the server answered a redirect, which the client does not follow: " +
	"set Config.BaseURL to the address it redirects to"

// redirectBodies are what a redirect's answer can hold: a page, an error body that
// names a code, a category, a retry and a wait, the same fields with no detail
// wrapper, a plain detail, and nothing.
var redirectBodies = []string{
	"moved to https://other.example/x",
	`{"detail":{"message":"word-a","code":"SCHEMA_PENDING","category":"capacity","retryable":true,"retry_after_s":7}}`,
	`{"message":"word-a","code":"RATE_LIMITED","category":"dependency","retryable":true,"retry_after_s":7}`,
	`{"detail":"word-a"}`,
	"",
}

// redirectServer answers every request with status, a Location on another host and
// body, and counts the requests in calls.
func redirectServer(t *testing.T, status int, body string, calls *atomic.Int32) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		calls.Add(1)
		w.Header().Set("Location", "https://other.example/x")
		w.Header().Set("X-Request-Id", "key-1")
		w.WriteHeader(status)
		_, _ = io.WriteString(w, body)
	}))
	t.Cleanup(srv.Close)
	return srv
}

// assertRedirectError fails unless err is an *Error for op with status and the fixed
// sentence, and nothing of a redirect's body or Location.
func assertRedirectError(t *testing.T, err error, op string, status int) {
	t.Helper()
	var e *Error
	if !errors.As(err, &e) {
		t.Fatalf("error = %#v, want an *Error", err)
	}
	if e.Op != op || e.Status != status || e.Code != "" || e.Message != redirectSentence ||
		e.Category != CategoryInput || e.Retryable || e.RetryAfter != 0 || e.RequestID != "key-1" {
		t.Errorf("error = %#v", e)
	}
	if want := fmt.Sprintf("%s: HTTP %d: %s", op, status, redirectSentence); err.Error() != want {
		t.Errorf("text = %q, want %q", err.Error(), want)
	}
	for _, part := range []string{"word-a", "moved", "other.example", "SCHEMA_PENDING", "RATE_LIMITED"} {
		if strings.Contains(err.Error(), part) {
			t.Errorf("the error holds %q: %v", part, err)
		}
	}
}

func TestARedirectIsNamedInAFixedSentenceAndSentOnce(t *testing.T) {
	ctx := context.Background()
	for _, status := range []int{301, 302, 303, 307, 308} {
		for i, body := range redirectBodies {
			t.Run(fmt.Sprintf("%d/%d", status, i), func(t *testing.T) {
				var calls atomic.Int32
				srv := redirectServer(t, status, body, &calls)
				client := New(Config{BaseURL: srv.URL, APIKey: "tok", Org: "acme", Namespace: "support", Retry: fastRetry()})
				// memory.set is a write the client asks again after a retryable answer.
				_, err := client.Set(ctx, "release_window", "word-b", nil)
				assertRedirectError(t, err, "memory.set", status)
				if n := calls.Load(); n != 1 {
					t.Errorf("memory.set was sent %d times, want 1", n)
				}
				calls.Store(0)
				_, err = client.Knowledge.DownloadBytes(ctx, "s3://bucket/doc")
				assertRedirectError(t, err, "knowledge.download", status)
				_, err = client.Knowledge.UploadBytes(ctx, []byte("x"), "doc.txt")
				assertRedirectError(t, err, "knowledge.upload", status)
				if n := calls.Load(); n != 2 {
					t.Errorf("the file calls were sent %d times, want 2", n)
				}
			})
		}
	}
}

func TestAnAnswerThatIsNoRedirectKeepsItsBody(t *testing.T) {
	for _, status := range []int{300, 304, 400} {
		var calls atomic.Int32
		srv := redirectServer(t, status, `{"detail":{"message":"word-a","code":"VALIDATION"}}`, &calls)
		// A 304 carries no body, so its error is named by the status alone.
		code, message := "VALIDATION", "word-a"
		if status == http.StatusNotModified {
			code, message = "", "HTTP 304"
		}
		_, err := New(Config{BaseURL: srv.URL, APIKey: "tok"}).Get(context.Background(), "release_window")
		var e *Error
		if !errors.As(err, &e) || e.Status != status || e.Code != code || e.Message != message {
			t.Errorf("status %d: error = %#v", status, err)
		}
	}
}

func TestARedirectWhoseBodyIsCutOffShowsNoPartOfIt(t *testing.T) {
	const raw = `{"detail":{"message":"word-a","code":"RATE_LIMITED"`
	for _, status := range []int{301, 302, 303, 307, 308} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Location", "https://other.example/x")
			w.Header().Set("Content-Length", fmt.Sprint(len(raw)+1))
			w.WriteHeader(status)
			_, _ = io.WriteString(w, raw)
		}))
		client := New(Config{BaseURL: server.URL, APIKey: "tok", Org: "acme", Namespace: "support"})
		for op, call := range map[string]func() error{
			"memory.get": func() error {
				_, err := client.Get(context.Background(), "release_window")
				return err
			},
			"knowledge.upload": func() error {
				_, err := client.Knowledge.UploadBytes(context.Background(), []byte("x"), "doc.txt")
				return err
			},
		} {
			err := call()
			var e *Error
			if !errors.As(err, &e) || e.Op != op || e.Status != status || e.Retryable || !errors.Is(err, io.ErrUnexpectedEOF) {
				t.Errorf("%d %s: error = %#v", status, op, err)
				continue
			}
			for _, part := range []string{"word-a", "RATE_LIMITED", "other.example", "detail"} {
				if strings.Contains(err.Error(), part) || e.Code == part {
					t.Errorf("%d %s: the error holds %q: %v", status, op, part, err)
				}
			}
		}
		server.Close()
	}
}
