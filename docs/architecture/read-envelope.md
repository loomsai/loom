# Read envelope

`server/core/read_envelope.py` defines one set of models for a read answer that says what
it covered, where it was cut or how to read the rest. The answers about another time carry
its `Coverage` block; an op adopts the other fields as it fills them. This page explains
the rules those models hold, why the module does no I/O, and how a continuation and the
digest of who asks are built. The fields themselves are listed in the
[read envelope reference](../reference/read-envelope.md).

## One model for every coverage block

`Coverage` serves both kinds of read. An answer about another time sets its past-time
fields through `server.core.past_time.build_coverage`, and a read of the present sets its
legs, sources and counts. One wrap serializer (`Coverage._one_shape`) picks the shape from
`clock`:

- With `clock` set, the block dumps the past-time keys in their fixed order, nulls kept,
  and adds a present-time field only when it is set. A client that compares dumps of a
  past-time answer sees the same keys whatever else the model defines.
- Without `clock`, the block dumps `complete`, `legs`, `sources`, `withheld`, `trimmed`
  and `summary`, adds the other present-time fields when set, and never a past-time key.

The JSON schema is generated in validation mode, so the generated SDK types carry every
field, with the past-time ones optional.

`complete`, the summary sentence and the summary view are computed in one place,
`finish_coverage`, from the legs, sources and counts. A read adds what it learned through
`coverage_add_leg`, `coverage_withhold` and `coverage_trim`, then finishes the block once.
The summary sentence reads codes through three word maps, `LEG_WORDS`, `STATE_WORDS` and
`REASON_WORDS`, so a person reads words while an agent reads the codes in `legs`. A leg
that was not searched reads `<leg words> (<state words>[: <reason words>])`; a partly
searched leg, or one the request skipped, reads `<leg words> (<reason words>)`. A state or
a reason with no words adds nothing, and with neither the parenthesis is left out
(`leg_phrase`). A new leg reason needs its words in the same change;
`tests/unit/test_read_envelope.py` fails otherwise.

The words live only in `read_envelope.py`. The dashboard bundle cannot import the module,
so `scripts/codegen/coverage_words.py` writes the word maps, `LIVE_LEG_WORDS`,
`NARROWING_REASONS`, `ABSENCE_SENTENCE` and the ports of `leg_words` and `leg_phrase` to
`frontend/src/lib/coverageWords.ts`, and writes `tests/fixtures/coverage_phrases.json`,
`leg_phrase` over every leg, state and reason, which each port is tested against
(`frontend/src/lib/coverageWords.test.ts`). A dashboard page that names a leg, a state or
a reason imports that module rather than keeping a table of its own. A change that adds or
rewords a leg, a state or a reason reruns the generator; its `--check` in `make lint` and
CI fails on a stale module.

## Coverage counts only what the caller may read

Coverage is computed after the per-row access check, from what the caller may read:

- A namespace the caller cannot read is never named. A fan-out or scope limit names only
  the readable namespaces it left out, and `namespaces_unread_count` counts the rest
  without naming them.
- An item whose access list excludes the caller is counted nowhere: not in `withheld`,
  not in `trimmed`, not in a leg's `hits`. A count of content the caller cannot see would
  tell them it exists.
- A source note (`connect_to_read`, `source_withheld`) names a source in a collection the
  caller reads, never an item of it or a count: `SourceNote` holds a name, a namespace
  and a link, and refuses any other field. Who gets a note is the rule of the read that
  adds it.
- `recheck_unavailable` names only hits the answer serves; a hit a recheck drops leaves
  no trace. No view cuts the list, so an agent can tell each served hit that was not
  rechecked.
- The summary sentence is built from those counts and from readable names, so it can
  reveal no more than the structured block.

A read hands its notes to the builder in one `CoverageNotes` slot per answer:
`SectionResult.notes` for a `search.query` section, `KnowledgeSearchOutput._coverage_notes`
for a knowledge search. Several reads can note one answer, so each extends the slot with
`CoverageNotes.add` and none assigns it. A copy of an output shares its slot, so an
answer built from several searches takes a new slot that joins theirs
(`CoverageNotes.joined`). A code scope's merged answer joins the repository search's
notes whenever that search answered, even when none of its hits is served, so a
repository source the caller must connect to read is still named; the glossary's pass
joins its notes only once one of its passages is served, and otherwise discards them
with its proofs. The notes' words (`NOTE_WORDS`, `recheck_words`)
are in `read_envelope.py` with no port: every view renders them inside `summary`.

## Why the module is pure

`server/core/read_envelope.py` imports only `server.core` and the settings, and does no
I/O. Every plane's api models import the coverage model, and every plane's app code builds
it, so the module sits below all of them (`tests/unit/test_package_contracts.py`). It
imports the past-time value types from `server.core.past_time`; `build_coverage` imports
the model inside the function, which keeps the import one-way at module load. A rule such
as whether a leg was narrowed away is a pure function of the block, which keeps it a table
test with no fake.

## Continuations

`NextCall` is a call: an op and its arguments, with no tool. `render_next`
(`server/transport/next_render.py`) renders it for the connection that asks, resolving the
MCP tool from the operation registry. An op the connection cannot reach (a write on a
read-only connection, an op whose tool the listing does not carry and `loom_op` does not
route, as for an op hidden from MCP) renders as nothing, so a rendered reply never names a
call that would be refused. A tool the listing carries renders as itself, a hidden op's
included: the `assistant` toolset lists `memory.search`.

