"""The `slack` kind's spec: its threads and channel-days, their origin locator, when a
copy was last confirmed current, and its private-channel options. Pure: rendering stays in
`server.knowledge.domain.slack`.

A source that reads private channels names who reads their copies when it is added
(`private_channels`): `members`, each copy read by its channel's current members through
the namespace's mirror, or `namespace`, every reader of the namespace, which a person
attests is the channels' intended audience (`audience_attested`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from server.core.datetimes import parse_iso_aware, utc_now
from server.core.hashing import sha256_text
from server.knowledge.domain import slack
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    OptionSpec,
    answer_attested,
    capabilities,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import ITEM_FIELDS, SLACK_PRIVATE_MIGRATION

_RELIST = timedelta(seconds=slack.RELIST_S)


def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
    """`{team, channel, thread_ts}` of a thread, `{team, channel, day}` of a channel-day;
    None for an address that is neither."""
    a = slack.parse_address(source_uri)
    if a is None:
        return None
    where = {"thread_ts": a.thread_ts} if a.day is None else {"day": a.day.isoformat()}
    return {"team": a.team_id, "channel": a.channel_id, **where}


def synced_at(detail: Mapping[str, Any], source_uri: str) -> datetime | None:
    """The channel's last recent listing (its entry's `since`) for an item that listing
    reads again, one whose thread starts or day falls on its last `RELIST_S` of days;
    else the channel's last finished walk (`walked_at`). None without the channel's
    entry."""
    a = slack.parse_address(source_uri)
    channels = detail.get("slack_channels")
    if a is None or not isinstance(channels, Mapping):
        return None
    entry = channels.get(a.channel_id)
    if not isinstance(entry, Mapping):
        return None
    since = slack.parse_ts(str(entry.get("since") or ""))
    start = slack.day_start(a.day) if a.day is not None else slack.parse_ts(a.thread_ts)
    if since is not None and start is not None:
        if start >= slack.day_start(slack.utc_day(since - _RELIST)):
            return since
    return parse_iso_aware(entry.get("walked_at"))


# Who reads a private channel's copies: its current members, or every reader of the
# namespace.
PRIVATE_ACCESS = ("members", "namespace")
# The statement a person attests for `access: namespace`; the stored attestation holds
# its SHA-256, so a later change of the words is told apart.
AUDIENCE_ATTESTATION = (
    "The readers of this namespace are the intended audience of the private channels this "
    "source reads."
)


def parse_private_channels(value: Any) -> dict[str, str]:
    """`{"access": "members" | "namespace"}` as sent; ValueError for any other value."""
    if not isinstance(value, Mapping) or set(value) != {"access"}:
        raise ValueError
    if value["access"] not in PRIVATE_ACCESS:
        raise ValueError
    return {"access": str(value["access"])}


def parse_attested(value: Any) -> dict[str, str]:
    """An attestation as stored: when it was given and the SHA-256 of the statement;
    ValueError for any value but true."""
    if value is not True:
        raise ValueError
    return {"at": utc_now().isoformat(), "sha256": sha256_text(AUDIENCE_ATTESTATION)}


# Who reads the copies of the private channels the source reads; absent reads public
# channels only. Set when the source is added.
PRIVATE_CHANNELS = OptionSpec(
    key="private_channels",
    default=None,
    parse=parse_private_channels,
    expects='{"access": "members"} or {"access": "namespace"}',
    gate=SLACK_PRIVATE_MIGRATION,
)
# A person's statement that the namespace's readers are the private channels' intended
# audience, which `private_channels` access `namespace` needs.
AUDIENCE_ATTESTED = OptionSpec(
    key="audience_attested",
    default=None,
    parse=parse_attested,
    expects="true",
    person_only=True,
    gate=SLACK_PRIVATE_MIGRATION,
    answer=answer_attested,
)

SPEC = KindSpec(
    kind="slack",
    item_types=tuple(ITEM_FIELDS["slack"]),
    document_item_types=frozenset({"slack_thread", "slack_channel_day"}),
    options=(AUTHOR_TAGS, PRIVATE_CHANNELS, AUDIENCE_ATTESTED),
    author_tags_default=frozenset(),
    ceiling=Terms("allowed"),
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="Y",
        complete_enumeration="Y",
        document_permissions="Y",
        identities="Y",
        service_auth="Y",
        live_ops="Y",
        revisions="Y",
        subscriptions="N",
    ),
    # The words are its private channels' (`source_contract.NATIVE_WORDS`); the public
    # channels it reads are shown to the whole namespace, so it has no permission bound.
    lag=KindLag(
        freshness_target_s=FRESHNESS_TARGET_S["slack"], deletion_s=26 * 3600, permissions_s=None
    ),
    facet_prefixes=("channel:", *FACET_PREFIXES),
    kind_tag_prefixes=(),
    document_id=document_id,
    synced_at=synced_at,
)

__all__ = [
    "AUDIENCE_ATTESTATION",
    "AUDIENCE_ATTESTED",
    "PRIVATE_ACCESS",
    "PRIVATE_CHANNELS",
    "SPEC",
    "document_id",
    "parse_attested",
    "parse_private_channels",
    "synced_at",
]
