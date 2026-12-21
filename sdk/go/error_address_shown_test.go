package loom

import (
	"context"
	"errors"
	"net/url"
	"sync/atomic"
	"testing"
)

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
		// A host outside ASCII is shown in the ASCII form the client connects to, given
		// as text or percent-escaped, and keeps its port.
		{"https://löom.example/v1/memory.get", "https://xn--lom-sna.example/v1/memory.get"},
		{"https://löom.example:8443/v1/memory.get", "https://xn--lom-sna.example:8443/v1/memory.get"},
		{"https://ci:made-up@löom.example/v1/memory.get?key=word", "https://xn--lom-sna.example/v1/memory.get"},
		{"https://l%C3%B6om.example/v1/memory.get", "https://xn--lom-sna.example/v1/memory.get"},
		// A host outside ASCII that has no ASCII form: a character that changes the
		// direction of the text stands inside it.
		{"https://lo\u202eom.example", placeholder},
		// A bracketed host is an address: a byte outside ASCII in its zone stays escaped.
		{"http://[fe80::1%25é]:7777/v1/memory.get", "http://[fe80::1%25%C3%A9]:7777/v1/memory.get"},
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

func TestAnUnansweredCallNamesAHostOutsideASCIIInItsASCIIForm(t *testing.T) {
	const shown = "https://xn--lom-sna.example/v1/memory.get"
	var sent atomic.Int32
	_, err := addressClient("https://löom.example", countingHTTPClient(&sent)).Get(context.Background(), "release_window")
	var e *Error
	if !errors.As(err, &e) || e.Op != "memory.get" || e.Status != 0 || e.Code != "NETWORK" {
		t.Fatalf("error = %#v", err)
	}
	if want := `memory.get: HTTP 0 NETWORK: Post "` + shown + `": no answer`; err.Error() != want {
		t.Errorf("text = %q, want %q", err.Error(), want)
	}
	var request *url.Error
	if !errors.As(err, &request) || request.Op != "Post" || request.URL != shown {
		t.Errorf("request error = %#v, want Post on %s", request, shown)
	}
	if n := sent.Load(); n != 1 {
		t.Errorf("the HTTP client was called %d times, want 1", n)
	}
}
