"""A person erasure's keep-out in a code namespace's change history: a merged change, a
review comment or an issue whose author's login a keep-out entry of the namespace holds is
written with its text empty, its number, author and times kept, so the history keeps its
shape and no read serves the person's words, and its description is not queued for
read-back (docs/architecture/speaker-erasure.md#upstream-ids-forms-and-change-history).

Only a GitHub entry's history names its authors by login; another entry's names none an
entry can hold.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from server.code.app.run_links import repo_id_of_entry
from server.code.domain.index.remote import issue_web_url, pr_web_url
from server.erasure.domain.speaker_match import CODE_HOST_KIND, SuppressionEntry
from server.knowledge.app import suppression
from server.knowledge.domain.discussion import speaker_key

WORKER_ACTOR = "worker:code-pr-history"  # what the history worker's audit rows are written as
# The columns of each change-history table that hold an author's words.
TEXT_COLUMNS: dict[str, tuple[str, ...]] = {
    "code_pr_history": ("title", "body_excerpt", "lexemes"),
    "code_pr_reviews": ("body",),
    "code_gh_items": ("title",),
}
# What the audit rows count each table's rows as, the `kind` of their subject: a change's
# or an issue's own text (its history row and its item row hold one text, counted once)
# or a review comment on it.
ROW_KINDS: dict[str, str] = {
    "code_pr_history": "item",
    "code_gh_items": "item",
    "code_pr_reviews": "review_comment",
}


def _holding(s: suppression.Suppressor, author: str, address: str) -> tuple[SuppressionEntry, ...]:
    """The entries of `s` that keep the login `author` out of the change at `address`."""
    if not author:
        return ()
    return s.named_by((speaker_key("uid", f"{CODE_HOST_KIND}:{author}"),), address)


@dataclass(slots=True)
class KeepOut:
    """The keep-out entries of one entry's namespace, read on the first rows a write tests
    and kept for the rest (a pass with nothing to write reads none), and the rows written
    without their text since the last `audit`, whose rows `actor` writes."""

    cfg: Any
    actor: str
    suppressor: suppression.Suppressor | None = None  # None until the first rows are tested
    kept: suppression.KeptRows = field(default_factory=suppression.KeptRows)

    async def _entries(self) -> suppression.Suppressor:
        """The entry's keep-out, read once: none for an entry not read from GitHub. Raises
        SuppressionUnreadable, so the caller writes nothing rather than the person's
        words."""
        if self.suppressor is None:
            if self.cfg.pr_source != CODE_HOST_KIND:
                self.suppressor = suppression.Suppressor.of(self.cfg.org, ())
            else:
                self.suppressor = await suppression.suppressor(self.cfg.org, self.cfg.namespace)
        return self.suppressor

    def _address(self, number: int, *, pr: bool) -> str:
        """The change's web address, or for an entry whose web address is not known the
        repository id and the number, so each change keeps its own audit rows."""
        web = pr_web_url if pr else issue_web_url
        url = web(self.cfg.repo, number, git_remote=self.cfg.git_remote, pr_source=CODE_HOST_KIND)
        return url or f"{repo_id_of_entry(self.cfg) or self.cfg.repo}#{number}"

    async def blank(self, table: str, rows: Sequence[dict[str, Any]]) -> None:
        """Empty, in place, the text columns of each row of `table` whose author an entry
        keeps out, and count it for `audit`."""
        if not rows or not (s := await self._entries()).entries:
            return
        for row in rows:
            number = int(row["number"] if table == "code_gh_items" else row["pr_number"])
            address = self._address(number, pr=bool(row.get("is_pr", True)))
            hit = _holding(s, str(row.get("author") or ""), address)
            if hit:
                row.update(dict.fromkeys(TEXT_COLUMNS[table], ""))
                self.kept.add(hit, address, ROW_KINDS[table])

    async def readable(self, prs: Sequence[Any]) -> list[Any]:
        """`prs` without the changes whose author an entry keeps out: their descriptions
        are not read back."""
        if not prs or not (s := await self._entries()).entries:
            return list(prs)
        return [pr for pr in prs if not _holding(s, pr.author, self._address(pr.number, pr=True))]

    async def audit(self) -> None:
        """One `speaker.suppressed` audit row per entry, change and kind of row `blank`
        kept out since the last call, once those rows landed. Never raises."""
        if not self.kept.rows:
            return
        kept, self.kept = self.kept, suppression.KeptRows()
        await suppression.audit_rows(
            self.cfg.org,
            self.cfg.namespace,
            kept,
            actor=self.actor,
            source_id=repo_id_of_entry(self.cfg),
        )


__all__ = ["ROW_KINDS", "TEXT_COLUMNS", "WORKER_ACTOR", "KeepOut"]
