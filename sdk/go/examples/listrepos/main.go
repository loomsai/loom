// List the code repositories visible to a Loom credential.
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"time"

	loom "github.com/ClickHouse/loom/sdk/go"
)

func main() {
	repo := flag.String("repo", "", "repository to list, as owner/name or URL")
	flag.Parse()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	client := loom.New(loom.Config{
		Org:   os.Getenv("LOOM_ORG"),
		Agent: "repo-inventory",
	})
	var opts []loom.CodeReposOption
	if *repo != "" {
		opts = append(opts, loom.WithRepo(*repo))
	}
	out, err := client.Code.Repos(ctx, opts...)
	if err != nil {
		log.Fatal(err)
	}
	if len(out.Repos) == 0 {
		fmt.Println("No code repositories are visible to this client.")
		return
	}
	fmt.Println("REPOSITORY\tBRANCH\tNAMESPACE")
	for _, repo := range out.Repos {
		fmt.Printf("%s\t%s\t%s\n", text(repo.Repo), text(repo.Branch), text(repo.Namespace))
	}
}

func text(value *string) string {
	if value == nil {
		return "-"
	}
	return *value
}
