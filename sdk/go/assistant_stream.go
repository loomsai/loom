package loom

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"strings"
	"unicode"
)

const assistantChatOp = "assistant/chat/completions"

// AssistantStreamInput sets optional arguments for [AssistantService.Stream].
type AssistantStreamInput struct {
	// Namespace overrides the client's namespace. If neither is set, the server chooses.
	Namespace string
	// History holds earlier user and assistant messages in conversation order.
	History []AssistantMessage
}

// AssistantEvent holds either provisional Text or the final Answer.
type AssistantEvent struct {
	Text   string
	Answer *AssistantAnswer
}

// AssistantAnswer is the completed answer and its checked evidence.
type AssistantAnswer struct {
	Text      string
	RunID     string
	Model     string
	Mirrored  bool
	Citations []AssistantCitation
	// Support is unchecked when the server sends no known support value.
	Support      string
	UnknownNames []string
	Steps        []AssistantStep
	Usage        *AssistantUsage
}

// AssistantStep is a tool step reported with the final citations.
type AssistantStep struct {
	Op   string `json:"op"`
	Text string `json:"text"`
	OK   bool   `json:"ok"`
}

// AssistantUsage holds the token counts reported by the Assistant.
type AssistantUsage struct {
	PromptTokens     uint64 `json:"prompt_tokens"`
	CompletionTokens uint64 `json:"completion_tokens"`
	TotalTokens      uint64 `json:"total_tokens"`
}

// Stream opens a streaming Assistant answer. The bearer token determines the caller's
// identity. Use [WithInput] to set a namespace or pass earlier messages.
//
// The question must contain non-whitespace text. The context covers the HTTP
// request and reads, but cannot interrupt a session protection store call.
// Call Close after canceling or stopping early. The stream never follows redirects
// or retries an accepted answer.
func (s AssistantService) Stream(ctx context.Context, question string, opts ...Option[AssistantStreamInput]) (*AssistantStream, error) {
	capture := responseCapture(ctx)
	capture.store(nil)
	// The server drops empty turns, including Python's extra whitespace characters.
	if strings.TrimFunc(question, func(r rune) bool { return unicode.IsSpace(r) || r >= '\x1c' && r <= '\x1f' }) == "" {
		return nil, fmt.Errorf("%s: question must not be blank", assistantChatOp)
	}
	in := applyOptions(opts)
	messages := make([]AssistantMessage, 0, len(in.History)+1)
	messages = append(messages, in.History...)
	messages = append(messages, AssistantMessage{Role: "user", Content: question})
	raw, err := json.Marshal(struct {
		Messages []AssistantMessage `json:"messages"`
		Stream   bool               `json:"stream"`
	}{messages, true})
	if err != nil {
		return nil, fmt.Errorf("%s: encode request: %w", assistantChatOp, err)
	}
	requestID, err := requestIDFor(ctx)
	if err != nil {
		return nil, err
	}
	c := *s.client
	httpClient := *c.http
	httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	c.http = &httpClient
	ctx, attempts := withAuthAttempts(ctx, 0)
	// Cancel as well as Close: closing a wrapped body can wait on its reader.
	ctx, cancel := context.WithCancel(ctx)
	opened := false
	defer func() {
		if !opened {
			cancel()
		}
	}()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/v1/"+assistantChatOp, bytes.NewReader(raw))
	if err != nil {
		return nil, fmt.Errorf("%s: %w", assistantChatOp, errBaseURL)
	}
	c.setRequestHeaders(req, requestID, "", 0, "application/json", "text/event-stream")
	if namespace := firstNonBlank(in.Namespace, c.identity.Namespace); namespace != "" {
		req.Header.Set("X-Loom-Namespace", namespace)
	}
	resp, err := c.sendAuthenticated(req, assistantChatOp, &requestID, &redirectState{}, true)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		raw, readErr := readResponseWithLimit(resp.Body, credentialResponseLimit)
		if refused := c.observeResponse(assistantChatOp, raw, readErr, resp.StatusCode, func(bool) {
			cancel()
			_ = resp.Body.Close()
		}); refused != nil {
			return nil, refused
		}
		failure := errorFromResponse(assistantChatOp, resp.StatusCode, raw, requestID, resp.Header.Get("Retry-After"))
		failure.cause = readErr
		if readErr != nil || requestMayHaveRun(failure) || resp.StatusCode == http.StatusRequestTimeout ||
			resp.StatusCode >= 300 && resp.StatusCode < 400 {
			failure.Retryable = false
		}
		return nil, failure
	}
	metadata := responseMetadata(resp, requestID, c.recordRate(assistantChatOp, resp.Header), attempts.sent-1)
	stream := &AssistantStream{
		ctx: ctx, cancel: cancel, client: s.client, body: resp.Body, capture: capture, metadata: metadata,
	}
	mediaType, _, err := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	if resp.StatusCode != http.StatusOK || mediaType != "text/event-stream" || err != nil {
		stream.stop(false, stream.protocolError(errors.New("expected an HTTP 200 event stream")))
		return nil, stream.Err()
	}
	stream.frames = newAssistantFrames(resp.Body)
	opened = true
	return stream, nil
}

