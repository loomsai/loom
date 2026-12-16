package wire_test

import (
	"encoding/json"
	"math"
	"strconv"
	"testing"

	"github.com/ClickHouse/loom/sdk/go/wire"
)

func TestMemorySetRequestJSON(t *testing.T) {
	off := false
	tags := []string{}
	relations := [][3]string{{"job", "uses", "queue"}}
	input := wire.MemorySetInput{
		Org:       "org",
		Namespace: "ns",
		Agent:     "agent",
		MemoryKey: "key",
		Value:     json.RawMessage(`{"sequence":9007199254740993}`),
		Tags:      &tags,
		Relations: &relations,
		Pinned:    &off,
	}
	fields := jsonFields(t, input)
	for key, want := range map[string]string{
		"memory_key": `"key"`,
		"value":      `{"sequence":9007199254740993}`,
		"tags":       `[]`,
		"relations":  `[["job","uses","queue"]]`,
		"pinned":     `false`,
	} {
		if got := string(fields[key]); got != want {
			t.Errorf("field %s = %q, want %s", key, got, want)
		}
	}
	if _, ok := fields["ttl_seconds"]; ok {
		t.Fatal("unset ttl_seconds was sent")
	}
}

func TestMemorySetDistinguishesNullAndZeroTTL(t *testing.T) {
	input := wire.MemorySetInput{TTLSeconds: wire.Null[int64]()}
	if got := string(jsonFields(t, input)["ttl_seconds"]); got != "null" {
		t.Fatalf("explicit null sent %q, want null", got)
	}
	input.TTLSeconds = wire.Some(int64(0))
	if got := string(jsonFields(t, input)["ttl_seconds"]); got != "0" {
		t.Fatalf("zero inner value sent %q, want 0", got)
	}
}

func TestNamespaceRegisterKeepsCoverageSweepOnJSONRoundTrip(t *testing.T) {
	for _, tc := range []struct{ name, member, want string }{
		{"omitted", "", ""},
		{"inherit", `,"coverage_sweep":null`, "null"},
		{"disabled", `,"coverage_sweep":false`, "false"},
		{"enabled", `,"coverage_sweep":true`, "true"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := `{"org":"org","namespace":"ns","owner_email":"owner"` + tc.member + `}`
			var request wire.NamespaceRegisterInput
			if err := json.Unmarshal([]byte(body), &request); err != nil {
				t.Fatal(err)
			}
			if got := string(jsonFields(t, request)["coverage_sweep"]); got != tc.want {
				t.Fatalf("round-trip coverage_sweep = %q, want %q", got, tc.want)
			}
		})
	}
}

func TestDecodeProjectedMemoryGet(t *testing.T) {
	// The projection keeps found/unchanged and the requested version and value.
	const body = `{"found":true,"unchanged":false,"version":9007199254740993,"value":[null,1]}`
	var out wire.MemoryGetOutput
	if err := json.Unmarshal([]byte(body), &out); err != nil {
		t.Fatal(err)
	}
	if out.Found == nil || !*out.Found || out.MemoryID != nil {
		t.Fatalf("projected fields decoded incorrectly: found=%v, memory_id=%v", out.Found, out.MemoryID)
	}
	if version, ok := out.Version.Get(); !ok || version != 9007199254740993 {
		t.Fatal("projected version was lost or rounded")
	}
	if got := string(out.Value); got != "[null,1]" {
		t.Errorf("value = %q, want [null,1]", got)
	}
}

func TestDecodeKnowledgeReportsAtTheLargestTargetVersion(t *testing.T) {
	// target_version is a ClickHouse UInt64, so the API accepts up to its maximum.
	var got wire.KnowledgeReportsGetOutput
	if err := json.Unmarshal([]byte(`{"found":true,"report":{"target_version":18446744073709551615}}`), &got); err != nil {
		t.Fatal(err)
	}
	report, ok := got.Report.Get()
	if !ok || report.TargetVersion == nil || *report.TargetVersion != math.MaxUint64 {
		t.Fatal("get lost the largest target version")
	}
	var list wire.KnowledgeReportsListOutput
	if err := json.Unmarshal([]byte(`{"reports":[{"target_version":18446744073709551615}]}`), &list); err != nil {
		t.Fatal(err)
	}
	if list.Reports == nil || len(*list.Reports) != 1 {
		t.Fatal("list lost its report")
	}
	if v := (*list.Reports)[0].TargetVersion; v == nil || *v != math.MaxUint64 {
		t.Fatal("list lost the largest target version")
	}
}

