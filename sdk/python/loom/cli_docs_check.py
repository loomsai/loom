"""`loom docs check`: the document check of what Loom stores, or of the Markdown files a
branch adds or changes before it merges, with the stored session.

  loom docs check --namespace team-arch
  loom docs check --repo widgets
  loom docs check docs/specs/auth.md --repo widgets
  loom docs check --changed [<base>] [--codes anchor_broken,document_link_broken]
  loom docs check --local docs/ README.md

A stored check reads a namespace (--namespace), a repository's documents (--repo) or one
document, and prints every finding with every place it names: anchors that resolve to
nothing, anchor declarations a write could not use, links to Loom documents that do not
exist for you, built-from sources that are gone, repositories whose marks were mostly
confirmed, near-duplicate sections and documents or sections over their size budget.

--changed sends the Markdown files the branch adds or changes since its merge base with
<base> (default: the checkout's trunk), and the untracked ones; --local the Markdown files
at or under the paths. Loom parses each as the repository mirror would, against the
trunk's indexed code, and stores nothing. A broken anchor that names a file, glob or
symbol the branch brings resolves after merge and does not count, nor does a link to a
file the checkout holds. Only anchor_invalid, anchor_broken and document_link_broken are
checked this way, and --codes may name only those. Without the base, --local counts only
untracked files as the branch's for a symbol anchor.

--codes names the findings that count (default: anchor_broken, anchor_invalid,
derived_from_gone, document_link_broken); the others are printed and do not count. What
a finding did not check (documents whose parse record is too old, a read cut short) is
printed under it.

Exit 0 when no finding of --codes counts, 1 when one does, 2 when the check could not
run or a code of --codes was not checked: a usage error, a code --changed or --local does
not check, a file over 1 MiB, an unknown repository, a base --changed cannot find, a
refusal of the server, or a server that does not support the check.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loom import _checkout
from loom.cli_docs import (
    CLI_TEXT,
    EXIT_FAILED,
    EXIT_NEGATIVE,
    EXIT_OK,
    REPO_HELP,
    Stop,
    add_command,
    in_repository_org,
    line,
    repository,
    resolve_document,
    say,
    say_text,
    warn,
)
from loom.cli_docs_marks import COMMIT_CHARS
from loom.cli_output import print_notes
from loom.errors import NotAppliedError

if TYPE_CHECKING:
    from loom.agent import Agent

OP = "knowledge.inspect"
# The server's codes (`check_rules`), copied: a test holds them equal.
ALL_CODES = (
    "anchor_broken",
    "anchor_invalid",
    "document_link_broken",
    "derived_from_gone",
    "anchor_precision_low",
    "near_duplicate_sections",
    "document_over_budget",
    "section_over_budget",
)
DEFAULT_CODES = ("anchor_broken", "anchor_invalid", "derived_from_gone", "document_link_broken")
CHECKOUT_CODES = ("anchor_invalid", "anchor_broken", "document_link_broken")
# The reasons an unresolved anchor was compared at no indexed head (the server's
# `NOT_BROKEN_REASONS`, copied: a test holds them equal); its words say so.
NOT_COMPARED_REASONS = ("repository_unknown", "not_indexed", "no_repository_scope")
MARKDOWN_SUFFIXES = (".md", ".markdown")
BATCH_ENTRIES = 50  # the server's bound on one call's texts
BATCH_BYTES = 1_048_576  # and on their UTF-8 bytes
PAGE = 100  # the places one call lists
# The size budgets, sent so a server that does not apply them says so.
BUDGETS = {"document_budget_bytes": 32_768, "section_budget_bytes": 8_192}


def _codes(text: str) -> tuple[str, ...]:
    codes = tuple(dict.fromkeys(c.strip() for c in text.split(",") if c.strip()))
    unknown = [c for c in codes if c not in ALL_CODES]
    if unknown or not codes:
        raise argparse.ArgumentTypeError(
            f"unknown code {', '.join(unknown) or '(none)'}; the codes are {', '.join(ALL_CODES)}"
        )
    return codes


def add_check_parser(actions: Any, common: argparse.ArgumentParser) -> None:
    p = add_command(
        actions,
        common,
        "check",
        "check stored documents, or the Markdown files of this checkout before they merge",
        description=__doc__,
    )
    p.add_argument(
        "target",
        nargs="?",
        metavar="document",
        help="one document: its source_uri, knowledge address, or with --repo its path",
    )
    p.add_argument(
        "--repo",
        type=_checkout.without_user_info,
        help=f"{REPO_HELP} (checkout modes: default its origin)",
    )
    p.add_argument(
        "--changed",
        nargs="?",
        const="",
        metavar="BASE",
        help="check the Markdown files this branch adds or changes since BASE (default: the "
        "checkout's trunk)",
    )
    p.add_argument(
        "--local", nargs="+", metavar="PATH", help="check the Markdown files at or under PATH"
    )
    p.add_argument(
        "--codes",
        type=_codes,
        metavar="CODE,...",
        help=f"the findings that count (default: {','.join(DEFAULT_CODES)}; with --changed "
        f"or --local, only {','.join(CHECKOUT_CODES)})",
    )


async def run_check(args: argparse.Namespace, agent: Agent) -> int:
    """Run the check the arguments name; its exit code."""
    checkout = args.changed is not None or args.local is not None
    if checkout and (args.target or args.namespace or (args.changed is not None and args.local)):
        warn("cli.check.checkout_usage")
        return EXIT_FAILED
    # a code the checkout check does not run would never count: asked for, it is refused
    if checkout and (unchecked := [c for c in args.codes or () if c not in CHECKOUT_CODES]):
        warn(
            "cli.check.checkout_codes",
            codes=", ".join(unchecked),
            checked=", ".join(CHECKOUT_CODES),
        )
        return EXIT_FAILED
    codes = args.codes or DEFAULT_CODES
    if checkout:
        return await _check_checkout(args, agent, codes)
    if not (args.target or args.repo or args.namespace):
        warn("cli.check.usage")
        return EXIT_FAILED
    if args.repo and args.namespace:
        warn("cli.scope_usage", cmd="check")
        return EXIT_FAILED
    return await _check_stored(args, agent, codes)


# ---------------------------------------------------------------- stored documents


@dataclass
class _Report:
    """What the calls of a stored check answered."""

    first: dict[str, Any]
    findings: dict[str, dict[str, Any]]  # code -> its finding, every page's places joined
    # code -> why it was not checked: skipped twice, or not applying to the report
    not_checked: dict[str, str] = field(default_factory=dict)
    # code -> what its rule ran without checking, as `skipped` said it
    notes: dict[str, list[str]] = field(default_factory=dict)
    answers: list[dict[str, Any]] = field(default_factory=list)

    def keep(self, answer: dict[str, Any]) -> None:
        """Keep a call's answer, and its `skipped` lines of the codes it ran, once each:
        what those rules did not check."""
        self.answers.append(answer)
        ran = (answer.get("coverage") or {}).get("rules_run") or ()
        for code, reason in _skipped(answer):
            if code in ran and reason not in self.notes.setdefault(code, []):
                self.notes[code].append(reason)


async def _check_stored(args: argparse.Namespace, agent: Agent, codes: Sequence[str]) -> int:
    row = await repository(agent, args.repo, cmd="check") if args.repo and not args.target else None
    if row is not None:
        in_repository_org(agent, row)
        namespace, source_uri = row["namespace"], ""
    elif args.target:
        namespace, source_uri = await resolve_document(
            agent, args.target, cmd="check", repo=args.repo or "", namespace=args.namespace or ""
        )
    else:
        namespace, source_uri = agent.namespace, ""
    base = {"namespace": namespace, **({"source_uri": source_uri} if source_uri else {})}
    report = await _stored_report(agent, base)
    counted = [c for c in codes if report.findings.get(c, {}).get("count", 0) > 0]
    failed = any(c in report.not_checked for c in codes)
    code = EXIT_FAILED if failed else EXIT_NEGATIVE if counted else EXIT_OK
    if args.json:
        return _print_json("stored", report.answers, counted, code)
    say("cli.check.header", target=source_uri or namespace)
    for finding in report.findings.values():
        _print_finding(
            finding, counts=finding["code"] in codes, notes=report.notes.get(finding["code"], ())
        )
    for not_checked, reason in report.not_checked.items():
        say("cli.check.not_checked", code=not_checked, reason=reason)
    if row is not None:
        _print_repository(report.first, row)
    if source_uri:
        _print_anchors(report.first)
    else:
        _print_anchor_totals(report.first)
    _print_summary(counted)
    print_notes(*report.answers)
    return code


def _print_json(
    mode: str, answers: Sequence[Mapping[str, Any]], counted: Sequence[str], code: int
) -> int:
    """--json's one object: the calls' answers, the codes that counted and the exit code;
    `code`."""
    print(json.dumps({"mode": mode, "answers": answers, "counted": counted, "exit": code}))
    return code


async def _stored_report(agent: Agent, base: Mapping[str, Any]) -> _Report:
    """The whole report: the namespace's or the document's, a code skipped there asked
    again on its own, a code that does not apply to it not checked, and every page of
    every finding."""
    first = await agent.call(OP, {**base, "sample_limit": PAGE, **BUDGETS})
    coverage = first.get("coverage") or {}
    ran = coverage.get("rules_run") or ()
    skipped = {c for c in coverage.get("rules_skipped") or () if c in ALL_CODES}
    # a code that does not apply to the report is named in `skipped` alone: not checked
    inapplicable: dict[str, str] = {}
    for code, reason in _skipped(first):
        if code not in ran and code not in skipped:
            inapplicable.setdefault(code, reason)
    if missing := [c for c in ALL_CODES if c not in {*ran, *skipped, *inapplicable}]:
        warn("cli.check.code_missing", code=missing[0])
        raise Stop(EXIT_FAILED)
    report = _Report(first, _by_code(first), inapplicable)
    report.keep(first)
    for code in sorted(skipped, key=ALL_CODES.index):
        again = await agent.call(OP, {**base, "finding": code, "sample_limit": PAGE})
        report.keep(again)
        if code in ((again.get("coverage") or {}).get("rules_run") or ()):
            report.findings = _by_code(
                {"findings": [*report.findings.values(), *again["findings"]]}
            )
        else:
            report.findings.pop(code, None)
            reasons = [r for c, r in _skipped(again) if c == code]
            report.not_checked[code] = reasons[0] if reasons else "skipped"
    for code, finding in report.findings.items():
        await _all_pages(agent, base, code, finding, report)
    return report


async def _all_pages(
    agent: Agent, base: Mapping[str, Any], code: str, finding: dict[str, Any], report: _Report
) -> None:
    """Join every later page of `finding`'s places to it."""
    cursor = finding.get("next_sample_cursor")
    while cursor:
        page = await agent.call(
            OP, {**base, "finding": code, "sample_cursor": cursor, "sample_limit": PAGE}
        )
        report.keep(page)
        more = _by_code(page).get(code) or {}
        finding["sections"] = [*(finding.get("sections") or ()), *(more.get("sections") or ())]
        cursor = more.get("next_sample_cursor")