// AssistantStream reads one answer. Use Next, Event, Err and Close from one goroutine.
// To interrupt a blocked Next, cancel the context passed to Stream.
type AssistantStream struct {
	ctx      context.Context
	cancel   context.CancelFunc
	client   *clientTransport
	body     io.ReadCloser
	frames   assistantFrames
	capture  *ResponseMetadataCapture
	metadata *ResponseMetadata
	event    AssistantEvent
	err      error

	answer       AssistantAnswer
	text         strings.Builder
	hasCitations bool
}

// Next advances to the next text or answer event. When it returns false, Err reports
// whether the stream failed. A failed stream may already have yielded text.
func (s *AssistantStream) Next() bool {
	s.event = AssistantEvent{}
	for s.body != nil {
		if err := s.ctx.Err(); err != nil {
			s.stop(false, s.readError(err))
			return false
		}
		data, err := s.frames.next()
		if err != nil {
			switch err {
			case errAssistantIncomplete, errAssistantEncoding, errResponseTooLarge:
				s.stop(false, s.protocolError(err))
			default:
				s.stop(false, s.readError(err))
			}
			return false
		}
		if bytes.Equal(data, []byte("[DONE]")) {
			if !s.hasCitations || s.answer.RunID == "" {
				s.stop(false, s.protocolError(errAssistantIncomplete))
				return false
			}
			s.answer.Text = s.text.String()
			s.event.Answer = &s.answer
			s.capture.store(s.metadata)
			s.stop(true, nil)
			return true
		}
		if err := s.client.observeResponse(assistantChatOp, data, nil, http.StatusOK, func(unchecked bool) {
			if unchecked {
				_ = s.closeBody()
			}
		}); err != nil {
			_ = s.closeBody()
			s.err = err
			return false
		}
		terminal, err := s.fold(data)
		if err != nil {
			s.stop(terminal, err)
			return false
		}
		if s.event.Text != "" {
			return true
		}
	}
	return false
}

// Event returns the current event. Call it after Next returns true.
func (s *AssistantStream) Event() AssistantEvent { return s.event }

// Err returns the first failure encountered while reading the stream.
func (s *AssistantStream) Err() error { return s.err }

// Close releases the response body and is safe to call more than once.
// Closing before completion marks a configured session protection store because
// the rest of the answer was not checked.
func (s *AssistantStream) Close() error { return s.stop(false, nil) }

func (s *AssistantStream) stop(checked bool, streamErr error) error {
	if s.body == nil {
		return nil
	}
	protection := s.client.protection
	unchecked := !checked && !s.answer.Mirrored && protection != nil
	if unchecked {
		protection.latch()
	}
	closeErr := s.closeBody()
	var markErr error
	if unchecked {
		markErr = protection.mark()
		if streamErr != nil {
			streamErr = errors.Join(streamErr, ErrSessionProtectionUnavailable)
		}
	}
	s.err = streamErr
	return errors.Join(markErr, closeErr)
}

func (s *AssistantStream) closeBody() error {
	if s.body == nil {
		return nil
	}
	s.cancel()
	err := s.body.Close()
	s.body = nil
	s.frames = assistantFrames{}
	s.text.Reset()
	return err
}

var errAssistantIncomplete = fmt.Errorf("Assistant stream ended without a complete answer: %w", io.ErrUnexpectedEOF)

