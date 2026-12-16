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
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	ctx = loom.WithRequestID(ctx, "memory-inspection")
	ctx, capture := loom.WithResponseMetadata(ctx)
	client := loom.New(loom.Config{
		Org: os.Getenv("LOOM_ORG"), Namespace: os.Getenv("LOOM_NAMESPACE"),
		Agent: "memory-inspection",
	})
	out, err := client.Memory.Get(ctx, "release-checklist")
	if err != nil {
		log.Fatal(err)
	}
	meta := capture.Snapshot()
	fmt.Printf("found=%v request_id=%s attempts=%d schema=%s\n",
		out.Found != nil && *out.Found, meta.RequestID, meta.Attempts, meta.SchemaVersion)
	if rate := client.RateLimit("memory.get"); rate != nil {
		fmt.Printf("quota remaining=%d limit=%d reset_seconds=%d\n",
			rate.Remaining, rate.Limit, rate.ResetSeconds)
	}
}
