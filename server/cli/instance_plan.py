"""The plan of a consolidation import: what each source org, namespace and subject becomes
on the target. Pure: it reads the bundle's identity rows and a snapshot of the target, and
writes nothing.

A plan is refused (`Plan.problems`) rather than guessed whenever a source name could land
on someone else's: a namespace the target already has, an account handle or email the
target already gives to an account, a subject the bundle cannot place, an end user
(`user:`) that may name other people in a target org that already serves others, or a
group, agent or `everyone`, which hold grants on collections only, and collections do not
move. Each problem says what settles it, and names the map entry where one does. The map
file (YAML):

    orgs:                                  # source org: target org (default: same name)
      acme: acme
    sso_same_issuer: false                 # the source signed people in with this IdP too
    namespaces:                            # "<org>/<namespace>": rule (default: create)
      acme/notes: {rename: notes-legacy}
      acme/lessons: {merge: lessons}       # add grants: true to carry its grants too
      acme/scratch: skip
    subjects:                              # "<org>/<subject>": rule (default: see below)
      acme/alice: u-alice-1a2b3c4d          # the same person's account on the target
      acme/bob: {claim: bob-legacy}         # a claimable account under a new handle
      acme/user:42: keep                    # the same end user on the target
      acme/sa:ci-1a2b3c: drop

A password account with no rule lands as a claimable one under its own handle: the
person's first single sign-on on the target asks for their old Loom password once and
links it (`docs/operations/sso.md#accounts`), and `loom sso adopt` links it too. A
claimed or dropped account's namespace goes with it, and a namespaces entry for it refuses
the plan; mapped onto a target account, its namespace follows its namespaces entry.
"""

from __future__ import annotations

import hashlib
import json
import re
import string
from collections.abc import Collection, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from server.auth.sharing import PERSONAL_ALIAS, is_collection
from server.core.datetimes import as_aware_utc
from server.core.naming import (
    NAMESPACE_MAX_LEN,
    SSO_NAMESPACE_PREFIX,
    is_anonymous_user,
    is_reserved_name,
    is_sso_namespace_name,
    slugify,
    validate_namespace_name,
)
from server.core.principals import (
    AGENT,
    EVERYONE,
    GROUP,
    SERVICE_ACCOUNT,
    USER,
    end_user_revocation_subject,
    has_aliases,
    is_reserved_subject,
)
from server.identity.domain.instance_map import MapFile, NsAction, NsRule, SubjectAction
from server.identity.domain.join_policy import OPEN, effective_join_policy


def is_email(subject: str) -> bool:
    """Whether a grant subject or revocation key is an address: an `@` in one that is not
    a one-spelling subject (`sa:`, `user:`, `group:`, `agent:`, its prefix in any case) or
    `everyone`, nor an end user's `<org>/user:<id>` key, whose ids may hold an `@` too."""
    return "@" in subject and has_aliases(subject.lower()) and not is_reserved_subject(subject)


@dataclass(frozen=True)
class TargetOrg:
    """What the plan reads of one target org."""

    # Name → its row as `load_target` reads it, or a released alias's entry.
    namespaces: Mapping[str, Mapping[str, Any]]
    # Every live account handle, grant subject and owner the org holds: none deleted, none
    # the target revoked outright, and no address its single sign-on refuses
    # (`instance_export.revocations`).
    subjects: frozenset[str]
    # (name, "<deployment>/<org>/<name>") of each namespace an earlier import created, to
    # the source row's created_at its audit row records: a run that stopped part way
    # resumes, never taken for a collision.
    landed: Mapping[tuple[str, str], str] = field(default_factory=dict)
    merged: frozenset[tuple[str, str]] = frozenset()  # (target namespace, source) merged into
    done: frozenset[tuple[str, str]] = frozenset()  # the landings an earlier run finished
    # The names landed in this org that the target refuses outright, lower-cased: revoked in
    # every org, or by this org's own SCIM token.
    revoked: frozenset[str] = frozenset()

    def holds(self, name: str, key: str) -> bool:
        """Whether namespace `name` is still landing `key`'s: finished, or its row the one
        that landing wrote."""
        if (name, key) in self.done:
            return True
        row = self.namespaces.get(name)
        return row is not None and landed_row(row, self.landed.get((name, key)))


