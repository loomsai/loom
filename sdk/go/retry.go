package loom

import (
	"compress/flate"
	"compress/gzip"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"math"
	"math/rand"
	"net"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"
)

type operationPolicy struct {
	idempotent bool
	readOnly   bool
	// False where the operation declares `replays=False`: the server keeps no answer of a
	// keyed call, so a resend under the same key runs it again. A read-only operation
	// keeps none either, whatever it declares.
	replays bool
}

// resendable reports whether the client keys a call and resends it after an ambiguous
// failure: an idempotent operation that is not read-only.
func (p operationPolicy) resendable() bool { return p.idempotent && !p.readOnly }

// deduplicated reports whether the server answers a resend under the call's key with the
// first answer. An operation that keeps no replay runs again instead, which is safe for an
// idempotent one.
func (p operationPolicy) deduplicated() bool { return p.resendable() && p.replays }

// TimeoutRetryMode controls retries when the request may already have run.
type TimeoutRetryMode string

const (
	RetryTimeoutNever TimeoutRetryMode = "never"
	// RetryTimeoutReplayable, the default, resends an idempotent operation that is not
	// read-only, under the call's one idempotency key.
	RetryTimeoutReplayable TimeoutRetryMode = "replayable"
	// RetryTimeoutAlways also resends reads and operations that are not idempotent, which
	// may duplicate writes.
	RetryTimeoutAlways TimeoutRetryMode = "always"
)

// RetryPolicy bounds retries and waiting for one logical call.
// Start with DefaultRetryPolicy and change the fields you need.
type RetryPolicy struct {
	// MaxAttempts includes the first ordinary attempt; 1 disables ordinary retries.
	MaxAttempts int
	// RetryStatuses selects ordinary retry statuses; nil uses 408 and 5xx.
	// An empty slice disables status retries. Operation restrictions still apply.
	RetryStatuses []int
	// Backoff doubles after each ordinary failure, up to BackoffMax.
	Backoff       time.Duration
	BackoffMax    time.Duration
	BackoffJitter float64
	// MaxRetryAfter caps an ordinary retry hint; a larger hint uses backoff instead.
	MaxRetryAfter time.Duration
	// RespectRetryAfter uses server hints for ordinary retries, independently of 429 waiting.
	RespectRetryAfter bool
	// TotalBackoffBudget bounds ordinary retry waits, separately from 429 waiting.
	TotalBackoffBudget time.Duration
	// RateLimitMaxWait bounds total 429 waiting; zero surfaces the first 429.
	RateLimitMaxWait time.Duration
	// RetryConnectionErrors retries a failed dial, before the request was sent.
	RetryConnectionErrors bool
	// RetryTimeouts controls ambiguous network failures, including truncated responses.
	RetryTimeouts TimeoutRetryMode
}

// DefaultRetryPolicy returns three attempts, with separate 15-second wait budgets.
func DefaultRetryPolicy() RetryPolicy {
	return RetryPolicy{
		MaxAttempts: 3, Backoff: 100 * time.Millisecond, BackoffMax: 5 * time.Second,
		BackoffJitter: 0.5, MaxRetryAfter: 60 * time.Second,
		RespectRetryAfter:  true,
		TotalBackoffBudget: 15 * time.Second, RateLimitMaxWait: 15 * time.Second,
		RetryConnectionErrors: true, RetryTimeouts: RetryTimeoutReplayable,
	}
}

func (p RetryPolicy) clone() RetryPolicy {
	p.RetryStatuses = slices.Clone(p.RetryStatuses)
	return p
}

func (p RetryPolicy) validate() error {
	if p.MaxAttempts < 1 {
		return fmt.Errorf("retry.MaxAttempts must be at least 1")
	}
	for name, value := range map[string]time.Duration{
		"Backoff": p.Backoff, "BackoffMax": p.BackoffMax, "MaxRetryAfter": p.MaxRetryAfter,
		"TotalBackoffBudget": p.TotalBackoffBudget, "RateLimitMaxWait": p.RateLimitMaxWait,
	} {
		if value < 0 {
			return fmt.Errorf("retry.%s must be non-negative", name)
		}
	}
	if math.IsNaN(p.BackoffJitter) || p.BackoffJitter < 0 || p.BackoffJitter > 1 {
		return fmt.Errorf("retry.BackoffJitter must be between 0 and 1")
	}
	switch p.RetryTimeouts {
	case RetryTimeoutNever, RetryTimeoutReplayable, RetryTimeoutAlways:
	default:
		return fmt.Errorf("retry.RetryTimeouts must be never, replayable or always")
	}
	for _, status := range p.RetryStatuses {
		if status < 100 || status > 599 {
			return fmt.Errorf("retry.RetryStatuses must contain HTTP statuses between 100 and 599")
		}
	}
	return nil
}

func (p RetryPolicy) delay(attempt int, slept time.Duration, hint *time.Duration) (time.Duration, bool) {
	if attempt >= p.MaxAttempts {
		return 0, false
	}
	base := math.Min(float64(p.BackoffMax), math.Ldexp(float64(p.Backoff), min(attempt-1, 1024)))
	// Clamp before converting: float64(MaxInt64) rounds beyond time.Duration.
	delay := min(p.BackoffMax, boundedDuration(base*(1-p.BackoffJitter/2+rand.Float64()*p.BackoffJitter)))
	if p.RespectRetryAfter && hint != nil && *hint <= p.MaxRetryAfter {
		delay = *hint
	}
	return delay, delay <= p.TotalBackoffBudget-slept
}

