package loom

import (
	"bytes"
	"encoding/json"
	"errors"
	"io/fs"
	"net/http"
	"os"
	"strconv"
	"strings"
	"testing"
)

type protectionVectors struct {
	Description string             `json:"description"`
	Vectors     []protectionVector `json:"vectors"`
}

// protectionVector holds either an envelope, with its fills, or the parts of a body.
type protectionVector struct {
	Name     string            `json:"name"`
	Envelope json.RawMessage   `json:"envelope"`
	Body     []json.RawMessage `json:"body"`
	Expect   string            `json:"expect"`
	Fill     []protectionFill  `json:"fill"`
}

type protectionFill struct {
	Key        string            `json:"key"`
	Count      int               `json:"count"`
	Value      json.RawMessage   `json:"value"`
	TextRepeat *protectionRepeat `json:"text_repeat"`
}

type protectionRepeat struct {
	Unit  string `json:"unit"`
	Count int    `json:"count"`
}

// body joins the vector's parts into the bytes of one answer: a string is its UTF-8
// bytes, an integer from 0 to 255 is one byte, and an object is its unit's UTF-8 bytes
// count times.
func (v protectionVector) body(t *testing.T) []byte {
	t.Helper()
	var joined []byte
	for _, part := range v.Body {
		switch part[0] {
		case '"':
			var text string
			if err := json.Unmarshal(part, &text); err != nil {
				t.Fatalf("body part %s: %v", part, err)
			}
			joined = append(joined, text...)
		case '{':
			var repeat protectionRepeat
			decoder := json.NewDecoder(bytes.NewReader(part))
			decoder.DisallowUnknownFields()
			if err := decoder.Decode(&repeat); err != nil || repeat.Unit == "" || repeat.Count <= 0 {
				t.Fatalf("body part %s is not a unit and a count: %v", part, err)
			}
			joined = append(joined, strings.Repeat(repeat.Unit, repeat.Count)...)
		default:
			octet, err := strconv.ParseUint(string(part), 10, 8)
			if err != nil {
				t.Fatalf("body part %s is not a string, a byte or a unit and a count", part)
			}
			joined = append(joined, byte(octet))
		}
	}
	return joined
}

// bodyOutcome is the outcome of the vector's body.
func (v protectionVector) bodyOutcome(t *testing.T) string {
	t.Helper()
	return observedOutcome(t, v.body(t))
}

// observedOutcome hands the bytes of one answer to observe, the function every route
// hands its answer to, on a client bound to a clean store.
func observedOutcome(t *testing.T, raw []byte) string {
	t.Helper()
	store := cleanStore()
	transport := &clientTransport{protection: &sessionProtection{store: store}}
	err := transport.observe("vectors", raw, nil, http.StatusOK)
	state, _, marks := store.snapshot()
	switch {
	case err == nil && marks == 0 && state == SessionClean:
		return "clean"
	case err == nil && marks == 1 && state == SessionProtected:
		return "mirrored"
	case errors.Is(err, ErrSessionProtectionUnavailable) && marks == 1 && state == SessionProtected:
		return "refused"
	}
	t.Fatalf("observe = %v with %d marks and the store %s", err, marks, state)
	return ""
}

// envelope decodes the vector's envelope as observe decodes an answer and applies each
// fill in order. Every element of a filled array is decoded on its own.
func (v protectionVector) envelope(t *testing.T) map[string]any {
	t.Helper()
	decoded, err := decodeJSON(v.Envelope)
	if err != nil {
		t.Fatalf("envelope: %v", err)
	}
	envelope, object := decoded.(map[string]any)
	if !object {
		t.Fatalf("envelope is not an object: %s", v.Envelope)
	}
	for _, fill := range v.Fill {
		if _, present := envelope[fill.Key]; !present {
			t.Fatalf("fill names %q, which the envelope lacks", fill.Key)
		}
		filled := make([]any, fill.Count)
		for i := range filled {
			value, err := decodeJSON(fill.Value)
			if err != nil {
				t.Fatalf("fill value: %v", err)
			}
			fields, object := value.(map[string]any)
			if !object {
				t.Fatalf("fill value is not an object: %s", fill.Value)
			}
			if fill.TextRepeat != nil {
				fields["text"] = strings.Repeat(fill.TextRepeat.Unit, fill.TextRepeat.Count)
			}
			filled[i] = fields
		}
		envelope[fill.Key] = filled
	}
	return envelope
}

// TestSessionProtectionVectors runs the vectors every Loom client shares: the walk over
// a vector's envelope, and a bound client's check over the bytes of a vector's body.
func TestSessionProtectionVectors(t *testing.T) {
	raw, err := os.ReadFile("../testdata/session_protection_vectors.json")
	if errors.Is(err, fs.ErrNotExist) {
		t.Skip("the session protection vectors live in the Loom repository, outside this module")
	}
	if err != nil {
		t.Fatal(err)
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	var file protectionVectors
	if err := decoder.Decode(&file); err != nil {
		t.Fatalf("the vector file: %v", err)
	}
	if len(file.Vectors) == 0 {
		t.Fatal("the vector file holds no vector")
	}
	names := map[string]bool{}
	for _, vector := range file.Vectors {
		if vector.Name == "" || names[vector.Name] {
			t.Fatalf("vector name %q is empty or repeated", vector.Name)
		}
		names[vector.Name] = true
		if (vector.Envelope == nil) == (vector.Body == nil) || (vector.Body != nil && vector.Fill != nil) {
			t.Fatalf("vector %q holds neither or both of envelope and body, or a fill beside a body", vector.Name)
		}
		t.Run(vector.Name, func(t *testing.T) {
			if vector.Body != nil {
				if got := vector.bodyOutcome(t); got != vector.Expect {
					t.Errorf("observe = %s, want %s", got, vector.Expect)
				}
				return
			}
			marked, err := markedEnvelope(vector.envelope(t))
			got := "clean"
			switch {
			case err != nil:
				got = "refused"
				if !errors.Is(err, ErrSessionProtectionUnavailable) {
					t.Errorf("the walk failed with %v, want ErrSessionProtectionUnavailable", err)
				}
			case marked:
				got = "mirrored"
			}
			if got != vector.Expect {
				t.Errorf("walk = %s, want %s", got, vector.Expect)
			}
		})
	}
}
