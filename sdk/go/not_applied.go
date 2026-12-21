package loom

import (
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strings"
)

// CodeNotApplied is the Code of the Error a call returns when a 2xx answer shows the
// server did not apply a field the request sent: it does not know the field, as an older
// build during a rolling upgrade does not. Fields names them and Stored tells whether a
// write was stored without them; the Error is retryable only when nothing was stored.
const CodeNotApplied = "NOT_APPLIED"

const (
	// audienceField is the field a reply echoes with the audience it was read for. An
	// operation whose row names it also counts a non-blank audienceHeader as an audience
	// sent.
	audienceField  = "audience"
	audienceHeader = "X-Loom-Audience"
	// eachEntry is how a row writes a field of each item of the request's entries.
	eachEntry = "entries[]."
)

// appliedField is one request field an operation checks was applied, and the answer
// field only a server that applied it sends ("": ignored_args alone tells).
type appliedField struct{ name, proof string }

// notAppliedDetail is what a CodeNotApplied Error adds. It sits behind a pointer, so an
// Error stays comparable.
type notAppliedDetail struct {
	fields []string
	stored bool
}

// Fields names the request fields a CodeNotApplied answer shows were not applied, in the
// order the operation lists them; nil for every other code.
func (e *Error) Fields() []string {
	if e.notApplied == nil {
		return nil
	}
	return slices.Clone(e.notApplied.fields)
}

// Stored reports whether a CodeNotApplied write was stored without Fields: sending it
// again writes it again. It is false for every other code.
func (e *Error) Stored() bool { return e.notApplied != nil && e.notApplied.stored }

// sentFields returns the fields of checked that request sent, in checked's order: a
// top-level field not null, entries[].f when some entry carries f not null, and audience
// also when the request carried the audience header. The entries items are decoded only
// for a row that names a field of them.
func sentFields(checked []appliedField, request map[string]json.RawMessage, audience bool) []appliedField {
	var entries []map[string]json.RawMessage
	if slices.ContainsFunc(checked, func(field appliedField) bool { return strings.HasPrefix(field.name, eachEntry) }) {
		// Entries that are not an array of objects send no field of them.
		_ = json.Unmarshal(request["entries"], &entries)
	}
	var sent []appliedField
	for _, field := range checked {
		name, each := strings.CutPrefix(field.name, eachEntry)
		if each && slices.ContainsFunc(entries, func(item map[string]json.RawMessage) bool { return present(item[name]) }) ||
			!each && (present(request[name]) || name == audienceField && audience) {
			sent = append(sent, field)
		}
	}
	return sent
}

// missingFields returns the names of the sent fields that answer shows were not applied,
// each without its entries[]. prefix: ignored_args names it, or its proof is absent or null.
func missingFields(sent []appliedField, answer map[string]json.RawMessage) []string {
	var ignored []string
	// An absent or malformed ignored_args names nothing.
	_ = json.Unmarshal(answer["ignored_args"], &ignored)
	var missing []string
	for _, field := range sent {
		bare := strings.TrimPrefix(field.name, eachEntry)
		if slices.Contains(ignored, bare) || field.proof != "" && !present(answer[field.proof]) {
			missing = append(missing, bare)
		}
	}
	return missing
}

// notAppliedMessage is the message every Loom SDK prints for an answer of op that did not
// apply fields. A stored write is never told to be sent again.
func notAppliedMessage(op string, fields []string, stored bool) string {
	done, pronoun := "answered", "them"
	if stored {
		done = "stored the write"
	}
	if len(fields) == 1 {
		pronoun = "it"
	}
	return fmt.Sprintf("%s: this server does not support %s; it %s without %s", op, strings.Join(fields, ", "), done, pronoun)
}

// audienceSent reports whether header carries a non-blank X-Loom-Audience, named in any case.
func audienceSent(header http.Header) bool {
	for name, values := range header {
		if strings.EqualFold(name, audienceHeader) && slices.ContainsFunc(values, func(v string) bool {
			return strings.TrimSpace(v) != ""
		}) {
			return true
		}
	}
	return false
}

// notApplied returns the Error for a status 2xx answer of op that shows a field of its row
// in appliedFieldOperations, sent in payload with header, was not applied; nil for an
// operation with no row, a request that sent none of its fields, and a body that is not a
// JSON object. It decodes the raw answer, which a typed output may not hold all of, and
// only once a checked field was sent. Stored is true unless the operation is read-only.
func notApplied(op string, status int, payload, answer []byte, header http.Header, requestID string) *Error {
	checked, ok := appliedFieldOperations[op]
	if !ok {
		return nil
	}
	var request map[string]json.RawMessage
	if json.Unmarshal(payload, &request) != nil {
		return nil
	}
	sent := sentFields(checked, request, audienceSent(header))
	if len(sent) == 0 {
		return nil
	}
	var decoded map[string]json.RawMessage
	if json.Unmarshal(answer, &decoded) != nil {
		return nil
	}
	fields := missingFields(sent, decoded)
	if len(fields) == 0 {
		return nil
	}
	stored := !operationPolicies[op].readOnly
	return &Error{
		Op: op, Status: status, Code: CodeNotApplied, Message: notAppliedMessage(op, fields, stored),
		Category: CategoryDependency, Retryable: !stored, RequestID: requestID,
		notApplied: &notAppliedDetail{fields: fields, stored: stored},
	}
}
