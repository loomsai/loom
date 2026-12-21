"""The Java chat memory window sends an op the registry marks session content only through
its automatic client, which sends nothing once the session protection store reads
protected."""

from __future__ import annotations

import re

import pytest

WINDOW = "sdk/java/src/main/java/com/clickhouse/loom/ConversationWindow.java"

# The op each client method the window calls sends.
METHOD_OPS = {
    "conversationAppend": "conversation.append",
    "conversationCreate": "conversation.create",
    "conversationGet": "conversation.get",
    "conversationDelete": "conversation.delete",
    "conversationThreads": "conversation.threads",
}

# The constructor's two calls choose the automatic client and send nothing.
CONSTRUCTOR_CALLS = {"withAutomaticCapture", "holdsSessionProtection"}

# A getter the window calls outside its constructor: the agent the client writes as,
# which sends nothing.
GETTERS = {"agent"}

# The two variables that hold a client: the one given and its automatic copy.
CLIENT_VARIABLES = {"client", "writer"}


def _window_source() -> str:
    from server.core.paths import REPO_ROOT

    return (REPO_ROOT / WINDOW).read_text()


def _check_window(source: str) -> None:
    """Fail unless every client method `source` uses is a `client.<method>(` or
    `writer.<method>(` call whose op is on the right side of the registry's marks."""
    from scripts.codegen.common import session_content_ops

    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.DOTALL)
    calls = [
        (field, method)
        for field, method in re.findall(r"\b(client|writer)\.(\w+)\(", code)
        if method not in CONSTRUCTOR_CALLS | GETTERS
    ]
    assert calls, "the window calls no client method"
    unknown = sorted({method for _, method in calls} - METHOD_OPS.keys())
    assert not unknown, f"METHOD_OPS names no op for {unknown}"

    # The scan above reads one spelling of a call. A method reference, a call split over
    # two lines and a call through another variable are none of it, so each use of a
    # method name is one of the calls found and the class holds a client in no third
    # variable, declared with its type or initialised from one of the two.
    for method in METHOD_OPS:
        uses = len(re.findall(rf"\b{method}\b", code))
        found = sum(1 for _, name in calls if name == method)
        assert uses == found, f"{method} is used {uses} times and called {found} times"
    declared = set(re.findall(r"\bLoomClient\s+(\w+)", code))
    assert declared <= CLIENT_VARIABLES, f"a client in {sorted(declared - CLIENT_VARIABLES)}"
    copied = re.search(r"=\s*(?:this\.)?(?:client|writer)\s*;", code)
    assert copied is None, f"a variable holds a client: {copied.group(0) if copied else ''}"

    marked = set(session_content_ops())
    by_client = {METHOD_OPS[method] for field, method in calls if field == "client"}
    by_writer = {METHOD_OPS[method] for field, method in calls if field == "writer"}
    assert not by_client & marked, f"sent outside the automatic client: {by_client & marked}"
    assert by_writer <= marked, f"not session content: {by_writer - marked}"
    assert by_writer == {"conversation.append", "conversation.create"}


def test_the_java_window_sends_session_content_only_through_its_automatic_client() -> None:
    """`ConversationWindow` holds the client as given in `client` and its automatic copy
    in `writer`. A window op that gains the `session_content` mark fails here until the
    window sends it through `writer`; a method this table lacks fails too."""
    _check_window(_window_source())


POINTER_WRITE = "    writer.conversationCreate(threadId, extra);\n"


@pytest.mark.parametrize(
    "second_write",
    [
        pytest.param("    client.conversationCreate(threadId, extra);\n", id="the-client-as-given"),
        pytest.param(
            "    java.util.function.BiConsumer<String, java.util.Map<String, ?>> create =\n"
            "        client::conversationCreate;\n"
            "    create.accept(threadId, extra);\n",
            id="a-method-reference",
        ),
        pytest.param(
            "    client\n        .conversationCreate(threadId, extra);\n", id="a-split-line"
        ),
        pytest.param(
            "    LoomClient plain = client;\n    plain.conversationCreate(threadId, extra);\n",
            id="an-alias",
        ),
        pytest.param(
            "    var plain = client;\n    plain.conversationCreate(threadId, extra);\n",
            id="an-inferred-alias",
        ),
        pytest.param(
            '    LoomClient plain = client;\n    plain.call("conversation.create", extra);\n',
            id="a-third-client-variable",
        ),
        pytest.param(
            '    var plain = client;\n    plain.call("conversation.create", extra);\n',
            id="an-inferred-third-client-variable",
        ),
        pytest.param(
            '    client.call("conversation.create", extra);\n', id="a-method-the-table-lacks"
        ),
    ],
)
def test_a_second_write_through_the_client_as_given_fails_the_check(second_write: str) -> None:
    """The check reads the window's source, so it holds only for the spellings it sees.
    Each case keeps the window's two writes and adds the pointer write once more through
    the client as given, in another spelling: every one fails the check."""
    source = _window_source()
    assert source.count(POINTER_WRITE) == 1
    with pytest.raises(AssertionError):
        _check_window(source.replace(POINTER_WRITE, POINTER_WRITE + second_write))
