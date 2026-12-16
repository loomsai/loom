package loom

import (
	"context"
	"fmt"
	"strings"

	"github.com/ClickHouse/loom/sdk/go/wire"
)

type idempotencyKeyContextKey struct{}
type retryPolicyContextKey struct{}

// WithRetryPolicy returns a context carrying a copy of policy for subsequent calls.
// Derived contexts inherit it; the client's default and other contexts are unchanged.
// Invalid policies are rejected before sending a request.
func WithRetryPolicy(ctx context.Context, policy RetryPolicy) context.Context {
	return context.WithValue(ctx, retryPolicyContextKey{}, policy.clone())
}

func (c *clientTransport) requestRetryPolicy(ctx context.Context) (RetryPolicy, error) {
	if policy, ok := ctx.Value(retryPolicyContextKey{}).(RetryPolicy); ok {
		return policy, policy.validate()
	}
	return c.retry, c.retryErr
}

// WithIdempotencyKey returns a context carrying key as the Idempotency-Key header.
// A supplied key does not enable replay or retries for an operation.
// Reuse it with the same operation and input when retrying a replayable write.
// Internal spaces and tabs are preserved. Empty keys, leading or trailing
// spaces or tabs, other control characters and non-ASCII bytes are rejected.
func WithIdempotencyKey(ctx context.Context, key string) context.Context {
	return context.WithValue(ctx, idempotencyKeyContextKey{}, key)
}

func requestIdempotencyKey(ctx context.Context, policy operationPolicy) (string, error) {
	key, supplied := ctx.Value(idempotencyKeyContextKey{}).(string)
	if supplied {
		if key == "" {
			return "", fmt.Errorf("idempotency key must not be empty")
		}
		if key[0] == ' ' || key[0] == '\t' || key[len(key)-1] == ' ' || key[len(key)-1] == '\t' {
			return "", fmt.Errorf("idempotency key must not have leading or trailing spaces or tabs")
		}
		for i := 0; i < len(key); i++ {
			if key[i] != '\t' && (key[i] < 32 || key[i] > 126) {
				return "", fmt.Errorf("idempotency key must contain only printable ASCII or internal tabs")
			}
		}
		return key, nil
	}
	if policy.replayable() {
		return newRequestID()
	}
	return "", nil
}

func requireNamedNamespace(op, namespace string) error {
	switch strings.TrimSpace(namespace) {
	case "", "-", "*":
		return fmt.Errorf("%s: namespace must be named explicitly", op)
	}
	return nil
}

func requirePolicyNamespace(op, scope string, namespace *string) error {
	if scope != "namespace" {
		return nil
	}
	if namespace == nil {
		return requireNamedNamespace(op, "")
	}
	return requireNamedNamespace(op, *namespace)
}

// Option sets fields on an operation's input. Options apply in order.
type Option[T any] func(*T)

// WithInput starts from a typed input. It replaces fields set by earlier options.
// A positional argument takes precedence unless the method treats it as omitted.
func WithInput[T any](input T) Option[T] {
	return func(dst *T) { *dst = input }
}

// Ptr marks an optional non-nullable field as present, even when value is zero.
func Ptr[T any](value T) *T { return &value }

// Some marks an optional nullable field as present with a value.
func Some[T any](value T) wire.Optional[T] { return wire.Some(value) }

// Null marks an optional nullable field as explicitly null.
func Null[T any]() wire.Optional[T] { return wire.Null[T]() }

func applyOptions[T any](opts []Option[T]) T {
	var input T
	for _, opt := range opts {
		if opt != nil {
			opt(&input)
		}
	}
	return input
}

func callOperation[T any](client *clientTransport, ctx context.Context, op string, in any) (*T, error) {
	var out T
	if err := client.call(ctx, op, in, &out); err != nil {
		return nil, err
	}
	return &out, nil
}
