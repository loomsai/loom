"""A profile's authorization block, the two credential files it needs and the chart
inputs that mount them."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from fixture import prepare
from loom_source_worker import main
from loom_source_worker.authorization import AuthorizationService
from loom_source_worker.direct_backend import ApprovedProfile, Authorization
from loom_source_worker.main import (
    StartupError,
    _application,
    _authorization_secrets,
    _parse_settings,
    profile_digests,
)
from loom_source_worker.mcp_client import MCPSourceConfig

# The digest of the fixture profile without a block, computed by a build that has no
# authorization block: records and approvals bound to it stay valid.
_DIGEST_WITHOUT_BLOCK = "81c4d9b046d144acd8719e07a09b99f042aa8c309fc0646da03940303c289d15"
_STATE_KEY = bytes(range(48))
_CLIENT_SECRET = "synthetic-client-secret"


@pytest.fixture
def block() -> dict[str, Any]:
    return {
        "authorization_endpoint": "https://login.example/oauth2/authorize",
        "token_endpoint": "https://login.example/oauth2/token",
        "client_id": "loom-source-worker",
        "scopes": ["documents.read", "offline_access"],
        "redirect_uri": "https://loom.example/source-accounts/callback",
        "client_secret_file": "client-docs",
        "resource_realm": "workspace-7",
    }


@pytest.fixture
def config() -> dict[str, Any]:
    return {
        "transport": "tls_proxy_unix",
        "worker_id": "83d061b4-2542-4db7-adc0-4b81b3280c08",
        "issuer": "deployment-source-grants",
        "vault": {"origin": "https://vault.example:8200", "mount": "worker-connections"},
        "read_limits": {
            "concurrent": 8,
            "concurrent_per_org": 2,
            "timeout_seconds": 20,
            "content_bytes": 100_000,
        },
        "profiles": [
            {
                "organizations": ["tenant"],
                "link_origins": ["https://docs.example"],
                "config": {
                    "endpoint": "https://mcp.example/rpc",
                    "bearer_audience": "https://mcp.example/rpc",
                    "limits": {"max_wire_bytes": 2_000_000},
                },
            }
        ],
    }


@pytest.fixture
def authorized(config: dict[str, Any], block: dict[str, Any]) -> dict[str, Any]:
    config["enrollment"] = True
    config["profiles"][0]["authorization"] = block
    return config


def _raw(config: dict[str, Any]) -> bytes:
    return json.dumps(config).encode()


def _unchained(error: BaseException) -> bool:
    """Whether a traceback of the refusal shows no earlier error, which may name a
    path or a value."""
    return error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)


def _refused(config: dict[str, Any]) -> None:
    with pytest.raises(StartupError, match="^invalid worker configuration$") as raised:
        _parse_settings(_raw(config))
    assert _unchained(raised.value)


def _secret_file(path: Path, value: bytes, mode: int = 0o400) -> None:
    if path.exists():
        path.chmod(0o600)
    path.write_bytes(value)
    path.chmod(mode)


@pytest.fixture
def credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty credentials directory in place of the worker's own."""
    directory = tmp_path / "credentials"
    directory.mkdir()
    monkeypatch.setattr(main, "_STATE_KEY", directory / "state-key")
    return directory


