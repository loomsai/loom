package loom

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const (
	assistantDelta = "data: {\"object\":\"chat.completion.chunk\",\"id\":\"answer-1\",\"model\":\"test-model\",\"choices\":[{\"delta\":{\"content\":\"hello \"}}]}\n\n"
	assistantFinal = "data: {\"object\":\"loom.citations\",\"id\":\"answer-1\",\"citations\":[],\"steps\":[]}\n\n"
	assistantDone  = "data: [DONE]\n\n"
	assistantRoute = "/v1/assistant/chat/completions"
)

func assistantTestClient(server *httptest.Server) *Client {
	return New(Config{BaseURL: server.URL, APIKey: "test-token", HTTPClient: server.Client()})
}

func writeAssistantEvent(w http.ResponseWriter, chunks ...string) {
	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	for _, chunk := range chunks {
		_, _ = io.WriteString(w, chunk)
	}
}

func TestAssistantStreamDoesNotSendBlankQuestion(t *testing.T) {
	var requests atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		writeAssistantEvent(w, assistantFinal, assistantDone)
	}))
	defer server.Close()
	client := assistantTestClient(server)
	for _, question := range []string{"", " \t\u3000\x1c"} {
		stream, err := client.Assistant.Stream(context.Background(), question, WithInput(AssistantStreamInput{
			History: []AssistantMessage{{Role: "user", Content: "Previous question"}},
		}))
		if stream != nil || err == nil || requests.Load() != 0 {
			t.Fatalf("blank question %q: stream=%v err=%v requests=%d", question, stream, err, requests.Load())
		}
	}
}

