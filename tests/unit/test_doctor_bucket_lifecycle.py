"""The doctor's `document_bucket_lifecycle` line: an erased or removed original leaves a
versioned document bucket only when a lifecycle rule expires its noncurrent versions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from server.cli import doctor
from server.core import object_store

PREFIX = "loom/"


def _rule(days: Any = 1, *, status: str = "Enabled", **scope: Any) -> dict[str, Any]:
    return {"Status": status, "NoncurrentVersionExpiration": {"NoncurrentDays": days}, **scope}


@pytest.mark.parametrize(
    ("rules", "days"),
    [
        ([_rule(Filter={})], 1),
        ([_rule(3, Filter={"Prefix": "lo"}), _rule(2, Prefix="")], 2),
        ([_rule(5, Filter={"And": {"Prefix": "loom/"}})], 5),
        ([_rule(Filter={"Prefix": "other/"})], None),
        ([_rule(Filter={"Tag": {"Key": "k", "Value": "v"}})], None),
        ([_rule(Filter={"And": {"Prefix": "loom/", "Tags": []}})], None),
        ([_rule(status="Disabled", Filter={})], None),
        ([_rule(0, Filter={})], None),
        ([_rule(True, Filter={})], None),
        (
            [
                {
                    "Status": "Enabled",
                    "Filter": {},
                    "NoncurrentVersionExpiration": {
                        "NoncurrentDays": 1,
                        "NewerNoncurrentVersions": 3,
                    },
                }
            ],
            None,
        ),
        ([{"Status": "Enabled", "Filter": {}, "Expiration": {"Days": 1}}], None),
    ],
)
def test_a_rule_covers_the_prefix_only_when_it_expires_every_noncurrent_version_there(
    rules: list[dict[str, Any]], days: int | None
) -> None:
    assert object_store.covering_days({"Rules": rules}, PREFIX) == days


def _refused(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "no"}}, "Get")


BUCKET, REPLICA = "acme-originals", "acme-replica"
_COVERED = {"Rules": [_rule(1, Filter={})]}


def _replicated(markers: str = "Enabled", prefix: str = "") -> dict[str, Any]:
    return {
        "Rules": [
            {
                "Status": "Enabled",
                "Filter": {"Prefix": prefix},
                "Destination": {"Bucket": f"arn:aws:s3:::{REPLICA}"},
                "DeleteMarkerReplication": {"Status": markers},
            }
        ]
    }


class _Bucket:
    """The document bucket and the bucket it replicates into, as the store answers them:
    an exception is raised, a replication of None is no replication configured."""

    def __init__(
        self,
        versioning: Any,
        lifecycle: Any = None,
        replication: Any = None,
        replica: Any = _COVERED,
    ) -> None:
        self.versioning, self.replication = versioning, replication
        self.lifecycles = {BUCKET: lifecycle, REPLICA: replica}

    def get_bucket_versioning(self, Bucket: str) -> dict[str, str]:
        if isinstance(self.versioning, Exception):
            raise self.versioning
        return {"Status": self.versioning} if self.versioning else {}

    def get_bucket_lifecycle_configuration(self, Bucket: str) -> Any:
        found = self.lifecycles[Bucket]
        if isinstance(found, Exception):
            raise found
        return found

    def get_bucket_replication(self, Bucket: str) -> Any:
        if self.replication is None:
            raise _refused("ReplicationConfigurationNotFoundError")
        if isinstance(self.replication, Exception):
            raise self.replication
        return {"ReplicationConfiguration": self.replication}


def _live_lines(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """What a doctor run prints for the document bucket, every other check stubbed."""
    from server.settings import settings

    monkeypatch.setattr(settings, "document_s3_bucket", BUCKET)
    monkeypatch.setattr(settings, "ch_host", "127.0.0.1")
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(doctor, "_doctor_ch_reachable", lambda *_a: (False, "down"))
    monkeypatch.setattr(doctor, "_doctor_ch_read_checks", lambda _s: [])
    monkeypatch.setattr(doctor, "_doctor_scim_token_check", lambda _s: ("scim_token", "PASS", ""))
    monkeypatch.setattr(doctor, "_doctor_llm_provider_check", lambda: ("llm_provider", "PASS", ""))
    return [line for line in doctor._run_live_checks() if line[0].startswith("document_bucket")]


@pytest.mark.parametrize(
    ("bucket", "grade", "words"),
    [
        (_Bucket(""), "PASS", "not versioned"),
        (_Bucket("Enabled", _COVERED), "PASS", "after 1 day(s): an erased original's last "),
        (_Bucket("Enabled", _COVERED), "PASS", "gone within 72 h"),
        # A longer window is the deployment's restore window: it passes, saying how long.
        (_Bucket("Enabled", {"Rules": [_rule(30, Filter={})]}), "PASS", "within 768 h"),
        (_Bucket("Suspended", _refused("NoSuchLifecycleConfiguration")), "FAIL", "NoncurrentDays"),
        (_Bucket("Enabled", {"Rules": [_rule(Filter={"Prefix": "x/"})]}), "FAIL", "no noncurrent"),
        (_Bucket(_refused("AccessDenied")), "WARN", "grant s3:GetBucketVersioning"),
        (
            _Bucket("Enabled", _refused("AccessDenied")),
            "WARN",
            "grant s3:GetLifecycleConfiguration",
        ),
        (
            _Bucket("Enabled", _COVERED, _refused("AccessDenied")),
            "WARN",
            "grant s3:GetReplicationConfiguration",
        ),
        (_Bucket(_refused("NoSuchBucket")), "WARN", "unreadable (NoSuchBucket)"),
        (_Bucket("Enabled", EndpointConnectionError(endpoint_url="x")), "WARN", "(EndpointConn"),
        (
            _Bucket("Enabled", _COVERED, _replicated()),
            "PASS",
            "72 h; replica 1: delete markers replicated, 72 h",
        ),
        (
            _Bucket("Enabled", _COVERED, _replicated("Disabled")),
            "FAIL",
            "replica 1 does not replicate delete markers",
        ),
        (
            _Bucket("Enabled", _COVERED, _replicated(), _refused("AccessDenied")),
            "WARN",
            "replica 1: lifecycle not readable",
        ),
        (
            _Bucket("Enabled", _COVERED, _replicated(), _refused("NoSuchLifecycleConfiguration")),
            "FAIL",
            "replica 1 has no noncurrent-version expiry",
        ),
        # A rule that copies another prefix only holds no document.
        (_Bucket("Enabled", _COVERED, _replicated("Disabled", "other/")), "PASS", "within 72 h"),
    ],
)
def test_the_doctor_grades_the_bucket_on_one_line_and_never_names_it(
    monkeypatch: pytest.MonkeyPatch, bucket: _Bucket, grade: str, words: str
) -> None:
    monkeypatch.setattr(object_store, "_client", lambda: bucket)
    monkeypatch.setattr(object_store, "root_prefix", lambda: PREFIX)
    settings = SimpleNamespace(document_s3_bucket=BUCKET)
    name, got, detail = doctor._doctor_bucket_lifecycle_check(settings)
    assert (name, got) == ("document_bucket_lifecycle", getattr(doctor, grade))
    assert words in detail and BUCKET not in detail and REPLICA not in detail
    # A permission is named only for a read the store denied.
    assert ("grant" in detail) == ("AccessDenied" in detail)
    # The run prints this line once, and no other line reads the bucket.
    assert _live_lines(monkeypatch) == [(name, got, detail)]


def test_no_document_bucket_passes() -> None:
    settings = SimpleNamespace(document_s3_bucket="")
    assert doctor._doctor_bucket_lifecycle_check(settings)[1] == doctor.PASS
