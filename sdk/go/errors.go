package loom

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"golang.org/x/net/idna"
)

var errResponseTooLarge = errors.New("response exceeds the size limit")

func readResponseWithLimit(body io.Reader, limit int64) ([]byte, error) {
	raw, err := io.ReadAll(io.LimitReader(body, limit+1))
	if int64(len(raw)) > limit {
		return nil, errResponseTooLarge
	}
	return raw, err
}

// Category says whose move an error is.
type Category string

// The categories the server names in detail.category.
const (
	CategoryInput         Category = "input"
	CategoryAuth          Category = "auth"
	CategoryCapacity      Category = "capacity"
	CategoryDependency    Category = "dependency"
	CategoryConfiguration Category = "configuration"
	CategoryInternal      Category = "internal"
)

// CodeInvalidResponse is the Code of an Error for a 2xx answer whose body is not JSON.
const CodeInvalidResponse = "INVALID_RESPONSE"

// CodeSecretRefused is the Code of a 422 Error for a document write whose text holds a
// credential-shaped value under a secret policy of refuse; nothing was stored. Its detail
// names the detector kinds, never the values.
const CodeSecretRefused = "SECRET_REFUSED"

// Error is a server refusal, an invalid response, or a network failure (Status 0).
// Match on Code, never on Message: the code is the contract.
// For a request that got no answer, Message and the *url.Error under the Error name
// the request address by scheme, host, port and path, without user information,
// query or fragment.
type Error struct {
	// Op is the operation called, like "memory.get".
	Op     string
	Status int
	// Code is the server's detail.code, like "RESOURCE_NOT_FOUND" or "RATE_LIMITED".
	Code    string
	Message string
	// Category comes from detail, else from a known permanent code or HTTP status.
	Category Category
	// Retryable is false for uncertain writes whose automatic key cannot be reused by the caller.
	Retryable bool
	// RetryAfter is how long to wait before resending; zero when the server named no wait.
	RetryAfter time.Duration
	// RequestID is the server's X-Request-Id; quote it in a bug report.
	RequestID      string
	cause          error
	notApplied     *notAppliedDetail
	retryHint      *time.Duration
	retryableNamed bool
	redirected     bool
	authTerminal   bool
	authFailure    bool
	authForget     bool
	authUnspent    bool
}

// Unwrap returns the transport or response-read error when available.
// A suppressed transport replay can replace the original peer failure.
// The *url.Error under a network failure names the request address by scheme, host,
// port and path.
func (e *Error) Unwrap() error { return e.cause }

// serverURLPlaceholder stands in an error for an address that cannot be shown by
// scheme, host, port and path.
const serverURLPlaceholder = "<server-url>"

// errBaseURL is returned by a call on a client whose address is no http(s) URL with a
// host. It names the option and holds no part of the address.
var errBaseURL = errors.New("loom: Config.BaseURL (or LOOM_BASE_URL) must be an http(s) URL with a host")

// errBaseURLAt is returned by a call on a client whose address is an http(s) URL with
// a host and holds an "@". It names the option and holds no part of the address. For
// an "@" that is no user information, atInPathAdvice follows it.
var errBaseURLAt = errors.New("loom: Config.BaseURL (or LOOM_BASE_URL) must be an http(s) URL without user:password@")

const atInPathAdvice = "; an @ in its path is written %40"

// httpURLWithHost reports whether u is an http(s) URL with a host, the only address
// the HTTP client is handed a request for.
func httpURLWithHost(u *url.URL) bool {
	return (u.Scheme == "http" || u.Scheme == "https") && u.Host != ""
}

// redirectMessage is the Message of an Error for an answer with a redirect status. It
// holds no part of the answer's body or of its Location header.
const redirectMessage = "the server answered a redirect, which the client does not follow: " +
	"set Config.BaseURL to the address it redirects to"

// redirectStatus reports whether status tells a client to ask another address.
func redirectStatus(status int) bool {
	switch status {
	case 301, 302, 303, 307, 308:
		return true
	}
	return false
}

// shownAddress returns raw as scheme, host, port and path: without user information,
// query or fragment, and with the path escaped as given. A host name that holds a byte
// outside ASCII is written in its ASCII form, the name the client connects to and
// credentialOrigin compares sessions by: percent-escaped, as a URL writes such a name,
// another client reads it as another host. A bracketed host is an address, which has
// no such form, and is written as a URL writes it. It returns serverURLPlaceholder for
// an address that does not parse, that has no host, whose host name outside ASCII has
// no ASCII form, or that holds an "@" once its user information is cut, where what
// stands before the "@" cannot be told from a path.
func shownAddress(raw string) string {
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" {
		return serverURLPlaceholder
	}
	u.User = nil
	if strings.Contains(u.String(), "@") {
		return serverURLPlaceholder
	}
	outsideASCII := func(r rune) bool { return r >= utf8.RuneSelf }
	if host := u.Hostname(); !strings.Contains(host, ":") && strings.IndexFunc(host, outsideASCII) >= 0 {
		host, err = idna.Lookup.ToASCII(host)
		if err != nil {
			return serverURLPlaceholder
		}
		if port := u.Port(); port != "" {
			host += ":" + port
		}
		u.Host = host
	}
	u.RawQuery, u.ForceQuery, u.Fragment, u.RawFragment = "", false, "", ""
	return u.String()
}

// locationHeaderReason is how the HTTP client's reason starts for a redirect whose
// Location header it cannot parse.
const locationHeaderReason = "failed to parse Location header "

// errLocationHeader is the reason shown for such a redirect. It holds no part of the
// header.
var errLocationHeader = errors.New("failed to parse Location header of a redirect")