def test_the_block_changes_the_profile_digest(
    config: dict[str, Any], block: dict[str, Any]
) -> None:
    [without] = profile_digests(_raw(config))
    config["enrollment"] = True
    config["profiles"][0]["authorization"] = block
    [with_block] = profile_digests(_raw(config))
    assert with_block != without
    settings = _parse_settings(_raw(config))
    parsed = settings.profiles[0].authorization
    assert parsed is not None
    assert parsed.scopes == ("documents.read", "offline_access")
    assert parsed.client_secret_file == "client-docs"

    # Every field of the block is hashed, and so is each default.
    changes: dict[str, Any] = {
        "authorization_endpoint": "https://login.example/oauth2/authorise",
        "token_endpoint": "https://login.example/oauth2/tokens",
        "client_id": "another-client",
        "scopes": ["offline_access", "documents.read"],
        "redirect_uri": "http://localhost:7777/source-accounts/callback",
        "client_secret_file": "client-other",
        "resource_realm": "workspace-8",
    }
    seen = {without, with_block}
    for name, value in changes.items():
        changed = copy.deepcopy(config)
        changed["profiles"][0]["authorization"][name] = value
        [digest] = profile_digests(_raw(changed))
        assert digest not in seen, name
        seen.add(digest)
    for name in ("scopes", "client_secret_file", "resource_realm"):
        absent = copy.deepcopy(config)
        del absent["profiles"][0]["authorization"][name]
        [digest] = profile_digests(_raw(absent))
        assert digest not in seen, name
        seen.add(digest)
    # A default written out is the same profile.
    minimal = copy.deepcopy(config)
    for name in ("scopes", "client_secret_file", "resource_realm"):
        del minimal["profiles"][0]["authorization"][name]
    [bare] = profile_digests(_raw(minimal))
    minimal["profiles"][0]["authorization"]["scopes"] = []
    assert profile_digests(_raw(minimal)) == [bare]


def test_a_profile_without_the_block_keeps_its_digest(config: dict[str, Any]) -> None:
    assert profile_digests(_raw(config)) == [_DIGEST_WITHOUT_BLOCK]
    # Enrollment is a worker setting, outside the profile.
    config["enrollment"] = True
    assert profile_digests(_raw(config)) == [_DIGEST_WITHOUT_BLOCK]


