# Source contract

A source's contract says what its reader can prove about the upstream, what the
upstream's terms let Loom keep, which read mode follows from both and an admin's choice,
and how stale each of its four clocks may get. This page covers the capability words and
how a qualification report proves them, the terms, the mode ladder and its step-down
rule, the quality tiers, the four clocks, the words each native kind declares and how a
kind's listing is proven per person.

The contract is pure code with no I/O and no settings: a caller passes the bounds it
reads. `loom knowledge source worker-capabilities` prints its eight worker words in
contract order. No path serves by mode, so a source reads as its kind and its settings
decide. The catalogue shows each source's mode, from the words its spec declares and
those a qualification proved ([qualification](#qualification)), and its clocks
([clocks on a card](#clocks-on-a-card)).

## Capability words

A reader declares the words it holds for each data set (a channel, a repository, a
table). A word holds when the reader does what the table says, and only a qualification
report proves it ([proof](#proof)).

| Word                   | Held when the reader                                                                        |
| ---------------------- | ------------------------------------------------------------------------------------------- |
| `listing`              | enumerates the data set's items page by page, and a cursor resumes after the last page read |
| `search`               | has the upstream answer a query over the data set                                           |
| `revisions`            | reads a revision on each item, so an unchanged item is not read again                       |
| `removal_evidence`     | reads the upstream's report that an item was removed, so a copy is retired on proof         |
| `subscriptions`        | receives the upstream's change notices for the data set                                     |
| `list_changes`         | lists what changed since a cursor, so a turn reads only the changes                         |
| `complete_enumeration` | lists everything its credential can read, so an item missing from a full listing is gone    |
| `document_permissions` | reads who may see each item, so each copy carries its access list                           |
| `identities`           | resolves the upstream's user ids to people, so an access list names principals Loom knows   |
| `service_auth`         | reads with a service credential no person owns                                              |
| `live_ops`             | answers a governed read at request time                                                     |
| `relations`            | reports typed links between items                                                           |
| `facets`               | reports typed field values on items                                                         |

The first eight are the words the worker's capability read answers, in the same order
(`WORKER_WORDS`); the [worker boundary](mcp-source-worker-boundary.md#what-a-server-supports)
has the rule for each of them.

### Proof

A word is proven only by a qualification report run against the source's current spec
digest. A declared word with no such report proves nothing, so a mode never rises on a
claim nobody checked. A stored report has:

| Field         | Holds                                                                       |
| ------------- | --------------------------------------------------------------------------- |
| `spec_digest` | the digest of the spec the report ran against: 64 lowercase hex characters  |
| `stage`       | `offline`, `live`, or `release` for a native kind proven in CI              |
| `api_version` | the upstream API version the report ran against                             |
| `results`     | at most 64 results, each a `word`, an `outcome`, a `reason` and a `fixture` |
| `ran_at`      | when the report ran, with its time zone                                     |

An outcome is `proven`, `failed` or `not_claimed`, and each text holds at most 200
characters. A report with a missing or mistyped field, an unknown word, stage or
outcome, a naive time or too many results does not parse, and the source reads as
having an unreadable report. A key the parser does not know is ignored.

Each word then has a state: declared, proven, when it was proven, and a reason.

| Reason             | When                                                                     |
| ------------------ | ------------------------------------------------------------------------ |
| empty              | proven, or not declared                                                  |
| `no_report`        | the source has no report                                                 |
| `unreadable`       | the stored report does not parse                                         |
| `other_digest`     | the report ran against another spec digest, or the source has no digest  |
| `not_claimed`      | the report has no result for the word, or a result that is `not_claimed` |
| `failed:<rule>`    | a result for the word failed, naming the rule it broke                   |
| `partial`          | proven, and the kind holds the word in part (`PARTIAL_WORDS`)            |
| `live_pending`     | the report for the current digest ran offline only                       |
| `no_release_proof` | a native kind declares the word and its release does not prove it        |

A word with several results is proven only when every one of them is `proven`, and any
`failed` result fails it. A namespace admin sees each word's reason on the card; any
other reader sees whether it is declared and proven, with no reason.

## Qualification

A qualification runs the conformance harness of the source worker
(`source_worker/loom_source_worker/conformance/`) over a spec: a worker's reader profile
or [read mapping](source-mapping.md#version-2), or a native kind's adapter in CI. The
spec claims its words in a `conformance` block and names the fixtures they are judged
on, recorded from the upstream once before and once after a few seeded changes (epochs
`e0` and `e1`). Each claimed word runs its criterion on a fresh reader over one epoch of
the recording, through a fake upstream that answers only what was recorded: a request
the fixtures do not hold fails the word `fixture_miss`.

| Word                   | Holds when, on the fixtures                                                                                                                                 | Live check                                                       |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------- |
| `listing`              | a walk of `e0` reads at least two pages, the first with a checkpoint; ids are unique, the same on a second walk, and are the recorded set                   | two pages, twice: unique ids, the same both times                |
| `list_changes`         | from the last checkpoint of a walk of `e0`, the changed-since listing of `e1` names the edits, the one at the newest second included, and nothing unchanged | none                                                             |
| `revisions`            | an unchanged document keeps its revision across the epochs, and the edited one gets another                                                                 | none                                                             |
| `removal_evidence`     | the deleted document reads `gone` in `e1`, and under each transient fault no present document does                                                          | a lookup of a document listed now answers, and not `gone`        |
| `complete_enumeration` | a walk of `e0` ends on a complete page naming the recorded set, and a walk whose second call fails ends on none                                             | none                                                             |
| `document_permissions` | each recorded grant arrives as the fetched document's access list                                                                                           | none                                                             |
| `identities`           | the identity reader lists the recorded users, groups and memberships                                                                                        | every membership names a listed user and group                   |
| `service_auth`         | the credential is a service's and every granted scope reads as read-only                                                                                    | the live checks ran on that credential, with no person's session |
| `live_ops`             | each recorded op's binding is read-only, its golden run ends within its deadline and its result validates against its schema                                | the golden runs, against the upstream                            |

A transient failure is never evidence of a removal: `removal_evidence` injects a server
error, a rate limit, a timeout and a refusal on the fetch, on the lookup and on a
listing's second call, and any of them read as `gone` fails the word
`transient_gone:<fault>`. A fault on the fetch or the lookup fails each call that names
the document: in a segment of its path, a query value or its body over HTTP, or in a
tool call's arguments. Live, a lookup the reader raises on, such as a rate limit,
proves nothing either: the word fails `live:reader:<code>`. A claimed word with no
criterion (`search`, `subscriptions`, `relations`, `facets`) fails `no_criterion`, so no
claim lifts a mode unchecked. A criterion that raises fails its own word alone
(`harness_error`), a word the recording holds no evidence for fails `no_fixtures`, and a
walk of the recording that passes 10,512 pages, one for each file a recording may hold
and one for each id its manifest may name, fails `too_many_pages`, so a reader whose
cursors cycle through the recorded answers ends before the deadline.

**The digest binding.** The `conformance` block sits inside the spec and pins its
fixtures by `fixtures_sha256`: the SHA-256 over the sorted lines
`<relative path>\t<SHA-256 of the file>`. So one changed fixture byte changes the spec's
digest, and every report the old bytes proved stops applying. A fixtures directory that
holds a symlink, is over its bounds or does not match its pin fails every claimed word
`fixtures_<rule>`.

**A worker source.** A claim from a server that lists `contract_v2` in its
`server_features` names `qualify` on the turn while no report is stored for the assigned
profile's digest (`first`), or while the stored one failed a word on what a later run
may not meet (`retry`): a live check, which read the upstream as it was then, a reader's
error, a deadline, fixtures as the worker found them mounted, or a harness that could
not run. A criterion's verdict on the recording stands until the spec changes. Once a
turn reported on the digest, stored or not, no turn is asked again for a day, and once
two stored reports in a row ran out of time (`deadline` or a reader's `timeout`, offline
or live), not again until the digest changes: a reader that waits longer between
requests than the run's bound allows would spend that bound of a turn every day. The
worker runs the harness on the bound profile, its fixtures and then the upstream, before
the listing; each call of a live check is a step of the turn's upstream share, and a
rate limit the upstream answers, a stop or a lost claim ends the turn as at any step,
with no further live call. The turn's last commit carries the report, and the server
stores it in the source's sync state when its `spec_digest` is the assigned digest, in
place of the one before. The card reads the stored report fail closed:

- no report, or one that does not parse, proves nothing;
- a report for another digest proves none of its words (`other_digest`);
- an offline report proves none (`live_pending`);
- a `document_permissions` pass is stored as failed, `leak_probe_pending`, since the
  worker alone never proves who may read a copy.

A worker of the release before reads no `qualify` and sends no report, so the source's
words stay unproven until the worker is upgraded.

**A native kind.** A native kind runs no turn of its own, so its release proves its
words: CI runs the same harness over each kind's recorded client fixtures
(`tests/integration/native_conformance.py`), and `NATIVE_PROVEN`
(`server/knowledge/domain/native_proof.py`) lists the words that run proves. The card
shows them proven with no run time, and every other declared word unproven,
`no_release_proof`. [Release proof](#release-proof) lists what each kind proves. A
kind's spec digest is the SHA-256 of its declared and proven words, so a release that
changes either is another spec.

Each stored report adds one to the counter `loom.source.qualification` a word, by stage,
word and outcome ([telemetry](../features/observability/telemetry.md)).

## Terms

A source's terms are one of `allowed` (copies with no bound), `bounded` (copies kept for
a number of days) or `forbidden` (no copies). An admin may tighten the spec's terms and
never loosen them: `tighter_terms` keeps the stricter of the two, and of two bounded
terms the fewer days.

## Modes

Each data set reads at one rung of a ladder, lowest first:

| Rung         | Serves                                         | Needs, any one set                                                                                  |
| ------------ | ---------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `none`       | nothing from the source                        | nothing                                                                                             |
| `live`       | a read at request time                         | `live_ops`                                                                                          |
| `cache(ttl)` | a read at request time, kept for `ttl` seconds | `live_ops`                                                                                          |
| `rolling(N)` | copies kept for `N` days                       | `listing`                                                                                           |
| `index`      | indexed copies kept in step                    | `listing`, `list_changes`, `removal_evidence`; or `listing`, `list_changes`, `complete_enumeration` |

Two words join a rung's every set. `service_auth` joins `rolling` and `index` when a team
credential reads the source; a person's own namespace, or a reader that needs no
credential, does not need it. `document_permissions` joins every rung that keeps copies
(`cache`, `rolling` and `index`) when the items carry their own permissions. A rung is
provable when every word of one of its sets is declared by the data set and proven;
`none` always is.

Three ceilings bound the mode:

- The capability ceiling is the highest provable rung.
- The terms ceiling is `live` for `forbidden` terms, `rolling(N)` for terms bounded to `N`
  days and `index` for `allowed` terms.
- The admin's choice, when there is one.

The computed mode is the lowest of the three. Of two ceilings on one rung, the shorter rolling
window or cache TTL is lower. When the lowest is not provable, the mode steps down to the
highest provable rung below it, ending at `none`. Terms that forbid copies with
`live_ops` unproven therefore give `none`, never a copy. Terms bounded to 30 days over a
data set that proves `index` give `rolling(30)`, and an admin's `rolling(7)` under them
gives `rolling(7)`. An admin's choice off the ladder, such as `delegated`, cannot be
ranked against the other two, so it bounds the mode at `none`. `Mode.missing` names the
unproven words of the cheapest way one rung above the capability ceiling.

An admin's choice is checked before it is kept (`check_choice`): `delegated` is reserved
and refused (`ModeNotBuilt`); a rung none of whose sets holds is refused naming the
missing words of its cheapest set (`RungUnproven`); and a choice above the lower of the
capability and terms ceilings is refused (`RungAboveCeiling`), by the same order as the
computed mode: `rolling(60)` under a `rolling(30)` ceiling is refused, and so is a
`rolling` choice with no window. A kept choice is therefore always provable and computes
as itself.

### Quality tiers

| Mode         | Tier                                                               |
| ------------ | ------------------------------------------------------------------ |
| `index`      | `indexed_mirrored` for a mirrored source, else `indexed_namespace` |
| `rolling(N)` | `rolling`                                                          |
| `cache(ttl)` | `cached`                                                           |
| `live`       | `live`                                                             |
| `none`       | `fetch_only` when an address can still be fetched, else none       |

## The four clocks

Each clock compares the time of its evidence with its bound, in seconds. `default_bounds`
gives each clock's default from the values its caller passes, and `clock_state` gives
its state:

| Clock             | Evidence                                                 | Default bound                                                                 | Past the bound                                                                              |
| ----------------- | -------------------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `content`         | the last sync                                            | three times the caller's `sync_interval_s`                                    | `behind`                                                                                    |
| `permissions`     | the last complete access listing                         | the caller's `acl_stale_s`                                                    | `withheld`                                                                                  |
| `discoverability` | the last observation of the groups the access lists name | the caller's `acl_stale_s`                                                    | `withheld`                                                                                  |
| `deletion`        | the last complete listing, which shows what is gone      | the caller's `deletion_max_s`, or its `worker_withhold_s` for a worker source | `withheld` when the caller passes `always_withhold` or the `withhold` action; else `behind` |

A clock within its bound is `current`. A clock the caller marks as not applying is
`not_applicable`: discoverability for a source with no group grants, for example.
Evidence that cannot be read, a bound of zero or less, or a time more than 300 seconds
ahead counts as past the bound, so an unknown clock never reads `current`.
`deletion_incident` is true past twice the deletion bound, or when the deletion evidence
cannot be read.

`tighter_bounds` keeps, per clock, the smaller of the spec's bound and a positive admin
value, so an admin may tighten a bound and never loosen it. `clamp_deletion` caps a
declared deletion bound at the caller's `deletion_max_s`.

### Clocks on a card

The governance worker's catalogue leg computes each source's clocks at every refresh
(`catalog_stats.clocks_of`) and keeps them in the source's clocks row of
`loom.knowledge_source_stats`. `knowledge.catalog` answers them on its card
([catalogue](../features/knowledge.md#catalogue)) with each state judged again at read
from the clock's time and bound (`catalog_stats.judged`), so a state never outlives the
refresh that wrote it. The bounds come from the settings:
content three times `knowledge_source_sync_interval_seconds`, permissions and
discoverability `knowledge_source_acl_stale_seconds`, and deletion
`knowledge_source_deletion_lag_max_seconds`, a worker source's
`knowledge_source_worker_copy_withhold_seconds` clamped to it. Content reads the last
complete turn, else the last sync; deletion reads the last full listing; a worker
source's both read its last verified turn. Permissions applies to a mirrored source
alone, discoverability to none yet. Mirrored and worker copies always withhold on the
deletion clock. A source shown to every reader of its namespace flags it, and with no
full listing within twice its bound is an `ops.incidents` incident of kind
`source_contract` with reason `deletion_lag`; a source with no full listing yet is judged
from when it was added, so a new one raises none before its first listing could
complete. The clocks row keeps from when the source raises it, and `ops.incidents`
compares that time with its own, so the incident starts on time between refreshes. A
removed source, or a source of a deactivated namespace, raises none: no pass refreshes
it, and its last clocks row stays until the table's TTL.

### Card examples

A card's examples are the questions its admin says the source answers, each with the
facet tags it filters by and the fields it relies on
([card examples](../features/knowledge.md#card-examples-and-field-checks)).
`catalog_probe.run` searches each example the card shows over the source's copies as a
viewer of the namespace in no group, so it proves what any reader finds and nothing a
mirror's access lists keep to their readers; its results index the shown list, so an
example the lint now catches is neither run nor shown. It calls the search past the
transport, so it passes the namespace's gate itself first: a collection admits only
through grants and a restricted namespace only through a grant of the reader's own, and
the probe holds none, so there every example is `unknown`. It takes no lease: it writes
only its probe row in the source's namespace, and of two runs at once the newest row is
read. The update that changes the examples starts a run without waiting for it; the
catalogue leg's probe lane runs the examples again when the probe row was made for other
examples (it names their digest) or is a day old, one card at a time beside the retags. A
run that could not search an example, or whose search found nothing while it noted a part
it could not read (a mirror's unread evidence), records it as `unknown`, which flags
nothing, so an embedder or evidence outage raises no incident. A failed check of a
mirror's candidates is noted for no reader, so that the answer says nothing of what
matched, and the probe reads it as any reader does: `no_hit`.

A source's fields come from the server, not from its worker. At the end of a full
listing that completed (a worker's `done` commit of a whole listing, or a native turn
that was full, complete and `ok`), `catalog_probe.record_fields` starts a task that reads
the distinct tag prefixes of the source's live copies and keeps them in its fields row,
so neither the commit's answer nor the sync turn waits for the read. After such a
listing those copies are the documents it listed, the unchanged ones a worker did not
send included, so a field only unchanged documents carry is never flagged as missing.
An example field outside that set is missing. When it changes the verdict, or the last
probe flags the card, the examples run again, so a card flagged before its source's
first listing clears once that listing ends. A mirrored source's fields are not read:
the governance figures are public and nothing of a mirror leaves it.

A probe row that flags its card is an `ops.incidents` incident of kind `source_contract`
with reason `card_probe_failing`, in the same statement as `deletion_lag`
(`catalog_store.contract_incidents`), and each governance pass publishes the count of
active sources whose newest probe row flags their card as
`loom.catalog.cards_probe_failing`, which the alert `LoomCatalogCardProbeFailing` reads.

## Native kinds

Each native kind declares a fixed set of words (`NATIVE_WORDS`). A word it holds in
part is proven with reason `partial`. The freshness target is the p95 time from an
upstream change to a searchable copy that the kind aims for: a reporting target, apart
from the content clock's bound.

| Kind         | Declares                                                                                                                                                              | In part      | Freshness target |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------ | ---------------- |
| `slack`      | `listing`, `revisions`, `removal_evidence`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops`                  | —            | 30 minutes       |
| `linear`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops` | `identities` | 30 minutes       |
| `notion`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `service_auth`, `live_ops`                                                               | `listing`    | 1 hour           |
| `gdrive`     | `listing`, `revisions`, `removal_evidence`, `subscriptions`, `list_changes`, `complete_enumeration`, `document_permissions`, `identities`, `service_auth`, `live_ops` | —            | 30 minutes       |
| `recording`  | none                                                                                                                                                                  | —            | —                |
| `repository` | `listing`, `revisions`, `removal_evidence`, `list_changes`, `complete_enumeration`, `service_auth`                                                                    | —            | 1 day            |

The `slack` row is a private channel's. A public channel's items are namespace-wide, so
it needs no `document_permissions`.

### Release proof

Each adapter in `tests/integration/native_conformance.py` reads through the calls its
kind's sync makes, replaying `tests/fixtures/native_conformance/<kind>/`. A kind whose
sync reads its whole listing in one call is listed in pages of two. The `repository`
adapter replays the documents leg's git reads (`head_sha`, `ls_tree_blobs`,
`show_file`) as calls by those names. A word no adapter proves stays unproven on every
card:

- `identities` and `live_ops`: no adapter records an identity reader or a live
  operation.
- `service_auth`: no recording holds the granted scopes, from which the criterion reads
  a read-only credential.
- `subscriptions`: the word has no criterion.

| Kind         | Proven                                                                             | Also unproven                                                               |
| ------------ | ---------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `gdrive`     | `listing`, `list_changes`, `revisions`, `removal_evidence`, `document_permissions` | `complete_enumeration`                                                      |
| `linear`     | `listing`, `revisions`, `removal_evidence`                                         | `list_changes`, `complete_enumeration`, `document_permissions`              |
| `notion`     | `listing`, `list_changes`, `revisions`, `removal_evidence`                         | —                                                                           |
| `repository` | `listing`, `revisions`, `complete_enumeration`                                     | `list_changes`, `removal_evidence`                                          |
| `slack`      | `listing`, `removal_evidence`                                                      | `revisions`, `list_changes`, `complete_enumeration`, `document_permissions` |

Why each of those stays unproven:

- `complete_enumeration`: the `gdrive`, `linear` and `notion` syncs retire a document
  that a whole listing misses only when its lookup reads it gone, so their adapters end
  no listing complete. The `slack` history may end above the channel's older messages.
- `list_changes`: every `linear` turn reads each project's whole list, and the
  `repository` leg compares the head's whole tree with the stored documents. The
  `slack` history lists a thread by its first message, so the sync finds a reply to an
  older thread by reading that thread again.
- `removal_evidence` (`repository`): the leg looks up no single path. It retires a path
  that the head's tree no longer selects.
- `revisions` (`slack`): a thread's revision is its newest reply's time, so an edit
  keeps it. The sync reads an edited thread again by the edit's time.
- `document_permissions`: the `linear` adapter reads no permission list. The `slack`
  sync removes the copies of a channel that turns private, so no `slack` copy carries
  an access list.

## Person listing

A kind lists per person when each person's own credential lists only what that person
may open, lists and opens nothing more once that person's access is removed, and returns
the same content of an item to two people with different rights. Three probes check this
on recorded walks against a ground truth, and one pure function decides it
(`loom_source_worker.person_listing.judge`). No read path relies on the result.

| Probe              | Fails when                                                                                                                                                          | Rule                               |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------- |
| soundness          | the denied person's listing names the item another person exposed to the integration; else a person's listing names an item the ground truth does not let them open | `listed_exposed`, `listed_denied`  |
| revocation         | after the access is removed, the person's listing still names the item, or an open of it under their credential returns it                                          | `revoked_listed`, `revoked_opened` |
| content invariance | the item fetched under two persons with different rights differs; a part only one of them opens that the kind lists as its own item leaves the item equal           | `content_differs`                  |

The probes run in that order and the first failure is the verdict, `<probe>:<rule>`. The
ground truth is stated from the upstream's own record of who may open each item, never
from a listing, which would prove a listing against itself. An open under a person's
credential is never evidence of soundness either, because the integration may open what
another person exposed to it, so an observation holds what was listed and fetched and
nothing about what was opened.

`enumeration_complete` is computed with every verdict: it is true only when every
person's walk ended complete, none ended complete only after a page error, and each
listing equals that person's ground truth. When it is false, an item missing from a
person's listing says nothing about whether they may open it. A `notion` walk never ends
complete, because the store's search is not an inventory of what a credential can open.

`judge` refuses a ground truth that breaks a rule, naming it: fewer than two or more than
eight persons (`persons`); a name other than a lowercase letter followed by at most 15
lowercase letters, digits or underscores (`person_name`); more than 10,000 ids for one
person (`too_many_ids`); an exposed item its exposer cannot open (`exposed_by`) or the
denied person can (`exposed_denied`); a revoked item its person cannot open (`revoked`);
an invariant item not open to two different persons whose ground truths differ
(`invariant`); and a value of another shape (`shape`). It refuses observations without
exactly one for each person, the revoked person's second epoch or both invariant persons'
digests of the item (`observations`).

### Record a kind

`source_worker/qualification/record_person_listing.py` records the `notion` kind. A
person with test accounts runs it; CI never calls the upstream and replays the committed
sets instead.

1. Set up a test workspace of synthetic pages with at least two test accounts that have
   different rights, each connected through the kind's connected-account integration. No
   page or account names a real person.
2. Write `ground_truth.json` from the store's sharing view of each page, never from a
   listing. It holds a page only one person opens, a page the other person shares with the
   integration that the first cannot open (`exposed`), a page both open, with a part only
   one of them opens where the store allows (`invariant`), and the page whose access is
   removed between the two epochs (`revoked`). Each person is keyed by a neutral name, and
   each id is written in the dashed form the API returns:

   ```json
   {
     "opens": {
       "a": [
         "00000000-0000-4000-8000-000000000001",
         "00000000-0000-4000-8000-000000000003",
         "00000000-0000-4000-8000-000000000004"
       ],
       "b": ["00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003"]
     },
     "exposed": { "item": "00000000-0000-4000-8000-000000000002", "by": "b", "denied": "a" },
     "revoked": { "person": "a", "item": "00000000-0000-4000-8000-000000000004" },
     "invariant": { "item": "00000000-0000-4000-8000-000000000003", "persons": ["a", "b"] }
   }
   ```

3. Record the first epoch with one `--person` for each person of `opens`, into a
   directory outside the repository: a raw recording holds upstream ids and is never
   committed. Each token file holds one person's token, which is read once and never
   printed, written or recorded.

   ```bash
   python source_worker/qualification/record_person_listing.py record --kind notion \
     --epoch e0 --ground-truth ground_truth.json \
     --person a=a.token --person b=b.token --raw-out /tmp/person-listing
   ```

4. Remove the revoked person's access to the revoked page in the store, then record the
   second epoch for that person into the same directory:

   ```bash
   python source_worker/qualification/record_person_listing.py record --kind notion \
     --epoch e1 --person a=a.token --raw-out /tmp/person-listing
   ```

5. Neutralize the tree, judge it, format the written files, and commit the set with the
   kind's row in [Results](#results):

   ```bash
   live=source_worker/tests/fixtures/person_listing/notion/live
   python source_worker/qualification/record_person_listing.py neutralize /tmp/person-listing --out "$live"
   python source_worker/qualification/record_person_listing.py judge "$live" --write
   make format
   ```

The recording:

- Walks the endpoints the kind's listing reads: search for pages and for data sources,
  each data source's query, the block children of each page found, with every nested
  block and each synced copy's original as the server's client reads them, the child
  pages and child databases in those blocks, and page reads. A page in the trash is never
  listed, as the server's sync reads it as absent. A child page counts as listed only once
  its own read answers, as the server's sync lists a child page: the block that names it
  is there whether or not the person may open it. A listing that reads another endpoint
  needs this walk extended and a new recording first.
- Writes one file a request, `persons/<name>/<epoch>/<nnnn>.json`: the method, path,
  query and a POST's body, and the answer's status and body. No header is recorded.
- Sends requests one at a time at the store's documented rate, with the API version the
  server's client sends, and at most 5,000 a person and epoch. A 429, a 5xx, a timeout or
  a dropped connection is asked again three times after the store's `Retry-After`, then
  the run stops, so a transient answer never drops an item and is never read as a
  refusal. A 403 or 404 on a read after search is recorded and the object skipped, and a
  synced copy whose original answers 403 or 404 is marked unreadable. A 403 or 404 on a
  later page of a listing stops the run, so what the earlier pages listed is never
  dropped. A listing whose next cursor is one it already followed stops the run too.
- Leaves a stopped run's `persons/<name>/<epoch>/` directories in place and refuses to
  record that epoch into them again, naming each one to remove. The ground truth is
  copied only after every e0 walk ends, so a stopped e0 run leaves none and an e1 run
  into that directory is refused: remove its `persons/<name>/e0/` directories, or record
  e0 into a fresh directory. A stopped e1 run needs only `persons/<name>/e1/` removed.
- Compares an item's properties, parent and trash flag and its blocks as nested. Cursors
  and request ids do not count; a property's own `has_more`, a cut relation, does. `judge`
  prints the paths at which two persons' content differs, never the values.

`neutralize` rewrites the whole tree, ground truth included, with one map held in memory:
each id becomes the same neutral id in every file, each address `user-<n>@example.test`
and each user's name `user-<n>`, in the user's own record and in the text of a mention of
them. Avatars are dropped. A page's, database's or data source's own URL points at its
neutral id on `pages.example.test`, and every other link at a neutral link there, one for
each distinct value: a URL property's value, the `href` of a mention or of a text link
(which repeats the link's URL, and takes the same neutral link) and every other `*_url`.
External file links point at `files.example.test`, and a signed file URL, which differs
per request, is blanked with its expiry. Text is kept. Nothing is written while a value
still holds an id the map did not produce, an address outside `example.test`, a user's
name as a word in any case, a signed URL query or an expiry, or when the directory holds
no `ground_truth.json`.

`judge` replays each person's epochs through the same walk and fetches. A request with no
recorded exchange stops it with exit code 2, never an answer of 404. It exits 0 when the
set is proven and 1 when it failed; `--json` prints the verdict as `verdict.json` holds it,
and `--write` writes that file into the set.

The synthetic sets under `source_worker/tests/fixtures/person_listing/notion/` seed each
outcome (`meets`, `composed`, `exposed`, `denied`, `revoked_listed`, `revoked_opened`,
`differs`). Each is the neutralized recording of a workspace that
`source_worker/tests/page_store.py` builds: the worker's tests record each workspace again
and compare it with its set, and replay every committed set to its `verdict.json`. When
the walk changes, `LOOM_UPDATE_PERSON_LISTING_SETS=1` records the synthetic sets again.
They prove the probes, never a kind.

### Results

A kind's row changes only through a recorded run, committed with its set. A kind that
proves `document_permissions` reads each item's own access list and is not probed.

| Kind     | Result  | Enumeration | Set |
| -------- | ------- | ----------- | --- |
| `notion` | not run | —           | —   |

A result reads `proven`, `failed: <probe> (<rule>)` or `not run`, and enumeration
`complete`, `incomplete` or `—`.

## Source entry points

- `server/knowledge/domain/source_contract.py`: `Word`, `WORDS`, `WORKER_WORDS`,
  `parse_report`, `capabilities_from`, `Capabilities`, `Terms`, `tighter_terms`,
  `LagBounds`, `default_bounds`, `tighter_bounds`, `clamp_deletion`, `DataSet`,
  `Contract`, `NATIVE_WORDS`, `PARTIAL_WORDS`, `FRESHNESS_TARGET_S`.
- `server/knowledge/domain/modes.py`: `Rung`, `ORDER`, `REQUIRES`, `required`,
  `provable`, `capability_ceiling`, `terms_ceiling`, `mode_for`, `mode`, `check_choice`,
  `quality_tier`, `clock_state`, `deletion_incident`.
- `server/cli/knowledge_source.py` (`_show_capabilities`): the worker words in order.
- `source_worker/loom_source_worker/person_listing.py`: `GroundTruth`,
  `PersonObservation`, `Verdict`, `TruthRefused`, `judge`, `PERSONS_MAX`, `IDS_MAX`.
- `source_worker/qualification/record_person_listing.py`: `record`, `neutralize`,
  `judge_set`, `walk`, `Replay`, `content_digest`.
- `server/knowledge/app/catalog_stats.py`: `bounds_for`, `clocks_of`, `refresh`; and
  `server/knowledge/app/catalog.py`: the card's mode and clocks.
- `server/knowledge/app/conformance.py`: `qualify_due`, `recorded`, `spec_digest`,
  `capabilities_for`; `server/knowledge/domain/native_proof.py`: `NATIVE_PROVEN`,
  `native_digest`.
- `source_worker/loom_source_worker/conformance/`: `spec.Conformance`,
  `fixtures.load_fixtures`, `fixtures.fixtures_digest`, `fake_upstream.Recorded`,
  `criteria.CRITERIA`, `harness.qualify`, and the `qualify` command (`cli.py`).

## Invariants

- A word is proven only by a live report for the source's current spec digest, or for
  a native kind by its release; a declared word alone proves nothing.
- A transient upstream failure never reads as a removal
  (`tests/unit/test_transient_never_gone.py`).
- The computed mode ranks at or below each of the three ceilings and sits on a provable
  rung.
- An admin tightens terms and bounds and never loosens them.
- A clock whose evidence cannot be read is past its bound.
- A person listing result comes from `judge` over recorded walks against a ground truth
  written apart from any listing, and a transient answer or a missing recording never
  reads as a refusal.
- `WORKER_WORDS` equals the fields of `WorkerCapabilitiesOutput`, `WorkerCapabilityWords`
  and the worker's `CapabilityReport`, in order (`tests/unit/test_source_contract.py`).

## Related

- [Document sources](document-sources.md)
- [Worker boundary: what a server supports](mcp-source-worker-boundary.md#what-a-server-supports)
- [Source governance](source-governance.md)
- [Source cards](../features/knowledge.md#source-cards): an admin's description, tags and
  authority grade of a source, and the lint that checks them
