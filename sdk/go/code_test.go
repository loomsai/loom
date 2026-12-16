package loom

import (
	"context"
	"errors"
	"net/http"
	"testing"
)

func TestCodeReposUsesClientIdentityAndReturnsRepositoryEntries(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"repos":[{"repo":"team/service","namespace":"code","branch":"main"}]}`, nil)
	repo := "team/service"
	out, err := newClient(srv).Code.Repos(context.Background(), WithRepo(repo), WithRepoFields("repo", "branch"))
	if err != nil {
		t.Fatal(err)
	}
	if rec.method != http.MethodPost || rec.path != "/v1/code.repos" || rec.header.Get("Authorization") != "Bearer tok" {
		t.Fatalf("unexpected request: %s %s, headers %v", rec.method, rec.path, rec.header)
	}
	assertBody(t, rec, map[string]any{
		"org": "acme", "namespace": "support", "agent": "assistant", "repo": repo,
		"fields": []any{"repo", "branch"},
	})
	if len(out.Repos) != 1 || out.Repos[0].Repo == nil || *out.Repos[0].Repo != repo {
		t.Fatalf("unexpected repos: %+v", out.Repos)
	}
}

func TestCodeReposWithNoOptionsListsAllVisibleEntries(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"repos":[]}`, nil)
	out, err := newClient(srv).Code.Repos(context.Background())
	if err != nil || out == nil || out.Repos == nil || len(out.Repos) != 0 {
		t.Fatalf("Repos = (%v, %v), want an empty list", out, err)
	}
	assertBody(t, rec, map[string]any{"org": "acme", "namespace": "support", "agent": "assistant"})
}

func TestCodeReposKeepsCandidateOrder(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"repos":[]}`, nil)
	_, err := newClient(srv).Code.Repos(context.Background(), WithRepoCandidates("team/fork", "team/upstream"))
	if err != nil {
		t.Fatal(err)
	}
	assertBody(t, rec, map[string]any{
		"org": "acme", "namespace": "support", "agent": "assistant",
		"repos": []any{"team/fork", "team/upstream"},
	})
}

func TestCodeReposKeepsExplicitIdentityAndServerError(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusForbidden, `{"detail":{"code":"AUTH_INSUFFICIENT"}}`, nil)
	namespace := "requested"
	out, err := newClient(srv).Code.Repos(context.Background(), func(input *CodeReposInput) {
		input.Namespace = &namespace
	})
	var apiErr *Error
	if out != nil || !errors.As(err, &apiErr) || apiErr.Code != "AUTH_INSUFFICIENT" {
		t.Fatalf("Repos = (%v, %v), want a typed authorization error", out, err)
	}
	assertBody(t, rec, map[string]any{"org": "acme", "namespace": namespace, "agent": "assistant"})
}

func TestCodeReposPreservesContextCancellation(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"repos":[]}`, nil)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, err := newClient(srv).Code.Repos(ctx)
	if !errors.Is(err, context.Canceled) || rec.path != "" {
		t.Fatalf("error = %v, request path = %q", err, rec.path)
	}
}
