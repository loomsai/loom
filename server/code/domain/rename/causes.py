"""Every verdict, target scope and cause a rename reply can carry, in closed sets, with the
next step for each cause.

A reply states each cause's step once in `next_steps`, however many sites carry it.
`<new>` in a step is the new name and `<language>` the target's language.
"""

from __future__ import annotations

from collections.abc import Iterable

# The reply's `RenameVerdict` and `RenameTarget.scope` values. Another build's cached plan
# may hold one this build lacks.
VERDICTS = frozenset(
    {
        "complete",
        "review_unresolved",
        "capped",
        "invalid_identifier",
        "shadowing",
        "ambiguous",
        "unavailable",
    }
)
SCOPES = frozenset({"module", "member", "nested"})
# The verdicts whose reply carries the plan's diff, and a patch_command when it edits a
# file; any other abstains.
DIFF_VERDICTS = frozenset({"complete", "review_unresolved"})
# Why one site is in `unresolved` rather than in the diff.
SITE_CAUSES = frozenset(
    {
        "dynamic_dispatch",
        "name_in_string",
        "annotation_string",
        "unbound_import",
        "star_import",
        "weak_binding",
        "fixture_request",
        "ambiguous_binding",
        "rebound_name",
        "dynamic_scope",
        "structural_member",
        "keyword_argument",
        "override_family",
        "external_base",
        "commonjs_module",
        "changed_since_index",
        "index_stale_file",
        "parse_failed",
        "parse_deadline",
        "unsupported_file",
        "outside_index",
        "file_too_large",
        "not_utf8",
        "file_not_edited",
        "shadowing",
    }
)
# Over a cap: the verdict is `capped` and the reply has no diff.
CAPPED = frozenset(
    {"files_capped", "edits_capped", "candidates_capped", "bytes_capped", "unresolved_capped"}
)
# The plan keeps its diff, but it is never `complete`: evidence was cut short, or a
# TypeScript or JavaScript plan is bound by scope rules and the index, which structural
# typing, declaration merging and module interop can get past (`scope_only`).
BLOCKING = frozenset(
    {
        "candidates_from_index",
        "edges_capped",
        "name_too_common",
        "new_name_too_common",
        "scope_only",
    }
)
# Stored with the plan: true of every page.
PLAN_CAUSES = CAPPED | BLOCKING | {"mentions_capped"}
# Set per reply, never stored: they depend on the page or on include_mentions.
REPLY_CAUSES = frozenset({"crlf_file", "diff_over_reply_size", "mentions_unlisted"})
_UNAVAILABLE = frozenset(
    {
        "no_index_head",
        "language_unsupported",
        "kind_unsupported",
        "parser_unavailable",
        "no_mirror",
        "mirror_behind",
        "definition_not_placed",
    }
)
_INVALID = frozenset(
    {"same_name", "not_an_identifier", "reserved_word", "dunder_name", "mangled_name", "not_nfkc"}
)
# A refusal carries no diff and one unresolved entry at the definition, with its cause.
REFUSAL_CAUSES = _UNAVAILABLE | _INVALID
VERDICT_OF_REFUSAL: dict[str, str] = dict.fromkeys(sorted(_UNAVAILABLE), "unavailable") | (
    dict.fromkeys(sorted(_INVALID), "invalid_identifier")
)
# A file with one of these sites keeps none of its edits: a partly renamed file does not
# parse or resolve, and its sites have to be renamed by hand anyway. `ambiguous_binding`
# counts only on an occurrence of a target variable.
ATOMIC_CAUSES = frozenset(
    {
        "rebound_name",
        "dynamic_scope",
        "ambiguous_binding",
        "changed_since_index",
        "index_stale_file",
        "parse_failed",
        "not_utf8",
        "file_too_large",
        "parse_deadline",
    }
)

_EDITOR = "Use your editor's rename."
_TOO_LARGE = "Too large for one plan; use your editor's rename."