func TestAssistantStreamDeliversTextBeforeCompletion(t *testing.T) {
	finish := make(chan struct{})
	closed := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != assistantRoute {
			t.Errorf("request = %s %s", r.Method, r.URL.Path)
		}
		for key, want := range map[string]string{
			"Authorization": "Bearer test-token", "X-Loom-Namespace": "override",
			"Accept": "text/event-stream", "Content-Type": "application/json",
			"X-Request-Id": "request-1", "X-Loom-Run-Id": "parent-run",
			"X-Loom-Retry-Count": "0", "X-Loom-SDK": sdkIdent, "Idempotency-Key": "",
		} {
			if got := r.Header.Get(key); got != want {
				t.Errorf("%s = %q, want %q", key, got, want)
			}
		}
		raw, err := io.ReadAll(r.Body)
		var got, want any
		_ = json.Unmarshal([]byte(`{"messages":[{"role":"assistant","content":"Earlier answer"},{"role":"user","content":"What next?"}],"stream":true}`), &want)
		if err != nil || json.Unmarshal(raw, &got) != nil || !reflect.DeepEqual(got, want) {
			t.Errorf("body = %s; read error = %v", raw, err)
		}
		w.Header().Set("X-Request-Id", "echo-1")
		writeAssistantEvent(w, assistantDelta)
		w.(http.Flusher).Flush()
		select {
		case <-finish:
		case <-r.Context().Done():
			return
		}
		// The UTF-8 character is split across HTTP flushes and the JSON across
		// SSE lines. The answer's end need not follow the socket's end.
		frame := ": heartbeat\r\ndata: {\"object\":\"chat.completion.chunk\",\r\ndata: \"choices\":[{\"delta\":{\"content\":\"世界\"}}]}\r\n\r\n"
		at := strings.Index(frame, "世") + 1
		_, _ = io.WriteString(w, frame[:at])
		w.(http.Flusher).Flush()
		_, _ = io.WriteString(w, frame[at:])
		_, _ = io.WriteString(w, "data: {\"object\":\"chat.completion.chunk\",\"usage\":{\"prompt_tokens\":12,\"completion_tokens\":5,\"total_tokens\":17}}\n\n")
		_, _ = io.WriteString(w, "data: {\"object\":\"loom.text_done\"}\n\n")
		_, _ = io.WriteString(w, "data: {\"object\":\"loom.citations\",\"id\":\"answer-1\",\"citations\":[{\"kind\":\"document\",\"text\":\"release runbook\",\"verified\":true}],\"support\":\"supported\",\"unknown_names\":[],\"steps\":[{\"op\":\"knowledge.search\",\"text\":\"Searched documents\",\"ok\":true}]}\n\n")
		_, _ = io.WriteString(w, "data: [DONE]\r\r")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
		close(closed)
	}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	ctx, capture := WithResponseMetadata(WithRequestID(WithIdempotencyKey(ctx, "unused"), "request-1"))
	client := New(Config{BaseURL: server.URL, APIKey: "test-token", Org: "ignored", Namespace: "configured"}).WithRun("parent-run")
	stream, err := client.Assistant.Stream(ctx, "What next?", WithInput(AssistantStreamInput{
		Namespace: "override", History: []AssistantMessage{{Role: "assistant", Content: "Earlier answer"}},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()
	if !stream.Next() || stream.Event() != (AssistantEvent{Text: "hello "}) || capture.Snapshot() != nil {
		t.Fatalf("first event = %+v, metadata = %+v, err = %v", stream.Event(), capture.Snapshot(), stream.Err())
	}
	close(finish)
	if !stream.Next() || stream.Event() != (AssistantEvent{Text: "世界"}) {
		t.Fatalf("split event = %+v, err = %v", stream.Event(), stream.Err())
	}
	if !stream.Next() || stream.Event().Answer == nil {
		t.Fatalf("missing final answer: %v", stream.Err())
	}
	want := &AssistantAnswer{
		Text: "hello 世界", RunID: "answer-1", Model: "test-model", Support: "supported",
		Citations:    []AssistantCitation{{Kind: "document", Text: "release runbook", Verified: Ptr(true)}},
		UnknownNames: []string{}, Steps: []AssistantStep{{Op: "knowledge.search", Text: "Searched documents", OK: true}},
		Usage: &AssistantUsage{PromptTokens: 12, CompletionTokens: 5, TotalTokens: 17},
	}
	if event := stream.Event(); event.Text != "" || !reflect.DeepEqual(event.Answer, want) {
		t.Fatalf("answer = %+v, want %+v", event.Answer, want)
	}
	if got := capture.Snapshot(); got == nil || got.RequestID != "echo-1" || got.Attempts != 1 {
		t.Fatalf("metadata = %+v", got)
	}
	if stream.Next() || stream.Err() != nil || stream.Close() != nil {
		t.Fatalf("unexpected outcome after final event: %+v, %v", stream.Event(), stream.Err())
	}
	select {
	case <-closed:
	case <-ctx.Done():
		t.Fatal("response body stayed open after the final event")
	}
}

func TestAssistantStreamRequiresCheckedCompletion(t *testing.T) {
	for _, test := range []struct {
		name, tail, code string
		status           int
		cause            error
	}{
		{"EOF without marker", assistantFinal, CodeInvalidResponse, 200, io.ErrUnexpectedEOF},
		{"unframed marker", assistantFinal + "data: [DONE]\n", CodeInvalidResponse, 200, io.ErrUnexpectedEOF},
		{"marker without evidence", assistantDone, CodeInvalidResponse, 200, io.ErrUnexpectedEOF},
		{"more text after evidence", assistantFinal + assistantDelta + assistantDone, CodeInvalidResponse, 200, nil},
		{"untyped text after evidence", assistantFinal + "data: {\"choices\":[{\"delta\":{\"content\":\"late\"}}]}\n\n" + assistantDone, CodeInvalidResponse, 200, nil},
		{"text done only", "data: {\"object\":\"loom.text_done\"}\n\n", CodeInvalidResponse, 200, io.ErrUnexpectedEOF},
		{"malformed JSON", "data: {\n\n", CodeInvalidResponse, 200, nil},
		{"malformed UTF-8", "data: {\"text\":\"\xff\"}\n\n", CodeInvalidResponse, 200, nil},
		{"oversize frame", "data: " + strings.Repeat("x", maxAssistantFrameBytes), CodeInvalidResponse, 200, errResponseTooLarge},
		{"runtime refusal", "data: {\"error\":{\"code\":\"ASSISTANT_UPSTREAM\",\"status\":502,\"category\":\"dependency\",\"retryable\":true}}\n\n", "ASSISTANT_UPSTREAM", 502, nil},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("X-Loom-Namespace") != "" {
					t.Error("unexpected namespace header")
				}
				w.Header().Set("X-Request-Id", "answer-error")
				writeAssistantEvent(w, assistantDelta, test.tail)
			}))
			defer server.Close()
			ctx, capture := WithResponseMetadata(context.Background())
			stream, err := assistantTestClient(server).Assistant.Stream(ctx, "Question")
			if err != nil {
				t.Fatal(err)
			}
			defer stream.Close()
			if !stream.Next() || stream.Event().Text != "hello " || stream.Next() {
				t.Fatalf("wrong sequence: %+v, %v", stream.Event(), stream.Err())
			}
			var failure *Error
			if !errors.As(stream.Err(), &failure) || failure.Code != test.code ||
				failure.Status != test.status || failure.RequestID != "answer-error" || failure.Retryable ||
				(test.cause != nil && !errors.Is(stream.Err(), test.cause)) || capture.Snapshot() != nil {
				t.Fatalf("err = %+v, metadata = %+v", stream.Err(), capture.Snapshot())
			}
		})
	}
}

