"""When a `loom` command declares session protection, as one table, and the hint an
undeclared call prints. Each part of the CLI tests its own `declares()` against these
rows, so the parts cannot drift."""

from __future__ import annotations

AGENT = {"LOOM_CLIENT_ID": "trust-1", "LOOM_WORKLOAD_TOKEN": "workload"}

# (name, standard output is a terminal, standard error is a terminal, environment, declares)
CASES: list[tuple[str, bool, bool, dict[str, str], bool]] = [
    ("a terminal", True, True, {}, True),
    ("a terminal and an empty variable", True, True, {"LOOM_SESSION_PROTECTION": ""}, True),
    ("a terminal with standard error piped", True, False, {}, True),
    ("piped output", False, False, {}, False),
    ("piped output with standard error a terminal", False, True, {}, False),
    ("a workload agent at a terminal", True, True, AGENT, False),
    (
        "a workload agent whose host set v1",
        False,
        False,
        {**AGENT, "LOOM_SESSION_PROTECTION": "v1"},
        True,
    ),
    ("piped output whose host set v1", False, False, {"LOOM_SESSION_PROTECTION": "v1"}, True),
    ("a terminal and v2", True, True, {"LOOM_SESSION_PROTECTION": "v2"}, False),
    ("a terminal and 1", True, True, {"LOOM_SESSION_PROTECTION": "1"}, False),
    ("a terminal and true", True, True, {"LOOM_SESSION_PROTECTION": "true"}, False),
    ("a terminal and V1", True, True, {"LOOM_SESSION_PROTECTION": "V1"}, False),
    ("a terminal and v1 after a space", True, True, {"LOOM_SESSION_PROTECTION": " v1"}, False),
    ("a client id with no workload token", True, True, {"LOOM_CLIENT_ID": "trust-1"}, True),
]

HINT = (
    "This call declared no session protection (its output is not a terminal, it runs as a "
    "workload agent, or LOOM_SESSION_PROTECTION holds another value). A host that enforces "
    "session protection sets LOOM_SESSION_PROTECTION=v1."
)