NEXT_STEP: dict[str, str] = {
    "dynamic_dispatch": "The receiver's type is not known here; if it is the target's owner,"
    " rename this site too.",
    "name_in_string": "A lookup by name; update the string if it means this symbol.",
    "annotation_string": "A string annotation names it; update the annotation.",
    "unbound_import": "This import may not bind the target: its module is not indexed or not"
    " read, hands the name out dynamically, or another binding of the name may replace it;"
    " check what it imports.",
    "star_import": "A star import may supply the name here, or <new> once renamed; import it"
    " by name, or rename the site if it is the target, and check this file's uses of <new>.",
    "weak_binding": "Only a low-confidence edge binds this site; check it.",
    "fixture_request": "pytest picks this fixture by name when the test runs; rename the"
    " request if it should keep using the renamed fixture.",
    "ambiguous_binding": "The index binds this line to another definition of the name too;"
    " check it.",
    "rebound_name": "The name is bound here other than by the target's declaration, or as"
    " both a type and a value; rename it in your editor.",
    "dynamic_scope": "Code in this file may bind names by computed ones (`exec`, `setattr`,"
    " `globals()`, a JavaScript `with`); rename it in your editor.",
    "structural_member": "An object literal may implement the type; rename the key if it does.",
    "keyword_argument": "A keyword argument may set this field;"
    " rename it if the call builds the owner.",
    "override_family": "Another class in the hierarchy defines this member;"
    " rename the family together in your editor.",
    "external_base": "A base class outside the index may define this member;"
    " check before renaming.",
    "commonjs_module": "CommonJS exports, requires and dynamic imports are not bound;"
    " edit them together.",
    "changed_since_index": "This file differs locally from as_of;"
    " rename this site after applying the diff.",
    "index_stale_file": "The index has not read this file at as_of yet; call again after it"
    " refreshes, or rename it in your editor.",
    "parse_failed": "The file does not parse cleanly; rename it in your editor.",
    "parse_deadline": "Not parsed within this call; call again: parsed files are cached.",
    "unsupported_file": "The plan does not parse this file type; rename it in your editor.",
    "outside_index": "The file holds the name but is not indexed; rename it in your editor.",
    "file_too_large": "Over the index's file size limit; rename it in your editor.",
    "not_utf8": "Not UTF-8 text; rename it in your editor.",
    "file_not_edited": "Another site in this file is unresolved, so the diff leaves the file"
    " alone; rename its sites in your editor.",
    "shadowing": "Pick another name, or rename the existing <new> first.",
    "candidates_from_index": "The mirror search timed out and the index chose the files,"
    " which can miss some; call again, or grep for the old name after applying.",
    "edges_capped": "The index holds more edges than one plan reads;"
    " review the diff before applying it.",
    "name_too_common": "Too many definitions share this name for one edge read, so only"
    " the target's own edges were read; review the diff before applying it.",
    "new_name_too_common": "Too many definitions share <new> to check each for a collision;"
    " check the owner's classes and fixtures for <new> before applying.",
    "scope_only": "This plan is bound by scope, not by a type checker: run the project's"
    " type check and tests after applying.",
    "mentions_capped": "More mentions exist than the reply lists; after applying,"
    " run local_check or grep for the old name.",
    "mentions_unlisted": "Comments, strings or docs still name it;"
    " call again with include_mentions=true to list them.",
    "crlf_file": "A file on this page has CRLF line endings, which a typed patch loses;"
    " apply with patch_command.",
    "diff_over_reply_size": "This file's diff is too large for one reply; apply with"
    " patch_command, or call over HTTP with format=patch.",
    "same_name": "<new> is already its name; choose another <language> identifier.",
    "not_an_identifier": "<new> is not a <language> identifier; choose one that is.",
    "reserved_word": "A reserved <language> word is never renamed to or from;"
    " choose another identifier.",
    "dunder_name": "Names that start and end with __ are protocol names the language calls"
    " itself; rename an ordinary name instead.",
    "mangled_name": "A leading __ on a class member turns name mangling on or off;"
    " give both names a leading __ or neither.",
    "not_nfkc": "<language> reads <new> as its NFKC form; use that spelling.",
    "mirror_behind": "Call again shortly; this host's mirror is fetching.",
    **dict.fromkeys(sorted(_UNAVAILABLE - {"mirror_behind"}), _EDITOR),
    **dict.fromkeys(sorted(CAPPED), _TOO_LARGE),
}

_LANGUAGE_NAMES = {
    "python": "Python",
    "typescript": "TypeScript",
    "tsx": "TypeScript",
    "javascript": "JavaScript",
}


def next_steps(causes: Iterable[str], *, new: str, lang: str) -> dict[str, str]:
    """cause -> its step, once per cause, in first-seen order."""
    language = _LANGUAGE_NAMES.get(lang, lang)
    return {
        c: NEXT_STEP[c].replace("<language>", language).replace("<new>", new)
        for c in dict.fromkeys(causes)
    }