// shownRequestError returns a copy of a *url.Error whose URL is shown by shownAddress,
// and any other error as given. The copy keeps Op and Err, so Unwrap, Timeout,
// errors.Is and errors.As answer as on the original, which belongs to the HTTP client.
// The one reason it does not keep is the HTTP client's for a Location header it cannot
// parse: errLocationHeader stands for it, and no error is under either.
func shownRequestError(err error) error {
	failure, ok := err.(*url.Error)
	if !ok {
		return err
	}
	shown := *failure
	shown.URL = shownAddress(failure.URL)
	if strings.HasPrefix(failure.Err.Error(), locationHeaderReason) {
		shown.Err = errLocationHeader
	}
	return &shown
}

func networkError(op, requestID string, cause error) *Error {
	return &Error{Op: op, Code: "NETWORK", Message: cause.Error(),
		Category: CategoryDependency, Retryable: failedDial(cause),
		RequestID: requestID, cause: cause}
}

func (e *Error) Error() string {
	if e.notApplied != nil {
		// The message names the op, and the answer was a success.
		return e.Message
	}
	if e.Code == "" {
		return fmt.Sprintf("%s: HTTP %d: %s", e.Op, e.Status, e.Message)
	}
	return fmt.Sprintf("%s: HTTP %d %s: %s", e.Op, e.Status, e.Code, e.Message)
}

type errorDetail struct {
	Code        string   `json:"code"`
	Message     string   `json:"message"`
	Category    string   `json:"category"`
	Retryable   *bool    `json:"retryable"`
	RetryAfterS *float64 `json:"retry_after_s"`
}

func errorFromResponse(op string, status int, body []byte, requestID, retryAfter string) *Error {
	var detail errorDetail
	var envelope struct {
		Detail json.RawMessage `json:"detail"`
	}
	switch {
	case redirectStatus(status):
		// The body of a redirect is not the server's error: no code, category or retry
		// hint is read from it.
		detail.Message = redirectMessage
	case json.Unmarshal(body, &envelope) == nil && len(envelope.Detail) > 0:
		if err := json.Unmarshal(envelope.Detail, &detail); err != nil {
			// A handler that refused with a plain string detail.
			var text string
			if json.Unmarshal(envelope.Detail, &text) == nil {
				detail.Message = text
			}
		}
	case json.Unmarshal(body, &detail) == nil:
		// The fields at the top level, with no detail wrapper.
	default:
		// Not JSON at all: a proxy or load balancer answered.
		detail.Message = snippet(body, 500)
	}

	e := &Error{Op: op, Status: status, Code: detail.Code, Message: detail.Message, RequestID: requestID}
	if e.Message == "" {
		e.Message = fmt.Sprintf("HTTP %d", status)
	}
	e.Category, e.Retryable = classByStatus(status)
	if category, permanent := permanentErrorCategory(e.Code); permanent {
		e.Category, e.Retryable = category, false
	}
	if c := Category(detail.Category); isCategory(c) {
		e.Category = c
	}
	if detail.Retryable != nil {
		e.Retryable = *detail.Retryable
		e.retryableNamed = true
	}
	raw := retryAfter
	if raw == "" && detail.RetryAfterS != nil {
		raw = strconv.FormatFloat(*detail.RetryAfterS, 'g', -1, 64)
	}
	if delay, ok := parseRetryAfter(raw, time.Now()); ok {
		e.RetryAfter = delay
		e.retryHint = &delay
	}
	return e
}

func permanentErrorCategory(code string) (Category, bool) {
	switch code {
	case "ANALYSIS_UNAVAILABLE", "ASSISTANT_UNAVAILABLE", "CODED_WIDTH_MISMATCH", "EGRESS_REFUSED",
		"GATEWAY_REQUIRED", "TENANCY_REFUSED", "SCHEMA_PENDING", "SESSION_PROTECTION_REQUIRED",
		"OVERRIDE_NOT_STORED", "INTEGRATION_NOT_CONFIGURED", "MODEL_CALLS_DISABLED",
		"NO_SIGNING_KEY", "NO_CELL", "NO_OPERATOR_CREDENTIAL", "ADMINISTRATION_UNPROVISIONED",
		"CELL_NOT_READY", "MODEL_ENDPOINT_INSECURE":
		return CategoryConfiguration, true
	case "MODEL_CALL_UNATTRIBUTED":
		return CategoryInternal, true
	case "PUBLICATION_PENDING", "RETRY_BUDGET_EXHAUSTED":
		return CategoryDependency, true
	}
	return "", false
}

// classByStatus is the server's own rule for an error whose body names no category,
// such as a proxy's page or an older server.
func classByStatus(status int) (Category, bool) {
	switch {
	case status == 401 || status == 403:
		return CategoryAuth, false
	case status == 408 || status == 429:
		return CategoryCapacity, true
	case status == 502 || status == 503 || status == 504:
		return CategoryDependency, true
	case status >= 500:
		return CategoryInternal, false
	default:
		return CategoryInput, false
	}
}

func isCategory(c Category) bool {
	switch c {
	case CategoryInput, CategoryAuth, CategoryCapacity, CategoryDependency, CategoryConfiguration, CategoryInternal:
		return true
	}
	return false
}

// snippet returns at most n bytes of b as text, cut on a rune boundary.
func snippet(b []byte, n int) string {
	if len(b) > n {
		b = b[:n]
		for len(b) > 0 && !utf8.Valid(b) {
			b = b[:len(b)-1]
		}
	}
	return strings.TrimSpace(string(b))
}
