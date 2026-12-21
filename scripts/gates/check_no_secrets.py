#!/usr/bin/env python3
"""Fail if a tracked file carries a credential.

`.gitignore` only stops the next file with a name you already thought of. It does
nothing about a differently-named backup, a key pasted into a doc, or one
hardcoded in a script. So this guard is on content, and it runs in CI on every
push.

Deliberately narrow. A scanner that cries wolf gets disabled, which is worse than
no scanner, so it matches only shapes that are unambiguously credentials:
provider-prefixed keys with their own length and alphabet requirements, the
chat, Linear and GitHub tokens loom stores as source credentials among them,
assignments to the variables loom keeps secrets in (a `LOOM_*` name ending
in PASSWORD, SECRET, TOKEN or KEY, optionally followed by `_PREVIOUS`, the
webhook signing secrets, and `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`), and the
credentials a URL or a command line carries: `scheme://user:secret@host`, a
database client's password argument or environment variable, and a signed,
webhook or capability link. For the assignments the captured value must
additionally have the SHAPE of a credential, and for the URL and command-line
credentials the shape of a password. Gating on shape rather than on a list of
known-fake strings matters: an allowlist is a file people add to until it
matches everything.

The URL, command-line and chat token shapes are the server detector's
(`server/memory/domain/sensitivity.py`), each with its value in a group; the cases
in `sdk/testdata/secret_vectors.json` say what the gate catches and passes.

    python scripts/gates/check_no_secrets.py          # scan tracked files
    python scripts/gates/check_no_secrets.py --all    # include untracked (local pre-commit use)
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]

# A credential-shaped value: long, and drawn only from the alphabet real keys use
# (so `${VAR}`, `pk-lf-...`, `changeme` and `dev-jwt-token` are all out), with at
# least one digit and one letter. Placeholders overwhelmingly fail one of these,
# which is why the check gates on SHAPE rather than on a growing allowlist of
# known-fake strings — an allowlist is a file people add to until it matches
# everything.
_CREDENTIAL_SHAPE = re.compile(r"^[A-Za-z0-9+/=_-]{16,}$")
_OBVIOUSLY_FAKE = re.compile(
    r"(?i)\b(ci[-_]?only|test|fake|dummy|example|placeholder|changeme|replace[-_]?me|sample|your[-_])",
)


def _looks_like_a_credential(value: str) -> bool:
    v = value.strip().strip("\"'")
    if not _CREDENTIAL_SHAPE.match(v):
        return False
    if not (any(c.isdigit() for c in v) and any(c.isalpha() for c in v)):
        return False
    return not _OBVIOUSLY_FAKE.search(v)


# A template or a mask in a value: `{password}`, `${TOKEN}`, `<secret>`, `%s` (a
# percent-encoded byte such as `%2F` is not one), `***`, `xxxx`.
_TEMPLATE = re.compile(r"[{}$<>]|%(?![0-9A-Fa-f]{2})|\*{3,}|x{4,}", re.I)


def _looks_like_a_password(value: str) -> bool:
    """A credential's value in a URL, a command line or a link: no template marker, and
    once percent-decoded 8 to 512 characters with a digit and a letter and no fake word.
    Shorter values are the fixtures' (`s3cret`, `hunter2`)."""
    v = value.strip().strip("\"'")
    if _TEMPLATE.search(v):
        return False
    v = unquote(v)
    if not 8 <= len(v) <= 512:
        return False
    if not (any(c.isdigit() for c in v) and any(c.isalpha() for c in v)):
        return False
    return not _OBVIOUSLY_FAKE.search(v)


# (label, regex). Each must capture the secret itself in a group (the first one
# that matched is the value), so the shape gate applies to the VALUE and not to the
# whole line. The OpenAI pattern excludes the other `sk-` providers so one key is
# one finding.
PROVIDER_KEY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("OpenAI API key", re.compile(r"\b(sk-(?!ant-|lf-)(?:proj-)?[A-Za-z0-9_-]{24,})")),
    ("Anthropic API key", re.compile(r"\b(sk-ant-[A-Za-z0-9_-]{24,})")),
    ("Langfuse secret key", re.compile(r"\b(sk-lf-[0-9a-fA-F-]{16,})")),
    ("Langfuse public key", re.compile(r"\b(pk-lf-[0-9a-fA-F-]{16,})")),
    ("AWS access key id", re.compile(r"\b(AKIA[0-9A-Z]{16})\b")),
    (
        "GitHub personal access token",
        re.compile(r"\b(ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{82})\b"),
    ),
    # Installation tokens can carry an application id and a JWT; retain the full shape.
    ("GitHub installation token", re.compile(r"\b(ghs_[A-Za-z0-9_.-]{36,})")),
    # Every chat token prefix: bot, user, app-level, refresh and configuration tokens.
    # Each ends in a run of 24 or more letters and digits after its ids, which an id-only
    # fixture (`xoxb-1111111111-2222222222-abc`) does not.
    (
        "chat token",
        re.compile(
            r"\b((?:xox[abeoprs]|xapp|xoxe\.xox[bp])-(?:[0-9A-Za-z]{1,32}-){0,4}[0-9A-Za-z]{24,})"
        ),
    ),
    ("Linear API key", re.compile(r"\b(lin_api_[A-Za-z0-9]{40})\b")),
    ("private key block", re.compile(r"(-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)")),
]
# The database clients whose password a command line can carry, and the flags each
# reads it after, as the server detector lists them (`PASSWORD_CLIENTS`).
_MYSQL_CLIENTS = ("mysql", "mysqldump", "mysqladmin", "mariadb")
PASSWORD_CLIENTS = (*_MYSQL_CLIENTS, "clickhouse-client", "mongosh", "redis-cli")


