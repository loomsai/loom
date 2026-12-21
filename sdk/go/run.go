package loom

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"sync"
)

// ErrRunFinishing means another Finish call is in progress on the same handle.
var ErrRunFinishing = errors.New("run completion is already in progress")

// ErrRunFinished means a Finish call has already succeeded on the same handle.
var ErrRunFinished = errors.New("run is already finished")

// RunHandle owns a run's client and the memory references reported on completion.
// Do not copy a handle. Use Client to make calls labelled with its run ID.
type RunHandle struct {
	client    *Client
	id        string
	userID    string
	sessionID string
	mu        sync.Mutex
	used      []string
	versions  map[string]uint64
	delivered map[string]struct{}
	finishing bool
	finished  bool
}

// StartRun opens a run using the same arguments as Run.Begin.
func (c *Client) StartRun(ctx context.Context, goal string, opts ...Option[RunBeginInput]) (*RunHandle, error) {
	input := applyOptions(opts)
	scope := c.clientTransport.identity
	if input.Org == "" {
		input.Org = scope.Org
	}
	if input.Namespace == "" {
		input.Namespace = scope.Namespace
	}
	if input.Agent == "" {
		input.Agent = scope.Agent
	}
	capture := responseCapture(ctx)
	if capture == nil {
		ctx, capture = WithResponseMetadata(ctx)
	}
	lifecycle := c.WithRun("")
	started, err := lifecycle.Run.Begin(ctx, goal, WithInput(input))
	if err != nil {
		return nil, err
	}
	if started.RunID == "" || len(started.RunID) > 128 || runLabel(started.RunID) != started.RunID {
		failure := invalidResponse("run.begin", 0, []byte("response holds an invalid run ID"), "")
		if metadata := capture.Snapshot(); metadata != nil {
			failure.Status = metadata.Status
			failure.RequestID = metadata.RequestID
		}
		return nil, failure
	}
	bound := lifecycle.WithRun(started.RunID)
	bound.clientTransport.identity = identity{Org: input.Org, Namespace: input.Namespace, Agent: input.Agent}
	handle := &RunHandle{client: bound, id: started.RunID, versions: make(map[string]uint64)}
	if input.UserID != nil {
		handle.userID = *input.UserID
	}
	if input.SessionID != nil {
		handle.sessionID = *input.SessionID
	}
	return handle, nil
}

// ID returns the server's run ID.
func (h *RunHandle) ID() string { return h.id }

// Client returns the run-labelled client. Its reads are not filtered by the label.
func (h *RunHandle) Client() *Client { return h.client }

// Used records memory keys the caller relied on. Reading a key does not mark it used.
func (h *RunHandle) Used(keys ...string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, key := range keys {
		h.recordUsed(key, 0)
	}
}

// UsedVersion records reliance on a specific version. The first nonzero version
// recorded for a key wins. Zero names no version.
func (h *RunHandle) UsedVersion(key string, version uint64) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.recordUsed(key, version)
}

func (h *RunHandle) recordUsed(key string, version uint64) {
	key = strings.TrimSpace(key)
	if key == "" {
		return
	}
	existing, seen := h.versions[key]
	if !seen {
		h.used = append(h.used, key)
	}
	if !seen || existing == 0 {
		h.versions[key] = version
	}
}

// Delivered records keys shown to the model. Calling it with no keys still
// limits credit to delivered keys; omitting the call does not limit credit.
func (h *RunHandle) Delivered(keys ...string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.delivered == nil {
		h.delivered = make(map[string]struct{})
	}
	for _, key := range keys {
		if key = strings.TrimSpace(key); key != "" {
			h.delivered[key] = struct{}{}
		}
	}
}

// Finish closes the run with status completed, failed or cancelled. The input
// options can supply the final response and other completion details, but the
// handle owns the run ID, scope, status and used and delivered references.
// A failed call leaves the handle open for an explicit retry.
func (h *RunHandle) Finish(ctx context.Context, status string, opts ...Option[RunCompleteInput]) (*RunCompleteOutput, error) {
	input := applyOptions(opts)
	if err := h.prepareFinish(&input, status); err != nil {
		return nil, err
	}
	result, err := h.client.Run.Complete(ctx, input)
	h.mu.Lock()
	h.finishing = false
	h.finished = err == nil
	h.mu.Unlock()
	return result, err
}

func (h *RunHandle) prepareFinish(input *RunCompleteInput, status string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	switch {
	case h.finishing:
		return ErrRunFinishing
	case h.finished:
		return ErrRunFinished
	}
	scope := h.client.clientTransport.identity
	input.Org, input.Namespace = scope.Org, scope.Namespace
	input.UserID, input.SessionID = nil, nil
	if h.userID != "" {
		input.UserID = Ptr(h.userID)
	}
	if h.sessionID != "" {
		input.SessionID = Ptr(h.sessionID)
	}
	input.RunID, input.Status = h.id, status
	keys := append([]string(nil), h.used...)
	input.MemoriesUsed = nil
	if len(keys) != 0 {
		input.MemoriesUsed = &keys
	}
	input.UsedVersions = nil
	knownVersion := false
	versions := make([]json.RawMessage, 0, len(keys))
	for _, key := range keys {
		version := h.versions[key]
		knownVersion = knownVersion || version != 0
		versions = append(versions, json.RawMessage(strconv.Quote(strconv.FormatUint(version, 10))))
	}
	if knownVersion {
		input.UsedVersions = &versions
	}
	input.MemoriesDelivered = nil
	if h.delivered != nil {
		delivered := make([]string, 0)
		for _, key := range keys {
			if _, ok := h.delivered[key]; ok {
				delivered = append(delivered, key)
			}
		}
		input.MemoriesDelivered = Some(delivered)
	}
	h.finishing = true
	return nil
}