func TestAssistantStreamReadsDeltasWithoutCompletionObject(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		writeAssistantEvent(w,
			"data: {\"id\":\"chatcmpl-1\",\"choices\":[{\"delta\":{\"content\":\"Seven \"}}]}\n\n",
			"data: {\"id\":\"chatcmpl-1\",\"object\":\"agent.delta\",\"choices\":[{\"delta\":{\"content\":\"memories.\"}}]}\n\n",
			"data: {\"id\":\"chatcmpl-1\",\"choices\":[],\"usage\":{\"prompt_tokens\":1000,\"completion_tokens\":100}}\n\n",
			"data: {\"id\":\"chatcmpl-1\",\"object\":\"loom.citations\",\"citations\":[],\"support\":\"none\"}\n\n",
			assistantDone,
		)
	}))
	defer server.Close()
	stream, err := assistantTestClient(server).Assistant.Stream(context.Background(), "Question")
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()
	for _, want := range []string{"Seven ", "memories."} {
		if !stream.Next() || stream.Event() != (AssistantEvent{Text: want}) {
			t.Fatalf("wanted %q, got %+v, %v", want, stream.Event(), stream.Err())
		}
	}
	if !stream.Next() || stream.Event().Answer == nil {
		t.Fatalf("missing final answer: %v", stream.Err())
	}
	answer := stream.Event().Answer
	if answer.Text != "Seven memories." || answer.RunID != "chatcmpl-1" || answer.Support != "none" ||
		answer.Usage == nil || *answer.Usage != (AssistantUsage{PromptTokens: 1000, CompletionTokens: 100}) {
		t.Fatalf("answer = %+v", answer)
	}
	if stream.Next() || stream.Err() != nil {
		t.Fatalf("unexpected event after final answer: %+v, %v", stream.Event(), stream.Err())
	}
}

func TestAssistantStreamDefaultsUnknownSupport(t *testing.T) {
	for _, test := range []struct{ name, field string }{
		{"missing", ""}, {"unrecognized", `,"support":"future"`}, {"not a string", `,"support":42`},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				writeAssistantEvent(w,
					`data: {"object":"loom.citations","id":"answer-1","citations":[]`+test.field+"}\n\n", assistantDone,
				)
			}))
			defer server.Close()
			stream, err := assistantTestClient(server).Assistant.Stream(context.Background(), "Question")
			if err != nil {
				t.Fatal(err)
			}
			defer stream.Close()
			if !stream.Next() || stream.Event().Answer == nil || stream.Event().Answer.Support != "unchecked" {
				t.Fatalf("expected unchecked support, got %+v, %v", stream.Event().Answer, stream.Err())
			}
		})
	}
}

func TestAssistantStreamReportsInterruptedHTTPBody(t *testing.T) {
	var requests atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		w.Header().Set("Content-Length", strconv.Itoa(len(assistantDelta)+1))
		w.Header().Set("X-Request-Id", "interrupted-answer")
		writeAssistantEvent(w, assistantDelta)
	}))
	defer server.Close()
	stream, err := assistantTestClient(server).Assistant.Stream(context.Background(), "Question")
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()
	if !stream.Next() || stream.Event().Text != "hello " || stream.Next() {
		t.Fatalf("unexpected event sequence: %+v, %v", stream.Event(), stream.Err())
	}
	var failure *Error
	if !errors.As(stream.Err(), &failure) || failure.Code != "NETWORK" ||
		failure.RequestID != "interrupted-answer" || failure.Retryable ||
		!errors.Is(stream.Err(), io.ErrUnexpectedEOF) || requests.Load() != 1 {
		t.Fatalf("interrupted response: err=%v requests=%d", stream.Err(), requests.Load())
	}
}

