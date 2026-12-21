package loom

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"testing"
)

// TestTheSignInLineIsTheSharedTablesRow holds loginCommand to the rows the sign-in
// lines of the Python and TypeScript clients are held to. A row holds login_go where
// the Go address rule shows its server another way.
func TestTheSignInLineIsTheSharedTablesRow(t *testing.T) {
	raw, err := os.ReadFile("../testdata/sign_in_commands.json")
	if errors.Is(err, fs.ErrNotExist) {
		t.Skip("the sign-in command table lives in the Loom repository, outside this module")
	}
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Rows []struct {
			Name    string  `json:"name"`
			Profile string  `json:"profile"`
			Server  *string `json:"server"`
			Login   string  `json:"login"`
			LoginGo string  `json:"login_go"`
		} `json:"rows"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("the table: %v", err)
	}
	if len(table.Rows) < 16 {
		t.Fatalf("the table holds %d rows, want 16 or more", len(table.Rows))
	}
	for _, row := range table.Rows {
		server, want := "", row.Login
		if row.Server != nil {
			server = *row.Server
		}
		if row.LoginGo != "" {
			want = row.LoginGo
		}
		if got := loginCommand(row.Profile, server); got != want {
			t.Errorf("%s: %s\n want %s", row.Name, got, want)
		}
	}
	for _, tc := range []struct{ name, profile, server, want string }{
		{"a byte that is no UTF-8 is written as U+FFFD", "a\xffb", "", "loom login --profile 'a�b'"},
		{
			"an address is repeated as given", "work", "https://EXAMPLE.org:443/base/",
			"loom login --server https://EXAMPLE.org:443/base/ --profile work",
		},
		{
			"a host outside ASCII is named in its ASCII form", "default", "https://löom.example",
			"loom login --server https://xn--lom-sna.example --profile default",
		},
		{
			"no part of an address that is no http or https URL is repeated", "default", "ftp://loom.example/base",
			"loom login --server '<server-url>' --profile default",
		},
	} {
		if got := loginCommand(tc.profile, tc.server); got != tc.want {
			t.Errorf("%s: %s\n want %s", tc.name, got, tc.want)
		}
	}
}