def _up_to_flag(*clients: str) -> str:
    """One of `clients`, then on its line a space or a tab before a flag."""
    return rf"\b(?:{'|'.join(map(re.escape, clients))})\b[^\n]{{0,256}}?[ \t]"


# A webhook URL's token is a whole path segment: a name that a `.`, `~` or `@` goes on
# from (`check-v2.sh`, a file in a `hooks/` directory) is not one.
_WEBHOOK_TOKEN = r"(?![A-Za-z0-9_-]{0,128}[.~@])([A-Za-z0-9_-]{16,128})"
# The credentials a URL or a command line carries. Each value must also have the shape
# of a password (`_looks_like_a_password`). Each pattern is ASCII (`re.A`), as the
# detector's are, so a letter matches only its own ASCII case.
CREDENTIAL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "credentialed URL",
        re.compile(
            # its slashes escaped or not (`https:\/\/` in JSON text), its user possibly empty
            r"\b[a-z][a-z0-9+.-]{0,31}:(?:\\?/){2}[^\s/?#@:\"'<>]{0,128}:([^\s/?#@\"'<>]{1,256})@",
            re.I | re.A,
        ),
    ),
    (
        "client password argument",
        re.compile(
            rf"(?:{_up_to_flag(*_MYSQL_CLIENTS)}(?:-p|--pass(?:word)?=)"
            rf"|{_up_to_flag('clickhouse-client', 'mongosh')}--password(?:=|[ \t]{{1,8}})"
            rf"|{_up_to_flag('mongosh')}-p[ \t]{{0,8}}"
            rf"|{_up_to_flag('redis-cli')}(?:-a|--pass)[ \t]{{1,8}}"
            r"|\b[A-Z][A-Z0-9_]{0,63}(?:PASSWORD|PASSWD|_PWD)=)"
            # a value, quoted or not, that starts with a template marker, a mask or
            # another flag is not a password
            r"[\"']?(?![$<{%\[-])([^\s\"']{6,128})",
            re.A,
        ),
    ),
    (
        "signed link",
        re.compile(
            r"[?&](?:(?:[a-z0-9]{1,16}-){0,3}signature|sig)=([A-Za-z0-9%/+=_.-]{16,512})",
            re.I | re.A,
        ),
    ),
    (
        "webhook URL",
        re.compile(
            r"https://(?:[A-Za-z0-9-]{1,63}\.){0,3}(?:hooks|webhooks?)\.[A-Za-z0-9.-]{1,200}"
            r"/(?:[A-Za-z0-9._~@-]{1,64}/){0,4}"
            + _WEBHOOK_TOKEN
            + r"|https://[A-Za-z0-9.-]{1,253}/(?:[A-Za-z0-9._~-]{1,64}/){0,4}(?:webhooks?|hooks)"
            r"/(?:[A-Za-z0-9._~@-]{1,64}/){0,4}" + _WEBHOOK_TOKEN,
            re.I | re.A,
        ),
    ),
    (
        "capability URL",
        re.compile(
            r"[?&](?:access_token|private_token|token|api_key|apikey|key|auth)"
            r"=([A-Za-z0-9%_.~-]{20,256})",
            re.I | re.A,
        ),
    ),
]
CREDENTIAL_LABELS = frozenset(label for label, _ in CREDENTIAL_PATTERNS)
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    *PROVIDER_KEY_PATTERNS,
    (
        "loom secret assignment",
        # The name must end at the `:` or `=` (a path such as
        # `..._TOKEN_FILE=/run/secrets/x1` has a credential's alphabet). The lookahead
        # drops LOOM_CLIENT_KEY_SECRET (a secret store id) and LOOM_SESSION_BRIEF_KEY
        # (a memory key). A webhook secret's NAME may hold lower-case letters
        # (webhook_secret_ref_ok).
        re.compile(
            r"""(?x)
            \b(?!(?:LOOM_CLIENT_KEY_SECRET|LOOM_SESSION_BRIEF_KEY)\b)
            (?:LOOM_[A-Z0-9_]*(?:PASSWORD|SECRET|TOKEN|KEY)(?:_PREVIOUS)?
              |LOOM_WEBHOOK_SECRET_[A-Za-z0-9_]+
              |OPENAI_API_KEY|ANTHROPIC_API_KEY)
            \s*[:=]\s*["']?([^\s"'#,}]{8,})
            """
        ),
    ),
    *CREDENTIAL_PATTERNS,
]

