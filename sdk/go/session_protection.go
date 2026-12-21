package loom

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"unicode/utf8"
)

// SessionProtectionState is the state a SessionProtectionStore reads.
type SessionProtectionState string

const (
	// SessionClean means no answer of the conversation carried text of a mirrored source.
	SessionClean SessionProtectionState = "clean"
	// SessionProtected means one did: nothing is sent from the conversation on its own.
	SessionProtected SessionProtectionState = "protected"
)

// SessionProtectionStore is the durable state of one logical conversation. The
// application owns it and shares one store among every client of that conversation.
//
// The state only moves from clean to protected; the interface has no reset.
// Neither method calls a client that holds the store: the client holds its lock while
// it calls the store, so such a call never returns.
type SessionProtectionStore interface {
	// Read returns the stored state. It returns an error for a missing, damaged or
	// unreadable state and never reads such a state as clean.
	Read() (SessionProtectionState, error)
	// Mark returns only after the protected state is durably stored.
	Mark() error
}

// ErrSessionProtectionUnavailable is returned when an answer could not be checked for
// the mirrored mark, when the store did not confirm the protected state, or when a
// call marked WithAutomaticCapture was made on a client without a store. The answer is
// withheld. Match it with errors.Is; it is not an *Error.
var ErrSessionProtectionUnavailable = errors.New("session protection state could not be confirmed")

// ErrAutomaticCaptureSuppressed is returned for a call marked WithAutomaticCapture
// once the store reads anything but clean. Nothing was sent. Match it with errors.Is;
// it is not an *Error.
var ErrAutomaticCaptureSuppressed = errors.New("automatic session capture is suppressed")

var errDeclareNeedsStore = errors.New("loom: Config.DeclareSessionProtection needs Config.SessionProtection")

type automaticCaptureContextKey struct{}

// WithAutomaticCapture returns a context that marks the calls made with it as sent by
// the application on its own (a hook, a callback, a background flush), not chosen by
// an agent. Derived contexts inherit the mark. Before each attempt of such a call of a
// session-content operation or a file route, the client reads Config.SessionProtection
// and refuses to send once the store reads anything but clean; a client without a
// store refuses every such call.
func WithAutomaticCapture(ctx context.Context) context.Context {
	return context.WithValue(ctx, automaticCaptureContextKey{}, true)
}

// The limits of one answer's walk: the nodes visited, the bytes of text blocks read,
// and the arrays and objects one answer or text block object may hold inside one
// another.
const (
	sessionWalkNodes     = 10000
	sessionWalkTextBytes = 4 << 20
	sessionWalkDepth     = 512
)

// sessionWalkPadding is what a text block may carry around the object it holds: Unicode
// white space, U+001C to U+001F, U+FEFF and NUL. Every client's walk drops the same
// characters.
const sessionWalkPadding = "\x00\t\n\v\f\r\x1c\x1d\x1e\x1f \u0085\u00a0\u1680" +
	"\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" +
	"\u2028\u2029\u202f\u205f\u3000\ufeff"

// sessionProtection is the in-memory latch over one store. It only moves to protected.
type sessionProtection struct {
	store   SessionProtectionStore
	mu      sync.Mutex
	tainted atomic.Bool
}