@dataclass(frozen=True)
class NsDecision:
    source_org: str
    source: str
    target_org: str
    target: str
    action: NsAction
    account: str = ""  # "claim" or "sso" when the namespace is an account the import makes
    grants: bool = True
    # Lands with join_policy approval: on the source anyone in its org could join it as a
    # viewer at once, and the target org serves others.
    approval: bool = False


@dataclass(frozen=True)
class SubjectDecision:
    source_org: str
    subject: str
    action: SubjectAction
    target: str = ""
    note: str = ""


@dataclass
class Plan:
    bundle: str  # the bundle's digest: a plan applies to the bundle it was made from
    orgs: dict[str, str]
    namespaces: list[NsDecision]
    subjects: list[SubjectDecision]
    problems: list[str]
    proposals: dict[str, dict[str, Any]]  # map entries that would settle the problems
    sso_same_issuer: bool = False  # whether the accounts' single sign-on links land

    def subject_map(self) -> dict[tuple[str, str], str | None]:
        """(source org, subject) → target subject, None for a dropped one."""
        out: dict[tuple[str, str], str | None] = {}
        for s in self.subjects:
            out[(s.source_org, s.subject)] = None if s.action == "drop" else s.target
        return out

    @property
    def digest(self) -> str:
        """Names the decisions and the bundle: `--expect-plan` refuses to apply a plan
        that changed."""
        body = json.dumps(
            {
                "bundle": self.bundle,
                "orgs": self.orgs,
                "sso_same_issuer": self.sso_same_issuer,
                "namespaces": [asdict(n) for n in self.namespaces],
                "subjects": [asdict(s) for s in self.subjects],
            },
            sort_keys=True,
        )
        return hashlib.sha256(body.encode()).hexdigest()[:16]


_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def gate_fold(subject: str) -> str:
    """A stored subject as the gate folds it to match a person's spelling, lowered by
    `str.lower()`: ClickHouse's `lower()`, which folds ASCII letters only."""
    return subject.translate(_ASCII_LOWER)


def gate_keys(name: str) -> set[str]:
    """The keys under which the gate matches a stored subject's `gate_fold` to account
    `name`: the handle a person signs in with, lowered by `str.lower()`, and the account's
    own tie, lowered as ClickHouse does (`gate_fold`). They differ only for a non-ASCII
    capital."""
    return {name.lower(), gate_fold(name)}


def is_account(row: Mapping[str, Any]) -> bool:
    """A namespace row someone signs in as: its owner is itself, and it holds a password
    or single sign-on made it."""
    name = str(row["namespace"])
    return str(row.get("owner_email") or "") == name and (
        bool(row.get("password_hash")) or is_sso_namespace_name(name)
    )


def exported_namespace(row: Mapping[str, Any]) -> bool:
    """A memory namespace the organization holds: not a code index's or a benchmark's,
    not a mirror's or a code store's (the index rebuilds them), not a collection (which does
    not move), and not soft-deleted."""
    name = str(row["namespace"])
    return (
        row.get("kind", "memory") == "memory"
        and bool(row.get("active", True))
        and not (is_reserved_name(name) or is_collection(name))
    )


def landed_row(row: Mapping[str, Any], created_at: Any) -> bool:
    """Whether a target namespace row is the one an import wrote from a source row created
    at `created_at`: it keeps that `created_at`, which a name registered since cannot have,
    and its owners have not deleted it."""

    def at(v: Any) -> Any:  # the bundle's ISO text or the target's naive UTC
        return as_aware_utc(datetime.fromisoformat(v) if isinstance(v, str) else v)

    return (
        bool(created_at)
        and bool(row.get("active", True))
        and row.get("created_at") is not None
        and at(row["created_at"]) == at(created_at)
    )


# A deployment's refusals, as a bundle's `revoked` section and the target's reads carry
# them (`instance_export.revocations`): (org, subject lower-cased) pairs, org '' for one
# that holds in every org and an org's name for one that its own SCIM token made in it
# alone.
Refusals = Collection[tuple[str, str]]


