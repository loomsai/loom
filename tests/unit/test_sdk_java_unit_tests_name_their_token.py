"""Every client a Java unit test builds names its token, the empty one where the case
sends none: a client built with no token option reads `LOOM_API_KEY` from the machine
that runs the suite and sends it with every request. The live suites, which carry an
`@EnabledIfEnvironmentVariable` gate, run against a server their caller names and read
the variable on purpose."""

from __future__ import annotations

import re

import pytest

from server.core.paths import REPO_ROOT

# The literals come first and keep only their delimiters: the `//` of an address in a
# string is no comment, and a `;`, a builder or a `.token(` inside a literal is no part
# of a chain.
_LITERAL_OR_COMMENT = re.compile(
    r'"(?:\\.|[^"\\\n])*"'  # a string literal
    r"|'(?:\\.|[^'\\\n])*'"  # a character literal
    r"|/\*.*?\*/"  # a block comment
    r"|//[^\n]*",  # a line comment
    re.DOTALL,
)
# `Builder`'s constructor is private, so these are the two ways a test builds a client:
# a builder chain, read up to the `;` that ends its statement or to the next client that
# statement builds, and `fromEnv`.
_CHAIN = re.compile(r"\bLoomClient\s*\.\s*builder\s*\(\s*\)(?:(?!\bLoomClient\b)[^;])*")
_FROM_ENV = re.compile(r"\bLoomClient\s*\.\s*fromEnv\s*\(")
_TOKEN = re.compile(r"\.\s*token\s*\(")
# A null token is no token, on a chain or on a builder a helper handed out: the client
# reads the variable.
_NULL_TOKEN = re.compile(r"\.\s*token\s*\(\s*null\s*\)")
# The two patterns read one spelling of a client. A method reference and a static import
# (of one member or of all) are none of it, so each use of a name is one the scan read:
# the name, every use of it, and the pattern that reads it.
_USES = {
    "LoomClient.builder": (re.compile(r"\bLoomClient\s*(?:\.|::)\s*(?:builder\b|\*)"), _CHAIN),
    "fromEnv": (re.compile(r"\bfromEnv\b"), _FROM_ENV),
}
# The live suites: each runs only when its caller's environment names a server, behind
# this gate, and reads the variable on purpose.
_LIVE_GATE = "@EnabledIfEnvironmentVariable"
_LIVE_SUITES = {
    "sdk/java/langchain4j/src/test/java/com/clickhouse/loom/langchain4j"
    "/LiveLoomChatMemoryStoreTest.java",
    "sdk/java/spring-ai/src/test/java/com/clickhouse/loom/springai"
    "/LiveLoomChatMemoryRepositoryTest.java",
}


def _emptied(match: re.Match[str]) -> str:
    """A literal as its two delimiters; a comment as its line breaks, so later lines keep
    their number."""
    text = match.group(0)
    return text[0] * 2 if text[0] in "\"'" else "\n" * text.count("\n")


def _reads_the_environment(source: str) -> list[int]:
    """The line of each `LoomClient.builder()` chain of `source` that names no token, of
    each `token(null)` and of each `LoomClient.fromEnv(`, comments and the contents of
    literals left out."""
    code = _LITERAL_OR_COMMENT.sub(_emptied, source)
    at = [built.start() for built in _CHAIN.finditer(code) if not _TOKEN.search(built.group(0))]
    at += [m.start() for pattern in (_NULL_TOKEN, _FROM_ENV) for m in pattern.finditer(code)]
    return sorted({code.count("\n", 0, start) + 1 for start in at})


def _unread(source: str) -> list[str]:
    """The names of `_USES` that `source` uses in a spelling the scan does not read."""
    code = _LITERAL_OR_COMMENT.sub(_emptied, source)
    return [
        name
        for name, (use, read) in _USES.items()
        if len(use.findall(code)) != len(read.findall(code))
    ]


