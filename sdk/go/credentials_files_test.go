package loom

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync/atomic"
	"testing"
)

func TestCredentialFileRoutes401Then429PreserveBytesAndQuota(t *testing.T) {
	for _, route := range []string{"upload", "download"} {
		t.Run(route, func(t *testing.T) {
			path := credentialHome(t)
			data := []byte("document bytes\n")
			var counts []string
			var refreshes int
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/.well-known/oauth-authorization-server":
					serveDiscovery(w, r)
				case "/oauth/token":
					refreshes++
					serveRefresh(t, w, r)
				default:
					counts = append(counts, r.Header.Get("X-Loom-Retry-Count"))
					body, _ := io.ReadAll(r.Body)
					if route == "upload" && string(body) != string(data) {
						t.Error("upload body changed")
					}
					if len(counts) == 1 {
						w.WriteHeader(401)
						return
					}
					if r.Header.Get("Authorization") != "Bearer new-access" {
						t.Error("file route did not use new token")
					}
					if len(counts) == 2 {
						w.Header().Set("Retry-After", "0.001")
						w.WriteHeader(429)
						return
					}
					if route == "upload" {
						w.WriteHeader(201)
						_ = json.NewEncoder(w).Encode(fileReceipt(data))
					} else {
						_, _ = w.Write(data)
					}
				}
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, 3600)
			client := New(Config{Profile: "work", Org: "org", Namespace: "docs", Agent: "agent"})
			ctx, capture := WithResponseMetadata(context.Background())
			if route == "upload" {
				if _, err := client.Knowledge.UploadBytes(ctx, data, "input.sql"); err != nil {
					t.Fatal(err)
				}
			} else {
				out, err := client.Knowledge.DownloadBytes(ctx, "source")
				if err != nil || string(out) != string(data) {
					t.Fatalf("out=%q err=%v", out, err)
				}
			}
			if refreshes != 1 || !reflect.DeepEqual(counts, []string{"0", "1", "2"}) || capture.Snapshot().Attempts != 3 {
				t.Fatalf("refreshes=%d counts=%v metadata=%+v", refreshes, counts, capture.Snapshot())
			}
		})
	}
}

func TestCredentialRedirectedWrite401DoesNotRefreshOrReplay(t *testing.T) {
	for _, route := range []string{"append", "upload"} {
		t.Run(route, func(t *testing.T) {
			path := credentialHome(t)
			var writes, refreshes atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/oauth/token", "/.well-known/oauth-authorization-server":
					refreshes.Add(1)
					t.Error("receipt 401 attempted refresh")
				case "/receipt":
					w.WriteHeader(401)
					_, _ = io.WriteString(w, `{"detail":"receipt refused"}`)
				default:
					writes.Add(1)
					w.Header().Set("Location", "/receipt")
					w.WriteHeader(303)
				}
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, 3600)
			client := New(Config{Profile: "work", Org: "org", Namespace: "docs",
				HTTPClient: &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return nil }}})
			var err error
			if route == "upload" {
				_, err = client.Knowledge.UploadBytes(context.Background(), []byte("bytes"), "input.sql")
			} else {
				_, err = client.WorkingMemory.Append(context.Background(), "addition")
			}
			var failure *Error
			if !errors.As(err, &failure) || !failure.redirected || failure.Retryable || writes.Load() != 1 || refreshes.Load() != 0 {
				t.Fatalf("writes=%d refreshes=%d err=%v", writes.Load(), refreshes.Load(), err)
			}
		})
	}
}

func TestCredentialCrossOriginRedirectNeverSendsSession(t *testing.T) {
	path := credentialHome(t)
	var otherCalls atomic.Int32
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		otherCalls.Add(1)
		t.Error("cross-origin session request")
	}))
	defer other.Close()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Location", other.URL+"/stolen")
		w.WriteHeader(307)
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 3600)
	client := New(Config{Profile: "work", HTTPClient: &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return nil }}})
	_, err := client.Get(context.Background(), "key")
	if err == nil || otherCalls.Load() != 0 {
		t.Fatalf("calls=%d err=%v", otherCalls.Load(), err)
	}
}

func TestCredentialDiscoveryCannotRedirectExchangeOrChangeOrigin(t *testing.T) {
	for _, kind := range []string{"discovery-redirect", "foreign-endpoint", "exchange-redirect", "org-fallback"} {
		t.Run(kind, func(t *testing.T) {
			path := credentialHome(t)
			var otherCalls, exchangeCalls atomic.Int32
			other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { otherCalls.Add(1) }))
			defer other.Close()
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/.well-known/oauth-authorization-server":
					switch kind {
					case "discovery-redirect":
						w.Header().Set("Location", other.URL)
						w.WriteHeader(302)
					case "foreign-endpoint":
						_ = json.NewEncoder(w).Encode(map[string]string{"device_authorization_endpoint": other.URL, "token_endpoint": other.URL})
					case "org-fallback":
						w.WriteHeader(404)
						_, _ = io.WriteString(w, `{"authorization_server":"https://issuer.example"}`)
					default:
						serveDiscovery(w, r)
					}
				case "/oauth/token":
					exchangeCalls.Add(1)
					if kind == "exchange-redirect" {
						w.Header().Set("Location", other.URL)
						w.WriteHeader(307)
					} else {
						serveRefresh(t, w, r)
					}
				default:
					_, _ = io.WriteString(w, `{}`)
				}
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, 0)
			retry := DefaultRetryPolicy()
			retry.MaxAttempts = 1
			_, err := New(Config{Profile: "work", Retry: &retry}).Get(context.Background(), "key")
			if kind == "org-fallback" {
				if err != nil || exchangeCalls.Load() != 1 {
					t.Fatalf("exchange=%d err=%v", exchangeCalls.Load(), err)
				}
			} else if err == nil {
				t.Fatal("unsafe discovery succeeded")
			}
			if otherCalls.Load() != 0 {
				t.Fatal("oauth followed another origin")
			}
		})
	}
}