def revoked_subject(revoked: Refusals, org: str, subject: str) -> bool:
    """Whether `revoked` refuses `subject` of `org` outright: in every org under its own
    name, or an end user's under the key its tokens are revoked by, or in `org` alone."""
    s = subject.lower()
    if ("", s) in revoked or (org, s) in revoked:
        return True
    return s.startswith(USER) and ("", end_user_revocation_subject(org, s).lower()) in revoked


def _collection_only(subject: str) -> bool:
    """A subject that holds grants on collections only, which do not move."""
    return subject.startswith((GROUP, AGENT)) or subject == EVERYONE


def legacy_name(name: str, *, account: str = "") -> str:
    """The name to propose in place of `name`, which the target refuses, for a namespace
    or an account of `NsDecision.account`'s kind: never `name`, nor what another name
    yields, so the proposal settles the problem. A single sign-on account's has the form
    single sign-on gives a person, which its row needs to stay an account (`is_account`),
    in the ASCII a namespace name takes, though JIT keeps any letter: what `slugify` keeps
    of `name`, cut as JIT cuts its part, then 8 hex drawn from `name`. Else `name` with
    `-legacy`; where a password account's loses single sign-on's prefix, which it may not
    take, or the name limit cuts it, 8 hex drawn from `name` keep it apart from the name
    that leaves."""
    h = hashlib.sha256(name.encode()).hexdigest()[:8]
    if account == "sso":
        slug = slugify(name.removeprefix(SSO_NAMESPACE_PREFIX), max_len=40) or "user"
        return f"{SSO_NAMESPACE_PREFIX}{slug}-{h}"
    claim = account == "claim"
    base = re.sub(f"^({re.escape(SSO_NAMESPACE_PREFIX)}|-)+", "", name) if claim else name
    if base == name and len(name) <= NAMESPACE_MAX_LEN - len("-legacy"):
        return f"{name}-legacy"
    return f"{base[: NAMESPACE_MAX_LEN - len(f'-{h}-legacy')]}-{h}-legacy".lstrip("-")


def _name_problem(name: str) -> str | None:
    try:
        validate_namespace_name(name)
    except ValueError as e:
        return str(e)
    if is_reserved_name(name) or is_collection(name) or name == PERSONAL_ALIAS:
        return f"{name!r} is a reserved name"
    return None


@dataclass
class _Org:
    """The work of planning one source org."""

    source: str  # the source deployment's id
    org: str
    target_org: str
    rules: MapFile
    target: TargetOrg
    # Lower-cased email → each (org, subject) it signs in as on the target, in any
    # org: single sign-on refuses an email whose accounts are in two orgs.
    signs_in: Mapping[str, list[tuple[str, str]]]
    rows: dict[str, Mapping[str, Any]]  # the source org's namespace rows by name
    selected: list[str]
    plan: Plan
    taken: dict[str, str]  # target name → source it lands from, across the target org
    # Lower-cased email → "<org>/<account>" of each account of the bundle that lands with
    # it, across every source org: single sign-on refuses an email two accounts hold.
    emails: dict[str, str]
    shared: bool  # the target org serves others, or another source org lands in it
    # The bundle's refusals: the source subjects revoked outright and the emails its single
    # sign-on refuses, revoked or deactivated by SCIM (`Refusals`).
    revoked: Refusals

    def problem(self, text: str, key: str = "", section: str = "", fix: Any = None) -> None:
        self.plan.problems.append(f"{self.org}: {text}")
        if key and section:
            self.plan.proposals.setdefault(section, {})[key] = fix

    def subject(self, d: SubjectDecision) -> None:
        self.plan.subjects.append(d)

    def occupied(self, target: str, source: str) -> bool:
        """Whether the target holds `target` other than as this source's landing: one an
        earlier run finished, or one it started whose row is still the one it wrote."""
        landing = f"{self.source}/{self.org}/{source}"
        return target in self.target.namespaces and not self.target.holds(target, landing)

    def claim_name(self, name: str, source: str) -> bool:
        """Reserve `name` in the target org for `source`; False (and a problem) when it
        is taken, by this source org or another one landing in the same target org."""
        if (other := self.taken.get(name)) is not None:
            self.problem(
                f"{source} and {other} both land on namespace {name!r}: give one another name "
                "in the map"
            )
            return False
        self.taken[name] = f"{self.org}/{source}"
        return True


