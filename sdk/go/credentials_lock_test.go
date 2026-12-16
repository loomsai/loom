package loom

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestCredentialLockContendingOwnersAndCleanup(t *testing.T) {
	dir := t.TempDir()
	var inside atomic.Int32
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 4; j++ {
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				lock, err := acquireCredentialLock(ctx, dir)
				cancel()
				if err != nil {
					t.Error(err)
					return
				}
				if inside.Add(1) != 1 {
					t.Error("multiple lock owners")
				}
				if err := lock.reserve(context.Background()); err != nil {
					t.Error(err)
				}
				inside.Add(-1)
				lock.close()
			}
		}()
	}
	wg.Wait()
	for _, name := range []string{".credentials.lock.d", ".credentials.lock.d.breaking"} {
		if _, err := os.Stat(filepath.Join(dir, name)); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("residue %s: %v", name, err)
		}
	}
}

func TestCredentialLockCancellationDoesNotDeleteOwner(t *testing.T) {
	dir := t.TempDir()
	lock, err := acquireCredentialLock(context.Background(), dir)
	if err != nil {
		t.Fatal(err)
	}
	defer lock.close()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := acquireCredentialLock(ctx, dir); !errors.Is(err, context.Canceled) {
		t.Fatalf("err=%v", err)
	}
	if readCredentialOwner(lock.path) != lock.owner {
		t.Fatal("cancelled waiter removed lock")
	}
}

func TestCredentialStaleDirectoryAndWriteReservation(t *testing.T) {
	for _, reserved := range []bool{false, true} {
		t.Run(map[bool]string{false: "stale holder", true: "paused writer"}[reserved], func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, ".credentials.lock.d")
			if err := os.Mkdir(path, 0700); err != nil {
				t.Fatal(err)
			}
			held := `{"pid":1,"host":"foreign","nonce":"old"}`
			if err := os.WriteFile(filepath.Join(path, "owner"), []byte(held), 0600); err != nil {
				t.Fatal(err)
			}
			if err := os.Chtimes(path, time.Now().Add(-time.Hour), time.Now().Add(-time.Hour)); err != nil {
				t.Fatal(err)
			}
			var claim *credentialClaim
			if reserved {
				var err error
				claim, err = acquireCredentialClaim(context.Background(), path+".breaking", "write", false)
				if err != nil {
					t.Fatal(err)
				}
				defer claim.close()
				if err := os.Chtimes(claim.path, time.Now().Add(-time.Hour), time.Now().Add(-time.Hour)); err != nil {
					t.Fatal(err)
				}
			}
			ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
			defer cancel()
			lock, err := acquireCredentialLock(ctx, dir)
			if reserved {
				if err == nil {
					lock.close()
					t.Fatal("stale write reservation reclaimed")
				}
				if readCredentialOwner(path) != held || readCredentialOwner(claim.path) != claim.owner {
					t.Fatal("paused writer lost ownership")
				}
			} else {
				if err != nil {
					t.Fatal(err)
				}
				if readCredentialOwner(path) == held {
					t.Fatal("stale owner retained")
				}
				lock.close()
			}
		})
	}
}

func TestCredentialLostOwnerCannotWriteOrDeleteSuccessor(t *testing.T) {
	dir := t.TempDir()
	lock, err := acquireCredentialLock(context.Background(), dir)
	if err != nil {
		t.Fatal(err)
	}
	if err := lock.reserve(context.Background()); err != nil {
		t.Fatal(err)
	}
	claim := lock.claim.Load()
	if err := os.WriteFile(filepath.Join(lock.path, "owner"), []byte("successor"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claim.path, "owner"), []byte("successor-claim"), 0600); err != nil {
		t.Fatal(err)
	}
	if lock.validate() == nil {
		t.Fatal("lost owner validated")
	}
	claim.close()
	if readCredentialOwner(claim.path) != "successor-claim" {
		t.Fatal("deleted successor reservation")
	}
	if err := os.RemoveAll(claim.path); err != nil {
		t.Fatal(err)
	}
	lock.close()
	if readCredentialOwner(lock.path) != "successor" {
		t.Fatal("deleted successor lock")
	}
}

func TestCredentialWaitCancellationSendsNoRequest(t *testing.T) {
	path := credentialHome(t)
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1) }))
	defer server.Close()
	saveTestSession(t, path, server.URL, 0)
	lock, err := acquireCredentialLock(context.Background(), filepath.Dir(path))
	if err != nil {
		t.Fatal(err)
	}
	defer lock.close()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	_, err = New(Config{Profile: "work"}).Get(ctx, "key")
	if !errors.Is(err, context.DeadlineExceeded) || calls.Load() != 0 {
		t.Fatalf("calls=%d err=%v", calls.Load(), err)
	}
}

func TestCredentialProcessWorker(t *testing.T) {
	if os.Getenv("LOOM_GO_RENEW_CHILD") != "1" {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := New(Config{Profile: "work"}).Get(ctx, "key"); err != nil {
		t.Fatal(err)
	}
}

func TestCredentialSeparateProcessesRefreshOnce(t *testing.T) {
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
				t.Error("child used stale token")
			}
			_, _ = io.WriteString(w, `{}`)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 0)
	var commands []*exec.Cmd
	for i := 0; i < 4; i++ {
		command := exec.Command(os.Args[0], "-test.run=^TestCredentialProcessWorker$")
		command.Env = append(os.Environ(), "LOOM_GO_RENEW_CHILD=1")
		if err := command.Start(); err != nil {
			t.Fatal(err)
		}
		commands = append(commands, command)
	}
	for _, command := range commands {
		if err := command.Wait(); err != nil {
			t.Error(err)
		}
	}
	if refreshes.Load() != 1 {
		t.Fatalf("refreshes=%d", refreshes.Load())
	}
}
