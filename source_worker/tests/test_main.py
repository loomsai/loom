import asyncio
import json
import logging
import os
import re
import ssl
import sys
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from loom_source_worker.direct_backend import ApprovedProfile, DirectBackend
from loom_source_worker.main import (
    _CONFIG_BYTES,
    StartupError,
    _parse_settings,
    _read_vault_token,
    _read_verifier,
    _server_config,
    _vault_tls,
    main,
    profile_digests,
    profile_fields,
)
from loom_source_worker.mcp_client import MCPSourceConfig
from loom_source_worker.protocol import AccountGrant, ReadBinding
from loom_source_worker.read_service import ReadFailure
from starlette.applications import Starlette


@pytest.fixture
def config():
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
                    "limits": {"max_wire_bytes": 2_000_000},
                },
            }
        ],
    }


@pytest.mark.parametrize(
    ("limits", "vault_mount", "same"),
    [
        ({"max_pages": 8}, None, True),  # a default written out
        ({"timeout_seconds": 30}, None, True),  # 30 and 30.0 parse alike
        ({}, "other-mount", True),  # settings outside the profile are not hashed
        ({"max_pages": 9}, None, False),  # a changed defaulted field
    ],
)
def test_a_profile_digest_covers_parsed_defaults_and_nothing_else(
    config, limits, vault_mount, same
):
    [before] = profile_digests(json.dumps(config).encode())
    config["profiles"][0]["config"]["limits"].update(limits)
    if vault_mount is not None:
        config["vault"]["mount"] = vault_mount
    [after] = profile_digests(json.dumps(config).encode())
    assert (after == before) is same


_SEARCH = {
    "name": "search",
    "argument_name": "q",
    "input_schema": {
        "type": "object",
        "properties": {"q": {"type": "string"}, "cursor": {"type": "string"}},
        "required": ["q"],
    },
    "output_schema": {"type": "object"},
    "items_path": ["results"],
    "cursor_argument": "cursor",
    "next_cursor_path": ["next"],
}


def test_a_profile_without_a_search_mapping_keeps_its_digest(config):
    # The digest a build without the search mapping computes for the fixture profile:
    # records, approvals and accounts are bound to it.
    pinned = "ed99fe89b4a429011cf284f152639e74f929c0c09c18f79a800dbf8c32f2b960"
    assert profile_digests(json.dumps(config).encode()) == [pinned]
    config["profiles"][0]["config"]["search"] = None
    assert profile_digests(json.dumps(config).encode()) == [pinned]


def test_a_search_mapping_changes_the_digest(config):
    [without] = profile_digests(json.dumps(config).encode())
    source = config["profiles"][0]["config"]
    source["search"] = dict(_SEARCH)
    settings = _parse_settings(json.dumps(config).encode())
    assert settings.profiles[0].config.search.items_path == ("results",)
    assert settings.profiles[0].config.search.id_path == ("id",)
    mapped = settings.profiles[0].digest
    source["search"]["title_path"] = None
    [edited] = profile_digests(json.dumps(config).encode())
    assert len({without, mapped, edited}) == 3


@pytest.mark.parametrize(
    "change",
    [
        {"next_cursor_path": None},  # a cursor argument without a cursor path
        {"cursor_argument": None},  # a cursor path without a cursor argument
        {"cursor_argument": "q"},  # the cursor argument is the query argument
        {"cursor_argument": "after"},  # not a property of the input schema
        {
            # The cursor argument is not a string.
            "input_schema": {
                "type": "object",
                "properties": {"q": {"type": "string"}, "cursor": {"type": "integer"}},
                "required": ["q"],
            }
        },
        {"items_path": None},
        {"fixed_arguments": {"cursor": "first"}},  # the cursor argument is fixed
        {"items_path": []},
        {"id_path": []},
        {"title_path": []},
        {"next_cursor_path": []},
        {"argument_name": "query"},  # not a property of the input schema
        {"text_path": ["text"]},  # a field of the read mapping
        {
            # A required input property that nothing fills.
            "input_schema": {
                "type": "object",
                "properties": {"q": {"type": "string"}, "kind": {"type": "string"}},
                "required": ["q", "kind"],
            },
            "cursor_argument": None,
            "next_cursor_path": None,
        },
        {
            # The query argument is not a string.
            "input_schema": {"type": "object", "properties": {"q": {"type": "integer"}}},
            "cursor_argument": None,
            "next_cursor_path": None,
        },
        {
            # A required cursor: the first page sends none.
            "input_schema": {
                "type": "object",
                "properties": {"q": {"type": "string"}, "cursor": {"type": "string"}},
                "required": ["q", "cursor"],
            }
        },
    ],
)
def test_an_invalid_search_mapping_refuses_start_up(config, change):
    source = config["profiles"][0]["config"]
    source["search"] = dict(_SEARCH)
    _parse_settings(json.dumps(config).encode())
    source["search"].update(change)
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(json.dumps(config).encode())


