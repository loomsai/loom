"""ClickHouse predicates that tell worker source rows from native ones."""

from __future__ import annotations

# Inventory and restore must notice a damaged worker row even if only one marker survived.
WORKER_HISTORY = "(source_kind = 'mcp' OR kind = 'mcp' OR credential_mode = 'worker')"

# Matches a native connected row bound to `{kind:String}`, never a worker row; callers
# add the organization and owner predicates.
NATIVE_ACCOUNT_BINDING = (
    f"credential_mode = 'connected' AND source_kind = {{kind:String}} AND NOT {WORKER_HISTORY}"
)


# Matches an assignment, active or retired: a worker-mode row that names no owner. No
# owner's deletion reaches one, so no restore check counts it.
WORKER_ASSIGNMENT = "(owner_subject = '' AND credential_mode = 'worker')"

# Matches every worker-marked row a restore verifies: all but the assignments.
WORKER_RESTORE_ROWS = f"{WORKER_HISTORY} AND NOT {WORKER_ASSIGNMENT}"

# Whether no worker account can vouch for a row of `WORKER_RESTORE_ROWS`: it names no
# owner, or its connection id is not the canonical text of a UUID other than zero (lower
# case, with dashes), the one spelling a registration writes and Postgres answers.
WORKER_UNVERIFIABLE = (
    "(owner_subject = '' OR toUUIDOrZero(connection_id) = "
    "toUUID('00000000-0000-0000-0000-000000000000') "
    "OR toString(toUUIDOrZero(connection_id)) != connection_id)"
)

# Matches every raw worker row of `{org:String}` that names an owner and is bound to
# one of the accounts in `{connections:Array(String)}`, in any namespace.
WORKER_ACCOUNT_ROWS = (
    f"org = {{org:String}} AND {WORKER_HISTORY} AND owner_subject != '' "
    "AND connection_id IN {connections:Array(String)}"
)


def worker_owner_rows(before: int | None) -> str:
    """Matches every raw worker row one `(org, owner_subject)` owns, bound to
    `{org:String}` and `{owner:String}`, in any namespace; with `before` (unix seconds,
    bound to `{before:Int64}`), only registrations made earlier. A registration's
    `created_at` is carried to each of its versions, so its later rewrites match too."""
    registered = "" if before is None else " AND toUnixTimestamp(created_at) < {before:Int64}"
    owner = "org = {org:String} AND owner_subject = {owner:String}"
    return f"{owner} AND {WORKER_HISTORY}{registered}"