def test_a_missing_key_file_refuses_the_profile_at_start_up(
    authorized: dict[str, Any],
    credentials: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _parse_settings(_raw(authorized))
    with pytest.raises(StartupError, match="^invalid state key file$") as raised:
        _authorization_secrets(settings)
    assert str(credentials) not in str(raised.value)

    # The whole start-up refuses too, once every other file is in place.
    grant_key = Ed25519PrivateKey.generate()
    verifier = tmp_path / "grant-verifier.pem"
    verifier.write_bytes(
        grant_key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    _secret_file(credentials / "vault-token", b"synthetic-vault-token")
    enrollment_key = Ed25519PrivateKey.generate().private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
    )
    _secret_file(credentials / "enrollment-key.pem", enrollment_key)
    monkeypatch.setattr(main, "_VERIFIER", verifier)
    monkeypatch.setattr(main, "_VAULT_TOKEN", credentials / "vault-token")
    monkeypatch.setattr(main, "_ENROLLMENT_KEY", credentials / "enrollment-key.pem")
    with pytest.raises(StartupError, match="^invalid state key file$"):
        _application(settings)
    _secret_file(credentials / "state-key", _STATE_KEY)
    with pytest.raises(StartupError, match="^invalid client secret file$"):
        _application(settings)
    _secret_file(credentials / "client-docs", _CLIENT_SECRET.encode() + b"\n")
    refreshers: list[Any] = []
    monkeypatch.setattr(
        main.DirectBackend, "refresh_with", lambda _self, refresh: refreshers.append(refresh)
    )
    routes = {route.path for route in _application(settings).routes}  # type: ignore[attr-defined]
    # A worker with a block refreshes the tokens its backend loads.
    assert [refresh.__func__ for refresh in refreshers] == [AuthorizationService.refresh]
    assert routes == {
        "/v1/live",
        "/v1/check-access",
        "/v1/list",
        "/v1/capabilities",
        "/v1/watch",
        "/v1/enroll",
        "/v1/authorize/start",
        "/v1/authorize/finish",
        "/v1/authorize/revoke",
    }


def test_a_short_key_or_a_missing_client_secret_refuses_start_up_without_echo(
    authorized: dict[str, Any], credentials: Path
) -> None:
    settings = _parse_settings(_raw(authorized))
    key, secret = credentials / "state-key", credentials / "client-docs"

    def refused(message: str) -> None:
        with pytest.raises(StartupError, match=f"^{message}$") as raised:
            _authorization_secrets(settings)
        text = f"{raised.value} {raised.value!r}"
        for value in (str(credentials), "client-docs", _CLIENT_SECRET, "state-key"):
            assert value not in text
        assert _unchained(raised.value)

    _secret_file(secret, _CLIENT_SECRET.encode())
    for value, mode in (
        (b"k" * 31, 0o400),  # short
        (b"k" * 4097, 0o400),  # long
        (_STATE_KEY, 0o444),  # readable by everyone
        (_STATE_KEY, 0o600),  # writable
    ):
        _secret_file(key, value, mode)
        refused("invalid state key file")
    key.chmod(0o600)
    key.unlink()
    key.mkdir()
    refused("invalid state key file")
    key.rmdir()

    _secret_file(key, _STATE_KEY)
    secret.chmod(0o600)
    secret.unlink()
    refused("invalid client secret file")
    for value, mode in (
        (b"two words", 0o400),
        (b"\xff", 0o400),
        (b"s" * 8193, 0o400),
        (b"\n", 0o400),
        (_CLIENT_SECRET.encode(), 0o644),
    ):
        _secret_file(secret, value, mode)
        refused("invalid client secret file")

    # Exactly 32 bytes of key and a secret with one trailing newline are read as they are.
    _secret_file(key, b"k" * 32, 0o440)
    _secret_file(secret, _CLIENT_SECRET.encode() + b"\n", 0o440)
    secrets = _authorization_secrets(settings)
    assert secrets is not None
    assert secrets.state_key == b"k" * 32
    assert secrets.client_secrets["client-docs"].get_secret_value() == _CLIENT_SECRET
    shown = f"{secrets!r} {secrets.client_secrets!r}"
    assert _CLIENT_SECRET not in shown and "kkkk" not in shown
    with pytest.raises(TypeError):
        secrets.client_secrets["client-other"] = secrets.client_secrets["client-docs"]  # type: ignore[index]


def test_a_configuration_without_a_block_reads_no_new_file(
    config: dict[str, Any], credentials: Path
) -> None:
    # The directory is empty: a read of either file would refuse.
    assert _authorization_secrets(_parse_settings(_raw(config))) is None
    assert list(credentials.iterdir()) == []


def test_two_profiles_may_name_one_client_secret_and_a_public_client_names_none(
    authorized: dict[str, Any], credentials: Path
) -> None:
    second = copy.deepcopy(authorized["profiles"][0])
    second["organizations"] = ["other-tenant"]
    public = copy.deepcopy(authorized["profiles"][0])
    public["organizations"] = ["third-tenant"]
    del public["authorization"]["client_secret_file"]
    authorized["profiles"] += [second, public]
    _secret_file(credentials / "state-key", _STATE_KEY)
    _secret_file(credentials / "client-docs", _CLIENT_SECRET.encode())
    secrets = _authorization_secrets(_parse_settings(_raw(authorized)))
    assert secrets is not None
    assert list(secrets.client_secrets) == ["client-docs"]


@pytest.mark.parametrize("field", ["authorization_endpoint", "token_endpoint"])
@pytest.mark.parametrize(
    "value",
    [
        "http://login.example/oauth2/token",
        "https://login.example/oauth2/token?tenant=one",
        "https://user:password@login.example/oauth2/token",
        "https://user@login.example/oauth2/token",
        "https://login.example/oauth2/../token",
        "https://login.example/./token",
        "https://login.example/oauth2/token#fragment",
        "https://login.example/oauth2/to%6ben",
        "https://login.example/oauth2\\token",
        "https://login.example/oauth2/ token",
        "https://login.example:0/oauth2/token",
        "https:///oauth2/token",
        "https://login.example/" + "a" * 2048,
        "login.example/oauth2/token",
        "",
        7,
        None,
    ],
)
def test_an_endpoint_outside_the_policy_is_refused(
    authorized: dict[str, Any], field: str, value: Any
) -> None:
    _parse_settings(_raw(authorized))
    authorized["profiles"][0]["authorization"][field] = value
    _refused(authorized)
    del authorized["profiles"][0]["authorization"][field]
    _refused(authorized)


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ("https://loom.example/source-accounts/callback", True),
        ("https://loom.example:8443/callback", True),
        ("http://localhost/callback", True),
        ("http://localhost:7777/callback", True),
        ("http://127.0.0.1:7777/callback", True),
        ("http://[::1]:7777/callback", True),
        ("http://[::1]/callback", True),
        ("http://loom.example/callback", False),
        ("http://localhost.example/callback", False),
        ("http://LOCALHOST:7777/callback", False),
        ("http://127.0.0.2:7777/callback", False),
        ("http://127.1:7777/callback", False),
        ("http://[::ffff:127.0.0.1]:7777/callback", False),
        ("http://localhost:/callback", False),
        ("http://localhost:0/callback", False),
        ("http://user@localhost:7777/callback", False),
        ("http://localhost:7777/callback?next=1", False),
        ("http://localhost:7777/../callback", False),
        ("https://loom.example/callback#done", False),
        ("ftp://localhost/callback", False),
        ("loom://callback", False),
    ],
)
def test_a_redirect_address_is_https_or_loopback_http(
    authorized: dict[str, Any], value: str, accepted: bool
) -> None:
    authorized["profiles"][0]["authorization"]["redirect_uri"] = value
    if accepted:
        parsed = _parse_settings(_raw(authorized)).profiles[0].authorization
        assert parsed is not None and parsed.redirect_uri == value
    else:
        _refused(authorized)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client_id", ""),
        ("client_id", "two words"),
        ("client_id", "c" * 256),
        ("client_id", "clé"),
        ("client_id", None),
        ("scopes", ["documents.read", "documents.read"]),
        ("scopes", [f"scope-{n}" for n in range(33)]),
        ("scopes", [""]),
        ("scopes", ["two words"]),
        ("scopes", ['quoted"scope']),
        ("scopes", ["back\\slash"]),
        ("scopes", ["s" * 256]),
        # One character over what a token record's scope holds.
        ("scopes", [*(str(n) * 255 for n in range(7)), "a" * 128, "b" * 128]),
        ("scopes", "documents.read"),
        ("scopes", None),
        ("client_secret_file", "docs"),
        ("client_secret_file", "client-"),
        ("client_secret_file", "client-Docs"),
        ("client_secret_file", "client-docs/../vault-token"),
        ("client_secret_file", "/run/loom-source-worker/credentials/client-docs"),
        ("client_secret_file", "client-" + "a" * 56),
        ("client_secret_file", "client-docs\n"),
        ("client_secret_file", ""),
        ("resource_realm", ""),
        ("resource_realm", "two words"),
        ("resource_realm", "r" * 256),
        ("resource_realm", 7),
    ],
)
def test_an_invalid_block_field_is_refused_without_echo(
    authorized: dict[str, Any], field: str, value: Any
) -> None:
    authorized["profiles"][0]["authorization"][field] = value
    _refused(authorized)


