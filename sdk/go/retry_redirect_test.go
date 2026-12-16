package loom

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestRedirectDialFailureUsesAmbiguousPolicy(t *testing.T) {
	for _, op := range []string{"working_memory.append", "memory.set", "memory.get"} {
		for _, mode := range []TimeoutRetryMode{RetryTimeoutNever, RetryTimeoutReplayable, RetryTimeoutAlways} {
			t.Run(op+"/"+string(mode), func(t *testing.T) {
				var calls atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					calls.Add(1)
					http.Redirect(w, r, "http://receipt.invalid/result", http.StatusSeeOther)
				}))
				defer server.Close()
				tr := http.DefaultTransport.(*http.Transport).Clone()
				tr.Proxy = nil
				dialErr := &net.OpError{Op: "dial", Err: errors.New("receipt unavailable")}
				tr.DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
					if addr == "receipt.invalid:80" {
						return nil, dialErr
					}
					return (&net.Dialer{}).DialContext(ctx, network, addr)
				}
				defer tr.CloseIdleConnections()
				p := fastRetry()
				p.RetryTimeouts = mode
				h := &http.Client{Transport: tr, CheckRedirect: func(r *http.Request, _ []*http.Request) error {
					// Caller policies can replace the destination context.
					*r = *r.WithContext(context.Background())
					return nil
				}}
				c := New(Config{BaseURL: server.URL, HTTPClient: h, Retry: p})
				var out any
				err := c.call(context.Background(), op, struct{}{}, &out)
				want := int32(1)
				if mode == RetryTimeoutAlways || mode == RetryTimeoutReplayable && op == "memory.set" {
					want = int32(p.MaxAttempts)
				}
				var e *Error
				if !errors.As(err, &e) || !errors.Is(err, dialErr) || calls.Load() != want {
					t.Fatalf("original POSTs=%d want=%d error=%v", calls.Load(), want, err)
				}
				wantRetryable := mode == RetryTimeoutAlways && op != "memory.set"
				if e.Retryable != wantRetryable {
					t.Fatalf("Retryable=%t want=%t", e.Retryable, wantRetryable)
				}
			})
		}
	}
}

func TestRedirectPolicyRejectionIsPermanent(t *testing.T) {
	for _, hops := range []int{1, 2} {
		t.Run(strconv.Itoa(hops), func(t *testing.T) {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				http.Redirect(w, r, "/next", http.StatusTemporaryRedirect)
			}))
			defer server.Close()
			rejected := &net.OpError{Op: "dial", Err: io.EOF}
			h := &http.Client{CheckRedirect: func(_ *http.Request, via []*http.Request) error {
				if len(via) == hops {
					return rejected
				}
				return nil
			}}
			defer h.CloseIdleConnections()
			_, err := New(Config{BaseURL: server.URL, HTTPClient: h, Retry: fastRetry()}).Set(context.Background(), "k", "v", nil)
			var e *Error
			if !errors.As(err, &e) || !errors.Is(err, rejected) || e.Retryable || calls.Load() != int32(hops) {
				t.Fatalf("policy rejection retried: %v requests=%d", err, calls.Load())
			}
		})
	}
}

func TestRedirectReceiptRefusalDoesNotRepeatAppend(t *testing.T) {
	for _, status := range []int{408, 429, 503} {
		t.Run(strconv.Itoa(status), func(t *testing.T) {
			var posts atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					_, _ = io.Copy(io.Discard, r.Body)
					posts.Add(1)
					http.Redirect(w, r, "/receipt", http.StatusSeeOther)
					return
				}
				w.Header().Set("Retry-After", "0.002")
				w.WriteHeader(status)
				_, _ = io.WriteString(w, `{}`)
			}))
			defer server.Close()
			h := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return nil }}
			defer h.CloseIdleConnections()
			p := fastRetry()
			p.RateLimitMaxWait = 20 * time.Millisecond
			_, err := New(Config{BaseURL: server.URL, HTTPClient: h, Retry: p}).WorkingMemory.Append(context.Background(), "once")
			var e *Error
			if !errors.As(err, &e) || e.Status != status || e.Retryable || posts.Load() != 1 {
				t.Fatalf("receipt refusal repeated append: %v POSTs=%d", err, posts.Load())
			}
		})
	}
}

func TestTransportTracksEveryReplacementBody(t *testing.T) {
	base := retryRoundTripper(func(req *http.Request) (*http.Response, error) {
		replacement, err := req.GetBody()
		if err != nil {
			t.Fatalf("unread body cannot recover: %v", err)
		}
		body, err := io.ReadAll(replacement)
		_ = replacement.Close()
		if err != nil || string(body) != "once" {
			t.Fatalf("replacement=%q error=%v", body, err)
		}
		next, err := req.GetBody()
		if next != nil || err == nil {
			t.Fatal("consumed replacement was implicitly replayed")
		}
		return nil, err
	})
	req, _ := http.NewRequest(http.MethodPost, "http://fixture", strings.NewReader("once"))
	_, err := (singleAttemptTransport{base: base}).RoundTrip(req)
	if err == nil {
		t.Fatal("replay refusal disappeared")
	}
	original, err := req.GetBody()
	if err != nil {
		t.Fatal("caller redirect factory changed", err)
	}
	_ = original.Close()
}