func TestAssistantStreamDoesNotRepeatGeneration(t *testing.T) {
	for _, status := range []int{http.StatusRequestTimeout, http.StatusTooManyRequests, http.StatusServiceUnavailable, http.StatusTemporaryRedirect, 0} {
		t.Run(strconv.Itoa(status), func(t *testing.T) {
			var requests atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				_, _ = io.Copy(io.Discard, r.Body)
				if r.URL.Path == "/another" {
					writeAssistantEvent(w, assistantFinal, assistantDone)
					return
				}
				if status == 0 {
					conn, _, err := w.(http.Hijacker).Hijack()
					if err != nil {
						t.Error(err)
						return
					}
					_ = conn.Close()
					return
				}
				w.Header().Set("Location", "/another")
				w.Header().Set("Retry-After", "0")
				w.WriteHeader(status)
				_, _ = io.WriteString(w, `{"detail":{"code":"REFUSED","retryable":true}}`)
			}))
			defer server.Close()
			httpClient := server.Client()
			httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return nil }
			client := New(Config{BaseURL: server.URL, APIKey: "test-token", HTTPClient: httpClient})
			stream, err := client.Assistant.Stream(context.Background(), "Question")
			var failure *Error
			if stream != nil || !errors.As(err, &failure) || failure.Status != status || requests.Load() != 1 {
				t.Fatalf("status=%d: stream=%v err=%v requests=%d", status, stream, err, requests.Load())
			}
			if wantRetryable := status == http.StatusTooManyRequests; failure.Retryable != wantRetryable {
				t.Fatalf("status=%d: retryable=%v, want %v", status, failure.Retryable, wantRetryable)
			}
		})
	}
}

func TestAssistantStreamStoredCredentialRecovery(t *testing.T) {
	for _, test := range []struct {
		name, refusal string
		recover       bool
		secondRefusal bool
	}{
		{"coded", `{"detail":{"code":"AUTH_INVALID"}}`, true, false},
		{"second refusal", `{"detail":{"code":"AUTH_INVALID"}}`, true, true},
		{"generic 401", `{"detail":"unauthorized"}`, false, false},
		{"malformed coded refusal", `{"detail":{"code":"AUTH_INVALID","retryable":"yes"}}`, false, false},
		{"uncertain 401", `{"detail":{"code":"AUTH_INVALID"}}` + strings.Repeat(" ", credentialResponseLimit), false, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			path := credentialHome(t)
			var requests, refreshes atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/.well-known/oauth-authorization-server":
					serveDiscovery(w, r)
				case "/oauth/token":
					refreshes.Add(1)
					serveRefresh(t, w, r)
				case assistantRoute:
					n := requests.Add(1)
					w.Header().Set("X-Request-Id", fmt.Sprintf("echo-%d", n))
					raw, _ := io.ReadAll(r.Body)
					if string(raw) != `{"messages":[{"role":"user","content":"Question"}],"stream":true}` {
						t.Errorf("unexpected request body %s", raw)
					}
					if r.Header.Get("X-Request-Id") != "original" || r.Header.Get("X-Loom-Namespace") != "configured" ||
						r.Header.Get("X-Loom-Retry-Count") != strconv.Itoa(int(n)-1) {
						t.Errorf("unexpected request headers: %v", r.Header)
					}
					wantToken := "Bearer new-access"
					if n == 1 {
						wantToken = "Bearer old-access"
					}
					if r.Header.Get("Authorization") != wantToken {
						t.Error("missing expected credential")
					}
					if n == 1 || test.secondRefusal {
						w.WriteHeader(http.StatusUnauthorized)
						_, _ = io.WriteString(w, test.refusal)
						return
					}
					writeAssistantEvent(w, assistantFinal, assistantDone)
				default:
					t.Errorf("unexpected route %q", r.URL.Path)
				}
			}))
			defer server.Close()
			saveTestSession(t, path, server.URL, 3600)
			ctx, capture := WithResponseMetadata(WithRequestID(context.Background(), "original"))
			stream, err := New(Config{Profile: "work", Namespace: "configured"}).Assistant.Stream(ctx, "Question")
			if test.recover && !test.secondRefusal {
				if err != nil {
					t.Fatal(err)
				}
				defer stream.Close()
				if !stream.Next() || stream.Event().Answer == nil || stream.Next() || stream.Err() != nil {
					t.Fatalf("renewed stream did not finish: %v", stream.Err())
				}
				if got := capture.Snapshot(); got == nil || got.Attempts != 2 || got.RequestID != "echo-2" {
					t.Fatalf("metadata = %+v", got)
				}
			} else {
				var failure *Error
				if !errors.As(err, &failure) || failure.Status != http.StatusUnauthorized || failure.Retryable {
					t.Fatalf("err = %v", err)
				}
			}
			wantRefreshes := int32(0)
			if test.recover {
				wantRefreshes = 1
			}
			if requests.Load() != 1+wantRefreshes || refreshes.Load() != wantRefreshes {
				t.Fatalf("requests = %d, refreshes = %d", requests.Load(), refreshes.Load())
			}
		})
	}
}

