"""The secret guard has to fire on real credentials and stay quiet on fixtures.

A scanner nobody trusts gets disabled, and a scanner that finds nothing is
indistinguishable from one that is broken. So both directions are tested: real
credential shapes must be caught, and the placeholders that legitimately live in
`.env.example`, compose files and help strings must not be.

`test_repo_is_clean` is the one that runs in anger — it scans every tracked file
on every `pytest tests/unit`, so a finding fails the build rather than waiting for a
review to notice.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.gates import check_no_secrets as mod
from scripts.gates.check_no_secrets import _looks_like_a_credential, _scan

ROOT = Path(__file__).resolve().parents[2]


def _findings(tmp_path: Path, name: str, content: str, monkeypatch) -> list:
    """Scan one throwaway file through the real scanner."""
    f = tmp_path / name
    f.write_text(content)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    return _scan(name)


# --- must fire -----------------------------------------------------------------
# Every provider format loom holds.
# Assembled from fragments at runtime rather than written as literals: the
# fixtures ARE credentials by construction, so a literal here is a true positive. Splitting them keeps the
# scanner blind to no file at all, which is better than an exemption it could
# hide behind.
_BODY = "Ab3dEfGh1jKlMn0pQrStUvWx2Yz4Ab6dEfGh8jKl"
_HEX = "7a3b9c1d2e4f5a6b7c8d9e0f1a2b3c4d"
_VALUE = "Xk92mQ7vLp3RtY8w"
# A Slack bot token: team and bot user ids, then 24 letters and digits. A user token
# carries a third id and 32 hex digits.
_SLACK_BOT = "xox" + "b-" + "123456789012-" + "1234567890123-" + _BODY[:24]
_SLACK_USER = "xox" + "p-" + "123456789012-" + "1234567890123-" + "1234567890124-" + _HEX
_LINEAR = "lin_" + "api_" + _BODY
# An app-level chat token: an app id, a team id, then 64 hex digits.
_CHAT_APP = "xa" + "pp-" + "1-" + "A0B1C2D3E4F-" + "2345678901234-" + _HEX * 2
# A password with a digit and a letter, as a URL or a command line carries one.
_PASSWORD = "Zq8wV3nT5kLm"


def _line(var: str, *parts: str) -> str:
    return var + "=" + "".join(parts)


CAUGHT = [
    ("openai.txt", _line("OPENAI_API_KEY", "sk-", "proj-", _BODY)),
    ("anthropic.txt", _line("ANTHROPIC_API_KEY", "sk-", "ant-api03-", _BODY[:28])),
    ("lf.txt", _line("LOOM_LANGFUSE_ADMIN_TOKEN", "pk-", "lf-", _HEX)),
    ("chpw.txt", _line("LOOM_CH_PASSWORD", _VALUE)),
    ("jwt.txt", _line("LOOM_JWT_SECRET", "9f2b7c4e1a8d6503", "bE7fA1c9D2e4F6a8")),
    ("aws.txt", "aws_access_key_id = " + "AKIA" + "IOSFODNN7ABCDEFG"),
    ("key.pem.txt", "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBg\n"),
    ("slack_bot.txt", _line("SLACK_BOT_TOKEN", _SLACK_BOT)),
    ("slack_user.txt", '{"token": "' + _SLACK_USER + '"}'),
    ("linear.txt", "linear api key " + _LINEAR),
    # Assignments to the other secret settings, whose values carry no provider prefix.
    ("scim.txt", _line("LOOM_SCIM_TOKEN", _VALUE)),
    ("oidc.yaml", "LOOM_OIDC_CLIENT_SECRET: " + _VALUE),
    ("jwt_previous.txt", _line("LOOM_JWT_SECRET_PREVIOUS", _VALUE)),
    ("connect.txt", _line("LOOM_CONNECT_NOTION_CLIENT_SECRET", _VALUE)),
    ("coverage.txt", _line("export LOOM_CODE_COVERAGE_SOURCE_PASSWORD", '"', _VALUE, '"')),
    ("name_key.txt", _line("LOOM_ANALYTICS_EXPORT_NAME_KEY", _VALUE)),
    ("webhook.txt", _line("LOOM_WEBHOOK_SECRET_ACME__CHAT", _VALUE)),
    # A webhook secret's NAME may hold lower-case letters.
    ("webhook_lower.txt", _line("LOOM_WEBHOOK_SECRET_ACME__alerts", _VALUE)),
    # The credentials a URL or a command line carries.
    ("password_arg.sh", "mysql -h db.internal -u app -p" + _PASSWORD + " app"),
    ("cred_url.env", "DATABASE_URL=postgres://app:" + _PASSWORD + "@db.internal/app"),
    ("cred_url_json.txt", '{"dsn": "mysql:\\/\\/svc:' + _PASSWORD + '@db.internal"}'),
    ("chat_app.txt", "token " + _CHAT_APP),
    ("signed_link.md", "<https://files.example/o?X-Store-Signature=" + _HEX + ">"),
    ("webhook.md", "post to https://hooks.chat.example/services/T0/B0/" + _BODY[:24]),
    ("webhook_host.md", "notify https://webhook.ci.example/t/" + _BODY[:20]),
    ("webhook_path.md", "notify https://ci.example/api/webhook/" + _BODY[:20]),
    ("password_only_url.txt", "REDIS_URL=redis://:" + _PASSWORD + "@cache.internal:6379/0"),
    ("capability.md", "https://files.example/d/1?token=" + _BODY[:32]),
]


@pytest.mark.parametrize("name,content", CAUGHT)
def test_real_credential_shapes_are_caught(
    tmp_path: Path, monkeypatch, name: str, content: str
) -> None:
    hits = _findings(tmp_path, name, content, monkeypatch)
    assert hits, f"scanner missed a live-looking credential in {content[:32]!r}"


# --- must stay quiet -----------------------------------------------------------
# Lines of the kinds this repo holds that a naive scanner flags. They are the
# reason it gates on shape.
IGNORED = [
    ("env.example.txt", "LOOM_JWT_SECRET=dev-only-jwt-secret-do-not-use-in-prod"),
    ("ci.txt", "LOOM_JWT_SECRET: ci-only-jwt-secret"),
    ("compose.txt", "OPENAI_API_KEY=${OPENAI_API_KEY}"),
    ("help.txt", "raise SystemExit(\"set LOOM_LANGFUSE_ADMIN_TOKEN='pk-lf-...:sk-lf-...'\")"),
    ("docs.txt", "LOOM_CH_PASSWORD=your-password-here"),
    ("shell.txt", 'LOOM_CH_PASSWORD="${LOOM_CH_PASSWORD:?set it}"'),
    ("keydoc.txt", "# LOOM_JWT_SECRET may be a PEM RSA key: -----BEGIN PRIVATE KEY-----..."),
    ("example_sk.txt", "ANTHROPIC_API_KEY=sk-ant-example-not-a-real-key-000"),
    ("kebab.txt", "css_class = 'sk-" + "navigation-drawer-collapsed-state'"),
    ("binary.bin", "OPENAI_API_KEY=" + "sk-" + "proj-" + _BODY),
    # Unit-test credentials: a Slack token whose secret part is too short, a Linear key
    # that is not 40 letters and digits.
    ("slack_fixture.txt", "xox" + "b-1111111111-2222222222-abc"),
    ("linear_fixture.txt", 'KEY = "lin_' + 'api_unit-test-key"'),
    # A name that runs on past its secret word holds no secret; the path to a secret
    # file passes the shape gate, so the name is what stops it.
    ("token_file.txt", _line("LOOM_CODE_GIT_PROXY_TOKEN_FILE", "/run/secrets/git-token1")),
    ("key_file.txt", _line("LOOM_CLIENT_KEY_FILE", "/run/secrets/client-key1")),
    ("budget.txt", _line("LOOM_CONTEXT_TOKEN_BUDGET", _VALUE)),
    # Names that end in a secret word but hold a reference: the bot key's secret store
    # id and the session brief's memory key.
    ("key_secret.txt", _line("LOOM_CLIENT_KEY_SECRET", "loom/bots/ci-runner01")),
    ("brief_key.txt", _line("LOOM_SESSION_BRIEF_KEY", "auto/acme/feature-search2")),
    # A deploy-time placeholder holds no digit.
    (
        "placeholder.txt",
        _line("LOOM_DOCUMENT_EXTRACTOR_TOKEN", "__LOOM_DOCUMENT_EXTRACTOR_TOKEN__"),
    ),
    # A URL's or a command line's password must have a password's shape: no word alone,
    # no template, no prompt for one, no fake word and no fixture's short value.
    ("smtp_help.txt", "smtps://user:password@host"),
    ("dsn_template.txt", "postgres://loom:{PG_PASSWORD}@127.0.0.1"),
    ("short_fixture.txt", "https://robot:s3cret@loom.example"),
    ("prompt.sh", "mysql -h db.internal -u app -p"),
    ("env_flag.sh", "mysql -p$MYSQL_PASSWORD"),
    ("fake_env.txt", "DB_PASSWORD=changeme"),
    ("fake_query.md", "https://files.example/d/1?token=example-token-value-0001"),
    # a flag that starts with `-p` after no database client
    ("sort.txt", "sort by -prior.distance, then -pair[0]"),
    # a chat token prefix in prose, and an id-only fixture
    ("prefix.md", "bot tokens start with xoxb- and app tokens with xapp-"),
    ("chat_fixture.txt", "xox" + "b-1234567890-abcdefghij"),
]


@pytest.mark.parametrize("name,content", IGNORED)
def test_placeholders_do_not_fire(tmp_path: Path, monkeypatch, name: str, content: str) -> None:
    hits = _findings(tmp_path, name, content, monkeypatch)
    assert not hits, f"false positive on a known-safe line: {content[:60]!r} -> {hits}"


@pytest.mark.parametrize(
    "content,label",
    [
        (_line("X", "sk-", "ant-api03-", _BODY[:28]), "Anthropic API key"),
        (_line("X", "sk-", "lf-", _HEX), "Langfuse secret key"),
        (_line("X", "sk-", "proj-", _BODY), "OpenAI API key"),
        (_line("X", _SLACK_BOT), "chat token"),
        (_line("X", _SLACK_USER), "chat token"),
        (_line("X", _CHAT_APP), "chat token"),
        ("mysql -u app -p" + _PASSWORD, "client password argument"),
        (_line("LOOM_CH_PASSWORD", _BODY), "loom secret assignment"),
        (_line("X", _LINEAR), "Linear API key"),
        (_line("LOOM_SCIM_TOKEN", _LINEAR), "Linear API key"),
    ],
)
def test_one_key_is_one_finding(tmp_path: Path, monkeypatch, content: str, label: str) -> None:
    hits = _findings(tmp_path, "one.txt", content, monkeypatch)
    assert [h.label for h in hits] == [label]


def test_findings_name_no_part_of_the_value(tmp_path: Path, monkeypatch) -> None:
    secret = "sk-" + "proj-" + _BODY
    (hit,) = _findings(tmp_path, "r.txt", "OPENAI_API_KEY=" + secret, monkeypatch)
    assert str(hit) == "r.txt:1: OpenAI API key"
    (hit,) = _findings(tmp_path, "p.sh", "psql postgres://app:" + _PASSWORD + "@db", monkeypatch)
    assert str(hit) == "p.sh:1: credentialed URL"


def test_each_pattern_names_what_a_file_must_hold_for_it() -> None:
    assert set(mod._NEEDLES) == {label for label, _ in mod.SECRET_PATTERNS}
    assert all(n == n.lower() for needles in mod._NEEDLES.values() for n in needles)


@pytest.mark.parametrize("name,content", CAUGHT + IGNORED)
def test_reading_only_the_patterns_a_file_holds_drops_no_finding(
    tmp_path: Path, monkeypatch, name: str, content: str
) -> None:
    # a file is read only for the patterns whose text it holds (`_NEEDLES`); read for every
    # pattern, each row has the same findings
    found = _findings(tmp_path, name, content, monkeypatch)
    monkeypatch.setattr(mod, "_NEEDLES", dict.fromkeys(mod._NEEDLES, ("",)))
    assert _scan(name) == found


def test_password_gate_requires_a_passwords_shape() -> None:
    assert mod._looks_like_a_password(_PASSWORD)
    assert mod._looks_like_a_password("Qm9Lp2Xr8Tz4%3D")  # a percent-encoded byte
    assert not mod._looks_like_a_password("s3cr%2Ft")  # 7 characters once decoded
    assert not mod._looks_like_a_password("password")  # no digit
    assert not mod._looks_like_a_password("{password1}")  # a template
    assert not mod._looks_like_a_password("pass%s1234")  # a format marker
    assert not mod._looks_like_a_password("xxxx1234")  # a mask
    assert not mod._looks_like_a_password("example-pass-0001")  # a fake word


def test_shape_gate_requires_letters_digits_and_length() -> None:
    assert _looks_like_a_credential("9f2b7c4e1a8d6503bE7fA1c9D2e4F6a8")
    assert not _looks_like_a_credential("short1a")  # too short
    assert not _looks_like_a_credential("all-lowercase-words")  # no digit
    assert not _looks_like_a_credential("1234567890123456")  # no letter
    assert not _looks_like_a_credential("${SOME_VARIABLE_NAME}")  # not the alphabet
    assert not _looks_like_a_credential("ci-only-secret-00000")  # obviously fake


def test_repo_is_clean() -> None:
    """The guard, run in anger, on every tracked file."""
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gates" / "check_no_secrets.py")],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 0, (
        f"a tracked file appears to contain a live credential:\n{r.stdout}\n{r.stderr}"
    )
