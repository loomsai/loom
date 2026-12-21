package loom

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"testing"
)

func TestStartRunInvalidIDReturnsSDKError(t *testing.T) {
	server, _ := fakeServer(t, http.StatusCreated, `{"run_id":" invalid "}`, map[string]string{
		"X-Request-Id": "begin-request",
	})
	client := New(Config{BaseURL: server.URL, APIKey: "test"})
	handle, err := client.StartRun(t.Context(), "goal")
	var failure *Error
	if handle != nil || !errors.As(err, &failure) {
		t.Fatalf("StartRun = %v, %v, want an SDK error without a handle", handle, err)
	}
	if failure.Code != CodeInvalidResponse || failure.Op != "run.begin" ||
		failure.Category != CategoryInternal || failure.Status != http.StatusCreated ||
		failure.RequestID != "begin-request" {
		t.Fatalf("invalid run ID error lacks response context: %+v", *failure)
	}
}

func TestRunHandleBindsIndependentClients(t *testing.T) {
	calls := make(chan recorded, 8)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		calls <- recorded{path: r.URL.Path, header: r.Header, body: body}
		if r.URL.Path == "/v1/run.begin" {
			fmt.Fprintf(w, `{"run_id":%q,"started_at":"2026-01-01T00:00:00Z"}`, body["goal"])
			return
		}
		fmt.Fprint(w, `{"results":[]}`)
	}))
	defer server.Close()
	client := New(Config{BaseURL: server.URL, APIKey: "test", Org: "org", Namespace: "default", Agent: "writer"})
	var workers sync.WaitGroup
	for _, id := range []string{"first", "second"} {
		workers.Go(func() {
			handle, err := client.StartRun(t.Context(), id, WithInput(RunBeginInput{Namespace: id}))
			if err != nil {
				t.Error(err)
				return
			}
			if handle.ID() != id {
				t.Errorf("run ID = %q, want %q", handle.ID(), id)
			}
			if _, err := handle.Client().Search(t.Context(), id, nil); err != nil {
				t.Error(err)
			}
		})
	}
	workers.Wait()
	if _, err := client.Search(t.Context(), "parent", nil); err != nil {
		t.Fatal(err)
	}
	close(calls)
	count := 0
	for call := range calls {
		count++
		label := call.header.Get("X-Loom-Run-Id")
		if call.path == "/v1/run.begin" {
			if label != "" || call.body["namespace"] != call.body["goal"] {
				t.Errorf("unexpected begin: %+v", call)
			}
			continue
		}
		if _, exists := call.body["run_id"]; exists {
			t.Errorf("search unexpectedly filters by run: %+v", call)
		}
		if call.body["query"] == "parent" {
			if label != "" || call.body["namespace"] != "default" {
				t.Errorf("parent changed: %+v", call)
			}
		} else if label == "" || call.body["query"] != label || call.body["namespace"] != label {
			t.Errorf("search bound to wrong run: %+v", call)
		}
	}
	if count != 5 {
		t.Fatalf("received %d calls, want 5", count)
	}
}

