"""Worker route provisioning consumes deployment-owned file references only."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from cryptography.x509.oid import NameOID
from pydantic import ValidationError

from server.core import pg
from server.knowledge.app.mcp_worker_route_config import load_worker_routes
from server.knowledge.app.mcp_worker_routes import ProfileFields, open_worker_routes
from server.knowledge.app.mcp_worker_runtime import current_directory, source_worker_runtime
from server.settings import Settings

_ROUTE = {
    "worker_id": "d59962ea-a918-497a-a284-984c5ddc7dfd",
    "origin": "https://worker.example",
    "issuer": "loom",
    "trust_ca_file": "trust.pem",
    "client_certificate_file": "trust.pem",
    "client_key_file": "client.pem",
    "grant_key_file": "grant.pem",
    "profiles": {"org": [{"digest": "f" * 64, "modes": ["live"]}]},
}


def _write_private_key(path, key) -> None:
    path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))


def _provision(tmp_path, grant: Ed25519PrivateKey, route: dict) -> None:
    client = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(client.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(client, algorithm=None)
    )
    (tmp_path / "trust.pem").write_bytes(cert.public_bytes(Encoding.PEM))
    _write_private_key(tmp_path / "client.pem", client)
    _write_private_key(tmp_path / "grant.pem", grant)
    (tmp_path / "routes.json").write_text(json.dumps({"version": 1, "workers": [route]}))


@pytest.mark.asyncio
@pytest.mark.parametrize("pg_authority", [True, False])
async def test_provision_operator_pins_trust_and_loads_only_loom_keys(
    tmp_path, monkeypatch, pg_authority
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: pg_authority)
    grant = Ed25519PrivateKey.generate()
    _provision(tmp_path, grant, _ROUTE)
    path = tmp_path / "routes.json"
    (route,) = load_worker_routes(path)
    assert route.enrollment_verifier is None
    assert route.tls.cert_store_stats()["x509_ca"] == 1
    assert route.grant_key.public_key().public_bytes_raw() == grant.public_key().public_bytes_raw()
    async with open_worker_routes((route,)) as routes:
        assert routes.permits(route.worker_id, "org", "f" * 64, "live", False)
    assert current_directory() is None
    monkeypatch.setenv("LOOM_KNOWLEDGE_SOURCE_WORKER_ROUTES_FILE", str(path))
    async with source_worker_runtime(Settings().knowledge_source_worker_routes_file):
        directory = current_directory()
        if pg_authority:
            assert directory is not None
            assert directory.worker(route.worker_id) is not None
        else:
            assert directory is None
    assert current_directory() is None


def test_an_enrollment_verifier_is_the_workers_own_public_key(tmp_path) -> None:
    verifier = Ed25519PrivateKey.generate()
    (tmp_path / "verifier.pem").write_bytes(
        verifier.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    grant = Ed25519PrivateKey.generate()
    _provision(tmp_path, grant, {**_ROUTE, "enrollment_verifier_file": "verifier.pem"})
    (route,) = load_worker_routes(tmp_path / "routes.json")
    assert route.enrollment_verifier is not None
    assert route.enrollment_verifier.public_bytes_raw() == verifier.public_key().public_bytes_raw()
    # A private key file or another key type is no verifier, and Loom's own grant key
    # cannot verify statements.
    (tmp_path / "loom.pem").write_bytes(
        grant.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    (tmp_path / "ec.pem").write_bytes(
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    for file in ("grant.pem", "loom.pem", "ec.pem"):
        _provision(tmp_path, grant, {**_ROUTE, "enrollment_verifier_file": file})
        with pytest.raises(ValueError, match="^invalid source worker route configuration in "):
            load_worker_routes(tmp_path / "routes.json")


def _person_route(tmp_path, **changes) -> dict:
    verifier = Ed25519PrivateKey.generate()
    (tmp_path / "verifier.pem").write_bytes(
        verifier.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    profiles = [
        {"digest": "f" * 64, "modes": ["live"], "person_authorization": True},
        {"digest": "e" * 64, "modes": ["live"]},
    ]
    route = {**_ROUTE, "enrollment_verifier_file": "verifier.pem", "profiles": {"org": profiles}}
    return route | changes


@pytest.mark.asyncio
async def test_a_profile_entry_may_allow_a_persons_authorization(tmp_path) -> None:
    _provision(tmp_path, Ed25519PrivateKey.generate(), _person_route(tmp_path))
    (route,) = load_worker_routes(tmp_path / "routes.json")
    # Off unless the entry says so, and carried to the profile the handlers read.
    assert [profile.person_authorization for profile in route.profiles] == [True, False]
    async with open_worker_routes((route,)) as routes:
        allowed = routes.profile(route.worker_id, "org", "f" * 64)
        other = routes.profile(route.worker_id, "org", "e" * 64)
    assert allowed is not None and allowed.person_authorization
    assert other is not None and not other.person_authorization
    # The key is a boolean: a string is refused, as every other value of the file is.
    wrong = _person_route(tmp_path)
    wrong["profiles"]["org"][0]["person_authorization"] = "yes"
    _provision(tmp_path, Ed25519PrivateKey.generate(), wrong)
    with pytest.raises(ValueError, match=r"profiles\.\[org\]\.0\.person_authorization"):
        load_worker_routes(tmp_path / "routes.json")


@pytest.mark.parametrize(
    "wrong",
    [
        {"keep": []},
        {"keep": ["id"] * 501},
        {"keep": ["id"], "redact": ["id: mask"] * 501},
        {"keep": ["x" * 1101]},
        {"keep": "id"},
        {"keep": ["id"], "hash": ["id"]},
        {"keep": ["id"], "contact.email_cnry-7d1f": "domain"},
        {"redact": ["id: mask"]},
    ],
)
def test_a_profile_entry_may_state_its_field_profile(tmp_path, wrong) -> None:
    """Fails when a stated field profile out of its bounds loads, or when the startup
    error names a key beside `keep` and `redact`: it may be a path of the upstream
    record, pasted with a token in it."""
    route = json.loads(json.dumps(_ROUTE))
    stated = {"keep": ["contact.email", "id"], "redact": ["contact.email: domain"]}
    route["profiles"]["org"] = [
        {"digest": "f" * 64, "modes": ["live"], "fields": stated},
        {"digest": "e" * 64, "modes": ["live"]},
    ]
    _provision(tmp_path, Ed25519PrivateKey.generate(), route)
    (loaded,) = load_worker_routes(tmp_path / "routes.json")
    assert [profile.fields for profile in loaded.profiles] == [
        ProfileFields(("contact.email", "id"), ("contact.email: domain",)),
        None,
    ]
    route["profiles"]["org"][0]["fields"] = wrong
    _provision(tmp_path, Ed25519PrivateKey.generate(), route)
    with pytest.raises(ValueError, match=r"profiles\.\[org\]\.0\.fields") as refused:
        load_worker_routes(tmp_path / "routes.json")
    # The location stops at the object, as the worker names a key there.
    location = str(refused.value).rsplit(" at ", 1)[1]
    assert location in {f"workers.0.profiles.[org].0.fields{k}" for k in ("", ".keep", ".redact")}
    assert "cnry-7d1f" not in str(refused.value)


def test_person_authorization_without_an_enrollment_verifier_is_refused(tmp_path) -> None:
    # The account a person authorizes is linked through the worker's enrollment.
    route = _person_route(tmp_path)
    del route["enrollment_verifier_file"]
    _provision(tmp_path, Ed25519PrivateKey.generate(), route)
    with pytest.raises(ValueError, match="^invalid source worker route configuration in ") as e:
        load_worker_routes(tmp_path / "routes.json")
    assert "workers.0" in str(e.value)
    # The same worker without the key loads.
    for profile in route["profiles"]["org"]:
        profile.pop("person_authorization", None)
    _provision(tmp_path, Ed25519PrivateKey.generate(), route)
    assert len(load_worker_routes(tmp_path / "routes.json")) == 1


@pytest.mark.asyncio
async def test_runtime_without_configuration_leaves_directory_disabled() -> None:
    async with source_worker_runtime(""):
        assert current_directory() is None


def test_route_file_rejects_inline_upstream_credentials_without_echo(tmp_path) -> None:
    path = tmp_path / "routes.json"
    secret = "not-a-real-token"
    path.write_text(json.dumps({"version": 1, "workers": [{**_ROUTE, "upstream_bearer": secret}]}))
    with pytest.raises(ValueError, match="^invalid source worker route configuration") as error:
        load_worker_routes(path)
    message = str(error.value)
    assert str(path) in message
    assert "workers.0.upstream_bearer" in message
    assert secret not in message
    assert error.value.__suppress_context__


def test_route_file_errors_name_the_file_without_values(tmp_path) -> None:
    path = tmp_path / "routes.json"
    secret = "secret-issuer-value-" + "x" * 300
    path.write_text(json.dumps({"version": 1, "workers": [{**_ROUTE, "issuer": secret}]}))
    with pytest.raises(ValueError) as error:
        load_worker_routes(path)
    message = str(error.value)
    assert str(path) in message and "workers.0.issuer" in message
    assert secret[:20] not in message
    with pytest.raises(ValueError, match="^invalid source worker route configuration in ") as error:
        load_worker_routes(tmp_path / "missing.json")
    assert str(tmp_path / "missing.json") in str(error.value)


@pytest.mark.parametrize(
    "profiles",
    [
        {"org": [{"digest": "F" * 64, "modes": ["live"]}]},
        {"org": [{"digest": "f" * 64, "modes": []}]},
        {"org": [{"digest": "f" * 64, "modes": ["write"]}]},
        {"o" * 256: [{"digest": "f" * 64, "modes": ["live"]}]},
    ],
)
def test_route_file_refuses_profiles_of_the_wrong_shape(tmp_path, profiles) -> None:
    # The profile dataclass trusts the file model for these shapes.
    path = tmp_path / "routes.json"
    path.write_text(json.dumps({"version": 1, "workers": [{**_ROUTE, "profiles": profiles}]}))
    with pytest.raises(ValueError, match="^invalid source worker route configuration") as error:
        load_worker_routes(path)
    assert "workers.0.profiles.[org]" in str(error.value)
    assert "o" * 256 not in str(error.value)  # an org key is a value, never echoed


@pytest.mark.parametrize(
    ("field", "configured", "above_limit"),
    [
        ("knowledge_source_worker_frame_timeout_s", 0.25, 1.01),
        ("knowledge_source_worker_live_timeout_s", 4.0, 8.01),
        ("knowledge_source_worker_publication_timeout_s", 1.0, 2.01),
    ],
)
def test_worker_limits_accept_lower_values_and_reject_out_of_range_values(
    monkeypatch, field: str, configured: float, above_limit: float
) -> None:
    env = f"LOOM_{field.upper()}"
    monkeypatch.setenv(env, str(configured))
    assert getattr(Settings(), field) == configured
    for invalid in (0, above_limit):
        monkeypatch.setenv(env, str(invalid))
        with pytest.raises(ValidationError) as error:
            Settings()
        assert [item["loc"] for item in error.value.errors()] == [(field,)]


@pytest.mark.asyncio
async def test_a_routes_file_without_postgres_is_named_once(monkeypatch, caplog) -> None:
    from server.knowledge.app import mcp_worker_runtime as runtime

    monkeypatch.setattr(runtime.pg, "enabled", lambda: False)
    caplog.set_level("WARNING", logger=runtime.__name__)
    async with runtime.source_worker_runtime("/etc/loom/worker-routes.json"):
        assert runtime.current_directory() is None
    named = [r for r in caplog.records if "LOOM_STORAGE_AUTHORITY" in r.getMessage()]
    assert len(named) == 1 and named[0].name == runtime.__name__