def test_a_printed_profile_digest_is_the_one_the_worker_accepts(config):
    raw = json.dumps(config).encode()
    [digest] = profile_digests(raw)
    assert re.fullmatch(r"[0-9a-f]{64}", digest)

    class Store:
        async def get(self, connection_id):
            # An operator's record, bound to the printed digest: resolving it loads no
            # token record.
            bound = SimpleNamespace(org="tenant", profile_digest=digest)
            return SimpleNamespace(auth="bearer", binding=bound)

    backend = DirectBackend(Store(), _parse_settings(raw).profiles)

    def binding(profile_digest: str) -> ReadBinding:
        return ReadBinding(
            worker_id=uuid4(),
            org="tenant",
            namespace="team",
            source_id=uuid4(),
            selection_generation=1,
            requester="alice",
            connection_id=uuid4(),
            connection_generation=1,
            profile_digest=profile_digest,
            resource_id="urn:fixture:doc",
        )

    reader = asyncio.run(backend.resolve(binding(digest)))
    assert reader.profile.digest == digest  # type: ignore[attr-defined]
    with pytest.raises(ReadFailure, match="denied"):
        asyncio.run(backend.resolve(binding("0" * 64)))
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        profile_digests(b"{}")


def test_resource_profile_and_transport_settings(config):
    settings = _parse_settings(json.dumps(config).encode())
    assert str(settings.worker_id) == config["worker_id"]
    assert settings.vault.origin == "https://vault.example:8200"
    assert settings.vault.timeout_seconds == 3
    assert settings.profiles[0].organizations == ("tenant",)
    with pytest.raises(FrozenInstanceError):
        settings.profiles[0].config.endpoint = "https://other.example/rpc"

    transport = _server_config(Starlette(), settings.read_limits, enrollment=settings.enrollment)
    assert transport.ws == "none"
    assert not transport.access_log
    assert transport.log_config is None
    assert not transport.proxy_headers


def test_watch_sessions_defaults_to_32_and_refuses_257(config):
    assert "watch_sessions" not in config["read_limits"]
    [digest] = profile_digests(json.dumps(config).encode())
    assert _parse_settings(json.dumps(config).encode()).read_limits.watch_sessions == 32
    for accepted in (0, 1, 256):
        config["read_limits"]["watch_sessions"] = accepted
        settings = _parse_settings(json.dumps(config).encode())
        assert settings.read_limits.watch_sessions == accepted
        # The limit is the worker's, not a profile's: no digest moves with it.
        assert profile_digests(json.dumps(config).encode()) == [digest]
    for refused in (257, -1, 1.0, "32", True, None):
        config["read_limits"]["watch_sessions"] = refused
        with pytest.raises(StartupError, match="^invalid worker configuration$"):
            _parse_settings(json.dumps(config).encode())


@pytest.mark.parametrize("limit", ["content", "wire"])
def test_refuses_slot_limits_above_the_worker_byte_budget(config, limit):
    settings = config["read_limits"]
    profile = config["profiles"][0]["config"]
    if limit == "content":
        settings["content_bytes"] = 1024 * 1024
    else:
        profile["limits"]["max_wire_bytes"] = 2 * 1024 * 1024
    _parse_settings(json.dumps(config).encode())
    if limit == "content":
        settings["content_bytes"] += 1
    else:
        profile["limits"]["max_wire_bytes"] += 1
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(json.dumps(config).encode())


def test_mapped_read_profile_is_validated_at_startup(config):
    source = config["profiles"][0]["config"]
    source.update(
        bearer_audience="https://mcp.example/rpc",
        read={
            "name": "read_document",
            "argument_name": "id",
            "input_schema": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
                "required": ["id", "text"],
                "additionalProperties": False,
            },
            "id_path": ["id"],
            "title_path": None,
            "uri_path": None,
        },
    )
    settings = _parse_settings(json.dumps(config).encode())
    assert settings.profiles[0].config.bearer_audience == "https://mcp.example/rpc"
    assert settings.profiles[0].config.read.id_path == ("id",)
    assert len(settings.profiles[0].digest) == 64
    # A read answers one document: it has no cursor and no list of items.
    for name, value in (
        ("argument_nam", "id"),
        ("cursor_argument", "cursor"),
        ("next_cursor_path", ["next"]),
        ("items_path", ["results"]),
    ):
        source["read"][name] = value
        with pytest.raises(StartupError, match="^invalid worker configuration$"):
            _parse_settings(json.dumps(config).encode())
        del source["read"][name]
    source["approved_tools"] = ["read_document"]
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(json.dumps(config).encode())
    del source["approved_tools"]
    source["read"]["text_path"] = None
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(json.dumps(config).encode())


