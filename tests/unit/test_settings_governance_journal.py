"""`governance_journal_store` names a store the deployment has, or the process does not
start; '' resolves to the deployment's own (`governance_journal.store`)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from server.settings import Settings

POSTGRES = {"storage_authority": "postgres", "pg_dsn": "postgresql://loom@db.example.com/loom"}


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        (
            {"governance_journal_store": "bucket", "document_object_store": "clickhouse"},
            "governance_journal_store=bucket needs document_object_store=s3",
        ),
        (
            {"governance_journal_store": "postgres", "storage_authority": "clickhouse"},
            "governance_journal_store=postgres needs storage_authority=postgres",
        ),
    ],
)
def test_a_store_the_deployment_lacks_is_refused(values, message):
    with pytest.raises(ValidationError, match=message):
        _settings(**values)


def test_the_stores_it_has_are_taken():
    assert _settings().governance_journal_store == ""
    assert _settings(governance_journal_store="postgres", **POSTGRES).governance_journal_store
