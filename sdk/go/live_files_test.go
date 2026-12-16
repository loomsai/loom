package loom_test

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	loom "github.com/ClickHouse/loom/sdk/go"
)

func filesLiveClient(t *testing.T, token string) (*loom.Client, context.Context) {
	t.Helper()
	base := os.Getenv("LOOM_GO_FILES_URL")
	if base == "" {
		t.Skip("run through tests/integration/test_sdk_go_files.py")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	t.Cleanup(cancel)
	return loom.New(loom.Config{
		BaseURL: base, Org: os.Getenv("LOOM_GO_FILES_ORG"), Namespace: "docs",
		Agent: "go-files", APIKey: token, DisablePacing: true,
	}), ctx
}

func TestLoomFilesUpload(t *testing.T) {
	client, ctx := filesLiveClient(t, os.Getenv("LOOM_GO_FILES_TOKEN"))
	data, err := os.ReadFile(os.Getenv("LOOM_GO_FILES_INPUT"))
	if err != nil {
		t.Fatal(err)
	}
	ctx, capture := loom.WithResponseMetadata(ctx)
	up, err := client.Knowledge.Upload(ctx, os.Getenv("LOOM_GO_FILES_INPUT"),
		loom.WithUploadContentType("application/pdf"), loom.WithUploadMaxBytes(8<<20))
	if err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256(data)
	if up.UploadID == "" || up.Namespace != "docs" || up.SHA256 != hex.EncodeToString(digest[:]) ||
		up.Size != int64(len(data)) || up.Filename != "manual.pdf" || up.Format != "pdf" ||
		up.ExpiresAt == "" || capture.Snapshot().Status != 201 {
		t.Fatalf("upload fields: %+v metadata=%+v", up, capture.Snapshot())
	}
	job, err := client.Knowledge.Ingest(ctx, "repo://go-files/manual.pdf",
		loom.WithInput(loom.KnowledgeIngestInput{UploadID: loom.Ptr(up.UploadID)}))
	if err != nil || job.State != "pending" {
		t.Fatalf("ingest: %+v %v", job, err)
	}
	out, err := json.Marshal(job)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(os.Getenv("LOOM_GO_FILES_JOB_FILE"), out, 0600); err != nil {
		t.Fatal(err)
	}
}

func TestLoomFilesReadBack(t *testing.T) {
	client, ctx := filesLiveClient(t, os.Getenv("LOOM_GO_FILES_TOKEN"))
	jobBytes, err := os.ReadFile(os.Getenv("LOOM_GO_FILES_JOB_FILE"))
	if err != nil {
		t.Fatal(err)
	}
	var job loom.KnowledgeIngestOutput
	if err := json.Unmarshal(jobBytes, &job); err != nil {
		t.Fatal(err)
	}
	status, err := client.Knowledge.IngestStatus(ctx, job.IngestionID)
	if err != nil || !status.Found || status.State == nil || *status.State != "ready" ||
		status.Retrieval == nil || *status.Retrieval != "ready" {
		t.Fatalf("ingest status: %+v %v", status, err)
	}
	original, err := os.ReadFile(os.Getenv("LOOM_GO_FILES_INPUT"))
	if err != nil {
		t.Fatal(err)
	}
	output := filepath.Join(t.TempDir(), "manual.pdf")
	if err := client.Knowledge.Download(ctx, job.SourceURI, output, loom.WithDownloadMaxBytes(8<<20)); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(output)
	if err != nil || !bytes.Equal(raw, original) {
		t.Fatalf("binary round trip: %d bytes, expected %d, err=%v", len(raw), len(original), err)
	}
}

func TestLoomFilesTextAndAuth(t *testing.T) {
	client, ctx := filesLiveClient(t, os.Getenv("LOOM_GO_FILES_TOKEN"))
	const uri, markdown = "repo://go-files/text", "# Retention\n\nKeep raw events for 30 days.\n"
	_, err := client.Knowledge.Add(ctx, loom.KnowledgeAddInput{SourceURI: uri, Content: markdown})
	if err != nil {
		t.Fatal(err)
	}
	raw, err := client.Knowledge.DownloadBytes(ctx, uri)
	if err != nil || string(raw) != markdown {
		t.Fatalf("text download: %q %v", raw, err)
	}
	for _, token := range []string{os.Getenv("LOOM_GO_FILES_WRONG_SCOPE"), os.Getenv("LOOM_GO_FILES_VIEWER")} {
		other, _ := filesLiveClient(t, token)
		_, err := other.Knowledge.UploadBytes(ctx, []byte("x"), "x.txt")
		var e *loom.Error
		if !errors.As(err, &e) || (e.Status != 401 && e.Status != 403) {
			t.Fatalf("upload authority: %v", err)
		}
	}
	other, _ := filesLiveClient(t, os.Getenv("LOOM_GO_FILES_WRONG_SCOPE"))
	raw, err = other.Knowledge.DownloadBytes(ctx, uri)
	var e *loom.Error
	if raw != nil || !errors.As(err, &e) || (e.Status != 401 && e.Status != 403) {
		t.Fatalf("download authority: %q %v", raw, err)
	}
	viewer, _ := filesLiveClient(t, os.Getenv("LOOM_GO_FILES_VIEWER"))
	raw, err = viewer.Knowledge.DownloadBytes(ctx, uri)
	if err != nil || string(raw) != markdown {
		t.Fatalf("viewer download: %q %v", raw, err)
	}
}

func TestLoomFilesMissingBearer(t *testing.T) {
	base := os.Getenv("LOOM_GO_FILES_AUTH_REQUIRED_URL")
	if base == "" {
		t.Skip("requires an explicit auth-required private server")
	}
	t.Setenv("LOOM_API_KEY", "")
	client := loom.New(loom.Config{BaseURL: base, Org: "example", Namespace: "docs", DisablePacing: true})
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	_, uploadErr := client.Knowledge.UploadBytes(ctx, []byte("x"), "x.txt")
	raw, downloadErr := client.Knowledge.DownloadBytes(ctx, "repo://missing")
	for _, err := range []error{uploadErr, downloadErr} {
		var e *loom.Error
		if !errors.As(err, &e) || e.Status != 401 {
			t.Fatalf("missing bearer: %v", err)
		}
	}
	if raw != nil {
		t.Fatal("unauthorized download returned bytes")
	}
}
