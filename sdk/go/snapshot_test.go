package loom_test

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"

	loom "github.com/ClickHouse/loom/sdk/go"
)

func TestNamespaceSnapshotCanBeRestoredAsTypedPayload(t *testing.T) {
	const snapshotJSON = `{"snapshot_id":"12345678-1234-4234-8234-123456789abc",
		"org":"acme","source_namespace":"support","created_at":"2026-01-01T00:00:00Z",
		"memory_count":0,"type_count":0,"grant_count":0,"audit_tail_count":0,
		"include_embeddings":false,"memories":[],"types":[],"grants":[],"audit_tail":[]}`
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/namespace.snapshot", func(w http.ResponseWriter, _ *http.Request) {
		var response map[string]json.RawMessage
		if err := json.Unmarshal([]byte(snapshotJSON), &response); err != nil {
			t.Error(err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		response["ignored_args"] = json.RawMessage(`["extra"]`)
		_ = json.NewEncoder(w).Encode(response)
	})
	requests := make(chan json.RawMessage, 1)
	mux.HandleFunc("/v1/namespace.restore", func(w http.ResponseWriter, r *http.Request) {
		var body json.RawMessage
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		requests <- body
		_, _ = io.WriteString(w, `{"restored":true}`)
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	c := loom.New(loom.Config{BaseURL: srv.URL, Org: "acme", Namespace: "support"})
	ctx := context.Background()
	snapshot, err := c.Namespace.Snapshot(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.IgnoredArgs == nil || len(*snapshot.IgnoredArgs) != 1 {
		t.Fatalf("missing response feedback: %v", snapshot.IgnoredArgs)
	}
	restored, err := c.Namespace.Restore(ctx, loom.NamespaceRestoreInput{
		TargetNamespace: "archive",
		Payload:         snapshot.NamespaceSnapshotPayload,
	})
	if err != nil || !restored.Restored {
		t.Fatalf("restore: %v, %v", restored, err)
	}
	var got, want any
	if err := json.Unmarshal(<-requests, &got); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(`{"org":"acme","target_namespace":"archive","payload":`+snapshotJSON+`}`), &want); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("restore body = %v, want %v", got, want)
	}
}