// protected reports whether an automatic send is refused. A store that cannot be read,
// or that reads anything but clean, latches; the store is not read again after that.
func (p *sessionProtection) protected() bool {
	if p.tainted.Load() {
		return true
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.tainted.Load() {
		return true
	}
	if state, err := p.store.Read(); err != nil || state != SessionClean {
		p.latch()
	}
	return p.tainted.Load()
}

func (p *sessionProtection) latch() { p.tainted.Store(true) }

// mark latches first, so no automatic send starts while the store is written, then
// asks the store to confirm. Every marked answer asks again: nothing is remembered as
// confirmed. The store's own error is not passed on.
func (p *sessionProtection) mark() error {
	p.latch()
	p.mu.Lock()
	defer p.mu.Unlock()
	if err := p.store.Mark(); err != nil {
		return ErrSessionProtectionUnavailable
	}
	if state, err := p.store.Read(); err != nil || state != SessionProtected {
		return ErrSessionProtectionUnavailable
	}
	return nil
}

// automaticAllowed refuses a send marked WithAutomaticCapture when op is session
// content and the store does not read clean. A route outside the operation table (the
// file routes) counts as session content. A call without the mark is never refused.
func (c *clientTransport) automaticAllowed(ctx context.Context, op string) error {
	if automatic, _ := ctx.Value(automaticCaptureContextKey{}).(bool); !automatic {
		return nil
	}
	if _, served := operationPolicies[op]; served && !sessionContentOperations[op] {
		return nil
	}
	if c.protection == nil {
		return fmt.Errorf("%s: %w", op, ErrSessionProtectionUnavailable)
	}
	if c.protection.protected() {
		return fmt.Errorf("%s: %w", op, ErrAutomaticCaptureSuppressed)
	}
	return nil
}

// observe checks one answer for the mirrored mark before any of its bytes reach the
// caller. A marked answer is released only after the store confirms the protected
// state. An answer that cannot be checked (a read failure, a body that is not UTF-8,
// is not one JSON object or nests more than sessionWalkDepth arrays and objects inside
// one another, a mark that is not a Boolean) marks the store and is withheld.
func (c *clientTransport) observe(op string, raw []byte, readErr error, status int) error {
	return c.observeResponse(op, raw, readErr, status, nil)
}

// afterCheck runs before any store write, after the in-memory latch is set if required.
// An unchecked response cannot be delivered, so its reader can be closed immediately.
func (c *clientTransport) observeResponse(op string, raw []byte, readErr error, status int, afterCheck func(unchecked bool)) error {
	if c.protection == nil {
		if afterCheck != nil {
			afterCheck(false)
		}
		return nil
	}
	marked, checkErr := responseProtectionMark(raw, readErr, status)
	if afterCheck != nil {
		if marked || checkErr != nil {
			c.protection.latch()
		}
		afterCheck(checkErr != nil)
	}
	if !marked && checkErr == nil {
		return nil
	}
	if err := c.protection.mark(); err != nil || checkErr != nil {
		return fmt.Errorf("%s: %w", op, ErrSessionProtectionUnavailable)
	}
	return nil
}

func responseProtectionMark(raw []byte, readErr error, status int) (bool, error) {
	if readErr != nil {
		return false, readErr
	}
	if len(raw) == 0 {
		if status == http.StatusNoContent || status == http.StatusNotModified {
			return false, nil
		}
		return false, ErrSessionProtectionUnavailable
	}
	value, err := decodeJSON(raw)
	if err != nil {
		return false, err
	}
	if _, object := value.(map[string]any); !object {
		return false, ErrSessionProtectionUnavailable
	}
	return markedEnvelope(value)
}

// decodeJSON decodes exactly one JSON value. Numbers stay text, so one of any size
// decodes; bytes that are not UTF-8, anything after the value, and a value that nests
// more than sessionWalkDepth arrays and objects inside one another are errors.
func decodeJSON(raw []byte) (any, error) {
	if !utf8.Valid(raw) {
		return nil, errors.New("not UTF-8")
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	if _, err := decoder.Token(); err != io.EOF {
		return nil, errors.New("more than one JSON value")
	}
	// The nodes of one level, replaced by their children: no recursion over the value.
	level := []any{value}
	for depth := 0; depth < sessionWalkDepth && len(level) > 0; depth++ {
		var next []any
		for _, node := range level {
			switch container := node.(type) {
			case map[string]any:
				for _, child := range container {
					next = append(next, child)
				}
			case []any:
				next = append(next, container...)
			}
		}
		level = next
	}
	for _, node := range level {
		switch node.(type) {
		case map[string]any, []any:
			return nil, errors.New("nested too deep")
		}
	}
	return value, nil
}

// markedEnvelope reports whether a decoded answer carries "mirrored": true: at the top
// level, under result, structuredContent or error.data, in a row of items, or in the
// JSON object a text block of content holds. It returns
// ErrSessionProtectionUnavailable for a mark that is not a Boolean, a text block that
// starts an object after its padding and is not one, and an answer past the walk's
// limits.
func markedEnvelope(value any) (bool, error) {
	stack := []any{value}
	remaining := sessionWalkNodes
	textBytes := sessionWalkTextBytes
	for len(stack) > 0 {
		remaining--
		if remaining < 0 {
			return false, ErrSessionProtectionUnavailable
		}
		item, object := stack[len(stack)-1].(map[string]any)
		stack = stack[:len(stack)-1]
		if !object {
			continue
		}
		if mirrored, present := item["mirrored"]; present {
			flag, boolean := mirrored.(bool)
			if !boolean {
				return false, ErrSessionProtectionUnavailable
			}
			if flag {
				return true, nil
			}
		}
		for _, key := range [...]string{"result", "structuredContent"} {
			if child, ok := item[key].(map[string]any); ok {
				stack = append(stack, child)
			}
		}
		if failure, ok := item["error"].(map[string]any); ok {
			if data, ok := failure["data"].(map[string]any); ok {
				stack = append(stack, data)
			}
		}
		if items, ok := item["items"].([]any); ok {
			if len(stack)+len(items) > remaining {
				return false, ErrSessionProtectionUnavailable
			}
			stack = append(stack, items...)
		}
		content, ok := item["content"].([]any)
		if !ok {
			continue
		}
		if len(stack)+len(content) > remaining {
			return false, ErrSessionProtectionUnavailable
		}
		remaining -= len(content)
		for _, block := range content {
			fields, ok := block.(map[string]any)
			if !ok {
				continue
			}
			if kind, _ := fields["type"].(string); kind != "text" {
				continue
			}
			text, ok := fields["text"].(string)
			if !ok {
				continue
			}
			textBytes -= len(text)
			if textBytes < 0 {
				return false, ErrSessionProtectionUnavailable
			}
			trimmed := strings.Trim(text, sessionWalkPadding)
			if !strings.HasPrefix(trimmed, "{") {
				continue
			}
			parsed, err := decodeJSON([]byte(trimmed))
			if err != nil {
				return false, ErrSessionProtectionUnavailable
			}
			stack = append(stack, parsed)
		}
	}
	return false, nil
}