func (p RetryPolicy) rateDelay(slept time.Duration, hint *time.Duration) (time.Duration, bool) {
	if slept >= p.RateLimitMaxWait {
		return 0, false
	}
	delay := time.Second
	if hint != nil && (*hint == 0 || *hint >= time.Millisecond) && *hint <= 60*time.Second {
		delay = *hint
	}
	// Python surfaces a zero-wait hint rather than spinning on repeated 429s.
	delay = min(delay, 5*time.Second, p.RateLimitMaxWait-slept)
	return delay, delay > 0
}

func waitRetry(ctx context.Context, delay time.Duration) error {
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return ctx.Err()
	}
}

func (p RetryPolicy) retryStatus(e *Error, op operationPolicy) bool {
	_, permanent := permanentErrorCategory(e.Code)
	if e.Status == 429 || e.Category == CategoryConfiguration || permanent {
		return false
	}
	selected := e.Status == 408 || e.Status >= 500 && e.Status <= 599
	if p.RetryStatuses != nil {
		selected = slices.Contains(p.RetryStatuses, e.Status)
	}
	return selected && (op.idempotent || e.Status == 408 || e.Code == "AUTH_UNAVAILABLE")
}

func requestMayHaveRun(e *Error) bool {
	if e.redirected {
		return true
	}
	if e.Status == 0 {
		return !failedDial(e.cause) && ambiguousNetwork(e.cause)
	}
	return e.Status >= 200 && e.Status <= 299 ||
		e.Status >= 500 && e.Status <= 599 && e.Code != "AUTH_UNAVAILABLE"
}

func failedDial(err error) bool {
	var redirect *redirectError
	if errors.As(err, &redirect) {
		return false
	}
	var op *net.OpError
	if !errors.As(err, &op) {
		return false
	}
	// net/http wraps a failed dial to an HTTPS proxy in proxyconnect.
	if op.Op == "proxyconnect" {
		return failedDial(op.Err)
	}
	return op.Op == "dial"
}

func (p RetryPolicy) retryNetwork(err error, op operationPolicy) bool {
	if failedDial(err) {
		return p.RetryConnectionErrors
	}
	return (p.RetryTimeouts == RetryTimeoutAlways ||
		p.RetryTimeouts == RetryTimeoutReplayable && op.resendable()) && ambiguousNetwork(err)
}

func ambiguousNetwork(err error) bool {
	// A bad URL, certificate or redirect policy is not a transient execution failure.
	var redirect *redirectError
	if errors.As(err, &redirect) {
		var certificate *tls.CertificateVerificationError
		if redirect.rejected || errors.As(redirect.cause, &certificate) {
			return false
		}
		return failedDial(redirect.cause) || ambiguousNetwork(redirect.cause)
	}
	var network net.Error
	var socket *net.OpError
	var corrupt flate.CorruptInputError
	// A proxy TLS handshake can wrap a read/write failure, not just a dial, and
	// TCPConn.ReadFrom wraps the failure of a request body's copy into the socket.
	if errors.As(err, &socket) && (socket.Op == "proxyconnect" || socket.Op == "readfrom") {
		return ambiguousNetwork(socket.Err)
	}
	return errors.Is(err, errBodyReplaySuppressed) ||
		errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) ||
		// A body written to a connection the transport already closed: over TLS, tls.Conn
		// returns this bare, with no OpError around it.
		errors.Is(err, net.ErrClosed) ||
		errors.Is(err, gzip.ErrHeader) || errors.Is(err, gzip.ErrChecksum) || errors.As(err, &corrupt) ||
		errors.As(err, &network) && network.Timeout() ||
		errors.As(err, &socket) && (socket.Op == "read" || socket.Op == "write") ||
		http2PeerReset(err)
}

func http2PeerReset(err error) bool {
	// Go 1.22's net/http stream error is private and has no typed As support.
	// With GetBody disabled, transport retry errors lose their Unwrap chain.
	for ; err != nil; err = errors.Unwrap(err) {
		message := err.Error()
		code := "INTERNAL_ERROR"
		if inner, suppressed := strings.CutPrefix(message, "http2: Transport: cannot retry err ["); suppressed {
			var ok bool
			message, ok = strings.CutSuffix(inner, "] after Request.Body was written; define Request.GetBody to avoid this error")
			if !ok {
				continue
			}
			if message == "http2: Transport received Server's graceful shutdown GOAWAY" {
				return true
			}
			code = "REFUSED_STREAM"
		}
		// Match only these peer failures, not local or protocol errors.
		stream, ok := strings.CutPrefix(message, "stream error: stream ID ")
		if !ok {
			continue
		}
		stream, ok = strings.CutSuffix(stream, "; "+code+"; received from peer")
		if !ok {
			continue
		}
		id, parseErr := strconv.ParseUint(stream, 10, 31)
		if parseErr == nil && id > 0 {
			return true
		}
	}
	return false
}

func boundedDuration(n float64) time.Duration {
	if n >= float64(math.MaxInt64) {
		return time.Duration(math.MaxInt64)
	}
	return time.Duration(n)
}

func parseRetryAfter(raw string, now time.Time) (time.Duration, bool) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0, false
	}
	if value, err := strconv.ParseFloat(raw, 64); err == nil {
		if math.IsNaN(value) || math.IsInf(value, 0) || value >= float64(math.MaxInt64)/float64(time.Second) {
			return 0, false
		}
		return time.Duration(max(0, value) * float64(time.Second)), true
	}
	date, err := http.ParseTime(raw)
	if err != nil {
		return 0, false
	}
	return max(0, date.Sub(now)), true
}
