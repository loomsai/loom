// The runbook example gives a release agent a document and a working memory
// block, then asks Loom to assemble context for the next step.
package main

import (
	"context"
	"fmt"
	"log"
	"os"
	"strings"
	"time"

	loom "github.com/ClickHouse/loom/sdk/go"
)

func main() {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	client := loom.New(loom.Config{
		Org:       os.Getenv("LOOM_ORG"),
		Namespace: os.Getenv("LOOM_NAMESPACE"),
		Agent:     "release-assistant",
	})
	if err := run(ctx, client); err != nil {
		log.Fatal(err)
	}
}

func run(ctx context.Context, client *loom.Client) error {
	const uri = "https://example.com/runbooks/loom-go-sdk-release-demo"
	const runbook = "# Release checklist\nVerify staging health and confirm the rollback version before deploying."
	doc, err := client.Knowledge.Upsert(ctx, loom.KnowledgeUpsertInput{
		SourceURI: uri,
		Title:     loom.Ptr("Release checklist"),
		Content:   runbook,
	})
	if err != nil {
		return err
	}
	saved, err := client.Knowledge.Get(ctx, uri)
	if err != nil {
		return err
	}
	if content, ok := saved.Content.Get(); !saved.Found || !ok || content != runbook {
		return fmt.Errorf("could not read back runbook %q", uri)
	}
	fmt.Printf("Read runbook %s\n", doc.DocID)

	const block = "go-sdk-release-demo"
	const note = "Staging is healthy. The rollback version still needs confirmation."
	if _, err := client.WorkingMemory.Set(ctx, note, loom.WithWorkingMemorySetBlockKey(block)); err != nil {
		return err
	}
	memory, err := client.WorkingMemory.Get(ctx, loom.WithWorkingMemoryGetBlockKey(block))
	if err != nil {
		return err
	}
	if !memory.Found || memory.Content == nil || *memory.Content != note {
		return fmt.Errorf("could not read back working memory block %q", block)
	}
	fmt.Printf("Read working memory: %s\n", *memory.Content)

	pack, err := client.Context.Pack(ctx, "What does the release checklist say about staging health and rollback?",
		loom.WithPackKnowledge(true), loom.WithPackTokenBudget(800))
	if err != nil {
		return err
	}
	if !strings.Contains(pack.Sections["knowledge"], "Verify staging health") ||
		!strings.Contains(pack.Sections["working_memory"], note) {
		return fmt.Errorf("context pack did not contain both the runbook and working memory")
	}
	fmt.Printf("Context pack: %d sections, %d token budget\n%s\n", pack.SectionCount, pack.TokenBudget, pack.Rendered)
	return nil
}