def _signs_in_elsewhere(o: _Org, name: str, handle: str, email: str) -> str:
    """The first target account other than this source's landing of `name` as `handle`,
    while it is still the import's, that `email` signs in as; '' when none. One of another
    org is not named: the plan names subjects of the orgs the import names only."""
    landed = f"{o.source}/{o.org}/{name}"
    for org, h in o.signs_in.get(email, []):
        if (org, h) != (o.target_org, handle) or not o.target.holds(handle, landed):
            return repr(f"{org}/{h}") if org == o.target_org else "an account of another org"
    return ""


def _still_signs_in(o: _Org, name: str) -> str:
    """The handle an earlier bundle landed source account `name` under, whichever the map
    gives now, that still signs in on the target and that the target has not revoked;
    '' when none. Only the target's revocation also ends the tokens and sessions it has
    had since."""
    key = f"{o.source}/{o.org}/{name}"
    for handle, landing in sorted(o.target.landed):
        row = o.target.namespaces.get(handle) or {}
        if (
            landing == key
            and o.target.holds(handle, key)
            and handle.lower() not in o.target.revoked
            # A deleted account signs nobody in (password and single sign-on read `active`).
            and bool(row.get("active", True))
            and (
                bool(row.get("password_hash"))
                or any((o.target_org, handle) in held for held in o.signs_in.values())
            )
        ):
            return handle
    return ""


def _plan_account(o: _Org, name: str, row: Mapping[str, Any]) -> None:
    """One source account: claimed under its handle (or the map's), the same person's
    target account, or left out with its namespace."""
    key = f"{o.org}/{name}"
    rule = o.rules.subjects.get(key)
    # Revoked on the source: it lands with no password, email or link, so none is checked.
    revoked = revoked_subject(o.revoked, o.org, name)
    email = "" if revoked else str(row.get("contact_email") or "").strip().lower()
    sso = not row.get("password_hash")
    kind = "sso" if sso else "claim"
    if revoked and (held := _still_signs_in(o, name)):
        # Whatever the map does with it now: dropped or claimed again, that landing stays.
        o.problem(
            f"account {name!r}: the source revoked it after an earlier bundle landed it, and "
            f"{o.target_org}/{held} still signs in on the target: revoke it there (`loom "
            f"revoke-token --subject {held}`, which revokes {held!r} in every org of the "
            "deployment), then plan again"
        )
        return
    # A claimed or dropped account's namespace goes with it; a mapped one's has its own rule.
    if o.rules.namespaces.get(key) is not None and (rule is None or rule.action != "map"):
        o.problem(f"namespaces.{key}: an account's namespace follows its subjects entry")
    if rule is not None and rule.action == "drop":
        o.subject(SubjectDecision(o.org, name, "drop", note="account and namespace left out"))
        o.plan.namespaces.append(NsDecision(o.org, name, o.target_org, "", "skip"))
        return
    if rule is not None and rule.action == "map":
        account = not (_collection_only(rule.target) or rule.target.startswith(USER))
        if not account or rule.target not in o.target.subjects:
            o.problem(
                f"subjects.{key}: {rule.target!r} is no live account, grant subject or owner "
                f"of {o.target_org} on the target a namespace can name"
            )
            return
        o.subject(SubjectDecision(o.org, name, "map", rule.target))
        _plan_namespace(o, name)  # no longer an account: its namespace follows its rule
        return
    if rule is not None and rule.action == "keep":
        o.problem(f"subjects.{key}: an account is claimed, mapped or dropped, not kept")
        return
    handle = rule.target if rule is not None and rule.target else name
    if email and (holder := _signs_in_elsewhere(o, name, handle, email)):
        # Nothing proves that account's contact email: the proposal hands it nothing.
        o.problem(
            f"account {name!r}: its email already signs in as {holder} on the target; map "
            "it there if it is the same person (same org only), or drop it",
            key,
            "subjects",
            "drop",
        )
        return
    if email and (other := o.emails.get(email)):
        o.problem(
            f"account {name!r}: its email is also {other!r}'s, which this bundle brings too, "
            "and single sign-on refuses an email two accounts hold: drop one",
            key,
            "subjects",
            "drop",
        )
        return
    if sso and not o.rules.sso_same_issuer and not revoked:
        o.problem(
            f"account {name!r} signs in with single sign-on and has no password to prove it "
            "on the target: map it to the person's target account, or set "
            "sso_same_issuer: true when the source used this identity provider",
            key,
            "subjects",
            "drop",
        )
        return
    if handle != name and (bad := _name_problem(handle)):
        o.problem(f"subjects.{key}: {bad}")
        return
    # With no password, only a name of single sign-on's form keeps the row an account.
    fits = is_sso_namespace_name(handle) if sso else not handle.startswith(SSO_NAMESPACE_PREFIX)
    if handle != name and not fits:
        o.problem(
            f"subjects.{key}: {handle!r} is not a handle for this kind of account",
            key,
            "subjects",
            {"claim": legacy_name(name, account=kind)},
        )
        return
    if o.occupied(handle, name):
        o.problem(
            f"account {name!r}: the target already has namespace {handle!r}",
            key,
            "subjects",
            {"claim": legacy_name(handle, account=kind)},
        )
        return
    if not o.claim_name(handle, name):
        return
    if email:
        o.emails[email] = f"{o.org}/{name}"
    note = "revoked on the source: lands with no way to sign in" if revoked else email
    o.subject(SubjectDecision(o.org, name, "claim", handle, note=note))
    o.plan.namespaces.append(
        NsDecision(
            o.org,
            name,
            o.target_org,
            handle,
            "create",
            account=kind,
            approval=_opens(o, name),
        )
    )