# What a file's lowercased text must hold for each pattern to match in it: a file is
# read line by line only for the patterns it can match, since most files hold the text of
# none. `test_no_secrets_guard.py` and `test_secret_vectors.py` read every case with
# these needles and with an empty one for every pattern, and expect the same findings.
_NEEDLES: dict[str, tuple[str, ...]] = {
    "OpenAI API key": ("sk-",),
    "Anthropic API key": ("sk-ant-",),
    "Langfuse secret key": ("sk-lf-",),
    "Langfuse public key": ("pk-lf-",),
    "AWS access key id": ("akia",),
    "GitHub personal access token": ("ghp_", "github_pat_"),
    "GitHub installation token": ("ghs_",),
    "chat token": ("xox", "xapp-"),
    "Linear API key": ("lin_api_",),
    "private key block": ("-----begin ",),
    "loom secret assignment": ("loom_", "openai_api_key", "anthropic_api_key"),
    "credentialed URL": (":/", ":\\/"),
    "client password argument": (*PASSWORD_CLIENTS, "passw", "_pwd"),
    "signed link": ("sig=", "signature="),
    "webhook URL": ("hook",),
    "capability URL": ("token=", "key=", "auth="),
}

# Binary-ish and vendored paths where a match is noise.
_SKIP_SUFFIX = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".pdf",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".zip",
    ".gz",
    ".tar",
    ".whl",
    ".so",
    ".bin",
    ".lock",
}
_SKIP_PARTS = {".git", "node_modules", ".venv", "dist", "build", "__pycache__"}
# This file necessarily contains the patterns it looks for.
_SKIP_FILES = {Path(__file__).resolve().relative_to(ROOT).as_posix()}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    label: str
    value: str

    def __str__(self) -> str:
        """Location and rule only: a short password's first and last characters are most
        of it."""
        return f"{self.path}:{self.line}: {self.label}"

    def annotation(self) -> str:
        """Report location and rule without copying any part of the matched value."""

        def property_value(value: str) -> str:
            for character, escaped in [
                ("%", "%25"),
                ("\r", "%0D"),
                ("\n", "%0A"),
                (":", "%3A"),
                (",", "%2C"),
            ]:
                value = value.replace(character, escaped)
            return value

        return (
            f"::error file={property_value(self.path)},line={self.line},"
            f"title={property_value(self.label)}::Possible credential."
        )


def _tracked_files(include_untracked: bool) -> list[str]:
    cmd = ["git", "ls-files", "-z"]
    if include_untracked:
        cmd = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=True)
    return [p for p in out.stdout.split("\0") if p]


def _scan(path: str) -> list[Finding]:
    p = ROOT / path
    if path in _SKIP_FILES or p.suffix.lower() in _SKIP_SUFFIX:
        return []
    if set(Path(path).parts) & _SKIP_PARTS:
        return []
    try:
        text = p.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return []
    lowered = text.lower()
    patterns = [
        (label, pattern)
        for label, pattern in SECRET_PATTERNS
        if any(needle in lowered for needle in _NEEDLES[label])
    ]
    hits: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pattern in patterns:
            for m in pattern.finditer(line):
                value = next(group for group in m.groups() if group)
                # Provider-prefixed patterns are self-validating (they encode
                # their own length and alphabet); the generic assignment pattern
                # and the URL and command-line credentials are not, so they have to
                # clear a shape gate.
                if label == "loom secret assignment" and not _looks_like_a_credential(value):
                    continue
                if label in CREDENTIAL_LABELS and not _looks_like_a_password(value):
                    continue
                if label != "private key block" and _OBVIOUSLY_FAKE.search(value):
                    continue
                # Random key bodies carry digits; `sk-some-long-kebab-name` is
                # an identifier.
                if value.startswith("sk-") and not any(c.isdigit() for c in value):
                    continue
                # A BEGIN marker truncated with an ellipsis is documentation
                # showing the SHAPE of a key, not a key. A real one is followed
                # by base64, not by "...".
                if label == "private key block" and "..." in line:
                    continue
                # A provider key assigned to a secret variable is one finding.
                if any(h.line == lineno and h.value == value for h in hits):
                    continue
                hits.append(Finding(path, lineno, label, value))
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--all",
        action="store_true",
        help="Also scan untracked files (useful as a local pre-commit check).",
    )
    args = ap.parse_args(argv)

    # A tracked env file is a finding on its own, whatever is inside it.
    env_like = re.compile(r"(^|/)\.env($|\.)")
    tracked = _tracked_files(args.all)
    bad_paths = [p for p in tracked if env_like.search(p) and not p.endswith(".example")]

    findings = [hit for path in tracked for hit in _scan(path)]

    if not findings and not bad_paths:
        print(f"no secrets found in {len(tracked)} files")
        return 0

    for p in bad_paths:
        print(f"{p}: an env file is tracked — untrack it and add it to .gitignore")
    for finding in findings:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(finding.annotation())
        print(finding)
    print(
        f"\n{len(findings) + len(bad_paths)} finding(s). If one is a false positive, "
        "make the value obviously fake (a `test-`/`example-` prefix) rather than "
        "widening the pattern.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
