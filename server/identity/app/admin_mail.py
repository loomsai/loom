"""The email a namespace's admins get when documents of one of its sources are removed for
good (docs/architecture/source-governance.md): the source, the counts and the reason, never a
title, an address or who asked. The removal is recorded before this runs, so nothing here
fails the op that removed them."""

from __future__ import annotations

import asyncio
import logging

from server.core import ch
from server.identity.app import invites, mail
from server.identity.app.namespace_membership import list_namespace_admins
from server.observability.budget_shape import current_budget_shape, note_budget_shape

log = logging.getLogger(__name__)


async def tell_source_admins(
    org: str,
    namespace: str,
    *,
    source: str,
    documents: int,
    reason: str,
    held: int = 0,
    pending: int = 0,
    withheld: bool = False,
) -> None:
    """Email the namespace's admins, at most the mailboxes a join request asks, under the
    mail limits counted against the caller (`invites.admins_to_mail`), that the `documents`
    copies of `source` the removal found are removed for good for `reason`: `held` of them
    once a legal hold is released, `pending` still being removed. A removal that found none
    emails nobody, and `withheld` (a mirror's) words the counts as its documents. A server
    that sends no mail, a call with no token to count the limits against, and any failed
    read or send email nobody and raise nothing."""
    if documents <= 0:
        return
    maker = invites.mail_maker()
    if not maker or not mail.can_send():
        return
    try:
        admins = await list_namespace_admins(ch.get_client(), org, namespace)
    except Exception as e:  # noqa: BLE001 — the removal is recorded; its email must not fail it
        log.warning("privacy removal mail: not sent: %s", type(e).__name__)
        return
    shape = current_budget_shape()
    try:
        admitted = await invites.admins_to_mail(org, maker, admins, what="privacy removal mail")
    finally:
        # The limits note a join request's `mail` shape; the removal's own shape prices
        # this request, its admins' notice included.
        note_budget_shape(shape)
    url = mail.sources_panel_url(namespace)
    counts = None if withheld else mail.RemovalCounts(documents, held, pending)
    # A failed send is logged in `_deliver`.
    await asyncio.gather(
        *(
            mail.send_privacy_removal(
                to, source=source, namespace=namespace, counts=counts, reason=reason, url=url
            )
            for to in admitted
        )
    )