def _opens(o: _Org, name: str) -> bool:
    """Whether a viewer could join the namespace at once, in a target org that serves
    others: the people of that org are not the source's."""
    return o.shared and effective_join_policy(dict(o.rows[name])) == OPEN


def takes_approval(d: NsDecision, landed: Mapping[str, Any] | None) -> bool:
    """Whether the landing writes `join_policy: approval`: where the plan asks it (`_opens`),
    on a row an earlier run wrote only while that row is still open, since its admins may
    have changed it, and no decision opens it."""
    return d.approval and (landed is None or effective_join_policy(dict(landed)) == OPEN)


def _plan_namespace(o: _Org, name: str) -> None:
    key = f"{o.org}/{name}"
    rule = o.rules.namespaces.get(key) or NsRule("create")
    if rule.action == "skip":
        o.plan.namespaces.append(NsDecision(o.org, name, o.target_org, "", "skip"))
        return
    target = rule.target or name
    if rule.action == "merge":
        row = o.target.namespaces.get(target)
        if row is None or not row.get("active", True) or row.get("kind", "memory") != "memory":
            o.problem(
                f"namespaces.{key}: the target has no memory namespace {target!r} to merge "
                "into: merge into one it has, or create it"
            )
            return
        o.plan.namespaces.append(
            NsDecision(o.org, name, o.target_org, target, "merge", grants=rule.grants)
        )
        return
    if bad := _name_problem(target):
        o.problem(f"namespaces.{key}: {bad}")
        return
    if is_sso_namespace_name(target):
        o.problem(
            f"namespace {target!r} has the form of a single sign-on account's name",
            key,
            "namespaces",
            {"rename": legacy_name(target)},
        )
        return
    if o.occupied(target, name):
        o.problem(
            f"the target already has namespace {target!r}",
            key,
            "namespaces",
            {"rename": legacy_name(target)},
        )
        return
    if o.claim_name(target, name):
        o.plan.namespaces.append(
            NsDecision(o.org, name, o.target_org, target, "create", approval=_opens(o, name))
        )


