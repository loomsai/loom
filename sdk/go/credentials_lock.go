package loom

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sync/atomic"
	"time"

	"github.com/gofrs/flock"
	"github.com/google/uuid"
)

const credentialLockPoll = 20 * time.Millisecond

// credentialLock uses the directory protocol shared with the other SDKs.
// The sibling file lock also excludes older Python clients.
type credentialLock struct {
	file        *flock.Flock
	path, owner string
	claim       atomic.Pointer[credentialClaim]
	stop, done  chan struct{}
}

type credentialClaim struct{ path, owner string }

func credentialOwner(kind string) (string, error) {
	host, err := os.Hostname()
	if err != nil {
		return "", err
	}
	nonce, err := uuid.NewRandom()
	if err != nil {
		return "", err
	}
	value, err := json.Marshal(map[string]any{
		"pid": os.Getpid(), "host": host, "time": float64(time.Now().UnixNano()) / 1e9,
		"nonce": nonce.String(), "kind": kind,
	})
	return string(value), err
}

func acquireCredentialLock(ctx context.Context, parent string) (*credentialLock, error) {
	caller := ctx
	ctx, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()
	if err := os.MkdirAll(parent, 0700); err != nil {
		return nil, authUnavailable("cannot create credentials directory", false)
	}
	file := flock.New(filepath.Join(parent, ".credentials.lock"), flock.SetPermissions(0600))
	ok, err := file.TryLockContext(ctx, credentialLockPoll)
	if err != nil || !ok {
		_ = file.Close()
		if ctx.Err() != nil {
			return nil, credentialWaitError(caller, ctx.Err())
		}
		return nil, authUnavailable("cannot acquire credentials file lock", true)
	}
	lock := &credentialLock{file: file, path: filepath.Join(parent, ".credentials.lock.d")}
	lock.owner, err = credentialOwner("lock")
	if err == nil {
		err = lock.acquireDirectory(ctx)
	}
	if err != nil {
		_ = file.Close()
		return nil, credentialWaitError(caller, err)
	}
	lock.stop, lock.done = make(chan struct{}), make(chan struct{})
	go lock.heartbeat()
	return lock, nil
}

func (l *credentialLock) acquireDirectory(ctx context.Context) error {
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		tmp, err := os.MkdirTemp(filepath.Dir(l.path), ".credentials.lock.d.*.tmp")
		if err != nil {
			return authUnavailable("cannot publish credentials lock", false)
		}
		err = os.WriteFile(filepath.Join(tmp, "owner"), []byte(l.owner), 0600)
		if err == nil {
			err = touchCredentialPath(tmp)
		}
		if err == nil {
			err = os.Rename(tmp, l.path)
		}
		_ = os.RemoveAll(tmp)
		if err == nil {
			return nil
		}
		if _, statErr := os.Stat(l.path); statErr != nil {
			if errors.Is(statErr, os.ErrNotExist) {
				continue
			}
			return authUnavailable("cannot publish credentials lock", false)
		}
		held := readCredentialOwner(l.path)
		if credentialLockStale(l.path, held) {
			claim, claimErr := acquireCredentialClaim(ctx, l.path+".breaking", "breaker", false)
			if claimErr == nil {
				err = nil
				if held == readCredentialOwner(l.path) && credentialLockStale(l.path, held) {
					err = removeCredentialDirectory(l.path)
				}
				claim.close()
				if err != nil {
					return authUnavailable("cannot remove stale credentials lock", false)
				}
			}
		}
		if err := waitRetry(ctx, credentialLockPoll); err != nil {
			return err
		}
	}
}

