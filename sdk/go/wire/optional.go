package wire

import (
	"encoding/json"
	"errors"
)

// Optional distinguishes an absent JSON field, null, and a value.
// Use the zero value, Null, or Some to construct it. Its slice representation
// lets encoding/json omit the zero value with omitempty on Go 1.22.
type Optional[T any] []*T

// Null returns an explicitly null value.
func Null[T any]() Optional[T] { return Optional[T]{nil} }

// Some returns a present value, including a scalar zero value.
func Some[T any](value T) Optional[T] { return Optional[T]{&value} }

// Get returns the value and true when it is present and non-null.
func (o Optional[T]) Get() (value T, ok bool) {
	if len(o) == 1 && o[0] != nil {
		return *o[0], true
	}
	return value, false
}

// IsNull reports whether the field explicitly contains null.
func (o Optional[T]) IsNull() bool { return len(o) == 1 && o[0] == nil }

// MarshalJSON encodes the value. A struct field tagged omitempty skips an unset value.
func (o Optional[T]) MarshalJSON() ([]byte, error) {
	switch len(o) {
	case 0:
		return []byte("null"), nil
	case 1:
		return json.Marshal(o[0])
	default:
		return nil, errors.New("wire.Optional must contain at most one value")
	}
}

// UnmarshalJSON records presence even when the field contains null.
func (o *Optional[T]) UnmarshalJSON(data []byte) error {
	var value *T
	if err := json.Unmarshal(data, &value); err != nil {
		return err
	}
	*o = Optional[T]{value}
	return nil
}