def _plan_subject(o: _Org, subject: str) -> None:
    """A grant subject, owner, memory user or actor that is no account of the bundle. With no
    rule, or `keep`, it lands under its own name only where that names no one else; `keep`
    decides that for an end user of a shared target org."""
    key = f"{o.org}/{subject}"
    rule = o.rules.subjects.get(key)
    action = rule.action if rule is not None else ""
    if rule is not None and rule.action == "claim":
        o.problem(f"subjects.{key}: only an account of the bundle can be claimed")
        return
    if action == "drop":
        o.subject(SubjectDecision(o.org, subject, "drop"))
        return
    if rule is not None and rule.action == "map":
        user = subject.startswith(USER)
        # An id, so two end users never land as one through the rows with no user.
        to_user = rule.target.startswith(USER) and not is_anonymous_user(rule.target[len(USER) :])
        if user and not to_user:
            o.problem(
                f"subjects.{key}: an end user maps to an end user's id (user:<id>, "
                "not '-' or empty, which name no user)"
            )
        elif not user and rule.target.startswith(USER):
            o.problem(f"subjects.{key}: only an end user maps to an end user (user:<id>)")
        elif _collection_only(rule.target):
            o.problem(f"subjects.{key}: {rule.target!r} holds grants on collections only")
        elif not user and rule.target not in o.target.subjects:
            o.problem(
                f"subjects.{key}: {rule.target!r} is no live subject of {o.target_org} on the "
                "target"
            )
        else:
            o.subject(SubjectDecision(o.org, subject, "map", rule.target))
        return
    if _collection_only(subject):
        o.problem(
            f"{subject!r} holds grants on collections only, and collections do not move: map "
            "the grant to a target subject, or drop it",
            key,
            "subjects",
            "drop",
        )
        return
    if subject.startswith(USER):
        revoked = revoked_subject(o.revoked, o.org, subject)
        if revoked and action != "keep":
            # The target does not carry the revocation: its issuer's tokens for the id
            # would read the rows again.
            o.problem(
                f"the source revoked {subject!r}: keep it only if the target's end-user "
                "issuer may let it read its rows again, or drop it",
                key,
                "subjects",
                "drop",
            )
        elif o.shared and action != "keep":
            # Another deployment's end-user issuer may name other people with the same id.
            o.problem(
                f"{subject!r} also names people of {o.target_org} on the target, which serves "
                "others: keep it when it is the same people (the same end-user issuer), or "
                "drop it",
                key,
                "subjects",
                "drop",
            )
        else:
            note = "revoked on the source: its grants stay behind" if revoked else ""
            o.subject(SubjectDecision(o.org, subject, "keep", subject, note=note))
        return
    # Service accounts sign with credentials the source issued: their owners make new ones
    # on the target, so their grants are not carried. A grant to `SA:ci` admits the `sa:ci`
    # token: the gate folds case.
    if subject.lower().startswith(SERVICE_ACCOUNT):
        if action == "keep":
            o.problem(
                f"{subject!r} is a service account, whose credentials do not move: its owner "
                "makes a new one on the target, so drop it",
                key,
                "subjects",
                "drop",
            )
        else:
            o.subject(
                SubjectDecision(
                    o.org, subject, "drop", note="service account: its owner makes a new one"
                )
            )
        return
    if is_email(subject):
        if revoked_subject(o.revoked, o.org, subject):
            # Single sign-on on the source refuses the address; on the target nothing would.
            if action == "keep":
                o.problem(
                    f"the source refuses sign-in by {subject!r} (revoked, or deactivated by "
                    "SCIM), so no grant to it lands: drop it",
                    key,
                    "subjects",
                    "drop",
                )
            else:
                note = "the source refuses sign-in by it"
                o.subject(SubjectDecision(o.org, subject, "drop", note=note))
            return
        # An email grant admits whoever proves the address at sign-in, on the target as on
        # the source; it is never tied to an account whose email the source did not verify.
        o.subject(SubjectDecision(o.org, subject, "keep", subject, note="email"))
        return
    o.problem(
        f"subject {subject!r} holds grants, owns a namespace, or verified, locked or wrote "
        "settings there, but is no account of the bundle, and may name someone else on the "
        "target: map it to its owner's target subject, or drop it",
        key,
        "subjects",
        "drop",
    )


