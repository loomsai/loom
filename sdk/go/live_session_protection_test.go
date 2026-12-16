package loom_test

import (
	"context"
	"errors"
	"os"
	"slices"
	"sync"
	"testing"
	"time"

	loom "github.com/ClickHouse/loom/sdk/go"
)

// liveStore is an in-memory store that counts its marks.
type liveStore struct {
	mu    sync.Mutex
	state loom.SessionProtectionState
	marks int
}

func (s *liveStore) Read() (loom.SessionProtectionState, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.state, nil
}

func (s *liveStore) Mark() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.marks++
	s.state = loom.SessionProtected
	return nil
}

// protectionLiveClient is a client of the server with mirrored sources on that
// tests/integration/test_sdk_go_session_protection.py names. A nil store sets none.
func protectionLiveClient(t *testing.T, store loom.SessionProtectionStore, declare bool) (*loom.Client, context.Context) {
	t.Helper()
	base := os.Getenv("LOOM_GO_PROTECTION_URL")
	if base == "" {
		t.Skip("run through tests/integration/test_sdk_go_session_protection.py")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	t.Cleanup(cancel)
	return loom.New(loom.Config{
		BaseURL: base, Org: os.Getenv("LOOM_GO_PROTECTION_ORG"), Namespace: "notes", Agent: "go-protection",
		APIKey: os.Getenv("LOOM_GO_PROTECTION_TOKEN"), DisablePacing: true,
		SessionProtection: store, DeclareSessionProtection: declare,
	}), ctx
}

func TestLoomSessionProtectionDeclaredClientWrites(t *testing.T) {
	store := &liveStore{state: loom.SessionClean}
	client, ctx := protectionLiveClient(t, store, true)
	const key, value = "go-protection/declared", "Deploys run Tue and Thu only."

	set, err := client.Set(ctx, key, value, &loom.SetOptions{MemoryType: "semantic", Tags: []string{"ops"}})
	if err != nil {
		t.Fatal(err)
	}
	got, err := client.Get(ctx, key)
	if err != nil {
		t.Fatal(err)
	}

	if !got.Found || string(got.Value) != `"`+value+`"` || got.MemoryType != "semantic" ||
		!slices.Equal(got.Tags, []string{"ops"}) || got.MemoryID != set.MemoryID || got.Version != set.Version ||
		set.MemoryID == "" || set.Version == 0 {
		t.Fatalf("read back %+v after set %+v", got, set)
	}
	store.mu.Lock()
	defer store.mu.Unlock()
	if store.state != loom.SessionClean || store.marks != 0 {
		t.Fatalf("store = %s after %d marks, want clean and unmarked", store.state, store.marks)
	}
}

// requireProtectionRequired fails unless err is the server's refusal of a client that
// did not declare session protection.
func requireProtectionRequired(t *testing.T, err error) {
	t.Helper()
	var refusal *loom.Error
	if !errors.As(err, &refusal) || refusal.Status != 409 || refusal.Code != "SESSION_PROTECTION_REQUIRED" ||
		refusal.Category != loom.CategoryConfiguration || refusal.Retryable {
		t.Fatalf("err = %v (%+v), want 409 SESSION_PROTECTION_REQUIRED", err, refusal)
	}
}

func TestLoomSessionProtectionUndeclaredClientIsRefused(t *testing.T) {
	client, ctx := protectionLiveClient(t, nil, false)
	const key = "go-protection/undeclared"

	_, err := client.Set(ctx, key, "never stored", nil)

	requireProtectionRequired(t, err)
	got, err := client.Get(ctx, key)
	if err != nil || got.Found {
		t.Fatalf("the refused write is readable: %+v %v", got, err)
	}
}

func TestLoomSessionProtectionStoreAloneIsRefused(t *testing.T) {
	store := &liveStore{state: loom.SessionClean}
	client, ctx := protectionLiveClient(t, store, false)

	_, err := client.Set(ctx, "go-protection/store-alone", "never stored", nil)

	requireProtectionRequired(t, err)
}