func TestKnowledgeReportSearchHitAtTheLargestVersion(t *testing.T) {
	// A hit's version covers a memory version's range, a ClickHouse UInt64.
	var got wire.KnowledgeReportsGetOutput
	body := `{"found":true,"report":{"search":{"request_id":"r1","op":"memory.search",` +
		`"hits":[{"kind":"memory","key":"k","version":18446744073709551615}]}}}`
	if err := json.Unmarshal([]byte(body), &got); err != nil {
		t.Fatal(err)
	}
	report, ok := got.Report.Get()
	if !ok {
		t.Fatal("get lost its report")
	}
	search, ok := report.Search.Get()
	if !ok || search.Hits == nil || len(*search.Hits) != 1 {
		t.Fatal("get lost the search's hit")
	}
	if v := (*search.Hits)[0].Version; v == nil || *v != math.MaxUint64 {
		t.Fatal("get lost the largest hit version")
	}
	top := uint64(math.MaxUint64)
	sent, err := json.Marshal(wire.KnowledgeReportSearchHit{Kind: "memory", Key: "k", Version: &top})
	if err != nil {
		t.Fatal(err)
	}
	if want := `{"kind":"memory","key":"k","version":18446744073709551615}`; string(sent) != want {
		t.Fatalf("hit = %s, want %s", sent, want)
	}
}

func TestDecodeProjectedMemoryGetDistinguishesNullAndOmitted(t *testing.T) {
	var out wire.MemoryGetOutput
	if err := json.Unmarshal([]byte(`{"found":true,"expires_at":null}`), &out); err != nil {
		t.Fatal(err)
	}
	if !out.ExpiresAt.IsNull() || out.ValidTo.IsNull() {
		t.Fatal("explicit null and omitted date are indistinguishable")
	}
	if _, ok := out.ExpiresAt.Get(); ok {
		t.Fatal("null expiry has a concrete value")
	}
	fields := jsonFields(t, out)
	if string(fields["expires_at"]) != "null" || fields["valid_to"] != nil {
		t.Fatalf("projection changed on encode: %v", fields)
	}
}

func TestDecodeCategoryRegisterWithoutWrittenIsNotACheckedWrite(t *testing.T) {
	// A server that does not check if_match_sha256 answers without written.
	var unchecked wire.NamespaceRegisterCategoryOutput
	if err := json.Unmarshal([]byte(`{"category_id":"c","embedded":true}`), &unchecked); err != nil {
		t.Fatal(err)
	}
	if _, ok := unchecked.Written.Get(); ok || unchecked.Written.IsNull() {
		t.Fatal("an answer without written reads as one that carries it")
	}
	for _, wrote := range []bool{true, false} {
		var checked wire.NamespaceRegisterCategoryOutput
		body := `{"category_id":"c","embedded":true,"written":` + strconv.FormatBool(wrote) + `}`
		if err := json.Unmarshal([]byte(body), &checked); err != nil {
			t.Fatal(err)
		}
		if got, ok := checked.Written.Get(); !ok || got != wrote {
			t.Fatalf("written %v decoded as %v, present %v", wrote, got, ok)
		}
	}
}

func TestOptionalRejectsInvalidValues(t *testing.T) {
	field := wire.Some(true)
	if err := json.Unmarshal([]byte(`"true"`), &field); err == nil {
		t.Fatal("accepted a JSON string as a bool")
	}
	if value, ok := field.Get(); !ok || !value {
		t.Fatal("failed decode discarded the prior value")
	}
	if _, err := json.Marshal(append(field, field...)); err == nil {
		t.Fatal("accepted an optional field containing multiple values")
	}
	var unset wire.Optional[bool]
	if got, err := json.Marshal(unset); err != nil || string(got) != "null" {
		t.Fatalf("standalone unset optional = %s, error = %v; want null", got, err)
	}
}

func TestDecodeHTTPResponseFeedback(t *testing.T) {
	const body = `{"found":false,"ignored_args":["memory_keey"],"did_you_mean":{"memory_keey":"memory_key"},"mirrored":true}`
	var out wire.MemoryGetOutput
	if err := json.Unmarshal([]byte(body), &out); err != nil {
		t.Fatal(err)
	}
	if out.IgnoredArgs == nil || len(*out.IgnoredArgs) != 1 || (*out.IgnoredArgs)[0] != "memory_keey" {
		t.Fatalf("missing ignored argument: %v", out.IgnoredArgs)
	}
	if out.DidYouMean == nil || (*out.DidYouMean)["memory_keey"] != "memory_key" {
		t.Fatalf("missing spelling suggestion: %v", out.DidYouMean)
	}
	if out.Mirrored == nil || !*out.Mirrored {
		t.Fatal("missing mirror flag")
	}
}

func TestRequiredZeroIsEncoded(t *testing.T) {
	out := wire.MemoryUpdateByIDOutput{}
	if got := string(jsonFields(t, out)["updated"]); got != "false" {
		t.Fatalf("required updated field = %q, want false", got)
	}
}

func jsonFields(t *testing.T, value any) map[string]json.RawMessage {
	t.Helper()
	body, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(body, &fields); err != nil {
		t.Fatal(err)
	}
	return fields
}