func TestAssistantStreamCloseAndCancel(t *testing.T) {
	for _, cancelRead := range []bool{false, true} {
		t.Run(fmt.Sprint("cancel=", cancelRead), func(t *testing.T) {
			closed := make(chan struct{})
			store := cleanStore()
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				writeAssistantEvent(w, assistantDelta)
				w.(http.Flusher).Flush()
				<-r.Context().Done()
				close(closed)
			}))
			defer server.Close()
			deadline, expire := context.WithTimeout(context.Background(), 3*time.Second)
			defer expire()
			ctx, cancel := context.WithCancel(deadline)
			defer cancel()
			client := New(Config{BaseURL: server.URL, APIKey: "test-token", SessionProtection: store})
			stream, err := client.Assistant.Stream(ctx, "Question")
			if err != nil {
				t.Fatal(err)
			}
			defer stream.Close()
			if !stream.Next() {
				t.Fatal(stream.Err())
			}
			if cancelRead {
				next := make(chan bool, 1)
				go func() { next <- stream.Next() }()
				cancel()
				if <-next || !errors.Is(stream.Err(), context.Canceled) {
					t.Fatalf("canceled read: %v", stream.Err())
				}
			} else if err := stream.Close(); err != nil {
				t.Fatal(err)
			}
			if err := stream.Close(); err != nil {
				t.Fatal(err)
			}
			select {
			case <-closed:
			case <-deadline.Done():
				t.Fatal("server did not observe closed response")
			}
			if state, _, marks := store.snapshot(); state != SessionProtected || marks != 1 {
				t.Fatalf("state=%s, marks=%d", state, marks)
			}
		})
	}
}

type slowAssistantProtection struct {
	*protectionStore
	marking chan struct{}
	release chan struct{}
}

func (s *slowAssistantProtection) Mark() error {
	close(s.marking)
	<-s.release
	return s.protectionStore.Mark()
}

func TestAssistantStreamDisconnectsBeforeWaitingForStore(t *testing.T) {
	for _, test := range []struct {
		name     string
		wire     string
		status   int
		explicit bool
	}{
		{"explicit close", assistantDelta, http.StatusOK, true},
		{"invalid event", "data: {\n\n", http.StatusOK, false},
		{"oversized refusal", strings.Repeat("x", credentialResponseLimit+1), http.StatusServiceUnavailable, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			store := &slowAssistantProtection{
				protectionStore: cleanStore(), marking: make(chan struct{}), release: make(chan struct{}),
			}
			closed := make(chan struct{})
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				w.WriteHeader(test.status)
				_, _ = io.WriteString(w, test.wire)
				w.(http.Flusher).Flush()
				<-r.Context().Done()
				close(closed)
			}))
			defer server.Close()
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			client := New(Config{BaseURL: server.URL, APIKey: "test-token", SessionProtection: store})
			done := make(chan error, 1)
			go func() {
				stream, err := client.Assistant.Stream(ctx, "Question")
				if err != nil {
					done <- err
					return
				}
				defer stream.Close()
				if test.explicit {
					done <- stream.Close()
				} else if stream.Next() {
					done <- errors.New("unchecked event reached the caller")
				} else {
					done <- stream.Err()
				}
			}()
			defer func() {
				close(store.release)
				err := <-done
				if test.explicit && err != nil || !test.explicit && !errors.Is(err, ErrSessionProtectionUnavailable) {
					t.Errorf("terminal error = %v", err)
				}
			}()
			for _, ch := range []<-chan struct{}{store.marking, closed} {
				select {
				case <-ch:
				case <-ctx.Done():
					t.Fatal("did not disconnect while protection persistence was pending")
				}
			}
			if _, err := client.Assistant.Stream(WithAutomaticCapture(ctx), "Automatic follow-up"); !errors.Is(err, ErrAutomaticCaptureSuppressed) {
				t.Fatalf("automatic send while persistence was pending: %v", err)
			}
		})
	}
}