func TestTransportPreservesBodyFactorySemantics(t *testing.T) {
	factoryErr := errors.New("cannot reopen body")
	for _, scenario := range []string{"nil-body", "no-body", "nil-factory", "factory-error", "read-error"} {
		t.Run(scenario, func(t *testing.T) {
			req, _ := http.NewRequest(http.MethodPost, "http://fixture", strings.NewReader("once"))
			switch scenario {
			case "nil-body":
				req.Body = nil
			case "no-body":
				req.Body = http.NoBody
			case "nil-factory":
				req.GetBody = nil
			case "factory-error":
				req.GetBody = func() (io.ReadCloser, error) { return nil, factoryErr }
			case "read-error":
				req.Body = refusedBody{}
			}
			base := retryRoundTripper(func(attempt *http.Request) (*http.Response, error) {
				switch scenario {
				case "nil-body", "no-body":
					if attempt.Body != req.Body {
						t.Fatal("empty body identity changed")
					}
				case "nil-factory":
					if attempt.GetBody != nil {
						t.Fatal("factory invented")
					}
				case "factory-error":
					body, err := attempt.GetBody()
					if body != nil || !errors.Is(err, factoryErr) {
						t.Fatal("factory error lost", err)
					}
				case "read-error":
					_, _ = attempt.Body.Read(make([]byte, 1))
					body, err := attempt.GetBody()
					if body != nil || err == nil {
						t.Fatal("read attempt allowed replay")
					}
				}
				return nil, io.EOF
			})
			_, _ = (singleAttemptTransport{base: base}).RoundTrip(req)
		})
	}
}

func TestRedirectCertificateFailureIsPermanent(t *testing.T) {
	target := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("untrusted target received request")
	}))
	defer target.Close()
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		http.Redirect(w, r, target.URL, http.StatusSeeOther)
	}))
	defer server.Close()
	tr := http.DefaultTransport.(*http.Transport).Clone()
	defer tr.CloseIdleConnections()
	h := &http.Client{Transport: tr, CheckRedirect: func(*http.Request, []*http.Request) error { return nil }}
	p := fastRetry()
	p.RetryTimeouts = RetryTimeoutAlways
	_, err := New(Config{BaseURL: server.URL, HTTPClient: h, Retry: p}).Set(context.Background(), "k", "v", nil)
	var e *Error
	var certificate *tls.CertificateVerificationError
	if !errors.As(err, &e) || !errors.As(err, &certificate) || e.Retryable || calls.Load() != 1 {
		t.Fatalf("certificate failure retried: %v requests=%d", err, calls.Load())
	}
}

type zeroWriteConn struct {
	net.Conn
	fail        atomic.Bool
	failedWrite chan []byte
}

func (c *zeroWriteConn) Write(p []byte) (int, error) {
	if c.fail.Load() {
		c.failedWrite <- bytes.Clone(p)
		return 0, &net.OpError{Op: "write", Err: errors.New("no request bytes sent")}
	}
	return c.Conn.Write(p)
}

func TestAppendRecoversZeroWriteReusedConnection(t *testing.T) {
	for _, mode := range []string{"standard", "sdk", "legacy"} {
		t.Run(mode, func(t *testing.T) {
			var dials, received atomic.Int32
			var first *zeroWriteConn
			failedWrite := make(chan []byte, 1)
			var peers sync.WaitGroup
			tr := &http.Transport{DialContext: func(context.Context, string, string) (net.Conn, error) {
				client, server := net.Pipe()
				_ = client.SetDeadline(time.Now().Add(3 * time.Second))
				_ = server.SetDeadline(time.Now().Add(3 * time.Second))
				conn := &zeroWriteConn{Conn: client, failedWrite: failedWrite}
				if dials.Add(1) == 1 {
					first = conn
				}
				peers.Add(1)
				go func() {
					defer peers.Done()
					defer server.Close()
					reader := bufio.NewReader(server)
					for {
						r, err := http.ReadRequest(reader)
						if err != nil {
							return
						}
						_, _ = io.Copy(io.Discard, r.Body)
						_ = r.Body.Close()
						received.Add(1)
						if _, err := io.WriteString(server, "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"); err != nil {
							return
						}
					}
				}()
				return conn, nil
			}}
			defer func() { tr.CloseIdleConnections(); peers.Wait() }()
			h := &http.Client{Transport: tr}
			if mode == "legacy" {
				h.Transport = &legacyStandardTransport{tr}
			}
			p := fastRetry()
			p.MaxAttempts = 1
			p.RetryTimeouts = RetryTimeoutNever
			c := New(Config{BaseURL: "http://fixture", HTTPClient: h, Retry: p})
			send := func() error {
				if mode != "standard" {
					_, err := c.WorkingMemory.Append(context.Background(), "once")
					return err
				}
				r, _ := http.NewRequest(http.MethodPost, "http://fixture", strings.NewReader("once"))
				resp, err := h.Do(r)
				if err == nil {
					_, _ = io.Copy(io.Discard, resp.Body)
					_ = resp.Body.Close()
				}
				return err
			}
			if err := send(); err != nil {
				t.Fatal(err)
			}
			first.fail.Store(true)
			if err := send(); err != nil || dials.Load() != 2 || received.Load() != 2 {
				t.Fatalf("zero-write recovery: %v dials=%d writes=%d", err, dials.Load(), received.Load())
			}
			var failed []byte
			select {
			case failed = <-failedWrite:
			default:
				t.Fatal("reused connection did not reach the injected zero-byte write")
			}
			if mode == "standard" {
				// The known memory reader buffers its body with the headers.
				if !strings.HasSuffix(string(failed), "\r\n\r\nonce") {
					t.Fatalf("control did not buffer the body: %q", failed)
				}
			} else if !strings.HasSuffix(string(failed), "\r\n\r\n") {
				// The SDK body wrapper makes net/http flush headers first.
				t.Fatalf("SDK buffered the body with the headers: %q", failed)
			}
		})
	}
}