The MCP transport renders every continuation of a result in one place, `render_nexts`,
after the lean pass and before the text block, for the listing of the call's connection.
It reads only the places the op's output model types as a `NextCall`
(`continuation_places`, worked out once per op from the model, with `loom_search`'s
knowledge section read as the `knowledge.search` answer it holds), so JSON a caller
wrote, such as a task's `brief` with a `next` key of its own, is served as written. The
admitted call carries the connection's URL selectors, and `render_nexts` asks for the
listing they make (`mcp_listing`, from the same `listed_tool_names` that `tools/list`
reads) at the first continuation it meets. The listing is not cached: it follows the
request's repository header and the settings. Only the dicts and lists on the way to a
continuation are copied; a result that holds none is served as it is, and no listing is
worked out. An idempotent replay renders before its fit for the assistant, as a served
answer does. HTTP serves `NextCall` as it dumps, `{op, arguments}`, with no walk over its
body. The full schema profile declares in each `outputSchema` a continuation as rendered
(`{tool, arguments}`, or `{op, arguments}` from the previous build) and a lifecycle
without a required `status`, which the lean pass leaves out when it is `current`
(`mcp_schemas._leaf_served_shape`). The lean pass drops a document hit's `next` when it
is the default read of its own whole document (`hit_evidence.is_default_next`), since
the `loom_search` description tells a reader to make that read from the hit's address,
and such a hit keeps its `namespace`; any other `next` is kept and rendered. A
compact-shaped profile sends only the description's first paragraph, which does not
say so, and there the default `next` stays (`mcp_call._AdmittedCall.reads_by_address`).

## Who asks

`principal_set_digest` hashes the canonical JSON of a caller's org, subject, acting
party, audience and `(namespace, role)` reach pairs, sorted and deduplicated, and its read
claims when it has any, to 32 hex characters. `server.auth.context.principal_of` is its
one caller-side builder. It reads the token, the request's host and the auth setting,
synchronously and with no query, so a synchronous caller can afford it on every request:

- the acting party names each party under its claim: a delegated token's creator, the
  bearer acting on behalf of another subject, the agent an end-user token names;
- the reach pairs are the token's per-namespace roles, or else its namespaces;
- the read claims are what else in the token changes which rows it reads: the roles it
  wields (`wielded_roles`, so a `platform_admin` a third-party client's session holds
  counts as `writer`, and on an org host as `org_admin`), whether its principal uses it
  itself (`principal_own`, which an org admin's reach past its claim needs), the person
  it reads mirrored documents as (`reader_identity.reader_subject`: a personal token's
  creator, a sign-in session's subject), an answer token's mirror admission,
  `read_scope` and `read_user_id`. Tokens one subject mints per end user therefore hash
  apart.

Each part is keyed by its claim, so one value under two claims never hashes alike. A
part the token leaves unset adds nothing, and a part a later version adds the same way
leaves the digest of a token that does not set it unchanged. The org is the token's own:
a `*` token may act in more than one org and hashes alike in each, so a store that keeps
content under a digest also keys it by the org the request acts in, as the identity tuple
of every row does.

The digest binds who asked, never what they may read now: a grant removed after a page
was stored leaves the digest unchanged. Nor does it hold what the request declares
beside the token, such as the session protection header. Whatever serves stored content
under a digest checks each item against the caller's current access, and the request's
declarations, when it serves it.

## Invariants

- One `Coverage` class serves every answer (`tests/unit/test_read_envelope_ops.py`).
- A past-time block dumps exactly the keys it always has; a present-time block dumps no
  past-time key.
- Coverage never names an unread namespace and never counts content the caller cannot read.
- The summary sentence carries no code: every leg reason has words.
- Leg, state and reason words are declared once, in `read_envelope.py`; every copy outside
  the server is generated from it (`tests/unit/test_coverage_words.py`).
- A field of a read answer that repeats an envelope meaning under another name is listed
  with its reason in `tests/unit/test_read_envelope_ops.py`.

## Source entry points

- `server/core/read_envelope.py`: `Coverage`, `LegCoverage`, `SourceCoverage`, `Envelope`,
  `Applied`, `Cut`, `NextCall`, `finish_coverage`, `summary_sentence`, `leg_phrase`,
  `principal_set_digest`.
- `scripts/codegen/coverage_words.py`: the dashboard's `coverageWords.ts` and the phrase
  fixture.
- `server/core/past_time.py`: `build_coverage`, the past-time fields.
- `server/transport/next_render.py`: `Listing`, `render_next`, `render_nexts`,
  `continuation_places`, `mcp_listing`.
- `server/transport/lean_results.py`: `lean_document_hit`, `lean_evidence`, `EVIDENCE_DEFAULTS`,
  `lean_discussion`.
- `server/knowledge/app/hit_evidence.py`: `default_next`, `is_default_next`.
- `server/transport/mcp_schemas.py`: `_leaf_served_shape`.
- `server/auth/context.py`: `principal_of`.

## Related

- [Read envelope reference](../reference/read-envelope.md)
- [Past-time reads](../features/memory/past-time-reads.md)
- [Security](security.md)