def test_a_read_profile_states_its_fields_and_keeps_its_digest_without_them(config):
    source = config["profiles"][0]["config"]
    source["read"] = {
        "name": "read_document",
        "argument_name": "id",
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "output_schema": {"type": "object"},
    }
    # The digest a build without field profiles computes: approvals are bound to it.
    pinned = "e7b6be5beb4290d7ed90e5b894a0af484cdb23849acd29959e610a0c95a99ee3"
    assert profile_digests(json.dumps(config).encode()) == [pinned]
    assert profile_fields(json.dumps(config).encode()) == [None]
    source["read"]["fields"] = None
    assert profile_digests(json.dumps(config).encode()) == [pinned]
    source["read"].update(
        text_path=[],
        fields={"keep": ["title", "id", "uri", "body"], "redact": {"body": "mask"}},
    )
    assert profile_digests(json.dumps(config).encode()) != [pinned]
    assert profile_fields(json.dumps(config).encode()) == [
        {"keep": ["body", "id", "title", "uri"], "redact": ["body: mask"]}
    ]
    for refused in (
        {"keep": ["id", "uri"]},  # the title is read outside keep
        {"keep": ["id", "title", "uri"], "redact": {"id": "mask"}},
        {"keep": ["id", "title", "uri"], "other": []},
    ):
        source["read"]["fields"] = refused
        with pytest.raises(StartupError, match="^invalid worker configuration$"):
            profile_fields(json.dumps(config).encode())


def test_readme_mapped_read_profile_loads(config):
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    marker = "to read through a `read_document` tool:\n\n```json\n"
    block = readme[readme.index(marker) + len(marker) :].split("```", 1)[0]
    config["profiles"][0]["config"] = json.loads(block)
    settings = _parse_settings(json.dumps(config).encode())
    assert settings.profiles[0].config.read.name == "read_document"


def test_readme_search_profile_and_listing_grant_load(config):
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    marker = "to search through a `search_documents`\ntool:\n\n```json\n"
    block = readme[readme.index(marker) + len(marker) :].split("```", 1)[0]
    config["profiles"][0]["config"] = json.loads(block)
    settings = _parse_settings(json.dumps(config).encode())
    assert settings.profiles[0].config.search.next_cursor_path == ("next_cursor",)
    marker = "source, selection or resource:\n\n```json\n"
    grant = readme[readme.index(marker) + len(marker) :].split("```", 1)[0]
    payload = grant.replace("PROFILE_DIGEST", settings.profiles[0].digest)
    assert AccountGrant.model_validate_json(payload).operation == "search"


@pytest.mark.parametrize("result_format", ["structured", "json_text", "text"])
def test_only_object_result_formats_load(config, result_format):
    config["profiles"][0]["config"]["read"] = {
        "name": "read",
        "argument_name": "id",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "result_format": result_format,
    }
    raw = json.dumps(config).encode()
    if result_format == "text":
        with pytest.raises(StartupError, match="^invalid worker configuration$"):
            _parse_settings(raw)
    else:
        assert _parse_settings(raw).profiles[0].config.read.result_format == result_format


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("transport",), "http"),
        (("worker_id",), "00000000-0000-0000-0000-000000000000"),
        (("issuer",), "issuer\n"),
        (("vault", "origin"), "http://vault.example"),
        (("vault", "origin"), "https://vault.example/path"),
        (("vault", "origin"), "https://vault.example?"),
        (("vault", "origin"), "https://user:password@vault.example"),
        (("vault", "origin"), "https://vault.example:0"),
        (("vault", "origin"), "https://vault.example:65536"),
        (("vault", "mount"), "connections/team"),
        (("vault", "token"), "unrecognized-secret"),
        (("vault", "timeout_seconds"), 11),
        (("vault", "timeout_seconds"), float("nan")),
        (("vault", "custom_ca"), "true"),
        (("read_limits", "concurrent"), "8"),
        (("read_limits", "concurrent_per_org"), 9),
        (("read_limits", "extra"), 1),
        (("profiles",), []),
        (("profiles", 0, "organizations"), ["tenant", "tenant"]),
        (("profiles", 0, "organizations"), []),
        (("profiles", 0, "organizations"), ["tenant-é"]),
        (("profiles", 0, "link_origins"), ["https://docs.example/path"]),
        (("profiles", 0, "link_origins"), ["https://docs.example"] * 2),
        (("profiles", 0, "link_origins"), ["https://user@docs.example"]),
        (("profiles", 0, "config", "endpoint"), "http://mcp.example/rpc"),
        (("profiles", 0, "config", "bearer_audience"), "https://other.example"),
        (("profiles", 0, "config", "approved_resource_ids"), []),
        (("profiles", 0, "config", "approved_tools"), []),
        (("profiles", 0, "config", "limits"), {"max_requests": 257}),
        (("profiles", 0, "config", "data_policy"), {"unknown": 1}),
    ],
)
def test_refuses_invalid_configuration_without_echo(config, path, value):
    target = config
    for field in path[:-1]:
        target = target[field]
    target[path[-1]] = value
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(json.dumps(config).encode())


