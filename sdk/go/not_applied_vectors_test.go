package loom

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"reflect"
	"testing"
)

type notAppliedVectors struct {
	Description string             `json:"description"`
	Vectors     []notAppliedVector `json:"vectors"`
}

type notAppliedVector struct {
	Name     string                     `json:"name"`
	Op       string                     `json:"op"`
	ReadOnly bool                       `json:"read_only"`
	Applied  appliedRow                 `json:"applied"`
	Payload  map[string]json.RawMessage `json:"payload"`
	Headers  map[string]string          `json:"headers"`
	Answer   map[string]json.RawMessage `json:"answer"`
	Raises   *notAppliedRaises          `json:"raises"`
}

type notAppliedRaises struct {
	Fields  []string `json:"fields"`
	Stored  bool     `json:"stored"`
	Message *string  `json:"message"`
}

// appliedRow is a row's fields and proofs in the file's order, which a map does not keep:
// the order is the order of the error's fields.
type appliedRow []appliedField

func (r *appliedRow) UnmarshalJSON(raw []byte) error {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	if token, err := decoder.Token(); err != nil || token != json.Delim('{') {
		return fmt.Errorf("a row is an object of request field to proof field: %s", raw)
	}
	for decoder.More() {
		var field, proof string
		token, err := decoder.Token()
		if err != nil {
			return err
		}
		field, _ = token.(string)
		if err := decoder.Decode(&proof); err != nil {
			return err
		}
		*r = append(*r, appliedField{name: field, proof: proof})
	}
	return nil
}

// TestNotAppliedVectors holds the check to the vectors every Loom SDK reads: the missing
// fields, and the Error built from them.
func TestNotAppliedVectors(t *testing.T) {
	raw, err := os.ReadFile("../testdata/not_applied_vectors.json")
	if errors.Is(err, fs.ErrNotExist) {
		t.Skip("the not-applied vectors live in the Loom repository, outside this module")
	}
	if err != nil {
		t.Fatal(err)
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	var file notAppliedVectors
	if err := decoder.Decode(&file); err != nil {
		t.Fatalf("the vector file: %v", err)
	}
	if file.Description == "" || len(file.Vectors) == 0 {
		t.Fatal("the vector file holds no description or no vector")
	}
	names := map[string]bool{}
	for _, vector := range file.Vectors {
		if vector.Name == "" || names[vector.Name] {
			t.Fatalf("vector name %q is empty or repeated", vector.Name)
		}
		names[vector.Name] = true
		t.Run(vector.Name, func(t *testing.T) {
			header := http.Header{}
			for name, value := range vector.Headers {
				// As sent: a name keeps its case, which the check must not depend on.
				header[name] = append(header[name], value)
			}
			fields := missingFields(sentFields(vector.Applied, vector.Payload, audienceSent(header)), vector.Answer)
			if vector.Raises == nil {
				if len(fields) != 0 {
					t.Fatalf("missing = %v, want none", fields)
				}
				return
			}
			if !reflect.DeepEqual(fields, vector.Raises.Fields) {
				t.Fatalf("missing = %v, want %v", fields, vector.Raises.Fields)
			}
			stored := !vector.ReadOnly
			if stored != vector.Raises.Stored {
				t.Fatalf("stored = %v, want %v", stored, vector.Raises.Stored)
			}
			if message := vector.Raises.Message; message != nil {
				if got := notAppliedMessage(vector.Op, fields, stored); got != *message {
					t.Fatalf("message = %q, want %q", got, *message)
				}
			}
		})
	}
}
