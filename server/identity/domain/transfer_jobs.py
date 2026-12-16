"""Under the Postgres authority an instance transfer is a job (`loom.jobs`) of this kind,
under no org since it spans orgs: ClickHouse's `loom.instance_transfer_orgs` names its
orgs. Its store and the erasure step name both. Pure."""

from __future__ import annotations

KIND = "instance_transfer"
ORG = ""