func acquireCredentialClaim(ctx context.Context, path, kind string, wait bool) (*credentialClaim, error) {
	owner, err := credentialOwner(kind)
	if err != nil {
		return nil, authUnavailable("cannot identify credentials lock owner", false)
	}
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if err = os.Mkdir(path, 0700); err == nil {
			if err = os.WriteFile(filepath.Join(path, "owner"), []byte(owner), 0600); err != nil {
				_ = os.RemoveAll(path)
				return nil, authUnavailable("cannot publish credentials write reservation", false)
			}
			return &credentialClaim{path: path, owner: owner}, nil
		}
		if errors.Is(err, os.ErrExist) && reclaimCredentialClaim(path, readCredentialOwner(path)) {
			continue
		}
		// A reservation can belong to a paused writer. Never reclaim it by age alone.
		if !errors.Is(err, os.ErrExist) || !wait {
			return nil, authUnavailable("credentials write reservation is unavailable", true)
		}
		if err := waitRetry(ctx, credentialLockPoll); err != nil {
			return nil, err
		}
	}
}

func (l *credentialLock) reserve(ctx context.Context) error {
	caller := ctx
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	claim, err := acquireCredentialClaim(ctx, l.path+".breaking", "write", true)
	if err != nil {
		return credentialWaitError(caller, err)
	}
	l.claim.Store(claim)
	return l.validate()
}

func credentialWaitError(caller context.Context, err error) error {
	if caller.Err() != nil {
		return caller.Err()
	}
	if errors.Is(err, context.DeadlineExceeded) {
		failure := authUnavailable("credentials lock wait timed out", true)
		failure.cause = err
		return failure
	}
	return err
}

func (l *credentialLock) validate() error {
	claim := l.claim.Load()
	if readCredentialOwner(l.path) != l.owner ||
		claim == nil || readCredentialOwner(claim.path) != claim.owner {
		return authUnavailable("credentials lock ownership was lost", false)
	}
	return nil
}

func (l *credentialLock) heartbeat() {
	defer close(l.done)
	ticker := time.NewTicker(10 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-l.stop:
			return
		case <-ticker.C:
			if readCredentialOwner(l.path) == l.owner {
				_ = touchCredentialPath(l.path)
			}
			if claim := l.claim.Load(); claim != nil && readCredentialOwner(claim.path) == claim.owner {
				_ = touchCredentialPath(claim.path)
			}
		}
	}
}

func (l *credentialLock) close() {
	close(l.stop)
	<-l.done
	if claim := l.claim.Load(); claim != nil {
		claim.close()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if claim, err := acquireCredentialClaim(ctx, l.path+".breaking", "release", true); err == nil {
		if readCredentialOwner(l.path) == l.owner {
			_ = removeCredentialDirectory(l.path)
		}
		claim.close()
	}
	_ = l.file.Close()
}

func (c *credentialClaim) close() {
	if readCredentialOwner(c.path) == c.owner {
		_ = removeCredentialDirectory(c.path)
	}
}

func readCredentialOwner(path string) string {
	raw, _ := os.ReadFile(filepath.Join(path, "owner"))
	return string(raw)
}

func touchCredentialPath(path string) error {
	now := time.Now()
	return os.Chtimes(path, now, now)
}

func credentialLockStale(path, held string) bool {
	info, err := os.Stat(path)
	if err != nil {
		return false
	}
	age := time.Since(info.ModTime())
	if age > 60*time.Second {
		return true
	}
	return age > 20*time.Second && credentialOwnerDead(held)
}

func credentialOwnerDead(held string) bool {
	var owner struct {
		Host string `json:"host"`
		PID  int    `json:"pid"`
	}
	host, err := os.Hostname()
	return err == nil && json.Unmarshal([]byte(held), &owner) == nil &&
		owner.Host == host && owner.PID > 0 && credentialPIDDead(owner.PID)
}

func reclaimCredentialClaim(path, held string) bool {
	info, err := os.Stat(path)
	if err != nil || time.Since(info.ModTime()) <= 20*time.Second ||
		!credentialOwnerDead(held) || readCredentialOwner(path) != held {
		return false
	}
	return removeCredentialDirectory(path) == nil
}

func removeCredentialDirectory(path string) error {
	nonce, err := uuid.NewRandom()
	if err != nil {
		return err
	}
	tomb := path + "." + nonce.String() + ".stale"
	if err = os.Rename(path, tomb); errors.Is(err, os.ErrNotExist) {
		return nil
	} else if err != nil {
		return err
	}
	return os.RemoveAll(tomb)
}