def test_the_bounds_of_a_block_field_are_accepted(authorized: dict[str, Any]) -> None:
    block = authorized["profiles"][0]["authorization"]
    block.update(
        client_id="c" * 255,
        scopes=[f"scope-{n}" for n in range(32)],
        client_secret_file="client-" + "a" * 55,
        resource_realm="r" * 255,
    )
    parsed = _parse_settings(_raw(authorized)).profiles[0].authorization
    assert parsed is not None and len(parsed.scopes) == 32
    # Joined by one space, as a token reply names them: 2,048 characters.
    block["scopes"] = [*(str(n) * 255 for n in range(7)), "a" * 128, "b" * 127]
    parsed = _parse_settings(_raw(authorized)).profiles[0].authorization
    assert parsed is not None and len(" ".join(parsed.scopes)) == 2048
    block["scopes"] = []
    parsed = _parse_settings(_raw(authorized)).profiles[0].authorization
    assert parsed is not None and parsed.scopes == ()


def test_a_block_without_a_bearer_audience_is_refused(authorized: dict[str, Any]) -> None:
    _parse_settings(_raw(authorized))
    del authorized["profiles"][0]["config"]["bearer_audience"]
    _refused(authorized)
    with pytest.raises(ValueError, match="^an authorization block needs a bearer audience$"):
        ApprovedProfile(
            MCPSourceConfig("https://mcp.example/rpc"),
            ("tenant",),
            authorization=Authorization(
                authorization_endpoint="https://login.example/authorize",
                token_endpoint="https://login.example/token",
                client_id="client",
                redirect_uri="https://loom.example/callback",
            ),
        )


