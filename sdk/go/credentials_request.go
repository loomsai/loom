package loom

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"unicode/utf8"
)

type authAttemptsKey struct{}
type authAttempts struct {
	sent    int
	resent  bool
	refused string
}

func withAuthAttempts(ctx context.Context, sent int) (context.Context, *authAttempts) {
	if state, ok := ctx.Value(authAttemptsKey{}).(*authAttempts); ok {
		return ctx, state
	}
	state := &authAttempts{sent: sent}
	return context.WithValue(ctx, authAttemptsKey{}, state), state
}

type sessionOriginTransport struct {
	base   http.RoundTripper
	server string
}

func (t sessionOriginTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	server, err := credentialOrigin(t.server)
	request, requestErr := credentialOrigin(req.URL.String())
	if err != nil || requestErr != nil || server != request {
		return nil, authInvalid("refusing to send session credentials to another origin")
	}
	return t.base.RoundTrip(req)
}

func authenticationError(err error, op, requestID string) error {
	err = requestError(err, op, requestID)
	if failure, ok := err.(*Error); ok {
		failure.authFailure = true
	}
	return err
}

func requestError(err error, op, requestID string) error {
	var failure *Error
	if errors.As(err, &failure) {
		copy := *failure
		copy.Op, copy.RequestID = op, requestID
		copy.authFailure = false
		return &copy
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return networkError(op, requestID, err)
	}
	return err
}

func (c *clientTransport) sendAuthenticated(
	req *http.Request, op string, requestID *string, redirects *redirectState, requireCodedRefusal bool,
) (*http.Response, error) {
	if c.protectionErr != nil {
		return nil, fmt.Errorf("%s: %w", op, c.protectionErr)
	}
	if c.authErr != nil {
		return nil, authenticationError(c.authErr, op, *requestID)
	}
	// No token is read or renewed for an address that holds an "@", and nothing is sent
	// to it. Any other address the HTTP client is not handed keeps errBaseURL, below.
	if httpURLWithHost(req.URL) && strings.Contains(c.baseURL, "@") {
		if req.URL.User != nil {
			return nil, fmt.Errorf("%s: %w", op, errBaseURLAt)
		}
		return nil, fmt.Errorf("%s: %w%s", op, errBaseURLAt, atInPathAdvice)
	}
	ctx, attempts := withAuthAttempts(req.Context(), 0)
	req = req.WithContext(ctx)
	if c.auth != nil {
		token, err := c.auth.token(ctx, attempts.refused)
		if err != nil {
			return nil, authenticationError(err, op, *requestID)
		}
		req.Header.Set("Authorization", "Bearer "+token)
	}
	for {
		if err := ctx.Err(); err != nil {
			return nil, networkError(op, *requestID, err)
		}
		req.Header.Set("X-Loom-Retry-Count", strconv.Itoa(attempts.sent))
		if attempts.refused != "" {
			attempts.resent = true
		}
		attempts.sent++
		if err := c.automaticAllowed(ctx, op); err != nil {
			return nil, err
		}
		// The HTTP client is handed a request only for an http(s) URL with a host.
		if !httpURLWithHost(req.URL) {
			return nil, fmt.Errorf("%s: %w", op, errBaseURL)
		}
		resp, err := c.http.Do(req)
		if err != nil {
			var authentication *Error
			if errors.As(err, &authentication) {
				return nil, requestError(authentication, op, *requestID)
			}
			// The caller is shown the request address by scheme, host, port and path.
			err = shownRequestError(err)
			if redirects.followed || redirects.rejected {
				err = &redirectError{cause: err, rejected: redirects.rejected}
			}
			return nil, networkError(op, *requestID, err)
		}
		if echoed := resp.Header.Get("X-Request-Id"); echoed != "" {
			*requestID = echoed
		}
		if c.auth == nil || resp.StatusCode != http.StatusUnauthorized || redirects.followed {
			return resp, nil
		}
		if attempts.resent || requireCodedRefusal {
			var raw []byte
			var readErr error
			if requireCodedRefusal {
				raw, readErr = readResponseWithLimit(resp.Body, credentialResponseLimit)
			} else {
				raw, readErr = io.ReadAll(io.LimitReader(resp.Body, credentialResponseLimit))
			}
			_ = resp.Body.Close()
			if refused := c.observe(op, raw, readErr, resp.StatusCode); refused != nil {
				return nil, refused
			}
			failure := errorFromResponse(op, resp.StatusCode, raw, *requestID, resp.Header.Get("Retry-After"))
			failure.authTerminal, failure.Retryable, failure.cause = true, false, readErr
			if attempts.resent || readErr != nil || !isCodedAuthRefusal(raw) {
				return nil, failure
			}
		} else {
			_ = resp.Body.Close()
		}
		attempts.refused = strings.TrimPrefix(req.Header.Get("Authorization"), "Bearer ")
		// Keep the original body and key; only a direct 401 proves refusal.
		token, err := c.auth.token(ctx, attempts.refused)
		if err != nil {
			return nil, authenticationError(err, op, *requestID)
		}
		next := req.Clone(ctx)
		if req.GetBody != nil {
			next.Body, err = req.GetBody()
		} else if req.Body != nil && req.Body != http.NoBody {
			err = authInvalid("cannot rebuild request body for authentication")
		}
		if err != nil {
			return nil, authenticationError(err, op, *requestID)
		}
		next.Header.Set("Authorization", "Bearer "+token)
		req = next
	}
}

// Only the server's coded refusal proves that it did not open the answer.
func isCodedAuthRefusal(raw []byte) bool {
	var refusal struct {
		Detail errorDetail `json:"detail"`
	}
	return utf8.Valid(raw) && json.Unmarshal(raw, &refusal) == nil && refusal.Detail.Code == "AUTH_INVALID"
}