func TestAssistantFramesCountCRLFBytes(t *testing.T) {
	const tail = "\r\n: ignored\r\ndata: event\r\n\r\n"
	for _, excess := range []int{0, 1, 2} {
		t.Run(strconv.Itoa(excess), func(t *testing.T) {
			wire := ":" + strings.Repeat("x", maxAssistantFrameBytes-1-len(tail)+excess) + tail
			frames := newAssistantFrames(strings.NewReader(wire))
			data, err := frames.next()
			if excess == 0 {
				if string(data) != "event" || err != nil {
					t.Fatalf("frame at limit: %q, %v", data, err)
				}
			} else if data != nil || !errors.Is(err, errResponseTooLarge) {
				t.Fatalf("frame with %d excess bytes: %q, %v", excess, data, err)
			}
		})
	}
}

func TestAssistantFramesAcceptBareCRAtByteLimit(t *testing.T) {
	t.Run("frame", func(t *testing.T) {
		const tail = "\rdata: event\r\r"
		wire := ":" + strings.Repeat("x", maxAssistantFrameBytes-1-len(tail)) + tail + "data: next\n\n"
		frames := newAssistantFrames(strings.NewReader(wire))
		for _, want := range []string{"event", "next"} {
			data, err := frames.next()
			if string(data) != want || err != nil {
				t.Fatalf("expected %q, got %q, %v", want, data, err)
			}
		}
	})
	t.Run("stream", func(t *testing.T) {
		const done = "data: [DONE]\r\r"
		comment := ":" + strings.Repeat("x", maxAssistantFrameBytes-3) + "\n\n"
		lastComment := comment[:len(comment)-len(done)-2] + "\n\n"
		for _, ending := range []string{"", "\n"} {
			wire := io.MultiReader(
				strings.NewReader(comment), strings.NewReader(comment), strings.NewReader(comment),
				strings.NewReader(lastComment), strings.NewReader(done+ending),
			)
			frames := newAssistantFrames(wire)
			data, err := frames.next()
			if ending == "" && (string(data) != "[DONE]" || err != nil) {
				t.Fatalf("exact stream limit: %q, %v", data, err)
			}
			if ending != "" && (data != nil || !errors.Is(err, errResponseTooLarge)) {
				t.Fatalf("exceeded stream limit: %q, %v", data, err)
			}
		}
	})
}

func TestAssistantStreamReportsHTTPClientTimeout(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		writeAssistantEvent(w, assistantDelta)
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	}))
	defer server.Close()
	httpClient := server.Client()
	httpClient.Timeout = time.Second
	client := New(Config{BaseURL: server.URL, APIKey: "test-token", HTTPClient: httpClient})
	stream, err := client.Assistant.Stream(context.Background(), "Question")
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()
	if !stream.Next() || stream.Next() {
		t.Fatalf("unexpected event sequence: %v", stream.Err())
	}
	var failure *Error
	if !errors.As(stream.Err(), &failure) || failure.Code != "NETWORK" || failure.Retryable ||
		!errors.Is(stream.Err(), context.DeadlineExceeded) {
		t.Fatalf("read timeout = %v", stream.Err())
	}
}

func TestAssistantStreamBoundsTheFullAnswer(t *testing.T) {
	text := strings.Replace(assistantDelta, "hello ", strings.Repeat("x", 1<<20), 1)
	comment := ":" + strings.Repeat("x", 1<<20) + "\n\n"
	for _, test := range []struct {
		name, frame string
		repetitions int
		wantText    int
	}{
		{"answer text", text, 5, maxAssistantTextBytes},
		{"raw stream", comment, 17, 0},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				for range test.repetitions {
					if _, err := io.WriteString(w, test.frame); err != nil {
						return
					}
				}
				_, _ = io.WriteString(w, assistantFinal+assistantDone)
			}))
			defer server.Close()
			stream, err := assistantTestClient(server).Assistant.Stream(context.Background(), "Question")
			if err != nil {
				t.Fatal(err)
			}
			defer stream.Close()
			n := 0
			for stream.Next() {
				if stream.Event().Answer != nil {
					t.Fatal("oversize stream produced a final answer")
				}
				n += len(stream.Event().Text)
			}
			if n != test.wantText || !errors.Is(stream.Err(), errResponseTooLarge) {
				t.Fatalf("delivered %d text bytes; err = %v", n, stream.Err())
			}
		})
	}
}

