package loom_test

import (
	"encoding/json"
	"testing"

	loom "github.com/ClickHouse/loom/sdk/go"
)

// Map indexing on these response fields compiled before use_guidance was typed.
func TestSearchSectionsAndCodeLessonsStayIndexableMaps(t *testing.T) {
	var out loom.SearchOutput
	if err := json.Unmarshal([]byte(`{"memory":{"results":[{"key":"k"}]},"knowledge":{"results":[]}}`), &out); err != nil {
		t.Fatal(err)
	}
	var results json.RawMessage = (*out.Memory)["results"]
	var knowledge json.RawMessage = (*out.Knowledge)["results"]
	if len(results) == 0 || len(knowledge) == 0 {
		t.Fatalf("sections lost their results: %s %s", results, knowledge)
	}

	var code loom.CodeSearchOutput
	if err := json.Unmarshal([]byte(`{"lessons":[{"memory_key":"m"}]}`), &code); err != nil {
		t.Fatal(err)
	}
	var key json.RawMessage = (*code.Lessons)[0]["memory_key"]
	if string(key) != `"m"` {
		t.Fatalf("lesson key = %s", key)
	}
}