def test_a_block_without_enrollment_is_refused(authorized: dict[str, Any]) -> None:
    _parse_settings(_raw(authorized))
    authorized["enrollment"] = False
    _refused(authorized)
    del authorized["enrollment"]
    _refused(authorized)
    # One profile with a block is enough, whatever the others hold.
    plain = copy.deepcopy(authorized["profiles"][0])
    del plain["authorization"]
    plain["organizations"] = ["other-tenant"]
    authorized["profiles"].insert(0, plain)
    _refused(authorized)
    authorized["enrollment"] = True
    assert len(_parse_settings(_raw(authorized)).profiles) == 2


def test_an_unknown_key_in_the_block_is_refused(authorized: dict[str, Any]) -> None:
    block = authorized["profiles"][0]["authorization"]
    for name, value in (
        ("audience", "https://mcp.example/rpc"),
        ("client_secret", _CLIENT_SECRET),
        ("state_key_file", "/run/loom-source-worker/credentials/state-key"),
        ("scope", "documents.read"),
    ):
        block[name] = value
        _refused(authorized)
        del block[name]
    _parse_settings(_raw(authorized))
    # A block is an object: an explicit null is not "no block".
    for value in (None, [], "block", True):
        authorized["profiles"][0]["authorization"] = value
        _refused(authorized)


def test_the_key_id_is_the_first_sixteen_hex_characters_of_the_keys_sha256(
    authorized: dict[str, Any], credentials: Path
) -> None:
    _secret_file(credentials / "state-key", _STATE_KEY)
    _secret_file(credentials / "client-docs", _CLIENT_SECRET.encode())
    secrets = _authorization_secrets(_parse_settings(_raw(authorized)))
    assert secrets is not None
    assert secrets.state_key == _STATE_KEY
    assert secrets.key_id == hashlib.sha256(_STATE_KEY).hexdigest()[:16]
    assert secrets.key_id == "4dbdc2b2b62cb007"
    # A key that ends in a newline keeps it: the bytes are used as they are.
    _secret_file(credentials / "state-key", _STATE_KEY + b"\n")
    other = _authorization_secrets(_parse_settings(_raw(authorized)))
    assert other is not None
    assert other.state_key == _STATE_KEY + b"\n" and other.key_id != secrets.key_id


def _chart_values() -> dict[str, Any]:
    """`chart/examples/qualification-values.yaml` as an object: the worker has no YAML
    dependency."""
    digest = "0" * 64
    return {
        "enabled": True,
        "images": {
            "worker": f"registry.example/loom/source-worker@sha256:{digest}",
            "proxy": "nginx:1.30.8-alpine@sha256:"
            "6437a63b5c529f0e06162b3f593c0154cff6fa2ea0f94fd7c27928cb399e022d",
        },
        "inputs": {
            "workerConfigMap": "source-worker-config-v1",
            "vaultTokenSecret": "source-worker-vault-token",
            "proxyTlsSecret": "source-worker-proxy-tls-v1",
        },
        "network": {
            "callers": [
                {
                    "namespace": "issuer-test",
                    "matchLabels": {"app.kubernetes.io/name": "approved-issuer"},
                }
            ],
            "dns": {
                "nameservers": ["192.0.2.53"],
                "pods": [{"namespace": "kube-system", "matchLabels": {"k8s-app": "kube-dns"}}],
            },
            "httpsPods": [
                {
                    "namespace": "credentials-test",
                    "matchLabels": {"app.kubernetes.io/name": "test-vault"},
                    "port": 8200,
                }
            ],
            "httpsCidrs": [{"cidr": "192.0.2.44/32", "port": 443}],
        },
    }