func TestAssistantStreamProtectsBeforeReturningText(t *testing.T) {
	const marker = "data: {\"mirrored\":true}\n\n"
	for _, test := range []struct {
		name, body                     string
		dropMark, wantText, wantAnswer bool
		wantProtection, wantFailure    bool
	}{
		{"clean", assistantDelta + assistantFinal + assistantDone, false, true, true, false, false},
		{"unknown field", "data: {\"Mirrored\":true}\n\n" + assistantDelta + assistantFinal + assistantDone, false, true, true, false, false},
		{"mirrored", marker + assistantDelta + assistantFinal + assistantDone, false, true, true, true, false},
		{"unconfirmed mark", marker + assistantDelta + assistantFinal + assistantDone, true, false, false, true, true},
		{"late mark", assistantDelta + marker + assistantFinal + assistantDone, false, true, false, true, true},
		{"unreadable", "data: {\"mirrored\":null}\n\n" + assistantDelta, false, false, false, true, true},
		{"truncated", assistantDelta + "data: {\"mirrored\":true}", false, true, false, true, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			store := cleanStore()
			store.dropMark = test.dropMark
			server := serveProtection(t, func(_ int, w http.ResponseWriter, r protectionRequest) {
				if r.header.Get("X-Loom-Session-Protection") != "v1" {
					t.Error("missing session protection declaration")
				}
				writeAssistantEvent(w, test.body)
			})
			client := New(Config{
				BaseURL: server.URL, APIKey: "test-token", SessionProtection: store, DeclareSessionProtection: true,
			})
			ctx := WithAutomaticCapture(context.Background())
			stream, err := client.Assistant.Stream(ctx, "Question")
			if err != nil {
				t.Fatal(err)
			}
			defer stream.Close()
			gotText, gotAnswer := false, false
			for stream.Next() {
				event := stream.Event()
				if event.Text != "" {
					gotText = true
					if test.name == "mirrored" {
						if state, _, _ := store.snapshot(); state != SessionProtected {
							t.Fatal("text reached caller before durable mark")
						}
						if _, err := client.Assistant.Stream(ctx, "Automatic follow-up"); !errors.Is(err, ErrAutomaticCaptureSuppressed) {
							t.Fatalf("automatic send during stream: %v", err)
						}
					}
				}
				if event.Answer != nil {
					gotAnswer = true
					if event.Answer.Mirrored != test.wantProtection {
						t.Fatalf("mirrored flag = %v", event.Answer.Mirrored)
					}
				}
			}
			if gotText != test.wantText || gotAnswer != test.wantAnswer || (stream.Err() != nil) != test.wantFailure {
				t.Fatalf("text=%v answer=%v err=%v", gotText, gotAnswer, stream.Err())
			}
			if test.wantProtection {
				if _, err := client.Assistant.Stream(ctx, "Automatic follow-up"); !errors.Is(err, ErrAutomaticCaptureSuppressed) {
					t.Fatalf("automatic send after stream: %v", err)
				}
			} else if state, _, marks := store.snapshot(); state != SessionClean || marks != 0 {
				t.Fatalf("clean stream: state=%s, marks=%d", state, marks)
			}
			if n := len(server.requests()); n != 1 {
				t.Fatalf("routed %d requests", n)
			}
		})
	}
}

func TestAssistantStreamRechecksProtectionAfterCoded401(t *testing.T) {
	path := credentialHome(t)
	store := cleanStore()
	var requests atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			serveDiscovery(w, r)
		case "/oauth/token":
			serveRefresh(t, w, r)
		case assistantRoute:
			requests.Add(1)
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = io.WriteString(w, `{"detail":{"code":"AUTH_INVALID"},"mirrored":true}`)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 3600)
	client := New(Config{Profile: "work", SessionProtection: store})
	if _, err := client.Assistant.Stream(WithAutomaticCapture(context.Background()), "Question"); !errors.Is(err, ErrAutomaticCaptureSuppressed) {
		t.Fatalf("automatic resend: %v", err)
	}
	if state, _, marks := store.snapshot(); state != SessionProtected || marks != 1 || requests.Load() != 1 {
		t.Fatalf("state=%s, marks=%d, requests=%d", state, marks, requests.Load())
	}
}