func TestRunHandleFinishPreservesReferencesAfterError(t *testing.T) {
	var attempts []recorded
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/run.begin":
			fmt.Fprint(w, `{"run_id":"run","started_at":"2026-01-01T00:00:00Z"}`)
		case "/v1/memory.search":
			fmt.Fprint(w, `{"results":[{"memory_key":"recall-only"}]}`)
		case "/v1/run.complete":
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
			attempts = append(attempts, recorded{body: body, header: r.Header})
			if len(attempts) == 1 {
				w.WriteHeader(http.StatusBadRequest)
				fmt.Fprint(w, `{"detail":{"code":"VALIDATION_ERROR","message":"refused"}}`)
				return
			}
			fmt.Fprint(w, `{"run_id":"run","status":"completed"}`)
		default:
			t.Errorf("unexpected path %s", r.URL.Path)
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	client := New(Config{BaseURL: server.URL, APIKey: "test", Org: "org", Namespace: "default", Agent: "writer"})
	handle, err := client.StartRun(t.Context(), "goal", WithInput(RunBeginInput{
		Namespace: "scope", UserID: Ptr("user"), SessionID: Ptr("session"),
	}))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := handle.Client().Search(t.Context(), "question", nil); err != nil {
		t.Fatal(err)
	}
	handle.Used("key", " key ", "unknown")
	handle.UsedVersion("key", 9007199254740993)
	handle.UsedVersion("key", 10)
	handle.Delivered("key", "key", "recall-only")
	option := WithInput(RunCompleteInput{Org: "wrong", Namespace: "wrong", RunID: "wrong", FinalResponse: Ptr("answer")})
	if _, err := handle.Finish(t.Context(), "completed", option); err == nil {
		t.Fatal("first completion unexpectedly succeeded")
	}
	result, err := handle.Finish(t.Context(), "completed", option)
	if err != nil || result.Status != "completed" {
		t.Fatalf("Finish = %v, %v", result, err)
	}
	if _, err := handle.Finish(t.Context(), "completed"); !errors.Is(err, ErrRunFinished) {
		t.Fatalf("repeated Finish = %v, want ErrRunFinished", err)
	}
	if len(attempts) != 2 {
		t.Fatalf("received %d completion attempts, want 2", len(attempts))
	}
	want := map[string]any{
		"org": "org", "namespace": "scope", "user_id": "user", "session_id": "session",
		"run_id": "run", "status": "completed", "final_response": "answer",
		"memories_used": []any{"key", "unknown"}, "used_versions": []any{"9007199254740993", "0"},
		"memories_delivered": []any{"key"},
	}
	for _, call := range attempts {
		if !reflect.DeepEqual(call.body, want) || call.header.Get("X-Loom-Run-Id") != "run" {
			t.Errorf("completion = %+v, want body %v with run label", call, want)
		}
	}
}

func TestRunHandleDistinguishesEmptyDeliveryFromOmitted(t *testing.T) {
	for _, delivered := range []bool{false, true} {
		var body map[string]any
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/v1/run.begin" {
				fmt.Fprint(w, `{"run_id":"run","started_at":"2026-01-01T00:00:00Z"}`)
				return
			}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
			fmt.Fprint(w, `{"run_id":"run","status":"cancelled"}`)
		}))
		t.Cleanup(server.Close)
		client := New(Config{BaseURL: server.URL, APIKey: "test"})
		handle, err := client.StartRun(t.Context(), "goal")
		if err != nil {
			t.Fatal(err)
		}
		handle.Used("key")
		if delivered {
			handle.Delivered()
		}
		if _, err := handle.Finish(t.Context(), "cancelled"); err != nil {
			t.Fatal(err)
		}
		value, present := body["memories_delivered"]
		if present != delivered || (present && !reflect.DeepEqual(value, []any{})) {
			t.Errorf("Delivered called = %v, got %v (present = %v)", delivered, value, present)
		}
	}
}

func TestRunHandleRefusesConcurrentFinish(t *testing.T) {
	arrived := make(chan struct{})
	release := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/run.begin" {
			fmt.Fprint(w, `{"run_id":"run","started_at":"2026-01-01T00:00:00Z"}`)
			return
		}
		close(arrived)
		<-release
		fmt.Fprint(w, `{"run_id":"run","status":"failed"}`)
	}))
	defer server.Close()
	client := New(Config{BaseURL: server.URL, APIKey: "test"})
	handle, err := client.StartRun(t.Context(), "goal")
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		_, err := handle.Finish(t.Context(), "failed")
		done <- err
	}()
	select {
	case <-arrived:
	case err := <-done:
		t.Fatalf("first Finish did not reach the server: %v", err)
	}
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	_, err = handle.Finish(cancelled, "completed")
	close(release)
	if !errors.Is(err, ErrRunFinishing) {
		t.Errorf("concurrent Finish = %v, want ErrRunFinishing", err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}
