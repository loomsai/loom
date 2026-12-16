package main

import (
	"context"
	"fmt"
	"log"
	"os"
	"time"

	loom "github.com/ClickHouse/loom/sdk/go"
)

func main() {
	if len(os.Args) != 4 {
		log.Fatal("usage: files <input-file> <source-uri> <output-file>")
	}
	if err := run(os.Args[1], os.Args[2], os.Args[3]); err != nil {
		log.Fatal(err)
	}
}

func run(input, sourceURI, output string) error {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	client := loom.New(loom.Config{
		Org: os.Getenv("LOOM_ORG"), Namespace: os.Getenv("LOOM_NAMESPACE"), Agent: "file-importer",
	})
	if err := ingest(ctx, client, input, sourceURI); err != nil {
		return err
	}
	if err := client.Knowledge.Download(ctx, sourceURI, output,
		loom.WithDownloadMaxBytes(128<<20)); err != nil {
		return err
	}
	fmt.Printf("downloaded to %s\n", output)
	return nil
}

func ingest(ctx context.Context, client *loom.Client, input, sourceURI string) error {
	upload, err := client.Knowledge.Upload(ctx, input,
		loom.WithUploadContentType(os.Getenv("LOOM_FILE_CONTENT_TYPE")),
		loom.WithUploadMaxBytes(128<<20))
	if err != nil {
		return err
	}
	job, err := client.Knowledge.Ingest(ctx, sourceURI,
		loom.WithInput(loom.KnowledgeIngestInput{UploadID: loom.Ptr(upload.UploadID)}))
	if err != nil {
		return err
	}
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		status, err := client.Knowledge.IngestStatus(ctx, job.IngestionID)
		if err != nil {
			return err
		}
		if !status.Found || status.State == nil {
			return fmt.Errorf("ingestion %s is missing", job.IngestionID)
		}
		switch *status.State {
		case "ready":
			if status.Retrieval == nil || *status.Retrieval != "ready" {
				return fmt.Errorf("ingestion %s is not ready for retrieval", job.IngestionID)
			}
			return nil
		case "failed", "cancelled", "partial":
			return fmt.Errorf("ingestion %s ended with state %s", job.IngestionID, *status.State)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
		}
	}
}
