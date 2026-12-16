"""The epistemic envelope of a graph answer.

`counts_floor: true` says that every count from the call graph is a floor.
It does not say WHY this particular answer is one, or whether this one is
in fact exact. Both are knowable from what the handler already holds:

  exact        the compiler tier indexed every seed file, no call site named
               like a seed was declined by the fast-tier resolver, and no
               override seed was left without its base declaration. The
               edges ARE the callers (modulo dynamic dispatch through
               function pointers, which no static index sees).
  lower_bound  at least one of those failed; `causes` names which, as
               machine-readable tokens an agent can branch on:
                 unresolved_calls        declined sites, no definition indexed
                 ambiguous_calls         declined sites, several definitions
                 dispatch_seeds_missing  a method seed with no resolvable base
                                         in a namespace whose compiler tier
                                         carries no override relationships
                 treesitter_only_files   a seed file only the parser indexed
                 external_calls          a seed file the index holds no
                                         symbols for at all (outside the
                                         indexed prefixes, unsupported
                                         language, or an index error) —
                                         its callers are external to the graph
                 scip_stale_files        a compiler-tier edge served from a file
                                         the fast tier rewrote after the compiler
                                         tier's last run, or whose document that
                                         run skipped: its line and caller come
                                         from content that tier never saw; or a
                                         seed in such a file, whose own calls
                                         and callers may be missing, or a
                                         symbol a callees walk expanded past
                                         its seeds, whose calls may be; for an
                                         incoming answer, any file the
                                         namespace holds marked skipped, which
                                         may hold a caller no edge shows
                 truncated               the walk stopped short of the graph (a node
                                         cap, a hop read cut at its row limit, a
                                         page): the answer lists part of it

code.callers and code.impact add the cross-repository causes after the envelope is
classified, and either one makes the answer a lower bound:

                 contract_match          `repo_group` was given and the targets carry
                                         a contract key: callers in the group's other
                                         repositories are matched by contract, never
                                         bound by a graph
                 cross_repo_not_searched:<group>
                                         a call without `repo_group` whose namespace
                                         the group holds beside another repository, on
                                         a target that carries a contract key: its
                                         other repositories may call it

The `cross_repo` block itself also carries deployment_unknown (gateways and rewrites
are not seen), calls_not_extracted:<namespace> (a member holding no contract fact),
deadline (the leg ran past its deadline) and truncated. A valued cause is
`<token>:<value>`, with no space, so an agent splits it on the first `:`.

Pure: no I/O, no settings import.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Epistemic = Literal["exact", "lower_bound"]

CAUSE_UNRESOLVED = "unresolved_calls"
CAUSE_AMBIGUOUS = "ambiguous_calls"
CAUSE_DISPATCH = "dispatch_seeds_missing"
CAUSE_TREESITTER = "treesitter_only_files"
CAUSE_EXTERNAL = "external_calls"
# A constructor seed with an empty walk in a namespace whose index may lack constructor
# calls through factories (`std::make_shared<T>`): the class may be constructed on every
# other line and the graph would not know. Cleared once the tier that answers for the
# seed carries them.
CAUSE_CTOR = "ctor_edges_absent"
# A served scip edge whose file changed after the compiler tier last ran, or whose
# document that run skipped: the row survives from an older tree (its call may have
# moved or gone), so it is no proof.
CAUSE_STALE = "scip_stale_files"
# The walk stopped before the graph did: whatever else holds, the rows are part of it.
CAUSE_TRUNCATED = "truncated"
# code.test_gate and code.impact's diff shape. A changed source line sits in no
# definition the index holds (module-level code, text added above a definition, a file
# with no definition or one the index does not hold), so no definition answers for it.
# Each op counts its own: code.impact places a line the diff adds on the diff's new side,
# a C++ member line of a class body or a Python attribute or docstring line of one on the
# class, a C++ prototype on the function it declares (in a class body on the class too),
# and counts any other line of a class body outside its methods too
# (`symbol.diff.place_lines`), where code.test_gate's line touches the class.
CAUSE_UNMAPPED = "unmapped_changes"
# code.impact's diff shape. The new side of a changed source file was asked for (an open
# PR's overlay, `new_side_sha`) and not read: the lines the diff adds there are placed on
# no function, so `unmapped_changes` may be only that. A parse that raised or ran past its
# limits is this cause alone on either side: the same file parses the same way.
CAUSE_NEW_SIDE_UNREAD = "new_side_unread"
# code.impact's diff shape, with `new_side_sha`. A read of the new side failed that a
# later call may read (a git call that raised, a mirror not ready, a parse the window did
# not run or that could not run here); `new_side_unread` is also named.
CAUSE_NEW_SIDE_FAILED = "new_side_failed"
# code.impact's diff shape, with `unmapped_changes`. A file the request reads was held,
# as the re-extraction has not healed it or the namespace's state was not read, so no line
# was placed on it, and `code_extractor_rechunk_enabled` is on: a later call may place it.
CAUSE_PLACEMENT_PENDING = "placement_pending"
# code.test_gate only. No verified coverage run measured a touched definition: its status
# comes from the static graph, which cannot show that no test runs it.
CAUSE_NO_COVERAGE = "no_coverage"
# code.test_gate only, with `at_commit` older than the indexed head: the head's links,
# filtered to the test files that commit holds (the operations page, `at_commit`).
CAUSE_HEAD_LINKS = "head_links"
# The cross-repository leg (server/code/app/cross_repo.py), named in the module docstring.
CAUSE_CONTRACT_MATCH = "contract_match"
CAUSE_DEPLOYMENT_UNKNOWN = "deployment_unknown"
CAUSE_CROSS_REPO_NOT_SEARCHED = "cross_repo_not_searched"  # valued: ":<group>"
CAUSE_CALLS_NOT_EXTRACTED = "calls_not_extracted"  # valued: ":<namespace>"
CAUSE_DEADLINE = "deadline"
CAUSES: tuple[str, ...] = (
    CAUSE_UNRESOLVED,
    CAUSE_AMBIGUOUS,
    CAUSE_DISPATCH,
    CAUSE_TREESITTER,
    CAUSE_EXTERNAL,
    CAUSE_CTOR,
    CAUSE_STALE,
    CAUSE_TRUNCATED,
    CAUSE_CONTRACT_MATCH,
    CAUSE_CROSS_REPO_NOT_SEARCHED,
)


@dataclass
class Envelope:
    epistemic: str
    causes: list[str] = field(default_factory=list)


def classify(
    *,
    unresolved: int,
    ambiguous: int,
    seed_paths: list[str],
    scip_paths: set[str],
    unindexed_paths: set[str] | None = None,
    dispatch_missing: bool = False,
    ctor_edges_absent: bool = False,
    scip_stale: bool = False,
    truncated: bool = False,
) -> tuple[str, list[str]]:
    """(epistemic, causes). Order of causes is the enum order above so two
    answers with the same gaps render the same list."""
    causes: list[str] = []
    if unresolved > 0:
        causes.append(CAUSE_UNRESOLVED)
    if ambiguous > 0:
        causes.append(CAUSE_AMBIGUOUS)
    if dispatch_missing:
        causes.append(CAUSE_DISPATCH)
    unindexed = unindexed_paths or set()
    if any(p and p not in scip_paths and p not in unindexed for p in seed_paths):
        causes.append(CAUSE_TREESITTER)
    if any(p in unindexed for p in seed_paths):
        causes.append(CAUSE_EXTERNAL)
    if ctor_edges_absent:
        causes.append(CAUSE_CTOR)
    if scip_stale:
        causes.append(CAUSE_STALE)
    if truncated:
        causes.append(CAUSE_TRUNCATED)
    return ("exact" if not causes else "lower_bound"), causes


def scip_coverage_from_rows(rows: list[dict[str, Any]]) -> set[str]:
    """Paths proven compiler-indexed by rows already in hand (a symbol row
    with tier == 'scip' in that path). Whatever is not in the result is
    unproven, not disproven — the repo read settles the remainder."""
    return {
        str(r.get("path") or "")
        for r in rows
        if str(r.get("tier") or "") == "scip" and r.get("path")
    }


def envelope(
    *,
    unresolved: int,
    ambiguous: int,
    seed_paths: list[str],
    scip_paths: set[str],
    unindexed_paths: set[str] | None = None,
    dispatch_missing: bool = False,
    ctor_edges_absent: bool = False,
    scip_stale: bool = False,
    truncated: bool = False,
) -> Envelope:
    """Classify a graph answer: epistemic and causes."""
    ep, causes = classify(
        unresolved=unresolved,
        ambiguous=ambiguous,
        seed_paths=seed_paths,
        scip_paths=scip_paths,
        unindexed_paths=unindexed_paths,
        dispatch_missing=dispatch_missing,
        ctor_edges_absent=ctor_edges_absent,
        scip_stale=scip_stale,
        truncated=truncated,
    )
    return Envelope(epistemic=ep, causes=causes)