def _plan_subjects(o: _Org, accounts: set[str], subjects: list[str]) -> list[SubjectDecision]:
    """Plan each of `subjects`, none an account of the bundle, and return the decisions
    of those that spell one: the source's gate folds case (`gate_fold`), so a grant or
    owner that spells exactly one account with its ASCII letters in another case is that
    account, unless the map drops it. Those are added once the plan has checked the
    accounts' own decisions."""
    folded: dict[str, list[str]] = {}
    for name in accounts:
        for key in gate_keys(name):
            folded.setdefault(key, []).append(name)
    chosen = {s.subject: s for s in o.plan.subjects if s.source_org == o.org}
    spelled = []
    for subject in subjects:
        of = folded.get(gate_fold(subject), [])
        rule = o.rules.subjects.get(f"{o.org}/{subject}")
        if len(of) != 1 or (rule is not None and rule.action == "drop"):
            _plan_subject(o, subject)
        elif rule is not None:
            o.problem(
                f"subjects.{o.org}/{subject}: {subject!r} spells the account {of[0]!r} and "
                "takes its decision: remove the entry, or drop it"
            )
        elif (a := chosen.get(of[0])) is not None:
            note = f"the account {a.subject!r}"
            spelled.append(SubjectDecision(o.org, subject, a.action, a.target, note))
        # Else the account's own problem refuses the plan, and once the map settles the
        # account, the spelling takes its decision.
    return spelled


def _check_users(o: _Org) -> None:
    """Two end users of one source org landing as one would share each other's rows: a
    memory's sort key holds its user, so one's row replaces the other's. Across source orgs
    one person may hold an id in each, so the map decides."""
    seen: dict[str, str] = {}
    for s in o.plan.subjects:
        if s.source_org != o.org or s.action == "drop" or not s.subject.startswith(USER):
            continue
        if (other := seen.get(s.target)) is not None:
            o.problem(
                f"subjects {other!r} and {s.subject!r} both land as {s.target!r}: map one to "
                "another user:<id>, or drop it"
            )
        seen[s.target] = s.subject


def _needs(d: NsDecision | None, kind: str) -> bool:
    """Whether a namespace's subjects of `kind` need deciding: all of a created one's;
    of a merged one its end users, and its grant subjects when it carries its grants (the
    target keeps its own owner, and a merge carries no attestation or settings); none of a
    skipped one's. With no decision, all: a landing with a problem keeps its proposals
    whole, and the org-wide user erasures (namespace `''`) name their users in any case."""
    if d is None or d.action == "create":
        return True
    return d.action == "merge" and (kind == "user" or (kind == "grant" and d.grants))


