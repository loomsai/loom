package loom_test

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"

	loom "github.com/ClickHouse/loom/sdk/go"
)

func TestClientValuesRemainComparable(t *testing.T) {
	var zero loom.Client
	if zero != (loom.Client{}) {
		t.Fatal("zero clients differ")
	}
	c := loom.New(loom.Config{})
	copied := *c
	values := map[loom.Client]string{*c: "original", zero: "zero"}
	if copied != *c || values[copied] != "original" || values[loom.Client{}] != "zero" {
		t.Fatal("copied client cannot retrieve its map entry")
	}
	if copied == *loom.New(loom.Config{}) {
		t.Fatal("independent clients have the same identity")
	}
}

func TestCopiedClientSharesConcurrentRequestState(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-RateLimit-Limit", "10000")
		w.Header().Set("X-RateLimit-Remaining", "9999")
		w.Header().Set("X-RateLimit-Reset", "1")
		_, _ = io.WriteString(w, `{"found":false}`)
	}))
	defer srv.Close()
	c := loom.New(loom.Config{BaseURL: srv.URL})
	copied := *c
	var wg sync.WaitGroup
	for i := 0; i < 24; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			var err error
			switch i % 3 {
			case 0:
				_, err = c.Get(context.Background(), "key")
			case 1:
				_, err = copied.Get(context.Background(), "key")
			default:
				_, err = copied.Memory.Get(context.Background(), "key")
			}
			if err != nil {
				t.Error(err)
			}
		}(i)
	}
	wg.Wait()
	copiedRates := copied.RateLimit("memory.get")
	originalRates := c.RateLimit("memory.get")
	if copiedRates == nil || originalRates == nil || *copiedRates != *originalRates ||
		originalRates.Remaining != 9999 {
		t.Fatalf("copy lost rate state: original=%+v copy=%+v", originalRates, copiedRates)
	}
}