def _by_code(answer: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The answer's document-check findings by code, in the check's order."""
    found = {f["code"]: dict(f) for f in answer.get("findings") or () if f["code"] in ALL_CODES}
    return {c: found[c] for c in ALL_CODES if c in found}


def _skipped(answer: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(code, reason) of each `<code>: <reason>` line of the answer's `skipped` that names
    a document-check code, in order."""
    lines = (str(text).partition(": ") for text in answer.get("skipped") or ())
    return [(code, reason) for code, sep, reason in lines if sep and code in ALL_CODES]


def _print_finding(finding: Mapping[str, Any], *, counts: bool, notes: Iterable[str]) -> None:
    count = int(finding.get("count") or 0)
    status = CLI_TEXT["cli.check.counts" if counts else "cli.check.not_counted"] if count else ""
    # anchor_precision_low counts the repositories it found low; every other code, documents
    by_repository = finding["code"] == "anchor_precision_low"
    say(
        "cli.check.finding_repositories" if by_repository else "cli.check.finding",
        code=finding["code"],
        severity=finding.get("severity", ""),
        count=count,
        status=f"  {status}" if status else "",
    )
    for note in notes:
        say("cli.check.note", note=note)
    for place in finding.get("sections") or ():
        where = _where(place["source_uri"], place.get("section", ""), place.get("line", 0))
        if place.get("boilerplate"):
            key = "cli.check.place_boilerplate"
        else:
            key = "cli.check.place_group" if place.get("group") else "cli.check.place"
        say(key, where=where, detail=place.get("detail", ""), group=place.get("group"))
    for low in finding.get("repositories") or ():
        say("cli.check.low", repo=low["repo"], value=low["value"], share=_share(low["precision"]))
        say("cli.check.remedy", remedy=low.get("remedy", ""))
    if count:
        say("cli.check.remedy", remedy=finding.get("remedy", ""))


def _where(uri: str, section: str, line_no: int | None = 0) -> str:
    at = f"{uri}:{line_no}" if line_no else uri
    return f"{at} › {section}" if section else at


def _share(value: float | None) -> str:
    return "–" if value is None else f"{round(value * 100)}%"


def _print_repository(first: Mapping[str, Any], row: Mapping[str, Any]) -> None:
    """The repository's check state and its flag precision, as the report served them."""
    rid = (row.get("documents") or {}).get("repo_id")
    for repo in first.get("repositories") or ():
        checked = repo.get("checked") or {}
        if repo.get("repo") != rid and checked.get("code_namespace") != row["namespace"]:
            continue
        if checked.get("note"):
            print(line(checked["note"]))
        precision = repo.get("precision") or {}
        buckets = [
            f"{b['value']} {_share(b.get('precision'))} ({b['by_text'] + b['by_confirm']})"
            for b in precision.get("buckets") or ()
            if b["dimension"] in ("channel", "change_kind")
        ]
        if buckets:
            days = precision.get("window_days", 30)
            say("cli.check.precision", days=days, buckets=" · ".join(buckets))
            confirms = precision.get("confirms") or {}
            say(
                "cli.check.confirms",
                n=confirms.get("confirms", 0),
                share=_share(confirms.get("agent_share")),
                days=days,
                old=precision.get("open_over_window", 0),
            )


def _print_anchors(first: Mapping[str, Any]) -> None:
    for doc in (first.get("listed") or ())[:1]:
        for a in doc.get("anchors") or ():
            where = a.get("section") or CLI_TEXT["cli.location_document"]
            say("cli.check.anchor", where=where, **_anchor_fields(a))


def _print_anchor_totals(first: Mapping[str, Any]) -> None:
    """The namespace's live anchors by state and channel: a finding names only the
    broken ones."""
    totals = first.get("anchors") or {}
    counts = [f"{t['state']} {t['channel']} {t['anchors']}" for t in totals.get("anchors") or ()]
    if counts:
        say(
            "cli.check.anchor_totals",
            n=totals.get("anchored_documents") or 0,
            totals=" · ".join(counts),
        )


def _anchor_fields(anchor: Mapping[str, Any]) -> dict[str, str]:
    reason = anchor.get("reason") or ""
    state = reason if reason in ("ambiguous", *NOT_COMPARED_REASONS) else anchor["state"]
    words = CLI_TEXT.get(f"cli.check.state.{state}", state)
    return {
        "declared": anchor["declared"],
        "channel": anchor["channel"],
        "kind": anchor["kind"],
        "state": words,
    }


def _print_summary(counted: Sequence[str]) -> None:
    if counted:
        say("cli.check.summary", n=len(counted), codes=", ".join(counted))
    else:
        say("cli.check.summary_clean")


# ---------------------------------------------------------------- a checkout's Markdown


@dataclass(frozen=True)
class _Checkout:
    """What a check of a checkout's texts reads of the checkout."""

    root: str
    changed: frozenset[str]  # paths the branch adds or changes, and the untracked ones
    listing: frozenset[str]  # every path git tracks or would track

    def holds(self, path: str) -> bool:
        """Whether `path` (from the root) is a file the branch brings when it merges: one
        git tracks or would track (an ignored file stays behind), present inside the
        checkout."""
        full = os.path.join(self.root, path)
        return path in self.listing and _inside(self.root, path) and os.path.isfile(full)


def _inside(root: str, path: str) -> bool:
    real_root = os.path.realpath(root)
    real = os.path.realpath(os.path.join(root, path))
    return os.path.commonpath([real_root, real]) == real_root


def resolves_after_merge(anchor: Mapping[str, Any], checkout: _Checkout) -> bool:
    """Whether a broken anchor names what the branch brings: a file the checkout holds, a
    glob some file of it matches, or a symbol in a file the branch adds or changes (a
    `#Name` symbol names no file, so it never does)."""
    kind, path = anchor["anchor"]["kind"], anchor.get("declared_path") or ""
    if kind == "file":
        return bool(path) and checkout.holds(path)
    if kind == "glob":
        try:
            pattern = re.compile(anchor.get("glob_re2") or "")
        except re.error:
            return False
        return bool(anchor.get("glob_re2")) and any(pattern.search(p) for p in checkout.listing)
    return bool(path) and path in checkout.changed


@dataclass(frozen=True)
class _Text:
    path: str
    content: str
    size: int  # UTF-8 bytes


async def _check_checkout(args: argparse.Namespace, agent: Agent, codes: Sequence[str]) -> int:
    checkout = _read_checkout(args.changed, local=args.local is not None)
    paths = checkout.changed if args.local is None else _local(args.local)
    files = sorted(p for p in paths if p.lower().endswith(MARKDOWN_SUFFIXES))
    if not files:
        say_text(args, "cli.check.no_files")
        return _print_json("checkout", [], [], EXIT_OK) if args.json else EXIT_OK
    ref = args.repo or _checkout.origin_repo(checkout.root)
    if not ref:
        warn("cli.repo_needed", cmd="check")
        return EXIT_FAILED
    row = await repository(agent, ref, cmd="check")
    in_repository_org(agent, row)
    repo = row["namespace"]
    texts, error = _texts(checkout, files)
    answers = [await _check_batch(agent, repo, batch) for batch in _batches(texts)]
    results = [r for a in answers for r in a["check_results"]]
    unknown = sorted({r["repo"] for r in results if not r["known"]})
    for ref in unknown:
        warn("cli.repo_unknown", cmd="check", ref=ref)
    known = [r for r in results if r["known"]]
    lines = [_file_lines(r, checkout) for r in known]
    found = {x.code for file_lines in lines for x in file_lines}
    counted = [c for c in codes if c in found]
    code = EXIT_FAILED if error or unknown else EXIT_NEGATIVE if counted else EXIT_OK
    if args.json:
        return _print_json("checkout", answers, counted, code)
    if known:
        commit = str(known[0].get("indexed_commit") or "")[:COMMIT_CHARS]
        say(
            "cli.check.checkout_header",
            repo=repo,
            n=len(known),
            commit=commit or CLI_TEXT["cli.check.not_indexed"],
        )
    for result, file_lines in zip(known, lines, strict=True):
        _print_file(result, file_lines, codes)
    # what a call did not check: links past its bounds
    for note_code, note in dict.fromkeys(n for a in answers for n in _skipped(a)):
        say("cli.check.text_note", code=note_code, note=note)
    _print_summary(counted)
    print_notes(*answers)
    return code


async def _check_batch(agent: Agent, repo: str, batch: Sequence[_Text]) -> dict[str, Any]:
    texts = [{"repo": repo, "repo_path": t.path, "content": t.content} for t in batch]
    answer = await agent.call(OP, {"namespace": repo, "check_texts": texts, "sample_limit": 0})
    if "check_results" not in answer:
        raise NotAppliedError("", ("check_texts",))
    return answer


def _read_checkout(changed: str | None, *, local: bool) -> _Checkout:
    """The checkout holding the current directory, with the paths its branch changed
    since its merge base with `changed` (default: its trunk). Under --local (`local`)
    those paths only tell which symbol anchors resolve after merge, so a base the
    checkout does not hold leaves the untracked files alone as changed."""
    root = _checkout.toplevel()
    if root is None:
        warn("cli.check.no_checkout")
        raise Stop(EXIT_FAILED)
    base = changed or _checkout.trunk_ref(root)
    since = _checkout.branch_base(root, base)
    if since is None and not local:
        warn("cli.check.no_base", base=base)
        raise Stop(EXIT_FAILED)
    if since is None:
        warn("cli.check.local_no_base", base=base)
        found = _checkout.listed_files(root, others_only=True)
    else:
        found = _checkout.changed_files(root, since)
    listing = _checkout.listed_files(root)
    if found is None or listing is None:
        warn("cli.check.git_failed")
        raise Stop(EXIT_FAILED)
    return _Checkout(root, frozenset(found), frozenset(listing))


def _local(paths: Sequence[str]) -> list[str]:
    found = _checkout.listed_files(None, paths)
    if found is None:
        warn("cli.check.git_failed")
        raise Stop(EXIT_FAILED)
    return found


def _texts(checkout: _Checkout, paths: Iterable[str]) -> tuple[list[_Text], bool]:
    """The text of each file, and whether one could not be checked: a file over
    BATCH_BYTES, or one whose real path is outside the checkout. A path git lists that
    is gone from the working tree is left out, and so, by name, is a symbolic link to
    nothing: neither holds a text."""
    texts: list[_Text] = []
    error = False
    for path in paths:
        full = os.path.join(checkout.root, path)
        if not os.path.lexists(full):
            continue
        if not os.path.exists(full):
            warn("cli.check.dangling", path=path)
            continue
        if not checkout.holds(path):
            warn("cli.check.outside", path=path)
            error = True
            continue
        with open(full, "rb") as f:
            data = f.read(BATCH_BYTES + 1)
        # as the repository mirror reads a file; a replaced byte only adds bytes
        content = data.decode("utf-8", "replace")
        size = len(content.encode("utf-8"))
        if size > BATCH_BYTES:
            warn("cli.check.too_large", path=path)
            error = True
            continue
        texts.append(_Text(path, content, size))
    return texts, error


def _batches(texts: Sequence[_Text]) -> list[list[_Text]]:
    """`texts` in order, packed greedily into calls of at most BATCH_ENTRIES texts and
    BATCH_BYTES bytes."""
    out: list[list[_Text]] = []
    size = 0
    for t in texts:
        if not out or len(out[-1]) == BATCH_ENTRIES or size + t.size > BATCH_BYTES:
            out.append([])
            size = 0
        out[-1].append(t)
        size += t.size
    return out


@dataclass(frozen=True)
class _Line:
    """One line of a checked file: the code of the finding it counts ('' for an anchor
    that resolves, or resolves after merge) and its `CLI_TEXT` line."""

    code: str
    key: str
    fields: dict[str, Any]


def _file_lines(result: Mapping[str, Any], checkout: _Checkout) -> list[_Line]:
    path = result["repo_path"]
    out = [_anchor_line(path, a, checkout) for a in result.get("anchors") or ()]
    for w in result.get("warnings") or ():
        fields = {"where": _where(path, w.get("section", "")), "text": w.get("text", "")}
        out.append(_Line("anchor_invalid", "cli.check.text_warning", fields))
    for link in result.get("links_broken") or ():
        target = link.get("target_path") or ""
        if target and checkout.holds(target):
            continue  # a link to a file the checkout holds exists once the branch merges
        where = _where(path, link.get("section", ""), link.get("line", 0))
        out.append(
            _Line(
                "document_link_broken",
                "cli.check.text_link",
                {"where": where, "link": link["link"]},
            )
        )
    return out


def _anchor_line(path: str, anchor: Mapping[str, Any], checkout: _Checkout) -> _Line:
    """Each anchor of a checked file is printed; a broken one counts unless what it names
    is the branch's."""
    fields = {"where": _where(path, anchor.get("section", "")), **_anchor_fields(anchor["anchor"])}
    if anchor.get("finding") != "anchor_broken":
        return _Line("", "cli.check.anchor", fields)
    if resolves_after_merge(anchor, checkout):
        return _Line("", "cli.check.text_resolves", fields)
    return _Line("anchor_broken", "cli.check.text_anchor", fields)


def _print_file(result: Mapping[str, Any], lines: Sequence[_Line], codes: Sequence[str]) -> None:
    key = "cli.check.file" if result.get("selected") else "cli.check.file_not_selected"
    say(key, path=result["repo_path"])
    for x in lines:
        status = ""
        if x.code:
            status = CLI_TEXT["cli.check.counts" if x.code in codes else "cli.check.not_counted"]
        say(x.key, code=x.code, status=f"  {status}" if status else "", **x.fields)