def test_every_client_a_java_unit_test_builds_names_its_token() -> None:
    """Fails when a Java unit test builds a client with no `.token(...)` in its builder
    chain, passes `token(null)` to a builder, or uses `LoomClient.fromEnv`: on a machine
    that sets `LOOM_API_KEY` that case sends the key to its local server. Fails too when
    a file names `LoomClient.builder` or `fromEnv` in a spelling the scan does not read,
    and when a file `_LIVE_SUITES` does not list carries the gate that leaves it out."""
    sources = {
        path.relative_to(REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((REPO_ROOT / "sdk" / "java").glob("**/src/test/java/**/*.java"))
    }
    gated = {name for name, text in sources.items() if _LIVE_GATE in text}
    assert gated == _LIVE_SUITES, f"not the live suites: {sorted(gated ^ _LIVE_SUITES)}"
    unit = {name: text for name, text in sources.items() if name not in _LIVE_SUITES}
    assert unit, "no Java unit test source was read"
    found = [
        f"{name}:{line}" for name, text in unit.items() for line in _reads_the_environment(text)
    ]
    assert not found, f"clients built from the environment's LOOM_API_KEY: {found}"
    unread = {name: names for name, text in unit.items() if (names := _unread(text))}
    assert not unread, f"used in a spelling the scan does not read as a client: {unread}"


_MADE_UP = """\
class MadeUpTest {
  // LoomClient.builder().baseUrl(url).org("o").build();
  /* LoomClient.builder().baseUrl(url)
      .org("o").build(); */
  LoomClient named = LoomClient.builder().baseUrl(url).token("").org("o").build();
  LoomClient bare = LoomClient.builder().baseUrl(url).org("o").build();
  LoomClient split =
      LoomClient.builder().baseUrl(url)
          .org("o").build();
  LoomClient literal = LoomClient.builder().baseUrl("http://127.0.0.1:1").token("").build();
  LoomClient env = LoomClient.fromEnv("o", "n", "a");
  List<LoomClient> two =
      List.of(
          LoomClient.builder().baseUrl(url).org("o").build(),
          LoomClient.builder().baseUrl(url).token("").org("o").build());
  LoomClient nulled = LoomClient.builder().baseUrl(url).token(null).org("o").build();
  LoomClient quoted = LoomClient.builder().baseUrl(url).agent(a + '"').token("").build();
  LoomClient handed = builder(url).token(null).build();
  LoomClient semicolon = LoomClient.builder().baseUrl("http://h/a;b").token("").build();
  String text = "LoomClient.builder().baseUrl(url).build()";
  LoomClient hidden = LoomClient.builder().baseUrl(url).agent(".token(").build();
}
"""


def test_the_scan_reports_a_chain_with_no_token_and_a_client_from_the_environment() -> None:
    """Fails when the scan misses a chain that names no token (on one line, split over
    two, ahead of a chain of the same statement that names one, or beside a literal that
    holds `.token(`), a null token (on a chain or on a builder a helper handed out) or a
    `fromEnv`, or reports a chain that names its token (also after a literal address, a
    string that holds a `;` or a character literal that holds a quote), one inside a
    comment or one inside a string."""
    assert _reads_the_environment(_MADE_UP) == [6, 8, 11, 14, 16, 18, 21]
    assert _unread(_MADE_UP) == []


@pytest.mark.parametrize(
    ("line", "name"),
    [
        pytest.param(
            "  Supplier<LoomClient.Builder> made = LoomClient::builder;",
            "LoomClient.builder",
            id="a-method-reference",
        ),
        pytest.param(
            "import static com.clickhouse.loom.LoomClient.builder;",
            "LoomClient.builder",
            id="a-static-import",
        ),
        pytest.param(
            "import static com.clickhouse.loom.LoomClient.*;",
            "LoomClient.builder",
            id="a-static-import-of-every-member",
        ),
        pytest.param(
            "import static com.clickhouse.loom.LoomClient.fromEnv;",
            "fromEnv",
            id="a-static-import-of-fromEnv",
        ),
        pytest.param(
            "  Callable<LoomClient> made = () -> fromEnv(org, namespace, agent);",
            "fromEnv",
            id="a-call-through-a-static-import",
        ),
    ],
)
def test_a_use_the_scan_does_not_read_as_a_client_is_named(line: str, name: str) -> None:
    """The scan reads `LoomClient.builder()` and `LoomClient.fromEnv(` where a statement
    spells them so. Each case adds a use in another spelling, which builds a client the
    scan does not see: the count of uses names it."""
    assert _unread(line + "\n" + _MADE_UP) == [name]
