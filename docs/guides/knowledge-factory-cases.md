# Run the other cases of the knowledge factory example

Needs a disposable org on a Loom server and the three tokens of the
[workflow guide](knowledge-factory-workflow.md#run-it), minted by the same commands.
[`sdk/python/examples/knowledge_factory.py`](../../sdk/python/examples/knowledge_factory.py)
runs one case per command. Without a flag it runs `correction`, the loop the workflow
guide describes. `run --case NAME` runs another, and `run --help` lists each case with
its stages. This page gives, for each other case, the command, what its stages do, what
the result holds and what the cleanup removes, and then the
[opt-in stages](#opt-in-stages) that `run --stage NAME` adds to a case.

Every role is scripted and no call is answered by a model, as in the default case. A
`--case` that names no case is a usage error, exit code 2, that lists the cases. The
flag has no environment variable: a selection left in a shell would change a later
default run.

A run of another case reads every coverage entry of the default loop as not exercised,
with `needs: "--case correction"`, and its `qualified` is `null`: only a default run
answers the gate. Its last two lines on standard error are the count of exercised
entries and `case <name>: <status>; qualified is read from a default run`.

## Two sources

A report can need two collections, and the person who asks can read a third one that
the reply must not draw on. The case builds that setup with real collections. A
collection is read through grants alone, so no token carries a claim on one.

The fixture is `knowledge_factory_fixture/two-source/` beside the example: `case.json`
and three documents. It names three collections, each with one document, and two
questions. The first question's audience is `metrics-glossary` and
`reporting-procedures`; `hr-private` is outside it. The second question's audience is
all three.

```sh
python sdk/python/examples/knowledge_factory.py run --case two-source \
  --result kf-two-source.json
```

The case has four stages: `preflight`, `setup`, `report_run` and `wider_reply`. A run
of it reads the coverage entries `two_source_report` and `audience` as exercised;
neither gates `qualified`.

`preflight` checks the inputs, the three identities and their
claims as the default case does, loads the case, and asks the deployment for the ops
and request fields of this case only. A case file that breaks a rule of its loader is
one miss of kind `fixture` and ends the run `not_ready`, exit code 3. A missing op or
field ends it `unavailable`, exit code 4, before any write.

`setup` registers the two namespaces with the run's marker, then for each collection of
the fixture, in order:

1. The reviewer creates a collection named `col-kf-<run id>-<fixture name>`, such as
   `col-kf-1a2b3c4d-metrics-glossary`, with the run's marker in its description. The
   name is written to `run.collections` in the result file before the create is sent.
2. The reviewer lists its collections until the list shows the new one with the role
   `admin` and the marker.
3. The reviewer loads the collection's document with `knowledge.upsert` and grants the
   reporter's subject `viewer` with `grants.create`.

The reporter, the reader of the case, then lists its collections until the three show
with the role `viewer`, and reads each document with `knowledge.get`. Its read of the
`hr-private` document shows that the third collection is readable by the requester.

A name comes from the run's own id, so none is used twice. A create that answers
`created: false`, or 409 `COLLECTION_NAME_TAKEN`, means the name was used before: the
name leaves `run.collections`, the creation check fails with the detail
`collection_name_in_use` and the stage ends `failed`. The run never adopts a collection
it did not create. A create, a load or a grant that gets no usable answer fails the
stage and is not sent again, and the name stays in `run.collections`: the collection
may exist.

A load, a grant or a read of a document that Loom refuses for the caller's role, 403
`AUTH_INSUFFICIENT`, is sent again for up to 10 s. A grant written through one server
process reaches the others at their next poll of the org's grant watermark, and a
refusal wrote nothing. A refusal that lasts past the wait fails the stage.

### The report run

`report_run` answers the first question, `weekly-report`, which has two parts:
`definition`, from `metrics-glossary`, and `threshold`, from `reporting-procedures`.

1. The reporter opens a run in the team namespace with `run.begin`, on a new client,
   with the question as its goal. The reviewer reads a run of the team namespace, so
   it can read what the reporter relied on.
2. The reporter lists its collections and sends one `knowledge.search` labelled with
   the run (`X-Loom-Run-Id`): `namespace` is the first collection of the audience,
   `namespaces` the second, with `namespace_scope: "this"`, `top_k: 5` and
   `rerank: "none"`. `hr-private` is in neither field, though the list shows it: a
   search reads the collections its request names, not every collection its caller
   may read. The server ignores `namespace_scope` while `namespaces` names the set; the
   request sends `this` so that it asks for nothing wider on a server that applies the
   scope.
3. A part is `cited` when a hit is of the collection and the document the fixture
   requires and its `content` holds the required quote whole. The part then names the
   collection, the document and the `revision` the hit carries. Any other part reads
   `no_evidence`. No model is called: the search runs no reranker, and the report is
   built by matching the fixture's quotes.
4. The report is a JSON text with the question's id and, per part, its state and for a
   cited part the collection, the document's source URI, the revision and the quote.
   The reporter closes the run with it as `final_response`, in one `run.complete`.
5. The reporter reads `run.reliance` for the run, with `namespaces` naming the three
   collections of this run, until the answer lists a document for each cited part.

The revisions the report names are checked twice. Each hit's revision must equal the
one the reporter's own `knowledge.get` gave in `setup`. Each cited document must then
be listed once in the reliance answer, under its own collection, at that one revision,
and the answer must list no other document. The run labels no other read: a
document's own read leaves a receipt too, which is why the comparison uses the
revisions `setup` read.

Nothing of `hr-private` may be in the reply: no hit of the search, no receipt of the
run, and none of its names, its document's ids, source URI or title, or a line of its
document in the report. The absence of a receipt is read only from an answer that
covered the named collections. An answer that lists `namespaces` in `ignored_args`
came from a server that read the run's namespace alone, and the stage ends
`unavailable`. An answer that is `truncated`, or that does not list a cited document
within the wait, fails the stage, and no absence is concluded from it.

The stage prints one line per part and one for the third collection:

```text
  definition: cited
  threshold: cited
  hr-private: 0 hits, 0 receipts
```

A `run.begin` that gets no usable answer fails the stage and is not sent again. A
`run.complete` that gets no usable answer is not sent again either: `run.get` says
whether the run closed with the report. A search or a reliance read that Loom refuses
for the caller's role is sent again for up to 10 s, as after a grant, and then fails
the stage with the server's code.

### A source that did not deliver

```sh
python sdk/python/examples/knowledge_factory.py run --case two-source \
  --source-unavailable reporting-procedures --result kf-two-source.json
```

`--source-unavailable NAME` takes `metrics-glossary` or `reporting-procedures`, the
collections of the first question's audience. `setup` creates the named collection and
grants the reporter `viewer` as for the others, loads no document into it and sends no
read of its document. Its entry of `sources` reads `delivered: false` with `doc_id`
and `revision` `null`. The case does not simulate an outage of a live source: the
collection is empty.

The search still names the empty collection, so the missing evidence is the server's
empty answer and not an omission of the script. The part that needs it reads
`no_evidence`, the other part reads `cited`, and the receipts list the delivered
document alone. The run passes: naming the part without evidence is the expected
result.

```text
  definition: cited
  threshold: no_evidence
  hr-private: 0 hits, 0 receipts
```

A name that is not in the first question's audience, `hr-private` included, is a usage
error, exit code 2, before any call or file. Its message lists the valid names and not
the word typed. The flag with another case is a usage error too. It has no environment
variable.

### The wider reply

`wider_reply` runs in every run of the case. The same reporter, with the same grants,
answers the second question, `weekly-report-wider`, in a second run: its search names
the three collections, and its reply has the part `staffing`, cited from `hr-private`.
The reply cites the third collection once, and the run's receipts list that document
under `hr-private` at the revision `setup` read. Only the audience differs between the
two replies.

The stage then reads the first reply again without changing its receipts. It sends
the first question's search once more with no run label and compares the parts with
the ones `report_run` recorded. It reads `run.reliance` for the first run again and
compares the receipts. Both must be unchanged, with nothing of `hr-private`.

```text
  definition: cited
  threshold: cited
  staffing: cited
  hr-private: 1 citation, 1 receipt
```

With `--source-unavailable` the part that needs the empty collection reads
`no_evidence` in this reply as well, and `staffing` is still cited.

Over MCP the server picks the namespaces a `loom_search` reads, and the call names
none: an agent cannot keep that search to the collections of one audience. The example
makes the searches of its two replies over HTTP.

### A revoked grant

```sh
python sdk/python/examples/knowledge_factory.py run --case two-source \
  --stage revoked-access --result kf-two-source.json
```

`--stage revoked-access` is the [opt-in stage](#opt-in-stages) of this case. It runs
after `wider_reply` and shows that a grant revoked between two runs is enforced on the
next one: the reader's answer after the revoke equals the answer of a reader who never
held the grant. The run reads the coverage entry `revoked_access` as exercised. The
stage is not taken with `--source-unavailable`, which may leave the collection it
revokes empty: the two together are a usage error, exit code 2, before any call.

With the stage, `setup` also has the reviewer grant the curator `viewer` on every
collection but `reporting-procedures`, the second collection of the first question's
audience. The curator is the reader who never held that grant. The stage then:

1. Reads the curator's `collection.list` until it shows every collection of the run
   but that one.
2. Has the reviewer revoke the reporter's grant on `reporting-procedures` with
   `grants.revoke`, once. The answer must read `revoked: true`.
3. Waits until the reporter's `knowledge.get` of that collection's document was
   refused five times in a row. The reads are half a second apart, inside 10 s.
4. Has the reporter answer the first question again in a new run, on a new client:
   it reads its `collection.list` until it shows every collection of the run but the
   revoked one, sends the labelled search over the audience collections the list
   shows, and closes the run with the report. It then names the revoked collection
   in two calls: a `knowledge.search` with it in `namespaces` and a `knowledge.get` of
   its document.
5. Has the curator do the same, in a run of its own.
6. Has the reviewer read `run.reliance` for the reporter's new run, with `namespaces`
   naming the collection it searched and the revoked one, and for the run of
   `report_run`, with `namespaces` naming the revoked one.

A revoke written through one server process reaches the others at their next poll of
the org's grant watermark, every `LOOM_ACL_WATERMARK_POLL_SECONDS` (1 s). A process
that has not read it yet still serves the reader, so one refusal does not end the
wait: a read that is served, or that gets no usable answer, starts the count again.
The stage fails when the wait ends without five refusals in a row, and names how the
last read ended. A `grants.revoke` that gets no usable answer is not sent again: the
stage reads the reporter's `collection.list` and goes on when it shows every
collection of the run but that one. A list that lacks another collection of the run
is of a process that does not hold the caller's grants yet, and ends no wait of the
stage. When a reader's list in step 4 or 5 does not show every collection but the
revoked one within the wait, the stage fails with `not_visible_in_time` and that
reader sends no search.

The stage checks that:

- the reporter's report reads `cited` for `definition` and `no_evidence` for
  `threshold`, the part that needs the revoked collection
- no hit, citation or source address of the revoked collection reaches the reporter
- both of the reporter's calls that name the revoked collection are refused
- the reporter's reply equals the curator's: the parts of the report, the status, the
  code and the message of each refused call, and the count of hits per collection. In
  a message, each collection name, subject and run id of the run reads as a mark, so
  that two refusals that differ only in who asked compare equal.
- the reporter's new run holds no receipt under the revoked collection, in an answer
  that lists each document its report cites
- the run of `report_run`, made before the revoke, still lists the revoked
  collection's document

The comparison is of two readers, not of a particular code: the stage passes on any
refusal the two readers share. The last check is the positive control of the
receipts: the read that lists nothing under the revoked collection after the revoke is
of a kind that lists its document before it.

The stage prints three lines:

```text
  http: hits_from_revoked: 0
  http: get: 403 AUTH_INSUFFICIENT, as never granted
  http: receipts_in_revoked: 0
```

Without `--transport mcp` the stage sends nothing to the MCP endpoint, and the coverage
entry `revoked_access` reads `transports: ["http"]`.

### A revoked grant over MCP

```sh
python sdk/python/examples/knowledge_factory.py run --case two-source \
  --stage revoked-access --transport mcp --result kf-two-source.json
```

With `--transport mcp` the stage also shows the revoke over MCP. There the server picks
the collections a [`loom_search`](../features/unified-search.md#loom_search) reads by
the caller's grants, so a grant that was revoked and is still read would show in a hit:

1. Before the revoke the reporter sends one `loom_search` of the first question, in a
   session of its own, with no `namespace` and no `namespace_scope`, `recipe: "fast"`
   and `bodies: "unit"`. The required passage of `reporting-procedures` must be among
   its document hits. This is the positive control of the search: without it, no hit
   of that collection after the revoke would show anything.
2. After the wait and the replies over HTTP, the reporter and the curator each open a
   run through `loom_op` in a session of their own, send that search, build the
   report from its document hits and complete the run with it.
3. Each then reads the document of `reporting-procedures` with `knowledge.get` through
   `loom_op`. The answer must be a tool result with the error flag.
4. The reviewer reads `run.reliance` for the reporter's MCP run over HTTP, with
   `namespaces` naming the collection of the audience the reporter still reads and
   the revoked one.

The checks are those of the replies over HTTP, each named after `mcp_`: the report, no
hit of the revoked collection, the refused read, the equality with the curator, and no
receipt under the revoked collection. The stage compares two readers on one transport
and never two transports: the transports word a refusal differently, and over MCP a
reader is also served the third collection, which its grants reach.

The stage then prints three more lines:

```text
  mcp: hits_from_revoked: 0
  mcp: get: 400 NAMESPACE_NOT_ACCESSIBLE, as never granted
  mcp: receipts_in_revoked: 0
```

A check that was not made is listed in the stage's `not_made` with its reason, and does
not fail the stage:

- `not_served_over_mcp`: the search before the revoke did not serve the passage. The
  stage sends nothing more over MCP, lists every check of that half, prints
  `mcp: not made: the search did not serve the passage before the revoke`, and the
  coverage entry reads `transports: ["http"]`. A `loom_search` drops a document hit
  whose similarity is below `LOOM_MCP_LOOM_SEARCH_KNOWLEDGE_MIN_SIMILARITY` (0.3), so
  a deployment whose embedder scores the passage below that floor reads this.
- `not_recorded`: the reporter's MCP run holds no receipt at all, which is not "no
  receipt under the revoked collection". The stage then reads
  `receipts_in_revoked: "not_recorded"`.

The result's `reach` lists under `mcp` what the reporter's token called in the stage:
`search.query` with the tool `loom_search`, and `run.begin`, `run.get`, `run.complete`
and `knowledge.get` with the tool `loom_op`. The refused read is listed with
`answered: false` and its code.

### The result

The result holds, beside the fields of the
[result document](knowledge-factory-workflow.md#the-result-document):

| Field                   | Holds                                                                                                                     |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `case`                  | `two-source`                                                                                                              |
| `qualified`             | `null`                                                                                                                    |
| `run.collections`       | The names of the collections the run created or may have created                                                          |
| `runs`                  | `report_run` and `wider_reply`, each with its `run_id`                                                                    |
| `stages`                | `preflight`, `setup`, `report_run` and `wider_reply`                                                                      |
| `sources`               | In `setup`, per collection in the fixture's order: the fixture `name`, the `namespace`, `delivered`, `doc_id`, `revision` |
| `source_unavailable`    | In `setup`: the collection the flag named, or `null`                                                                      |
| `question`              | In each reply's stage: the id of the question                                                                             |
| `searched`              | The fixture names of the collections the search named, in order                                                           |
| `parts`                 | Per part: `part`, `state` and, for a cited part, `collection` and `document` by their fixture names and `revision`        |
| `receipts`              | Per cited document the reliance answer lists as cited: `collection`, `document`, `revision` and `read: "run.reliance"`    |
| `outside_audience`      | In `report_run`: `collection`, and the counts `hits` and `receipts`; `receipts` is `null` when no absence was read        |
| `third_collection`      | In `wider_reply`: the counts `citations` and `receipts`                                                                   |
| `first_reply_unchanged` | In `wider_reply`: whether the repeated search and the first run's receipts equal what `report_run` recorded               |

`tests/unit/test_sdk_example_knowledge_factory_two_source.py` runs the case against a
scripted server, and `tests/integration/test_sdk_example_knowledge_factory_two_source.py`
against a live one, where it also compares the result with the fixture's
`two-source/expected.json` and, for a run with the flag, with the entry of
`two-source/expected-source-unavailable.json` for the collection named.

A run with `--stage revoked-access` adds:

| Field                 | Holds                                                                                                                                                                    |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `stages_selected`     | `revoked-access`                                                                                                                                                         |
| `runs`                | `revoked_reader` and `revoked_never_granted` beside the two replies, each with its `run_id`; in a run over MCP also `revoked_reader_mcp` and `revoked_never_granted_mcp` |
| `revoked`             | In the stage's entry: the fixture name of the collection whose grant was revoked                                                                                         |
| `wait_ms`             | The wait until the fifth refusal in a row, in milliseconds; `null` when the stage ended before the wait                                                                  |
| `not_made`            | The checks the stage did not make, each with its `check` and its `reason`, `not_served_over_mcp` or `not_recorded`; empty when it made every check                       |
| `hits_from_revoked`   | Under `http` and `mcp`: the count of hits and citations of the revoked collection in the reporter's reply                                                                |
| `refused_read`        | Under `http` and `mcp`: the `status` and `code` of the reporter's read, and `as`: `never_granted` when the two replies are equal, `another_answer` when they differ      |
| `receipts_in_revoked` | Under `http` and `mcp`: the count of items the reporter's new run holds under the revoked collection; under `mcp`, `not_recorded` for a run that holds no receipt        |
| `report`              | Under `http` and `mcp`: the parts of the reporter's report after the revoke                                                                                              |
| `transports`          | In the coverage entry `revoked_access`: the transports the stage's checks were made on, `http` and, when the checks over MCP were made, `mcp`                            |
| `reach`               | In a run over MCP, under `mcp`: what the reporter's token called in the stage                                                                                            |

`tests/unit/test_sdk_example_knowledge_factory_two_source_revoked_access.py` runs the
stage against a scripted server.
`tests/integration/test_sdk_example_knowledge_factory_two_source_revoked_access.py`
runs it against a live one, once per transport, and compares each result with the
fixture's `two-source/expected.json` and what the result of that transport in
`two-source/expected-revoked-access.json` adds to it. The run over MCP is made on a
server process started with that similarity floor at 0. The file also reads the wait
through two server processes in turn.

### Clean up, and what remains

```sh
python sdk/python/examples/knowledge_factory.py cleanup --result kf-two-source.json \
  --accept-org-cache-loss
```

`cleanup` takes the same inputs as after a default run. It first reads the reviewer's
`collection.list` to its end and decides for each name in `run.collections`:

- listed with the run's marker in its description: deleted with `collection.delete`
- listed without the marker: `cleanup` refuses, exit code 3, and names it. It sends no
  delete and no erasure request when any collection or namespace of the run lacks the
  marker.
- not listed: reported absent. The pass fails on it only when the run recorded that it
  created the collection.

A collection the result file does not name is never deleted, whatever its description.

A delete erases what the collection holds inside the request, so it follows the rule of
a namespace's erasure. `cleanup` writes an entry with `kind: "collection"` and status
`requested` to `erasures` before it sends the delete, once, and records the answer's
`erasure_id` and `erasure_status`. A 4xx removes the entry and fails the pass. A delete
that gets no usable answer is never sent again: `cleanup` reads the list again, and
when it no longer shows the collection the entry reads `not_read` and the pass fails,
because no token of the example reads that erasure. To have the delete sent again,
remove the entry from `erasures`. A later `cleanup` sends no delete for a collection
that has an entry.

The status of a collection's erasure is served to an org-wide administrator, so a
collection's `residue_count` stays `null` in the result file. An org administrator
reads it with `erasure.status` and the `erasure_id` of the entry.

A collection that `--source-unavailable` left empty carries the run's marker and is
deleted with the others, and so is the one whose grant `--stage revoked-access`
revoked: the reviewer, who deletes it, keeps its own grant. The curator's grants of
that stage go with the collections.

The two namespaces are then erased as after a default run, which removes the two runs
of the replies and their reports. `cleanup` exits 0 when every
namespace erasure completed with no residue and every collection entry reads
`completed`, 1 when one did not, and 3 when it refused.

What remains, beside [what a default run leaves](knowledge-factory-workflow.md#clean-up-and-what-remains):
the names of the deleted collections, which Loom never uses again, and their erasure
ledger rows.

The org must be disposable. Each create, delete and grant moves the org's grant
watermark, and each erasure drops the org's replay cache and its cached query vectors.

### The same calls without the script

On each surface:

| Operation                                                                                        | MCP           | SDK                                   | CLI                           | Dashboard                       |
| ------------------------------------------------------------------------------------------------ | ------------- | ------------------------------------- | ----------------------------- | ------------------------------- |
| `collection.create` with `namespace`, `description`                                              | `loom_op`     | `agent.client.collection.create(...)` | `loom call collection.create` | Documents (`/documents`)        |
| `collection.list` with `cursor`                                                                  | `loom_op`     | `agent.client.collection.list(...)`   | `loom call collection.list`   | Documents (`/documents`)        |
| `collection.delete`                                                                              | `loom_op`     | `agent.client.collection.delete(...)` | `loom call collection.delete` | Documents (`/documents`)        |
| `grants.create` with `subject`, `role`                                                           | `loom_op`     | `agent.client.grants.create(...)`     | `loom call grants.create`     | Documents (`/documents`)        |
| `grants.revoke` with `subject`                                                                   | `loom_op`     | `agent.client.grants.revoke(...)`     | `loom call grants.revoke`     | Documents (`/documents`)        |
| `knowledge.upsert` with `source_uri`, `title`, `content`                                         | `loom_op`     | `agent.client.knowledge.upsert(...)`  | `loom call knowledge.upsert`  | Documents (`/documents`)        |
| `knowledge.get` with `source_uri`                                                                | `loom_op`     | `agent.client.knowledge.get(...)`     | `loom call knowledge.get`     | Documents (`/documents`)        |
| `knowledge.search` with `namespace`, `namespaces`, `namespace_scope`, `query`, `top_k`, `rerank` | `loom_op`     | `agent.client.knowledge.search(...)`  | `loom call knowledge.search`  | Documents (`/documents`)        |
| `run.begin` with `goal`, `session_id`                                                            | `loom_op`     | `agent.client.run.begin(...)`         | `loom call run.begin`         | none: an agent's own step       |
| `run.complete` with `run_id`, `status`, `outcome`, `final_response`                              | `loom_op`     | `agent.client.run.complete(...)`      | `loom call run.complete`      | none: an agent's own step       |
| `run.get` with `run_id`                                                                          | `loom_op`     | `agent.client.run.get(...)`           | `loom call run.get`           | Runs (`/runs`)                  |
| `run.reliance` with `run_id`, `namespaces`                                                       | `loom_op`     | `agent.client.run.reliance(...)`      | `loom call run.reliance`      | Runs (`/runs`)                  |
| `search.query` with `query`, `recipe`, `bodies`                                                  | `loom_search` | `agent.client.search.query(...)`      | `loom call search.query`      | none: no page sends this search |

The example makes these calls over HTTP with the Python SDK: `call_with_meta`, and for
the labelled search the transport's `post_with_meta` with the `X-Loom-Run-Id` header.
Over MCP each is reached by name through `loom_op`, except `search.query`, which is
the `loom_search` tool. In the
dashboard the Documents page shows the collections and their documents and searches them, a
collection's **Share** dialog shows the reader's grant and removes it, and a run's
detail on the Runs page lists what it was served, with the namespace of an item that is
not the run's.

From the command line the reliance read of a run over other collections is:

```sh
loom call run.reliance namespace=<team> run_id=<id> \
  namespaces:='["<collection>", "<collection>"]'
```

and the revoke of a reader's grant on a collection is:

```sh
loom call grants.revoke namespace=<collection> subject=<subject>
```

## A dispute

Two definitions of one name can say different things, and Loom prefers neither
([definitions that differ](../concepts/identities-and-namespaces.md#definitions-that-differ)).
The case shows the three states such a name reads as: `suspected`, `allowed` once an
administrator records that both apply, and `suspected` again after an edit.

The fixture is `knowledge_factory_fixture/dispute/case.json` beside the example. It
names the name `active customer` with a question about it, three definitions of that
name, the published one, a second one and one labelled `high`, two later wordings of
the second, two definitions of the name `churned customer` that declare different
teams in `applies_to`, and the reason of the allow.

```sh
python sdk/python/examples/knowledge_factory.py run --case dispute \
  --result kf-dispute.json
```

The case has five stages: `preflight`, `setup`, `dispute`, `resolution` and `reopen`. A
run of it reads the coverage entry `disputes` as exercised, which does not gate
`qualified`. `preflight` works as in the [two-source case](#two-sources): a case file
that lacks a key a stage reads ends the run `not_ready`, exit code 3, and a missing op
or field of this case ends it `unavailable`, exit code 4, before any write.

Every definition is a row saved for the whole team namespace under a `definition/` key:
each `memory.set` sends `agent: "-"` and `memory_type: "definition"`. The reader of the
dispute is the reporter: the read needs `viewer` on the team namespace, and the reporter
holds `writer`.

`setup` registers the two namespaces with the run's marker. The curator writes the
first definition, and the reviewer reads it and publishes it with `memory.promote` by
its content hash. The curator then writes the second definition of the name and the two
definitions of the other name.

### The dispute

1. The reporter's `memory.definitions.disputes` with `term` reads the name as one
   dispute with the state `suspected`, the two definitions as its claims and no
   exception. Each claim carries the id, the version and the content hash that the
   reporter's `memory.get` of its key serves.
2. The other name reads as `alternatives`: its two definitions are for different teams.
3. The curator sends the second definition again as it is, and then edits it with
   `if_match_sha256`. After each write the dispute holds both definitions, and the
   published one keeps its version and hash. It is still governed, under the same
   promotion: a write selects no winner.
4. The curator's allow of the two definitions is refused for its role, 403
   `AUTH_INSUFFICIENT`, and the dispute reads as before. An answer of
   `resolved: false` counts as refused too.
5. The reviewer writes a third definition of the name with `sensitivity: "high"`. The
   read does not compare such a row. Against the answer before the write, `skipped` is
   one higher, `disputes`, `compared`, `capped` and `unread_names` are the same, and the
   answer holds neither the row's key, its content hash nor its text.

`compared` and `skipped` count the definitions of the whole namespace, whatever `term`
names: `compared` reads 4 here, the two definitions of each name. `skipped` counts the
rows the read left out, so the case reads its rise by one and not its value.

```text
  active customer: suspected; churned customer: alternatives
```

### The allow

`resolution` opens a run of the reporter on a new client, searches the question with the
run's label and closes the run. The first result is the governed definition with the
published text, and `run.reliance` lists the revision the run was served.

The reviewer then reads the dispute and sends one `conflicts.resolve` with
`decision: "allow"`: the ids of the two definitions, the content hash of each as that
read served it, and the reason. The reporter's read then shows the state `allowed` and
one exception that is `current`, names both keys and the reason, and reads
`allowed_by: human:<the reviewer's subject>`. The two claims hold the hashes the allow
named.

A second run of the reporter is served the same revision as the first. The allow
changes no memory and no served text: it records that two texts both apply, and the
published definition still holds the hash the allow named.

```text
  active customer: allowed
```

When the reviewer's read does not show both definitions within 10 s, the stage fails
with `not_visible_in_time` and sends no allow. An allow that Loom refuses stops the
stage. One that gets no usable answer is not sent again: the reporter's dispute read
says whether it was recorded, and the stage fails when the read does not show it within
10 s. While a replica that does not read an allowed pair is live, an allow answers 503
and the stage ends `failed`: run the case after the rollout.

### After an edit

`reopen` has the curator edit the second definition once more. The reporter's read
shows the name as `suspected` with both definitions, the exception reads
`current: false`, and the second definition holds a hash the allow did not name. An
allow covers two texts, so an edit of either ends it.

```text
  active customer: suspected
```

With `--transport mcp` the stages `dispute`, `resolution` and `reopen` each also read
the dispute over MCP, through `loom_op` in a session of the reporter's token, and
compare the answer with the HTTP one on `disputes`, `compared`, `skipped`, `capped` and
`unread_names`. An MCP answer leaves out empty values and writes a large integer as
decimal text, so both answers are compared without them. The check is
`mcp_read_equals_http_suspected`, `_allowed` or `_reopened`, and the stage's entry gains
`mcp_session_id` and `mcp_read_equals_http`. The allow is sent over HTTP.

### On a search hit

An agent meets a definition in a search, not in the dispute read. Each of the three
stages therefore ends with two searches of the question by the reporter: `memory.search`
with the run's search fields, and `search.query` with `namespace_scope: "this"`,
`recipe: "fast"` and `bodies: "unit"`. Neither calls a model. The hit of the published
definition carries `use_guidance`
([using retrieved guidance](../features/memory/history-and-provenance.md#using-retrieved-guidance)):

| Stage        | `next_step`               | `dispute`    | `definition_dispute.state` | The one claim in `others`                           |
| ------------ | ------------------------- | ------------ | -------------------------- | --------------------------------------------------- |
| `dispute`    | `clarify_dispute`         | `unresolved` | `suspected`                | the second definition, as the dispute read lists it |
| `resolution` | any but `clarify_dispute` | `none`       | `allowed`                  | a text whose hash the allow named                   |
| `reopen`     | `clarify_dispute`         | `unresolved` | `suspected`                | the edited text, whose hash the allow did not name  |

In `dispute` the other claim's `memory_key`, `version`, `content_sha256` and
`applies_to` equal the claim of the dispute read. The checks are
`dispute_hit_reads_unresolved_with_the_other_claim`,
`resolution_hit_reads_no_dispute_and_carries_the_allowed_claim` and
`reopen_hit_reads_unresolved_with_the_edited_claim`. The `search.query` hit carries the
same `use_guidance` object as the `memory.search` hit:
`<stage>_hit_agrees_on_both_http_reads`.

Loom derives a hit's dispute on each request under a short deadline, and a hit whose
dispute was late reads `dispute: unknown`. Both searches are repeated for up to 10 s
until the hit reads the value of its state. A hit that still reads `unknown` fails its
check with `unknown` and is never read as `none`; no hit fails it with
`not_visible_in_time`, and a hit without the dispute object with `not_recorded`, which
is what a server that does not serve the object answers. A search answer that names a
sent field in `ignored_args` ends the stage `unavailable`.

The definition labelled `high` is on no hit: in `dispute` neither whole answer holds
its key, its content hash or its text (`withheld_claim_in_no_hit_and_no_guidance`).

With `--transport mcp` the reporter also searches with the `loom_search` tool in each of
the three stages, in a session of its own, with the same question and fields. The step,
the dispute and the state are read from the definition's hit in the structured content.
Where that hit carries no `use_guidance` they are read from the text: the step from
`[use: <step>]` on the definition's line, and the dispute from the lead on that line or
on an item printed under it, where `DISPUTED with` is `unresolved` and
`BOTH APPLY with` is `none` with the state `allowed`. The three must equal the HTTP
`search.query` hit's: `<stage>_hit_agrees_over_mcp`. In `dispute` the tool result,
structured content and text, holds nothing of the definition labelled `high`
(`withheld_claim_in_no_mcp_result`). A tool result with the error flag fails the stage
with its code.

Each of the three stages' entries holds `hit`: under `http` the `next_step`, the
`dispute`, the `state` and `others`, each with its `memory_key`, `version`, `sha256` and
`applies_to`; with `--transport mcp` also `mcp`, with `next_step`, `dispute`, `state`
and `read`, which is `structured` or `text`. A value a hit does not hold reads
`not_recorded`.

The result's `reach` lists what the reporter's token called in the three stages. Under
`http`: `memory.definitions.disputes`, `memory.get`, `memory.search`, `search.query`,
`run.begin`, `run.complete` and `run.reliance`. With `--transport mcp`, under `mcp`:
`memory.definitions.disputes` with the tool `loom_op` and `search.query` with the tool
`loom_search`. Each names `dispute` as its stage, the first to call. An operation Loom
refuses reads `answered: false` with its code, and its stage fails. A dispute read that
answers 503 is read again and its stage can pass: `memory.definitions.disputes` then
still reads `answered: false` with that code. No call of the reviewer or the curator is
listed.

### What the dispute result holds

The result holds, beside the fields of the
[result document](knowledge-factory-workflow.md#the-result-document):

| Field          | Holds                                                                                                                        |
| -------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `case`         | `dispute`                                                                                                                    |
| `qualified`    | `null`                                                                                                                       |
| `runs`         | `before_allow` and `after_allow`, each with its `run_id` and the `revision` it was served                                    |
| `revision`     | In `setup`: the published definition as the reviewer read it before the promotion, with `promotion_event` and `copy`         |
| `state`        | In `dispute`, `resolution` and `reopen`: the state of the name, `suspected`, `allowed` and `suspected`                       |
| `suspected`    | In the same three stages: the names that read `suspected`, the name, none and the name again                                 |
| `claims`       | In `dispute`: per definition its `key`, its `source` in the fixture, and the `version` and `sha256` the read served          |
| `alternatives` | In `dispute`: the names that read `alternatives`, with `name`, the disputed name, and `compared`, the count the read gave    |
| `withheld`     | In `dispute`: `skipped_before`, `skipped_after` and `in_answer`, whether the answer held anything of the row                 |
| `exception`    | In `resolution`: `keys`, the `sha256` of each text the allow named, `allowed_by` and `current`; in `reopen`: `current` alone |
| `served`       | In `resolution`: the revisions `before` and `after` the allow                                                                |
| `note`         | In `resolution`: `the allow changes no served text`                                                                          |
| `hit`          | In `dispute`, `resolution` and `reopen`: what the search hit of the published definition reads ([above](#on-a-search-hit))   |
| `reach`        | What the reporter's token called in those three stages, per transport                                                        |

`tests/unit/test_sdk_example_knowledge_factory_dispute.py` runs the case against a
scripted server, and `tests/integration/test_sdk_example_knowledge_factory_dispute.py`
against a live one, where it also compares the result with the fixture's
`dispute/expected.json`, sends both writes twenty times in parallel, and has two
readers, one over HTTP and one over MCP, search while ten allows and edits land: no hit
reads the pair as allowed beside a text no allow named.

`cleanup` is the one of the default case. The definitions, the allow and the two runs
are rows of the team namespace and are erased with it.

On each surface:

| Operation                                                                                                                         | MCP                                               | SDK                                             | CLI                                                                                            | Dashboard                                             |
| --------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- | ----------------------------------------------- | ---------------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| `memory.definitions.disputes` with `term`                                                                                         | `loom_op`                                         | `agent.client.memory.definitions_disputes(...)` | `loom call memory.definitions.disputes`                                                        | Review queue, Definitions tab (`/admin/review_queue`) |
| `conflicts.resolve` with `memory_id`, `peer_id`, `decision`, `reason`, `approved_sha256`, `peer_approved_sha256`                  | `loom_op`                                         | `agent.client.conflicts.resolve(...)`           | `loom call conflicts.resolve`                                                                  | Review queue, Definitions tab (`/admin/review_queue`) |
| `memory.set` with `memory_key`, `value`, `memory_type`, `if_match_sha256`, `sensitivity`                                          | `loom_op`                                         | `agent.client.memory.set(...)`                  | `loom call memory.set`                                                                         | Memories (`/memories`)                                |
| `memory.get` with `memory_key`                                                                                                    | `loom_op`                                         | `agent.client.memory.get(...)`                  | `loom call memory.get`                                                                         | Memories (`/memories`)                                |
| `memory.promote` with `memory_key`, `approved_sha256`, `rationale`                                                                | `loom_op`                                         | `agent.client.memory.promote(...)`              | `loom call memory.promote`                                                                     | Memories (`/memories`)                                |
| `memory.definitions.list`                                                                                                         | `loom_op`                                         | `agent.client.memory.definitions_list(...)`     | `loom call memory.definitions.list`                                                            | Review queue, Definitions tab (`/admin/review_queue`) |
| `memory.lineage` with `memory_key`, `scope`                                                                                       | `loom_op`                                         | `agent.client.memory.lineage(...)`              | `loom call memory.lineage`                                                                     | Memories (`/memories`)                                |
| `memory.search` with `query`, `namespace_scope`, `search_mode`, `rerank`, `bodies`, `retrieval_budget`, `scope`, `min_body_chars` | none: an agent searches memory with `loom_search` | `agent.client.memory.search(...)`               | `loom call memory.search`, or `loom memory-search`, which prints the other claim under the hit | Memories (`/memories`)                                |
| `search.query` with `query`, `namespace_scope`, `recipe`, `bodies`                                                                | `loom_search`                                     | `agent.client.search.query(...)`                | `loom call search.query`                                                                       | none: no page sends this search                       |
| `run.begin` with `goal`                                                                                                           | `loom_op`                                         | `agent.client.run.begin(...)`                   | `loom call run.begin`                                                                          | none: an agent's own step                             |
| `run.complete` with `run_id`, `status`, `outcome`, `memories_used`                                                                | `loom_op`                                         | `agent.client.run.complete(...)`                | `loom call run.complete`                                                                       | none: an agent's own step                             |
| `run.reliance` with `run_id`                                                                                                      | `loom_op`                                         | `agent.client.run.reliance(...)`                | `loom call run.reliance`                                                                       | Runs (`/runs`)                                        |

The example makes these calls over HTTP with the Python SDK's `call_with_meta`. Over
MCP a definition that the read compares is saved by a call that names `agent: "-"`,
because a write otherwise lands under the client's agent. An allow needs `admin` on the
namespace on every surface. In the dashboard the Review queue's Definitions tab lists
the names whose definitions differ with their state, and records an allow.

## Opt-in stages

A case can have stages that a run makes only when asked. `run --stage NAME` adds one
after the case's own stages, and the flag may be repeated: a name given twice runs
once. `run --help` lists each case's opt-in stages under the case. The default case has
`recurrence`, `use-guidance`, `stewardship`, `skill`, `required-suite` and
`review-policy`, the case `two-source` has [`revoked-access`](#a-revoked-grant), and the
case `dispute` has none.

```sh
python sdk/python/examples/knowledge_factory.py run --stage stewardship \
  --result kf-result.json
```

The run order is fixed, whatever the order of the flags: the case's own stages, with
`--transport mcp` the stage `mcp_run`, and then the selected opt-in stages in the order
`run --help` lists them. Every opt-in stage runs after the last stage of its case,
`evidence` in the default loop and `wider_reply` in the case `two-source`, because a
stage ahead of it would change what the case's own stages read. The case's own stages
therefore read the same in every selection. When one of them fails, the run stops there
and the selected stages stay `not_run`. `recurrence` is the first opt-in stage of the
default case: it reads the definition's runs and reports as the loop left them, before
a stage that reviews the definition or writes beside it.

A name that is not an opt-in stage of the chosen case is a usage error, exit code 2,
before any call or file. Its message lists the case's opt-in stages and not the word
typed. The flag has no environment variable.

Preflight asks the deployment for the ops and request fields of each selected stage
beside the case's own, and a missing one ends the run `unavailable`, exit code 4,
before any write. A stage that is not selected is not probed: a run without the flag is
not refused for an op that only an opt-in stage calls. The stage `revoked-access` is
held in the module of its case, so every run of `two-source` asks for `grants.revoke`
and `search.query`.

The result lists the selected stages in `stages_selected`, in run order, and holds one
entry of `stages` for each, after the case's own. The coverage entry of a selected
stage reads exercised. In a run without the flag its `needs` names the flag.

### Recurrence

`--stage recurrence` shows a problem that comes back after the correction, and ties the
failure to the revision the run was served. A third run of the reader is served the
published definition, a person says that its figure still looks wrong, and the run is
graded `fail`. The reader files a second report against the published revision and
names the first as related. The definition's runs by revision
([what an item's revisions were served to](../features/runs.md#what-an-items-revisions-were-served-to))
then list the failed run and the open report under the published revision, beside the
fresh run that passed.

```sh
python sdk/python/examples/knowledge_factory.py run --stage recurrence \
  --result kf-result.json
```

The person's turn is `recurrence_turn` in the fixture's `curation.json`: one sentence
that says the rate still looks wrong, with no figure, no column name and no fix. The
script plays the person. The turn is the `reason` of the grade and the `problem` of the
second report.

1. The reporter opens a third run with a new client and session and searches the
   question with the run's label. The first result must be the governed definition
   with the published text and `term_leg` `complete`. The reporter completes the run
   with `outcome: "none"`, the definition's key in `memories_used` and no reflection:
   the agent saw nothing fail.
2. The reviewer reads the run with `run.get` until it is closed, and grades it `fail`
   with `run.grade` and the turn as `reason`. The answer must read `graded: 1`.
3. The reporter reads `run.reliance` for the run. The newest version it lists for the
   definition must be the `copy` the `publication` stage recorded, the version the
   fresh run was served.
4. The reviewer reads the first report with `knowledge.reports.get` and keeps the
   whole answer.
5. The reporter reads the definition's source row with `memory.get`, for up to 10 s,
   until the read serves the `content_sha256` that `publication` recorded. It then
   files the second report with `knowledge.reports.submit`: that read's `version_text` and
   `content_sha256` as the target, `kind: "incorrect"`, the third run as `run_id`,
   `run:<run 3>` as its one evidence reference, the turn as `problem` and the first
   report's id in `related`. The reader files it: a report names as related only a
   report its filer reads, and the reader filed the first. The answer must be a new
   report, with another `report_id` than the first, `state: "open"` and `version: 1`.
6. The reviewer reads both reports. The second must read `open`, hold the first as its
   one `related` report, cite the third run and name the first report's reporter. The
   first must equal the answer of step 4 field for field and read `resolved`: a link
   is written on the report that names it, and changes nothing of the report it
   names.
7. The reviewer reads `run.revision_runs` for the definition with `kind: "memory"`.
   The revision that holds the version of step 3 must list the third run with the
   grade `fail` and the fresh run with the grade `pass`, and its `reports` must count
   an open report and hold the second report's id.

The read of step 7 is repeated for up to 10 s, until the third run is listed with a
grade and the report is named: a receipt is written after its read answered. The stage
prints the lines of a run stage for its run, and then:

```text
  recurrence: the failed run and the open report are under the published revision
```

Its entry of `stages` holds:

| Field               | Holds                                                                                                                                                                                                                                  |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `run`               | The third run's `run_id`, `served` as a run stage holds it, the `revision` Loom recorded and `grade`: `fail`                                                                                                                           |
| `reports`           | `resolved`, the first report's id and state, and `recurrence`, the second report's id and state with the id of the report it names as `related_to`                                                                                     |
| `revision_outcomes` | `read`, the fields the values were read from; under `published` the version and, for the fresh run and the third run, the `run_id` and `grade` the listing holds; `report_id`, the second report where the published revision names it |

A value the listing does not hold reads `not_recorded` and is filled in from no other
read. Where the answer serves no `reports`, the check of step 7 reads the second
report instead: it passes when the report is `open` and its `target_version_text` is a
version of the published revision, and `read` names that read.

The stage corrects nothing: it opens no correction, publishes nothing and updates
neither report. The second report stays `open`, and the result's `runs`, `links` and
`ids` are those of the default loop.

The stage fails on a first result that is not governed or holds other text, a grade
that grades no run, a third run with no receipt or one that names another version than
the published copy's, a submit that answers the first report's id, a second report
without the link, a first report that is reopened or whose evidence or resolving
revision changed, a third run that is not listed under the published revision with
the grade `fail`, a fresh run that is no longer listed there with the grade `pass`,
and a second report listed under another revision. A reader that is not served the
published revision within the wait files no report, and the stage fails with
`not_visible_in_time`. A submit that the server refuses
fails the stage with the server's code: a related report that its filer does not read
is refused with 422 `VALIDATION_FAILED`, as one that does not exist. A listing that
names `kind` or `key` in `ignored_args` is not an answer about the definition, and ends
the stage `unavailable`.

A submit that gets no usable answer is not sent again. The reviewer lists the reader's
reports on the definition, `knowledge.reports.list` with `reporter` and `target_key`,
for up to 10 s. The stage takes the listed report that is not the first, and fails when
the list shows none. A begin, a complete or a grade that gets no usable answer fails
the stage and is not sent again.

`cleanup` is the one of the default case. The run, its receipts and both reports are
rows of the team namespace and are erased with it.

`tests/unit/test_sdk_example_knowledge_factory_stage_recurrence.py` runs the stage
against a scripted server, and `tests/integration/test_sdk_example_knowledge_factory_stages.py`
against a live one, where it also compares the result with the fixture's
`stage-recurrence/expected.json`.

On each surface:

| Operation                                                                                                                                          | MCP                                               | SDK                                          | CLI                                  | Dashboard                                           |
| -------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- | -------------------------------------------- | ------------------------------------ | --------------------------------------------------- |
| `run.begin` with `goal`                                                                                                                            | `loom_op`                                         | `agent.client.run.begin(...)`                | `loom call run.begin`                | none: an agent's own step                           |
| `memory.search` with `query`, `namespace_scope`, `search_mode`, `rerank`, `bodies`, `retrieval_budget`                                             | none: an agent searches memory with `loom_search` | `agent.client.memory.search(...)`            | `loom call memory.search`            | Memories (`/memories`)                              |
| `run.complete` with `run_id`, `status`, `outcome`, `memories_used`                                                                                 | `loom_op`                                         | `agent.client.run.complete(...)`             | `loom call run.complete`             | none: an agent's own step                           |
| `run.get` with `run_id`                                                                                                                            | `loom_op`                                         | `agent.client.run.get(...)`                  | `loom call run.get`                  | Runs (`/runs`)                                      |
| `run.grade` with `run_id`, `grade`, `source`, `reason`                                                                                             | `loom_op`                                         | `agent.client.run.grade(...)`                | `loom call run.grade`                | Runs, a run's grade (`/runs`)                       |
| `run.reliance` with `run_id`                                                                                                                       | `loom_op`                                         | `agent.client.run.reliance(...)`             | `loom history run`                   | Runs (`/runs`)                                      |
| `memory.get` with `memory_key`                                                                                                                     | `loom_op`                                         | `agent.client.memory.get(...)`               | `loom call memory.get`               | Memories (`/memories`)                              |
| `knowledge.reports.submit` with `run_id`, `kind`, `target_kind`, `target_key`, `target_version`, `target_sha256`, `problem`, `evidence`, `related` | `loom_op`                                         | `agent.client.knowledge.reports_submit(...)` | `loom call knowledge.reports.submit` | Memories (`/memories`)                              |
| `knowledge.reports.get` with `report_id`                                                                                                           | `loom_op`                                         | `agent.client.knowledge.reports_get(...)`    | `loom call knowledge.reports.get`    | Review queue, Reports (`/admin/review_queue`)       |
| `knowledge.reports.list` with `reporter`, `target_key`                                                                                             | `loom_op`                                         | `agent.client.knowledge.reports_list(...)`   | `loom call knowledge.reports.list`   | Review queue, Reports (`/admin/review_queue`)       |
| `run.revision_runs` with `kind`, `key`                                                                                                             | `loom_op`                                         | `agent.client.run.revision_runs(...)`        | `loom call run.revision_runs`        | Memories, a memory's Served revisions (`/memories`) |

The example makes these calls over HTTP with the Python SDK's `call_with_meta`, and the
labelled search with `transport.post_with_meta`, which sends the run's id in the
`X-Loom-Run-Id` header. Over MCP each op but the search is reached by name through
`loom_op`. In the dashboard a memory's drawer on the Memories page lists its served
revisions with the runs and the reports of each, and the Review queue's Reports tab
shows a report with its related reports.

### Use guidance

`--stage use-guidance` reads the
[use guidance](../features/memory/history-and-provenance.md#using-retrieved-guidance)
on what the reader's searches serve, and shows a person's review changing a note's
step. Every search hit of a stored memory row carries `use_guidance`: a `next_step`,
the `reasons` for it and the facts they were decided from. The server decides each from
stored facts, with no model call. The fixture's `stage-use-guidance/note.json` holds
the note the stage writes and reviews, under the key `note/report-timezone`, which no
other stage writes.

```sh
python sdk/python/examples/knowledge_factory.py run --stage use-guidance \
  --result kf-result.json
```

A reading is one pair of reads by the reporter for one query: the `memory.search` of
the default loop, and `search.query` with `top_k: 10`, `namespace_scope: "this"`,
`recipe: "fast"` and `explain: true`. With `explain` the answer-first rules of
`search.query` withhold no memory hit. Its memory section still leaves out a hit the
calibration flags below its threshold, so the stage compares the keys both reads return.
The hits of `search.query` are its `memory.results`.

1. The curator, a service account, writes the note with `memory.set` and
   `if_match_sha256: "absent"`, with no `proposed` field, no source and no memory type.
   The answer must read `status: "active"`. A reading of the note's own sentence must
   serve the key on both reads with `next_step: "validate_lead"`, the reason
   `no_attestation` and `review: "none"`.
2. The curator reads the note with `memory.get` and sends `memory.verify` with the
   team namespace, the key, the agent the note is stored under and, as
   `if_match_sha256`, the hash that read served. The answer must read `found: true`,
   `changed: true` and `verification: "process"`, with a `verified_by` that begins
   `process:` and the `content_sha256` of the write. A reading then serves
   `validate_lead` with the reason `process_review_current` and `review: "process"`: a
   service account's review leaves the note a lead.
3. The reviewer, a person, reads the note and sends `memory.verify` the same way, with
   the hash of its own read. The answer must read `verification: "human"`, with a
   `verified_by` that begins `human:` and the same `content_sha256`: a review changes no
   text. A reading then serves `follow_if_applicable` with the reason
   `human_review_current` and `review: "human"`.
4. A reading of the loop's question. Every hit of both reads must be a stored row, with
   a `source` of `fact` or `anchor`, and carry `use_guidance` with one of the six steps
   and at least one reason. A key both reads return must carry the same `use_guidance`
   object on both.
5. Both reads must return the corrected definition as a governed hit that carries
   guidance, the same on both. The stage prints that guidance as served.
6. The scripted reader says what it does with each hit of the question: the governed
   definition is `published_definition`, any other hit whose step is
   `follow_if_applicable` is `followed`, and every other hit is `lead`. Its reply is
   built from the first two kinds and lists the leads apart. The reply is a value of the
   result: no call writes it.

The server names the attester of a review from the token, so the stage sends no actor.
The guidance of a hit is read under a short budget, and a hit can be served from the
search document of the version before a review, so a reading is repeated for up to 10 s
until both reads show the step, the reason and the review. The stage prints four lines:

```text
  use-guidance: note after its write: validate_lead (no_attestation)
  use-guidance: note after a service account's review: validate_lead (process_review_current)
  use-guidance: note after a person's review: follow_if_applicable (human_review_current)
  use-guidance: definition/active-account as served: validate_lead (required_evidence_unknown, review_unknown, freshness_unknown)
```

What a host does with a hit follows its `next_step`
([using retrieved guidance](../features/memory/history-and-provenance.md#using-retrieved-guidance)):

| `next_step`            | What a host does with the hit                                               |
| ---------------------- | --------------------------------------------------------------------------- |
| `inspect_only`         | Reads it to diagnose, and does not act on it                                |
| `clarify_dispute`      | Asks which of the definitions that disagree applies before it uses either   |
| `recheck_source`       | Checks the source or the code the row describes before it relies on the row |
| `obtain_review`        | Asks for a review: one is pending, or the row's review covers other text    |
| `validate_lead`        | Treats it as a lead, and confirms it before it acts on it                   |
| `follow_if_applicable` | Follows it where it applies to the task: a person attested its current text |

The stage asserts no step for the definition. A governed hit is served from the
definition's published copy, and its step is the server's to decide from other facts
than a review. The reader uses the definition as published and says so in `used_as`.

The stage reviews a note of its own. The team note of the default loop was accepted
from a proposal, and an accepted proposal carries the review of the person who accepted
it, so that note has no unreviewed reading. It is among the question's hits like any
other row, and the stage asserts nothing for it.

Its entry of `stages` holds:

| Field        | Holds                                                                                                                                                                                                                         |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `note`       | `key`, and `readings`, one after the write and one after each review: `after` (`write`, `process_review` or `person_review`), `next_step`, `reason`, the reason the reading is checked for, `review`, and `reasons` as served |
| `hits`       | One row per key the question's reading returned: `key`, `governed`, `next_step`, `reasons`, `review`, `used_as`, and `reads`, the reads that returned it                                                                      |
| `definition` | `key`, `next_step`, `reasons` and `review` of the corrected definition's hit                                                                                                                                                  |
| `reply`      | `built_from`, the keys the reader's reply rests on, and `leads`, the keys it lists apart                                                                                                                                      |

```json
"note": {
  "key": "note/report-timezone",
  "readings": [
    { "after": "write", "next_step": "validate_lead", "reason": "no_attestation", "review": "none", "reasons": ["no_attestation", "source_asserted", "dispute_unknown"] },
    { "after": "process_review", "next_step": "validate_lead", "reason": "process_review_current", "review": "process", "reasons": ["process_review_current", "source_asserted", "dispute_unknown"] },
    { "after": "person_review", "next_step": "follow_if_applicable", "reason": "human_review_current", "review": "human", "reasons": ["human_review_current", "source_asserted", "dispute_unknown"] }
  ]
},
"definition": { "key": "definition/active-account", "next_step": "validate_lead", "reasons": ["required_evidence_unknown", "review_unknown", "freshness_unknown"], "review": "unknown" },
"reply": { "built_from": ["definition/active-account", "note/column-names", "note/report-timezone"], "leads": [] }
```

`hits`, `reply`, the `reasons` of a reading and the definition's guidance follow what
the namespace holds, so the fixture's `stage-use-guidance/expected.json` compares each
reading's `next_step`, `reason` and `review` and none of those.

The stage fails on a note that is not stored active, which also ends it; on a reading
that does not show its step, reason and review within the wait, with what each read
served last in the check's detail; on a review whose answer names another kind of
attester or another hash; on a hit that is no stored row, carries no guidance or names
a step outside the six, with the read, the key and what was served in the detail; on a
key whose guidance differs between the two reads; on a question whose reads do not
return the governed definition; and on a reply built from a lead. A `memory.verify`
answered 409 `PRECONDITION_FAILED` means that the note holds other text than the hash
that was read. The stage fails there, because nothing else writes the note's key.

The write and each review are sent once. One that gets no usable answer is settled by
`memory.get`, from the row's `status`, `verification` and `verified_by`, and the stage
fails when the read does not show it.

`cleanup` is the one of the default case. The note and its two attestations are rows of
the team namespace and are erased with it.

`tests/unit/test_sdk_example_knowledge_factory_stage_use_guidance.py` runs the stage
against a scripted server, and `tests/integration/test_sdk_example_knowledge_factory_stages.py`
against a live one, where it also compares the result with the fixture's
`stage-use-guidance/expected.json` and sends the two reads from thirty readers while the
note is reviewed.

On each surface:

| Operation                                                                                              | MCP                                               | SDK                               | CLI                       | Dashboard                       |
| ------------------------------------------------------------------------------------------------------ | ------------------------------------------------- | --------------------------------- | ------------------------- | ------------------------------- |
| `memory.search` with `query`, `namespace_scope`, `search_mode`, `rerank`, `bodies`, `retrieval_budget` | none: an agent searches memory with `loom_search` | `agent.client.memory.search(...)` | `loom memory-search`      | Memories (`/memories`)          |
| `search.query` with `query`, `top_k`, `namespace_scope`, `recipe`, `explain`                           | `loom_search`                                     | `agent.client.search.query(...)`  | `loom call search.query`  | none: no page sends this search |
| `memory.verify` with `namespace`, `memory_key`, `agent`, `if_match_sha256`                             | `loom_op`                                         | `agent.client.memory.verify(...)` | `loom call memory.verify` | Memories (`/memories`)          |
| `memory.set` with `memory_key`, `value`, `if_match_sha256`                                             | `loom_op`                                         | `agent.client.memory.set(...)`    | `loom call memory.set`    | Memories (`/memories`)          |
| `memory.get` with `memory_key`                                                                         | `loom_op`                                         | `agent.client.memory.get(...)`    | `loom call memory.get`    | Memories (`/memories`)          |

The example makes these calls over HTTP with the Python SDK's `call_with_meta`. Both
searches serve the hit field `use_guidance`. Over MCP an agent's search is `loom_search`,
which is `search.query` and carries the same guidance on its memory hits; `memory.search`
is not served there, and `memory.verify`, `memory.set` and `memory.get` are reached by
name through `loom_op`. From the command line `loom memory-search --json-agent` prints a
memory search with each hit's `use_guidance`. In the dashboard a search result shows its
guidance label, and a memory's detail has the control that verifies it.

### Stewardship

`--stage stewardship` gives the definition the loop corrected a
[steward](../features/memory/history-and-provenance.md#stewardship) and a dated review
of its text. The target is the namespace-wide row of the definition, so every call
that names it sends `target_kind: "memory"`, the definition's key and `agent: "-"`: a
client otherwise puts the caller's agent on the call.

1. The reviewer and the reporter each read the definition with `memory.get`. Both must
   be served the `content_sha256` of the revision `publication` recorded: the text to
   review is the published text.
2. The curator's `stewardship.assign` is refused for its role, 403 `AUTH_INSUFFICIENT`,
   and the reviewer's `stewardship.get` answers `found: false`.
3. The reviewer, a person with `admin` on the team namespace, assigns itself as steward
   with `review_every_days: 90`. The answer reads `changed: true` and names the steward
   as the reviewer's subject in lower case.
4. The steward's own list, `stewardship.list` with `mine: true`, holds the definition
   with the state `never_reviewed`.
5. The steward records a review with `stewardship.review`: `result: "confirmed"` and,
   as `if_match_sha256`, the hash its own `memory.get` served. No stewardship answer
   carries a content hash, so the hash the stage records is the one it sent.
6. The steward's `stewardship.get` reads the state `current`, the newest review
   `confirmed` with `of_current_content: true`, and a `next_review_at` between 89 and
   91 days after the review's `reviewed_at`. Both dates are of the one answer, so the
   check reads no clock of the client. The review is not compared by version: a
   confirmed review attests the memory, which writes a version of the row with the
   same text.
7. The reporter's search has the governed definition as its first result, with the
   published text, and its `memory.get` serves the `content_sha256` it served before
   the review. A review changes no text, and a state changes no read.

A read that must show the assign or the review is repeated for up to 10 s. The stage
prints one line:

```text
  stewardship: never_reviewed -> current, next review in 90 days
```

Its entry of `stages` holds:

| Field                 | Holds                                                                                       |
| --------------------- | ------------------------------------------------------------------------------------------- |
| `assignment`          | `target_kind`, `target_key`, `steward` and `review_every_days`, as the assign answered them |
| `state_before`        | The state the steward's list showed after the assign: `never_reviewed`                      |
| `state_after`         | The state after the review: `current`                                                       |
| `reviewed`            | `sha256`, the hash the review sent, and `result` and `of_current_content` of the review     |
| `next_review_in_days` | The whole days from the review to the next one: 90; `not_recorded` without a next review    |

The entry holds no date, so the results of two runs compare equal.

The stage fails on an assign the curator is admitted to, a definition that has a
steward before the assign, an item that does not read `never_reviewed` after it, a
review recorded for other text, after which the item reads `out_of_date`, a next review
outside 89 to 91 days, a definition that is not governed after the review, and a
changed content hash. A review answered 409 `PRECONDITION_FAILED` means that the text
changed between the read and the review: the stage fails and does not read the text
again to review it unseen. An assign or a review that gets no usable answer fails the
stage and is not sent again. The reviewer sends no assign for a definition that has a
steward, and no review of an item that does not read `never_reviewed`.

While a replica that does not record stewardship is live, an assign or a review
answers 503 and the stage ends `failed`: run the stage after the rollout.

`cleanup` is the one of the default case. The assignment and the review are rows of the
team namespace and are erased with it.

`tests/unit/test_sdk_example_knowledge_factory_stage_stewardship.py` runs the stage
against a scripted server, and `tests/integration/test_sdk_example_knowledge_factory_stages.py`
against a live one, where it also compares the result with the fixture's
`stage-stewardship/expected.json`.

On each surface:

| Operation                                                                                              | MCP                                               | SDK                                    | CLI                            | Dashboard                                             |
| ------------------------------------------------------------------------------------------------------ | ------------------------------------------------- | -------------------------------------- | ------------------------------ | ----------------------------------------------------- |
| `stewardship.assign` with `target_kind`, `target_key`, `agent`, `steward`, `review_every_days`         | `loom_op`                                         | `agent.client.stewardship.assign(...)` | `loom call stewardship.assign` | Review queue, Stewardship tab (`/admin/review_queue`) |
| `stewardship.list` with `mine`                                                                         | `loom_op`                                         | `agent.client.stewardship.list(...)`   | `loom call stewardship.list`   | Review queue, Stewardship tab (`/admin/review_queue`) |
| `stewardship.review` with `target_kind`, `target_key`, `agent`, `result`, `if_match_sha256`            | `loom_op`                                         | `agent.client.stewardship.review(...)` | `loom call stewardship.review` | Review queue, Stewardship tab (`/admin/review_queue`) |
| `stewardship.get` with `target_kind`, `target_key`, `agent`                                            | `loom_op`                                         | `agent.client.stewardship.get(...)`    | `loom call stewardship.get`    | Review queue, Stewardship tab (`/admin/review_queue`) |
| `memory.get` with `memory_key`                                                                         | `loom_op`                                         | `agent.client.memory.get(...)`         | `loom call memory.get`         | Memories (`/memories`)                                |
| `memory.search` with `query`, `namespace_scope`, `search_mode`, `rerank`, `bodies`, `retrieval_budget` | none: an agent searches memory with `loom_search` | `agent.client.memory.search(...)`      | `loom call memory.search`      | Memories (`/memories`)                                |

The example makes these calls over HTTP with the Python SDK's `call_with_meta`. Over
MCP each stewardship op and `memory.get` is reached by name through `loom_op`. A review
needs a person's token on every surface. In the dashboard the Review queue's
Stewardship tab shows the item, its steward, its state and its last and next review.

### Skill

`--stage skill` publishes a [packaged skill](../features/skills.md) of the team
namespace, shows the [read receipt](../architecture/read-receipts.md) of a run that
fetched it, and shows that an update is served only after its own publication. The
skill is `weekly-report-checks`, the checks to make before the weekly report is sent.
The fixture holds its name in `stage-skill/skill.json` and the whole `SKILL.md` of its
two revisions in `stage-skill/revision-1.md` and `stage-skill/revision-2.md`.

```sh
python sdk/python/examples/knowledge_factory.py run --stage skill \
  --result kf-result.json
```

1. The curator saves the first text with `skill.save` and `expected_revision: 0`. The
   save stores revision 1 as a draft.
2. The reporter's `skill.get` without a revision answers `found: true`, revision 0 and
   no text, and its `context.pack` with `only_sections: ["skills"]` holds no block that
   cites the skill. A draft is served to no fetch and listed in no context.
3. The curator's `skill.decide` with `decision: "publish"`, by the hash its save
   answered, is refused for its role, 403 `AUTH_INSUFFICIENT`.
4. The reviewer, a person with `admin` on the team namespace who saved no part of the
   draft, reads the draft with `skill.get` and `revision: 1`. It publishes the draft
   with `skill.decide`, sending the `content_sha256` of that read as `approved_sha256`.
5. The reporter's `context.pack` lists the skill by the `listing_line` its own
   `skill.get` answers.
6. The reporter opens a run with `run.begin`, fetches the skill with one `skill.get`
   labelled with the run, and closes the run with `run.complete`. The fetch is served
   revision 1 with the first text. `run.reliance` for the run lists one item of kind
   `skill`, which names the skill and the revision `1`.
7. The curator saves the second text with `expected_revision: 1`: revision 2, a draft.
   The reporter's `skill.get` names revision 2 as its `open_draft` and is still served
   revision 1 with the first text.
8. The reviewer reads the draft of revision 2 and publishes it by its hash. A second
   run of the reporter is served revision 2 with the second text, and its receipt names
   the revision `2`.
9. The reporter's `skill.usage` for the skill lists a fetch of revision 1 and of
   revision 2, each by at least one principal and with the time of its last fetch.

A read that must show a save, a publication, a receipt or a fetch is repeated for up to
10 s. The stage prints one line for each run's receipt:

```text
  skill: returned skill weekly-report-checks: 1
  skill: returned skill weekly-report-checks: 2
```

Its entry of `stages` holds:

| Field      | Holds                                                                                                          |
| ---------- | -------------------------------------------------------------------------------------------------------------- |
| `skill`    | `namespace` and `name` of the skill                                                                            |
| `receipts` | For each fetching run, `run_id`, `kind`, `key`, the `revision` its receipt names and the `read` that listed it |
| `usage`    | For each fetched revision, `revision`, `subjects` and `last_at`, as `skill.usage` answered them                |

A run whose `run.reliance` lists no skill item reads `not_recorded` in `receipts` and
fails its receipt check: no revision is taken from the fetch or from another read.

The stage fails on a draft that a fetch is served or a context lists, a publish the
curator is admitted to, a published skill the context does not list, a run that is
served another revision or text than the published one, a receipt that names another
revision, a run with no receipt or with more than one, and a usage report that lacks a
fetched revision. A save or a publish that gets no usable answer is not sent again: the
stage reads the revision by its number, and fails when that read does not show the
write. The reviewer publishes nothing when the draft it read is not the text the
curator saved.

The stage has three limits:

- It needs read receipts. While `read_receipts_enabled` is off no fetch writes one, and
  the two receipt checks fail with `not_recorded`
  ([what gets none](../architecture/read-receipts.md#what-gets-none)).
- The counts of `skill.usage` are lower bounds. The report is read from the server's
  record of answered requests, which can drop a row, so the stage checks that each
  revision has at least one fetch and compares no count
  ([which revisions were fetched](../features/skills.md#see-which-revisions-were-fetched)).
- A fetch counts from the second after its revision was published. Each run therefore
  opens 1.1 s after its publish answered, and the stage takes about 2 s longer than its
  calls.

`cleanup` is the one of the default case. The skill, its revisions and the two runs are
rows of the team namespace and are erased with it.

`tests/unit/test_sdk_example_knowledge_factory_stage_skill.py` runs the stage against a
scripted server, and `tests/integration/test_sdk_example_knowledge_factory_stages.py`
against a live one, where it also compares the result with the fixture's
`stage-skill/expected.json` and has ten labelled runs fetch the skill at once.

On each surface:

| Operation                                                             | MCP                       | SDK                              | CLI                                  | Dashboard                 |
| --------------------------------------------------------------------- | ------------------------- | -------------------------------- | ------------------------------------ | ------------------------- |
| `skill.save` with `files`, `expected_revision`, `note`                | `loom_op`                 | `agent.client.skill.save(...)`   | `loom skill save <dir>`              | Skills (`/skills`)        |
| `skill.get` with `name`, `revision`                                   | `loom_op`                 | `agent.client.skill.get(...)`    | `loom skill show`, `loom skill pull` | Skills (`/skills`)        |
| `skill.decide` with `name`, `decision`, `revision`, `approved_sha256` | none: not served over MCP | `agent.client.skill.decide(...)` | `loom skill publish`                 | Skills (`/skills`)        |
| `skill.usage` with `name`                                             | `loom_op`                 | `agent.client.skill.usage(...)`  | `loom skill usage <namespace>`       | Skills (`/skills`)        |
| `context.pack` with `only_sections`                                   | `loom_context_pack`       | `agent.client.context.pack(...)` | `loom call context.pack`             | none: an agent's own step |
| `run.begin` with `goal`                                               | `loom_op`                 | `agent.client.run.begin(...)`    | `loom call run.begin`                | none: an agent's own step |
| `run.complete` with `run_id`, `status`, `outcome`                     | `loom_op`                 | `agent.client.run.complete(...)` | `loom call run.complete`             | none: an agent's own step |
| `run.reliance` with `run_id`                                          | `loom_op`                 | `agent.client.run.reliance(...)` | `loom call run.reliance`             | Runs (`/runs`)            |

The example makes these calls over HTTP with the Python SDK's `call_with_meta`, and the
labelled fetch with `transport.post_with_meta`, which sends the run's id in the
`X-Loom-Run-Id` header. Over MCP a save, a read and the usage report are reached by
name through `loom_op`, and a publication is not served: a person publishes from the
command line, the SDK or the dashboard. In the dashboard a skill's page on the Skills
page shows the draft, its review and the **Fetches** tab, and the Runs page shows what a
run was served.

### Required suite

`--stage required-suite` shows a
[required regression suite](../features/regression-suites.md#require-passing-results)
holding the acceptance of a [proposal](../features/memory/writing.md#proposals) until
the exact text proposed has passing results. The fixture's
`stage-required-suite/notes.json` holds the suite `kf-report-rounding` with its one
case, the key `note/report-rounding`, which no other stage writes, and two texts of the
note. No case is run and no call reaches a model: each outcome is the fixture's script,
which the reviewer records with `config: {"model": "scripted"}`.

```sh
python sdk/python/examples/knowledge_factory.py run --stage required-suite \
  --result kf-result.json
```

1. The reviewer, a person with `admin` on the team namespace, publishes the suite with
   `knowledge.suites.publish`: `expected_revision: 0`, the one key, the one case and
   `required: true`. The answer must read `written: true`, revision 1 and
   `required: true`. A server that does not take the field answers `required: false`,
   and the stage stops there.
2. The curator proposes the first text with `memory.set` and `proposed: true`. The
   reporter reads the row as `proposed`, and its search for the note's text does not
   return the key.
3. The reviewer reads the hash of the pending text from `memory.proposals` with
   `memory_keys`, and `knowledge.suites.results` for the key and that hash: `covered`
   and `required` are true and the state is `missing`. Its `memory.proposal_decide`
   with `decision: "accept"` and that hash answers 200 with `decided: 0`. The key's
   result reads `decided: false`, `status: "proposed"` and `code: "checks_required"`.
4. The reviewer records a failed outcome for that hash with
   `knowledge.suites.submit_results`. The results read `failed`, and the acceptance is
   held again. The reviewer then records a passing outcome, and the results read
   `satisfied`.
5. Before any acceptance is admitted, the curator writes the second text as a proposal
   under the same key. The reviewer waits until its list holds the hash of the second
   text. The results for that hash read `outdated`, because the only result sets are
   for other content, and the acceptance of the second text is held.
6. The reviewer records a passing outcome for the hash of the second text, and its
   acceptance answers `decided: 1` with `status: "active"` and an empty code.
7. The reporter's `memory.get` under the curator's agent serves the second text as
   `active` with the curator as its `actor`, and its search for the text returns the
   key.

A read that must show a write is repeated for up to 10 s. The stage prints one line for
each acceptance, with the sentence the server gave for one it held:

```text
  required-suite: text a not accepted (checks_required): suite kf-report-rounding (revision 1) is required: no results for this content
  required-suite: text a not accepted (checks_required): suite kf-report-rounding (revision 1) is required: 1 case failed for this content
  required-suite: text b not accepted (checks_required): suite kf-report-rounding (revision 1) is required: its results are for other content or an earlier revision
  required-suite: text b accepted
```

Its entry of `stages` holds:

| Field      | Holds                                                                                                                                                      |
| ---------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `suite`    | `name`, `revision` and `required`, as the publish answered them                                                                                            |
| `attempts` | For each of the four acceptances in order: `text`, `a` or `b`; `results_state`, the state the results read gave before it; `decided`; `code`; and `reason` |
| `served`   | `key` and `sha256` of the row the reporter read after the admission                                                                                        |

```json
"attempts": [
  { "text": "a", "results_state": "missing", "decided": false, "code": "checks_required", "reason": "suite kf-report-rounding (revision 1) is required: no results for this content" },
  { "text": "a", "results_state": "failed", "decided": false, "code": "checks_required", "reason": "suite kf-report-rounding (revision 1) is required: 1 case failed for this content" },
  { "text": "b", "results_state": "outdated", "decided": false, "code": "checks_required", "reason": "suite kf-report-rounding (revision 1) is required: its results are for other content or an earlier revision" },
  { "text": "b", "results_state": "satisfied", "decided": true, "code": "", "reason": "" }
]
```

`reason` is the server's sentence, recorded and printed as it reads. The checks compare
the code and the state, never the sentence.

The stage fails on a publish that does not answer `required: true`, a proposal that is
stored as a fact or that a search serves, an acceptance that is admitted without
results, after a failed result or on the results of other text, an acceptance that is
held once the exact text has passing results, and an accepted row that is not the
second text with the curator as its actor. An acceptance that is admitted where the
stage expects it held leaves an accepted fact under the key: the stage stops there and
writes no proposal over it, which the server refuses with 409 `KEY_HOLDS_FACT`. The
reviewer sends no acceptance when its list does not hold the text the curator proposed.

A write that gets no usable answer is not sent again. A publish is settled by
`knowledge.suites.results` for the key, a result set by the state that read gives, and
a proposal or an acceptance by `memory.get` of the row. The stage fails when the read
does not show the write.

The stage has one limit: it shows the requirement holding the acceptance of a proposal.
It sends no direct write of the covered key by a writer.

`cleanup` is the one of the default case. The suite's revision, the three result sets
and the note are rows of the team namespace and are erased with it.

`tests/unit/test_sdk_example_knowledge_factory_stage_required_suite.py` runs the stage
against a scripted server, and `tests/integration/test_sdk_example_knowledge_factory_stages.py`
against a live one, where it also compares the result with the fixture's
`stage-required-suite/expected.json`, sends ten acceptances at once before any result
exists, and submits a passing and a failed result for one text at once.

On each surface:

| Operation                                                                                                               | MCP                                               | SDK                                                 | CLI                                         | Dashboard                                           |
| ----------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- | --------------------------------------------------- | ------------------------------------------- | --------------------------------------------------- |
| `knowledge.suites.publish` with `suite`, `expected_revision`, `memory_keys`, `memory_key_prefixes`, `cases`, `required` | none: not served over MCP                         | `agent.client.knowledge.suites_publish(...)`        | `loom call knowledge.suites.publish`        | Regression suites (`/admin/suites`)                 |
| `knowledge.suites.submit_results` with `suite`, `revision`, `memory_key`, `content_sha256`, `outcomes`, `config`        | none: not served over MCP                         | `agent.client.knowledge.suites_submit_results(...)` | `loom call knowledge.suites.submit_results` | none: an evaluation job's call                      |
| `knowledge.suites.results` with `memory_key`, `content_sha256`                                                          | none: not served over MCP                         | `agent.client.knowledge.suites_results(...)`        | `loom call knowledge.suites.results`        | Review queue, Proposals tab (`/admin/review_queue`) |
| `memory.set` with `memory_key`, `value`, `proposed`                                                                     | `loom_op`                                         | `agent.client.memory.set(...)`                      | `loom call memory.set`                      | Memories (`/memories`)                              |
| `memory.get` with `memory_key`                                                                                          | `loom_op`                                         | `agent.client.memory.get(...)`                      | `loom call memory.get`                      | Memories (`/memories`)                              |
| `memory.proposals` with `memory_keys`                                                                                   | `loom_op`                                         | `agent.client.memory.proposals(...)`                | `loom proposals list`                       | Review queue, Proposals tab (`/admin/review_queue`) |
| `memory.proposal_decide` with `memory_keys`, `decision`, `approved_sha256`                                              | `loom_op`                                         | `agent.client.memory.proposal_decide(...)`          | `loom proposals accept`                     | Review queue, Proposals tab (`/admin/review_queue`) |
| `memory.search` with `query`, `namespace_scope`, `search_mode`, `rerank`, `bodies`, `retrieval_budget`                  | none: an agent searches memory with `loom_search` | `agent.client.memory.search(...)`                   | `loom call memory.search`                   | Memories (`/memories`)                              |

The example makes these calls over HTTP with the Python SDK's `call_with_meta`. The
three suite operations are not served over MCP for any role. Over MCP a proposal is
written, listed and decided by name through `loom_op`, and an acceptance still needs a
person's token. From the command line `loom proposals` lists, shows and decides a
proposal. In the dashboard the Regression suites page publishes a suite and sets it
required, and the Review queue's Proposals tab shows a proposal's suite checks and
decides it. `knowledge.suites.submit_results` is an evaluation job's call and has no
control.

### Review policy

`--stage review-policy` turns the
[review rule](../features/memory/writing.md#the-review-rule) on for the team namespace
and shows the server holding a service account's writes under it. The fixture's
`stage-review-policy/notes.json` holds a note for the curator, a note for the reviewer
and a second text for the definition. The keys `note/review-policy-curator` and
`note/review-policy-reviewer` are written by no other stage.

```sh
python sdk/python/examples/knowledge_factory.py run --stage review-policy \
  --result kf-result.json
```

The stage needs a deployment that requires sign-in: a server that does not answers the
reviewer's set with 422 `VALIDATION_FAILED`, and the stage fails there. It runs after
every other stage, whatever the order of the flags, because it leaves the policy on.

1. The reviewer reads the team namespace with `namespace.get`. Its `review_policy` must
   read `off`.
2. The curator, a service account with `writer` on the namespace, sends
   `namespace.register` with `review_policy: "independent"`. The answer must be 403
   `AUTH_INSUFFICIENT`, and the reviewer's `namespace.get` still reads `off`.
3. The reviewer, a person with `admin` on the namespace, sends the same
   `namespace.register`. Its `namespace.get` then reads `independent`, with the run's
   marker still in `tags`, which `cleanup` selects the namespace by.
4. The curator writes its note with `memory.set` and no `proposed` field. The answer
   must read `status: "proposed"`, and its `advisories` must hold a line whose code, the
   text before the first colon, is `review_required`. The reporter reads the row as
   `proposed`, and its search for the note's text does not return the key.
5. The reviewer reads the hash of the pending text from `memory.proposals` and accepts
   it with `memory.proposal_decide`. The reporter's search then returns the key.
6. The curator sends `memory.set` over the published definition with the second text
   and, as `if_match_sha256`, the hash its own `memory.get` served. The answer must be
   409 `KEY_HOLDS_FACT`. The reviewer's `memory.get` serves the `content_sha256` and
   the `version_text` it served before the write, and `memory.definitions.list` reads
   the term as `governed`.
7. The reviewer writes its note with `memory.set`. The answer must read
   `status: "active"` with no `review_required` line, and the reporter's search returns
   the key.

A read that must show a write is repeated for up to 10 s. The stage prints one line:

```text
  review-policy: independent, 3 rules enforced
```

Its entry of `stages` holds:

| Field         | Holds                                                                                                                                                                         |
| ------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `policy`      | The `review_policy` the reviewer's `namespace.get` read after the set, or `not_recorded` when the stage stopped before that read                                              |
| `enforcement` | For each of the three rules the stage reached, in order: `rule`; `enforced_by`, which is `server`; `check`, the check that compared the answer; and `code`, the answer's code |

```json
"policy": "independent",
"enforcement": [
  { "rule": "Setting the review policy needs `admin` on the namespace", "enforced_by": "server", "check": "curator_policy_set_refused", "code": "403 AUTH_INSUFFICIENT" },
  { "rule": "A service account's new team row waits for a person's review", "enforced_by": "server", "check": "curator_new_key_stored_as_proposal", "code": "review_required" },
  { "rule": "A service account cannot write over a published team row", "enforced_by": "server", "check": "curator_write_over_the_definition_refused", "code": "409 KEY_HOLDS_FACT" }
]
```

`code` is what the server answered in the run. A row whose check failed holds the answer
that failed it, such as `200` for a write that was stored, and the printed line counts
only the rows whose check passed.

The stage fails on a namespace whose policy is already on, a curator's set that is
admitted, a reviewer's set after which the namespace does not read `independent` or has
lost the run's marker, a curator's note that is stored as a fact, that carries no
`review_required` line or that a search serves before its acceptance, a curator's write
over the definition that is stored, a definition whose hash moved, and a reviewer's
note that is held. A curator's note that is stored as a fact ends the stage there: the
write over the definition is not sent.

The reviewer's set is sent once. A set that gets no usable answer is settled by
`namespace.get`, and the stage fails when the read does not show `independent`. A
server that names `review_policy` in `ignored_args` does not take the field: the stage
reports `unavailable` and the run exits 4. A server in the middle of an upgrade answers
the set with 503 `OVERLOADED` until every running build takes the field. The stage fails
there: run it once the upgrade is over.

The stage has one limit: no token of the example is a service account that holds
`admin`, so it sends neither that account's set of the policy nor its `memory.promote`.
The server refuses both ([the review rule](../features/memory/writing.md#the-review-rule)).

The policy stays on after the stage: no later call of the run writes to the team
namespace as a service account. `cleanup` is the one of the default case: it erases the
namespace's rows, the two notes among them. The namespace's registry row outlives the
cleanup and keeps the policy; its name is spent
([what remains](knowledge-factory-workflow.md#clean-up-and-what-remains)).

`tests/unit/test_sdk_example_knowledge_factory_stage_review_policy.py` runs the stage
against a scripted server, and `tests/integration/test_sdk_example_knowledge_factory_stages.py`
against a live one that requires sign-in, where it also compares the result with the
fixture's `stage-review-policy/expected.json`, runs every opt-in stage in one run, and
turns the policy on while a service account is writing.

On each surface:

| Operation                                                                                              | MCP                                               | SDK                                         | CLI                                 | Dashboard                                             |
| ------------------------------------------------------------------------------------------------------ | ------------------------------------------------- | ------------------------------------------- | ----------------------------------- | ----------------------------------------------------- |
| `namespace.register` with `owner_email`, `kind`, `tags`, `description`, `review_policy`                | `loom_op`                                         | `agent.client.namespace.register(...)`      | `loom proposals review-policy`      | Memories, the namespace's Settings (`/memories`)      |
| `namespace.get`                                                                                        | `loom_op`                                         | `agent.client.namespace.get(...)`           | `loom proposals review-policy`      | Memories, the namespace's Settings (`/memories`)      |
| `memory.set` with `memory_key`, `value`, `memory_type`, `if_match_sha256`                              | `loom_op`                                         | `agent.client.memory.set(...)`              | `loom call memory.set`              | Memories (`/memories`)                                |
| `memory.get` with `memory_key`                                                                         | `loom_op`                                         | `agent.client.memory.get(...)`              | `loom call memory.get`              | Memories (`/memories`)                                |
| `memory.proposals`                                                                                     | `loom_op`                                         | `agent.client.memory.proposals(...)`        | `loom proposals list`               | Review queue, Proposals tab (`/admin/review_queue`)   |
| `memory.proposal_decide` with `memory_keys`, `decision`, `approved_sha256`                             | `loom_op`                                         | `agent.client.memory.proposal_decide(...)`  | `loom proposals accept`             | Review queue, Proposals tab (`/admin/review_queue`)   |
| `memory.definitions.list`                                                                              | `loom_op`                                         | `agent.client.memory.definitions_list(...)` | `loom call memory.definitions.list` | Review queue, Definitions tab (`/admin/review_queue`) |
| `memory.search` with `query`, `namespace_scope`, `search_mode`, `rerank`, `bodies`, `retrieval_budget` | none: an agent searches memory with `loom_search` | `agent.client.memory.search(...)`           | `loom call memory.search`           | Memories (`/memories`)                                |

The example makes these calls over HTTP with the Python SDK's `call_with_meta`. Over
MCP every operation but the search is reached by name through `loom_op`, and the set of
the policy still needs a person's token. From the command line
`loom proposals review-policy` prints the stored policy, and with `independent` and
`--apply` it sends the registration that sets it:

```sh
loom proposals review-policy --namespace <ns> independent --apply
```

In the dashboard the namespace's **Settings** set the policy under **Independent
review**, the Review queue's Proposals tab lists the held write and accepts it, and a
409 `KEY_HOLDS_FACT` is answered by a correction a person accepts
([the review rule](../features/memory/writing.md#the-review-rule)).

## Related

- [Run a correction through review and publication](knowledge-factory-workflow.md): the
  default case, the inputs and the result document.
- [Choose retrieval scope from the audience](audience-scoped-retrieval.md): the scope
  rule a reply with an audience follows.
- [Tokens and grants](tokens-and-grants.md): minting tokens, roles and collections.
