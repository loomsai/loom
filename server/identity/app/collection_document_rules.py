"""collection.document_rules_set: a collection's rules for its documents.

`namespace.register` refuses collections, so a collection takes the four rule fields it
takes for a namespace here, with the same role and person rules: a person who
administers the collection, over HTTP. The rules cover the collection alone; the answer
names the collections inside it that lack a rule the call set.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.auth import sharing
from server.auth.grant_claims import account_change
from server.core.ch import own_write_reads
from server.core.errors import ValidationError
from server.identity.api.models_collections import (
    CollectionDocumentRulesSetInput,
    CollectionDocumentRulesSetOutput,
)
from server.identity.store import collections as collections_repo
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.app import client_channel, document_rules
from server.observability import audit

_FIELDS = ("document_review", "protected_prefixes", "document_auto_anchors", "document_repo")


async def _change(input: CollectionDocumentRulesSetInput) -> document_rules.RulesChange:
    """The rules the call sets, resolved (`document_rules.rules_change`); 422 when it sets
    none (None keeps a value)."""
    change = await document_rules.rules_change(
        input.org,
        document_repo=input.document_repo,
        document_auto_anchors=input.document_auto_anchors,
        protected_prefixes=input.protected_prefixes,
        document_review=input.document_review,
    )
    if change is None:
        raise ValidationError(
            "send at least one of document_review, protected_prefixes, "
            "document_auto_anchors or document_repo; null keeps a value"
        )
    return change


async def handle_collection_document_rules_set(
    input: CollectionDocumentRulesSetInput,
) -> CollectionDocumentRulesSetOutput:
    """The transport checked ADMIN on the collection; the act is a person's alone."""
    org, namespace = input.org, input.namespace
    actor = document_rules.review_setter()
    document_rules.require_person("rules", actor=actor)
    if not sharing.is_collection(namespace):
        raise ValidationError(
            "document rules here take a collection (a col- name); use namespace.register "
            "for a namespace",
            reason="not_a_collection",
        )
    change = await _change(input)
    sent = tuple(f for f in _FIELDS if getattr(input, f) is not None)
    channel = client_channel.resolve(input.client_channel, actor=actor)
    async with account_change(org, namespace):
        with own_write_reads():
            row = await namespaces_repo.fetch_row(org, namespace)
            live = await collections_repo.fetch(org, namespace)
        if (
            row is None
            or row.get("kind") not in ("collection", "personal")
            or not row.get("active")
            or not live
        ):
            raise ValidationError(
                "document rules require an active collection", reason="not_a_collection"
            )
        before = await document_rules.stored_values(org, namespace)  # the audit row's `from`
        rules = await document_rules.set_namespace_rules(
            org, namespace, change, actor=actor, channel=channel
        )
    if changed := _diff(before, document_rules.rule_values(rules), sent):
        await audit.emit(
            "collection.document_rules",
            org=org,
            namespace=namespace,
            actor=actor,
            subject={**changed, "channel": channel},
        )
    return CollectionDocumentRulesSetOutput(
        namespace=namespace,
        rules=rules,
        children_without=await document_rules.children_without(org, namespace, rules, sent),
    )


def _diff(was: Mapping[str, Any], now: Mapping[str, Any], sent: tuple[str, ...]) -> dict[str, Any]:
    """{"from": ..., "to": ...} over the sent fields whose value changed between two
    `rule_values` (the prefixes' order is no change); {} when none did."""
    changed = [f for f in sent if was[f] != now[f]]
    if not changed:
        return {}
    return {"from": {f: was[f] for f in changed}, "to": {f: now[f] for f in changed}}