@pytest.mark.parametrize(
    ("organizations", "link_origins"),
    [
        ((), ()),
        (tuple(f"org-{n}" for n in range(257)), ()),
        (("o" * 256,), ()),
        (("tenant", "tenant"), ()),
        (("tenant",), tuple(f"https://docs{n}.example" for n in range(33))),
        (("tenant",), ("https://docs.example", "https://docs.example")),
        (("tenant",), ("https://docs.example?q=1",)),
        (("tenant",), ("https://docs.example/",)),
    ],
)
def test_approved_profile_refuses_invalid_scope(organizations, link_origins):
    config = MCPSourceConfig("https://mcp.example/rpc")
    with pytest.raises(ValueError, match="^invalid approved "):
        ApprovedProfile(config, organizations, link_origins)


def test_transport_is_required_and_duplicate_profiles_are_refused(config):
    transport = config.pop("transport")
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(json.dumps(config).encode())
    config["transport"] = transport
    config["profiles"].append(config["profiles"][0])
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(json.dumps(config).encode())


def test_a_key_written_twice_refuses_start_up(config):
    """Fails when a configuration that writes a key twice, even with one value, starts."""
    raw = json.dumps(config)
    _parse_settings(raw.encode())
    twice = raw.replace('"mount": ', '"mount": "worker-connections", "mount": ')
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(twice.encode())


@pytest.mark.parametrize(
    "raw", [b'{"vault":{"origin":"a","origin":"b"}}', b"{}\xff", b" " * (_CONFIG_BYTES + 1)]
)
def test_refuses_ambiguous_or_oversize_json(raw):
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(raw)


def test_worker_loads_only_a_single_public_verifier(tmp_path: Path):
    path = tmp_path / "verifier.pem"
    signer = Ed25519PrivateKey.generate()
    public = signer.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    private = signer.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    path.write_bytes(public)
    assert (
        _read_verifier(path).public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo) == public
    )
    for value in (private, public + private, b"x" * 4097):
        path.write_bytes(value)
        with pytest.raises(StartupError, match="^invalid grant verifier file$"):
            _read_verifier(path)
        with pytest.raises(StartupError, match="^invalid Vault CA file$"):
            _vault_tls(path)


def test_custom_vault_roots_preserve_hostname_verification(tmp_path: Path):
    signer = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test CA")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(signer.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(signer, None)
    )
    path = tmp_path / "vault-ca.pem"
    path.write_bytes(certificate.public_bytes(Encoding.PEM))
    context = _vault_tls(path)
    assert context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.cert_store_stats()["x509_ca"] == 1


def test_vault_token_is_read_from_restricted_file_on_each_use(tmp_path: Path):
    mount = tmp_path / "vault-token"
    current = tmp_path / "current"
    rotated = tmp_path / "rotated"
    current.write_bytes(b"test-first\n")
    current.chmod(0o440)
    mount.symlink_to(current)
    assert _read_vault_token(mount).get_secret_value() == "test-first"
    rotated.write_bytes(b"test-rotated")
    rotated.chmod(0o400)
    rotated.replace(current)
    assert _read_vault_token(mount).get_secret_value() == "test-rotated"
    current.chmod(0o444)
    with pytest.raises(OSError, match="^invalid Vault token file$"):
        _read_vault_token(mount)


@pytest.mark.parametrize("raw", [b"", b"test token", b"test\nsecond", b"a" * 8193])
def test_invalid_token_file_does_not_echo_contents(tmp_path: Path, raw: bytes):
    path = tmp_path / "vault-token"
    path.write_bytes(raw)
    path.chmod(0o400)
    with pytest.raises(OSError, match="^invalid Vault token file$"):
        _read_vault_token(path)


def test_the_entry_point_disables_logging_and_the_tls_key_log(monkeypatch):
    # SDK and HTTP diagnostics can carry upstream replies and document content.
    monkeypatch.setattr(sys, "argv", ["loom-source-worker", "unexpected"])
    monkeypatch.setenv("SSLKEYLOGFILE", "/synthetic/keys")
    level, umask = logging.root.manager.disable, os.umask(0)
    os.umask(umask)
    try:
        with pytest.raises(SystemExit, match="^loom-source-worker: no arguments are accepted$"):
            main()
        assert logging.root.manager.disable == sys.maxsize
        assert "SSLKEYLOGFILE" not in os.environ
    finally:
        logging.disable(level)
        os.umask(umask)