def test_chart_values_with_authorization_validate_against_the_schema() -> None:
    chart = Path(__file__).parents[1] / "chart"
    schema = json.loads((chart / "values.schema.json").read_text())
    validator = jsonschema.Draft7Validator(schema)
    values = _chart_values()
    # The object above is the example the chart ships, value for value.
    example = (chart / "examples" / "qualification-values.yaml").read_text()
    for text in (
        values["images"]["worker"],
        values["images"]["proxy"],
        *values["inputs"].values(),
        "192.0.2.53",
        "192.0.2.44/32",
    ):
        assert text in example
    validator.validate(values)

    values["inputs"].update(
        enrollmentKeySecret="source-worker-enrollment-key",
        stateKeySecret="source-worker-state-key",
        clientSecrets=[
            {"secret": "source-worker-clients", "key": "client-docs"},
            {"secret": "source-worker-clients", "key": "client-" + "a" * 55},
        ],
    )
    validator.validate(values)

    def refused(change: dict[str, Any]) -> None:
        changed = copy.deepcopy(values)
        changed["inputs"].update(change)
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(changed)

    refused({"stateKeyFile": "state-key"})
    refused({"stateKeySecret": "Not_A_Name"})
    refused({"stateKeySecret": {"secret": "source-worker-state-key"}})
    refused({"clientSecrets": [{"secret": "source-worker-clients", "key": "docs"}]})
    refused({"clientSecrets": [{"secret": "source-worker-clients", "key": "vault-token"}]})
    refused({"clientSecrets": [{"secret": "source-worker-clients", "key": "client-a/../b"}]})
    refused({"clientSecrets": [{"secret": "source-worker-clients", "key": "client-" + "a" * 56}]})
    refused({"clientSecrets": [{"secret": "source-worker-clients"}]})
    refused({"clientSecrets": [{"key": "client-docs"}]})
    refused(
        {"clientSecrets": [{"secret": "source-worker-clients", "key": "client-a", "mode": 420}]}
    )
    refused(
        {
            "clientSecrets": [
                {"secret": "source-worker-clients", "key": f"client-{n}"} for n in range(65)
            ]
        }
    )
    refused({"clientSecrets": "source-worker-clients"})


def test_the_readme_authorization_profile_loads(config: dict[str, Any], credentials: Path) -> None:
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    marker = "a person authorizes their own account through it:\n\n```json\n"
    example = json.loads(readme[readme.index(marker) + len(marker) :].split("```", 1)[0])
    assert example.keys() == {"organizations", "config", "authorization"}
    config["enrollment"] = True
    config["profiles"] = [example]
    settings = _parse_settings(_raw(config))
    parsed = settings.profiles[0].authorization
    assert parsed is not None
    # The example names every field of the block.
    assert example["authorization"].keys() == set(Authorization.__dataclass_fields__)
    assert settings.profiles[0].config.bearer_audience == example["config"]["endpoint"]
    _secret_file(credentials / "state-key", _STATE_KEY)
    assert parsed.client_secret_file is not None
    _secret_file(credentials / parsed.client_secret_file, _CLIENT_SECRET.encode())
    secrets = _authorization_secrets(settings)
    assert secrets is not None and list(secrets.client_secrets) == [parsed.client_secret_file]


def test_the_compose_fixture_writes_a_profile_without_a_block_that_loads(tmp_path: Path) -> None:
    prepare(tmp_path)
    raw = (tmp_path / "source_worker/operator/worker/config/config.json").read_bytes()
    [profile] = json.loads(raw)["profiles"]
    # An absent block is an absent key: a null is refused.
    assert "authorization" not in profile
    bindings = json.loads((tmp_path / "caller/bindings.json").read_text())
    assert profile_digests(raw) == [bindings["profile_digest"]]
