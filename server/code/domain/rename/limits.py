"""The caps of one rename plan: each bounds one build's work or the size of one reply,
page or cache row. Past one whose cause is in `causes.CAPPED`, the plan has no diff and
sends the caller to an editor, which no larger value would make safer."""

from __future__ import annotations

MAX_EDIT_FILES = 200  # not a setting: past it, capped; a partial rename does not compile
MAX_EDITS = 2_000  # not a setting: past it, capped; a partial rename does not compile
MAX_GREP_PATHS = 2_000  # not a setting: the mirror grep's path cap; past it, candidates_capped
MAX_CANDIDATE_FILES = 600  # not a setting: past it, candidates_capped; 600 fill the parse window
# Code candidates past it are bytes_capped; text and notebooks past what they leave are unread.
MAX_READ_BYTES = 32 * 2**20  # not a setting: blob bytes one build reads, its manifests aside
MAX_MANIFEST_BYTES = 4 * 2**20  # not a setting: manifest bytes one build reads for import roots
MAX_UNRESOLVED = 200  # not a setting: page 1 lists all unresolved sites; past it, unresolved_capped
MAX_MENTIONS = 200  # not a setting: mentions a plan keeps; mentions_count holds the rest
MAX_MENTION_FILES = 200  # not a setting: past it, mentions_capped; mentions never block a plan
MAX_SAME_NAME_DEFS = 500  # not a setting: edges_for_symbols reads at most 500 ids
MAX_EDGE_ROWS = 20_000  # not a setting: edge rows one build reads; at it, edges_capped
MAX_RECEIVER_ROOTS = 64  # not a setting: each adds a scan per file; past it, receivers are unknown
MAX_FAMILY = 200  # not a setting: bounds the inherits-edge read of each hierarchy level
FAMILY_DEPTH = 3  # inherits edges followed from the owner
# Files one plan reads beyond its candidates: those its module sets import through, a
# module target's files that star-import a file of its set, and a member target's subclass
# files, read for their bases. Past it, an import through one is unbound_import, a star
# importer is a star_import site and a subclass's bases are unknown.
MAX_FOLLOW = 50  # not a setting: each is one more blob read and parse of one build
# Rounds of reading the files module sets follow and planning again, each a blob read and
# an include-edge read in the build deadline, and for a module target a read of the edges
# into its set, whose files one mirror grep per commit answers for; module_set's own loop
# runs to its fixpoint.
MODULE_ROUNDS = 4
MAX_CANDIDATES = 20  # not a setting: bounds one ambiguous reply; a caller picks one symbol_id
MAX_CONFLICTS = 20  # not a setting: one conflict refuses the plan; more only lengthen the reply
PAGE_TOKENS = 8_000  # diff tokens one page carries
FIRST_PAGE_MIN_TOKENS = 2_000  # diff tokens page 1 keeps however long its lists are
SITE_TEXT_MAX = 100  # not a setting: line text in a site or mention; path:line locates the rest
UNRESOLVED_MAX_CHARS = 20_000  # not a setting: the serialized unresolved list page 1 holds
MENTIONS_MAX_CHARS = 8_000  # not a setting: the serialized mentions list page 1 holds
PARSE_WINDOW_S = 2.5  # not a setting: parse time one build spends; the rest is parse_deadline
BUILD_DEADLINE_S = 4.0  # not a setting: under code.rename_plan's 5,000 ms p99 budget