def plan(
    *,
    bundle: str,
    source: str,
    rules: MapFile,
    namespace_rows: Iterable[Mapping[str, Any]],
    selected: Mapping[str, list[str]],
    subjects_by_namespace: Mapping[str, Mapping[str, Mapping[str, set[str]]]],
    revoked: Refusals,
    targets: Mapping[str, TargetOrg],
    signs_in: Mapping[str, list[tuple[str, str]]],
) -> Plan:
    """The decisions for every source org in `selected` (org → exported namespaces) of
    deployment `source`. `subjects_by_namespace` is, per source org and namespace, the
    subjects it names by kind: `grant` subjects, its `owner`, its memories' end users
    (`user:<id>`), and each `actor` that verified or locked a memory or wrote a policy or
    guide revision, each decided where the namespace needs it (`_needs`); `targets` the
    target state of each target org; `signs_in` whom each email signs in as on the
    target; `revoked` the bundle's refusals: the source subjects revoked outright and the
    emails its single sign-on refuses, revoked or deactivated by SCIM (`Refusals`)."""
    p = Plan(
        bundle=bundle,
        orgs={},
        namespaces=[],
        subjects=[],
        problems=[],
        proposals={},
        sso_same_issuer=rules.sso_same_issuer,
    )
    by_org: dict[str, dict[str, Mapping[str, Any]]] = {}
    for r in namespace_rows:
        by_org.setdefault(str(r["org"]), {})[str(r["namespace"])] = r
    landing: dict[str, list[str]] = {}
    for org in selected:
        landing.setdefault(rules.orgs.get(org, org), []).append(org)
    taken: dict[str, dict[str, str]] = {}
    emails: dict[str, str] = {}
    for org in sorted(selected):
        target_org = rules.orgs.get(org, org)
        p.orgs[org] = target_org
        target = targets[target_org]
        # The names this import landed there and still holds; one someone registered since
        # is someone else's.
        ours = {
            name
            for name, key in target.landed
            if key.startswith(f"{source}/")
            # `<source>/<org>/<name>`: a name holds no `/`, an org may.
            and key.removeprefix(f"{source}/").rpartition("/")[0] in landing[target_org]
            and target.holds(name, key)
        }
        here = by_org.get(org, {})
        o = _Org(
            source=source,
            org=org,
            target_org=target_org,
            rules=rules,
            target=target,
            signs_in=signs_in,
            rows=here,
            selected=selected[org],
            plan=p,
            taken=taken.setdefault(target_org, {}),
            emails=emails,
            # Any name the import did not land, a deleted one or an alias included: the org's
            # end-user ids and their erasures outlive a namespace.
            shared=len(landing[target_org]) > 1 or bool(set(target.namespaces) - ours),
            revoked=revoked,
        )
        rows = o.rows
        # The rows an export writes, and no other: a checksum does not make a bundle's
        # content trusted. Another row is no landing, so neither it nor its subjects are
        # planned.
        foreign = {n for n in o.selected if n not in rows or not exported_namespace(rows[n])}
        for name in sorted(foreign):
            what = (
                "no export writes this row (a deleted one, a code index's, a mirror's or a "
                "collection's)"
                if name in rows
                else "the manifest names it, but the bundle holds no row for it"
            )
            o.problem(
                f"namespace {name!r}: {what}: export again and import the bundle the export wrote"
            )
        kept = set(o.selected) - foreign
        accounts = {n for n in kept if is_account(rows[n])}
        for name in sorted(accounts):
            _plan_account(o, name, rows[name])
        for name in sorted(kept - accounts):
            _plan_namespace(o, name)
        # An account is planned above, a problem there included.
        decided = accounts | {s.subject for s in p.subjects if s.source_org == org}
        lands = {d.source: d for d in p.namespaces if d.source_org == org}
        needed = {
            s
            for ns, kinds in subjects_by_namespace.get(org, {}).items()
            if ns not in foreign
            for kind, subs in kinds.items()
            if _needs(lands.get(ns), kind)
            for s in subs
        }
        spelled = _plan_subjects(o, accounts, sorted(needed - decided))
        _check_users(o)
        for s in p.subjects:
            if (
                s.source_org == org
                and s.action == "map"
                and revoked_subject(o.revoked, org, s.subject)
            ):
                if s.subject in accounts:
                    fix = "claim or drop it"
                elif s.subject.startswith(USER):
                    fix = "keep or drop it"
                else:
                    fix = "drop it"
                verb = "refuses sign-in by" if is_email(s.subject) else "revoked"
                o.problem(
                    f"subjects.{org}/{s.subject}: the source {verb} {s.subject!r}; mapping it "
                    f"gives its content to {s.target!r}, whose access stays: {fix}"
                )
        p.subjects.extend(spelled)  # each as its account, checked there
    # A map entry that names nothing is a typo: the plan it would have changed is not shown.
    names = {f"{org}/{n}" for org, ns in selected.items() for n in ns}
    handles = {
        f"{org}/{n}"
        for org, ns in selected.items()
        for n in ns
        if n in by_org.get(org, {}) and is_account(by_org[org][n])
    }
    known = {
        "orgs": set(selected),
        "namespaces": names,
        "subjects": handles
        | {
            f"{org}/{s}"
            for org, by_ns in subjects_by_namespace.items()
            for kinds in by_ns.values()
            for subs in kinds.values()
            for s in subs
        },
    }
    for section, keys in (
        ("orgs", rules.orgs),
        ("namespaces", rules.namespaces),
        ("subjects", rules.subjects),
    ):
        p.problems.extend(
            f"{section}.{k}: names nothing in this bundle"
            for k in sorted(set(keys) - known[section])
        )
    return p


def proposal_yaml(p: Plan) -> str:
    """The map entries that settle a plan's problems, as YAML to edit and pass back."""
    import yaml

    return str(yaml.safe_dump(p.proposals, sort_keys=True, default_flow_style=False))