func (s *AssistantStream) protocolError(err error) *Error {
	if canceled := s.ctx.Err(); canceled != nil {
		return s.readError(canceled)
	}
	return &Error{
		Op: assistantChatOp, Status: s.metadata.Status, Code: CodeInvalidResponse,
		Message: err.Error(), Category: CategoryInternal, RequestID: s.metadata.RequestID, cause: err,
	}
}

func (s *AssistantStream) readError(err error) *Error {
	if canceled := s.ctx.Err(); canceled != nil {
		err = canceled
	}
	failure := networkError(assistantChatOp, s.metadata.RequestID, err)
	failure.Retryable = false
	return failure
}

func (s *AssistantStream) fold(data []byte) (terminal bool, err error) {
	var fields map[string]json.RawMessage
	if json.Unmarshal(data, &fields) != nil || fields == nil {
		return false, s.protocolError(errors.New("invalid Assistant event"))
	}
	switch string(fields["mirrored"]) {
	case "", "false":
	case "true":
		if !s.answer.Mirrored {
			s.answer.Mirrored = true
			if s.text.Len() > 0 {
				return false, s.protocolError(errors.New("Assistant protection marker followed answer text"))
			}
		}
	default:
		return false, s.protocolError(errors.New("invalid Assistant protection marker"))
	}
	if raw := fields["error"]; raw != nil {
		detail := struct {
			Status int `json:"status"`
		}{Status: http.StatusServiceUnavailable}
		if raw[0] != '{' || json.Unmarshal(raw, &detail) != nil ||
			detail.Status < 400 || detail.Status >= 600 {
			return false, s.protocolError(errors.New("invalid Assistant error event"))
		}
		failure := errorFromResponse(assistantChatOp, detail.Status, raw, s.metadata.RequestID, "")
		failure.Retryable = false
		return true, failure
	}
	var object string
	if raw := fields["object"]; raw != nil && json.Unmarshal(raw, &object) != nil {
		return false, s.protocolError(errors.New("invalid Assistant event kind"))
	}
	// A delta or usage chunk can arrive without a completion object label.
	chunk := object == "chat.completion.chunk" || object != "loom.step" && (fields["choices"] != nil || fields["usage"] != nil)
	if s.hasCitations && (object == "loom.citations" || chunk) {
		return false, s.protocolError(errors.New("Assistant event followed final citations"))
	}
	switch {
	case object == "loom.citations":
		var final struct {
			ID           string               `json:"id"`
			Citations    *[]AssistantCitation `json:"citations"`
			UnknownNames []string             `json:"unknown_names"`
			Steps        []AssistantStep      `json:"steps"`
		}
		if json.Unmarshal(data, &final) != nil || final.Citations == nil {
			return false, s.protocolError(errors.New("invalid Assistant citations event"))
		}
		var support string
		_ = json.Unmarshal(fields["support"], &support)
		switch support {
		case "supported", "unsupported", "unchecked", "none":
		default:
			support = "unchecked"
		}
		s.answer.Citations, s.answer.Support = *final.Citations, support
		s.answer.UnknownNames, s.answer.Steps = final.UnknownNames, final.Steps
		s.answer.RunID, s.hasCitations = final.ID, true
	case chunk:
		return false, s.foldChunk(data)
	}
	return false, nil
}

func (s *AssistantStream) foldChunk(data []byte) error {
	var chunk struct {
		Model   string          `json:"model"`
		Usage   *AssistantUsage `json:"usage"`
		Choices []struct {
			Delta struct {
				Content string `json:"content"`
			} `json:"delta"`
		} `json:"choices"`
	}
	if json.Unmarshal(data, &chunk) != nil {
		return s.protocolError(errors.New("invalid Assistant completion chunk"))
	}
	if chunk.Model != "" {
		s.answer.Model = chunk.Model
	}
	if chunk.Usage != nil {
		s.answer.Usage = chunk.Usage
	}
	start := s.text.Len()
	for _, choice := range chunk.Choices {
		if len(choice.Delta.Content) > maxAssistantTextBytes-s.text.Len() {
			return s.protocolError(errResponseTooLarge)
		}
		s.text.WriteString(choice.Delta.Content)
	}
	s.event.Text = s.text.String()[start:]
	return nil
}
