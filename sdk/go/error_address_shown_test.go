package loom

import "testing"

func TestAnAddressIsShownByItsSchemeHostPortAndPath(t *testing.T) {
	const placeholder = "<server-url>"
	for i, tc := range []struct{ address, shown string }{
		{"http://ci:made-up@loom.example:7777/base/v1/memory.get?key=word#frag", "http://loom.example:7777/base/v1/memory.get"},
		{"http://ci:***@loom.example/v1/memory.get", "http://loom.example/v1/memory.get"},
		{"https://made-up@loom.example/v1/memory.get", "https://loom.example/v1/memory.get"},
		// The path stays escaped as given, and a bracketed host keeps its port.
		{"http://loom.example/a%2Fb/v1/memory.get", "http://loom.example/a%2Fb/v1/memory.get"},
		{"http://[::1]:7777/v1/memory.get", "http://[::1]:7777/v1/memory.get"},
		{"http://other.example/next?key=word", "http://other.example/next"},
		// The scheme is shown in lower case, and an escaped line break stays escaped.
		{"HTTP://ci:made-up@loom.example/v1/memory.get?key=word", "http://loom.example/v1/memory.get"},
		{"http://loom.example/a%0Ab/v1/memory.get", "http://loom.example/a%0Ab/v1/memory.get"},
		// An "@" is left once the user information is cut: what stands before it
		// cannot be told from a path.
		{"http://ci:8080/up@loom.example/v1/memory.get", placeholder},
		{"http://ci:12?34@loom.example", placeholder},
		{"http://ci/x:***@loom.example/v1/memory.get", placeholder},
		// No host, or no URL.
		{"ci:made-up@loom.example/v1/memory.get", placeholder},
		{"/next", placeholder},
		{"http://ci:made-up@loom.example:port", placeholder},
	} {
		if got := shownAddress(tc.address); got != tc.shown {
			t.Errorf("row %d: shown as %q, want %q", i, got, tc.shown)
		}
	}
}
