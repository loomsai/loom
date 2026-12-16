package loom

import (
	"context"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

type requestIDContextKey struct{}
type responseMetadataContextKey struct{}

var validRequestID = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)

// WithRequestID supplies the request ID for subsequent calls and their retries.
// Blank or invalid IDs are replaced with a UUID, as when no ID is supplied.
func WithRequestID(ctx context.Context, id string) context.Context {
	return context.WithValue(ctx, requestIDContextKey{}, id)
}

func requestIDFor(ctx context.Context) (string, error) {
	if id, ok := ctx.Value(requestIDContextKey{}).(string); ok && validRequestID.MatchString(id) {
		return id, nil
	}
	return newRequestID()
}

// RateLimit is the latest complete rate-limit header set for an operation.
type RateLimit struct {
	Limit        int64
	Remaining    int64
	ResetSeconds int64
}

type rateObservation struct {
	rate RateLimit
	at   time.Time
}

// ResponseMetadata describes a successfully decoded response.
type ResponseMetadata struct {
	Status         int
	RequestID      string
	SchemaVersion  string
	ServerTimingMS *float64
	RateLimit      *RateLimit
	Attempts       int
	Hint           string
	HintCode       string
}

// ResponseMetadataCapture stores response metadata without changing operation returns.
// Calls clear it on entry and publish on success. Use a separate capture per
// concurrent call; a shared capture cannot identify each call's result.
type ResponseMetadataCapture struct {
	mu    sync.Mutex
	value *ResponseMetadata
}

// WithResponseMetadata returns a context and a capture for subsequent calls.
func WithResponseMetadata(ctx context.Context) (context.Context, *ResponseMetadataCapture) {
	capture := &ResponseMetadataCapture{}
	return context.WithValue(ctx, responseMetadataContextKey{}, capture), capture
}

func responseCapture(ctx context.Context) *ResponseMetadataCapture {
	capture, _ := ctx.Value(responseMetadataContextKey{}).(*ResponseMetadataCapture)
	return capture
}

func (c *ResponseMetadataCapture) store(value *ResponseMetadata) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.value = value
}

// Snapshot returns an independent copy, or nil when no successful result is captured.
func (c *ResponseMetadataCapture) Snapshot() *ResponseMetadata {
	if c == nil {
		return nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.value == nil {
		return nil
	}
	out := *c.value
	if out.RateLimit != nil {
		rate := *out.RateLimit
		out.RateLimit = &rate
	}
	if out.ServerTimingMS != nil {
		timing := *out.ServerTimingMS
		out.ServerTimingMS = &timing
	}
	return &out
}

// RateLimit returns an independent snapshot for op, or nil before complete headers arrive.
func (c *clientTransport) RateLimit(op string) *RateLimit {
	c.rateMu.Lock()
	defer c.rateMu.Unlock()
	state, ok := c.rates[op]
	if !ok {
		return nil
	}
	rate := state.rate
	return &rate
}

func (c *clientTransport) recordRate(op string, headers http.Header) *RateLimit {
	limit, e1 := strconv.ParseInt(strings.TrimSpace(headers.Get("X-RateLimit-Limit")), 10, 64)
	remaining, e2 := strconv.ParseInt(strings.TrimSpace(headers.Get("X-RateLimit-Remaining")), 10, 64)
	reset, e3 := strconv.ParseInt(strings.TrimSpace(headers.Get("X-RateLimit-Reset")), 10, 64)
	c.rateMu.Lock()
	defer c.rateMu.Unlock()
	if e1 == nil && e2 == nil && e3 == nil {
		c.rates[op] = rateObservation{RateLimit{limit, remaining, reset}, c.now()}
	}
	state, ok := c.rates[op]
	if !ok {
		return nil
	}
	rate := state.rate
	return &rate
}

func (c *clientTransport) pace(ctx context.Context, op string) error {
	if c.disablePacing {
		return nil
	}
	c.rateMu.Lock()
	state, ok := c.rates[op]
	c.rateMu.Unlock()
	if !ok || state.rate.Remaining >= 1 {
		return nil
	}
	seconds := max(0.0, float64(state.rate.ResetSeconds)/float64(max(state.rate.Limit, 1)))
	seconds = min(5.0, seconds-max(0, c.now().Sub(state.at).Seconds()))
	if seconds <= 0 {
		return nil
	}
	return waitRetry(ctx, time.Duration(seconds*float64(time.Second)))
}

func appDurationMS(header string) *float64 {
	for _, metric := range strings.Split(header, ",") {
		params := strings.Split(metric, ";")
		if strings.TrimSpace(params[0]) != "app" {
			continue
		}
		for _, param := range params[1:] {
			key, value, ok := strings.Cut(param, "=")
			if !ok || strings.TrimSpace(key) != "dur" {
				continue
			}
			duration, err := strconv.ParseFloat(strings.TrimSpace(value), 64)
			if err != nil || math.IsNaN(duration) || math.IsInf(duration, 0) {
				return nil
			}
			return &duration
		}
	}
	return nil
}
