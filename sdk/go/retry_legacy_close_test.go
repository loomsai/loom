package loom

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"sync"
	"testing"
	"time"
)

type legacyCloseBody struct {
	closed  chan struct{}
	started chan struct{}
	once    sync.Once
	read    sync.Once
}

func (b *legacyCloseBody) Read([]byte) (int, error) {
	b.read.Do(func() { close(b.started) })
	select {
	case <-b.closed:
		return 0, errors.New("response closed by cancellation")
	case <-time.After(3 * time.Second):
		return 0, errors.New("test watchdog")
	}
}

func (b *legacyCloseBody) Close() error {
	b.once.Do(func() { close(b.closed) })
	return nil
}

type legacyCloseTransport struct {
	mu      sync.Mutex
	pending map[*http.Request]*http.Response
}

func (tr *legacyCloseTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	_, _ = io.Copy(io.Discard, req.Body)
	_ = req.Body.Close()
	body := &legacyCloseBody{closed: make(chan struct{}), started: make(chan struct{})}
	resp := &http.Response{StatusCode: 200, Header: make(http.Header), Body: body, Request: req}
	tr.mu.Lock()
	tr.pending[req] = resp
	tr.mu.Unlock()
	return resp, nil
}

func (tr *legacyCloseTransport) CancelRequest(req *http.Request) {
	tr.mu.Lock()
	resp := tr.pending[req]
	delete(tr.pending, req)
	tr.mu.Unlock()
	if resp != nil {
		// The read handshake also verifies the base's response was not mutated.
		body := resp.Body.(*legacyCloseBody)
		<-body.started
		_ = body.Close()
	}
}

func TestLegacyCancellationCanCloseRetainedResponse(t *testing.T) {
	tr := &legacyCloseTransport{pending: make(map[*http.Request]*http.Response)}
	p := fastRetry()
	p.MaxAttempts, p.RateLimitMaxWait = 1, 0
	h := &http.Client{Transport: tr, Timeout: 20 * time.Millisecond}
	_, err := New(Config{HTTPClient: h, Retry: p}).Get(context.Background(), "k")
	var timeout net.Error
	if !errors.As(err, &timeout) || !timeout.Timeout() {
		t.Fatalf("body close did not interrupt read with a timeout: %v", err)
	}
	tr.mu.Lock()
	defer tr.mu.Unlock()
	if len(tr.pending) != 0 {
		t.Fatalf("canceled request remains pending: %d", len(tr.pending))
	}
}
