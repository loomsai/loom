# MCP source worker

The source worker is a separate process that reads one selected resource from a remote
MCP server for a caller Loom has authorized. It holds the upstream credentials; Loom
holds none of them and sends none of its own to the remote server. This page states the
contract between the two. Running the worker is in its
[README](../../source_worker/README.md).

## Source entry points

- `source_worker/loom_source_worker/http_service.py` (`create_app`) serves the two
  read routes on the private socket, the enrollment route when `enrollment` is on
  (which requires the enrollment key), and the two authorization routes when a profile
  carries an authorization block.
- `source_worker/loom_source_worker/protocol.py` (`verify_read_grant`) checks a grant
  against the pinned issuer and the worker's own identity.
- `source_worker/loom_source_worker/enrollment.py` (`EnrollmentService.admitted`)
  checks an enrollment grant against the pinned issuer before it takes an enrollment
  slot; `EnrollmentService.statement` checks the connection record and signs the
  statement with the worker's enrollment key; `verify_authorization_grant` checks the
  grant that starts or finishes a person's authorization.
- `source_worker/loom_source_worker/authorization.py` (`AuthorizationService.start`)
  builds the address a person's browser opens; `AuthorizationService.finish` creates
  the binding record, redeems the code at the profile's token endpoint and stores the
  token.
- `source_worker/loom_source_worker/read_service.py` (`ReadService.admitted_read`)
  holds a read slot, checks the connection record and runs the read;
  `ReadService.admitted_watch` does the same for one source's watch call.
- `source_worker/loom_source_worker/watch.py` (`WatchRegistry`) keeps the watching
  session of each connection and what each source was told since its last call, in
  memory only.
- `source_worker/loom_source_worker/credential_store.py` (`VaultCredentialStore.get`)
  reads a connection's record from the KV v2 backend and `get_token` its token record;
  `create_binding`, `put_token`, `delete_token` and `mark_revoked` are its only writes.
- `source_worker/loom_source_worker/mcp_client.py` (`MCPSourceClient`) reads one
  resource over MCP within the profile's limits;
  `source_worker/loom_source_worker/_mcp_transport.py` (`resolve_public_address`)
  resolves the endpoint and refuses non-global addresses.
- `source_worker/loom_source_worker/direct_backend.py` (`DirectBackend`) picks the
  approved profile by digest and checks that it admits the organization.
- `source_worker/loom_source_worker/main.py` (`main`) turns logging off and parses the
  configuration before it serves; `profile_digests` computes the digests that records
  and grants are bound to, and `profile_fields` the field profile of each.
- `source_worker/loom_source_worker/field_profile.py` (`FieldProfile.apply`) keeps only
  the fields a profile allows of a record and redacts them before the record leaves the
  worker ([field profiles](#field-profiles)).

## Invariants

- A read needs a current grant from the pinned issuer whose operation matches the
  route, whose worker, requester, organization, connection, generation and profile
  digest match the worker and the connection record, whose profile admits the
  organization, and whose resource the returned document names.
- The connection record's generation equals the secret's current version, so rotating
  or revoking the secret ends every grant made for the old one.
- The worker checks the connection record before each upstream request and once after
  a failed read that did not time out, so a revocation during that read answers as
  that refusal.
- An enrollment statement attests only the binding the grant named and the digest of any
  resource realm the record declares, once the current connection record matches it, and
  is signed with a key that signs nothing else.
- A person's token, the code that bought it, the code verifier, the client secret and
  the state key appear in no reply, no error text and no log line. A token never exists
  without its binding record: the binding is written first, create-only, and the token
  after.
- An authorization calls only the token endpoint the profile's block names, at a public
  address, and follows no redirect. The audience it asks for, stores and reads with is
  the profile's one `bearer_audience`.
- A change notice proves nothing: the worker remembers that the server named an id,
  reads no resource for it, retires nothing and confirms no access. The only requests a
  watching session sends are `initialize`, `ping`, `resources/subscribe` and
  `resources/unsubscribe`, which the transport enforces.
- Loom's own credentials never reach the remote server, and the worker keeps, indexes
  and logs no document content.
- Under a field profile, no field of a record outside its keep paths and no kept value
  before its redaction leaves the worker, and a record the profile cannot be applied to
  leaves nothing. The document's id, and the revision and times its listing or table row
  gives it, leave whatever the profile keeps.

## Trust boundary

The worker contains no Loom server, database client or indexing code. It serves its
routes on a private Unix socket behind a TLS proxy that admits only the Loom service:
`POST /v1/live` returns the document, `POST /v1/check-access` returns its content
digest and fetch time without the body, `POST /v1/list` returns one page of the ids
and titles an account sees, and `POST /v1/capabilities` returns what the server behind an
account supports. None of the four takes a query string or a body.
`POST /v1/watch` names the resources of one source to watch and returns which of them
the server said changed. It takes no query string, and its body is the one that carries
data: a JSON array of 1 to 240 ids in at most 524,288 bytes, as `application/json`,
whose SHA-256 the grant signs. When `enrollment` is on, which requires the enrollment key, `POST /v1/enroll`
returns a signed statement that a connection is provisioned; it takes exactly the body
`{}` as `application/json` and no query string, and with `enrollment` off the worker
does not serve it. When a profile carries an authorization block,
`POST /v1/authorize/start` and `POST /v1/authorize/finish` run a person's own
authorization and `POST /v1/authorize/revoke` ends it; they take no body and no query
string, and a worker with no block does not serve them. The worker answers a query string, a body on a read, listing, capabilities or authorization
route, or a transfer encoding with `400` and `invalid`, and on the enrollment route also
a body other than `{}`, another content type or a content encoding, and on the watch
route a body past a bound, of another shape or with another digest than its grant's,
another content type or a content encoding; the proxy refuses
most of these first with its own non-JSON error page, whose statuses the
[README](../../source_worker/README.md#responses) lists.

Each request carries one grant: an Ed25519-signed token from a pinned issuer that lives
at most 30 seconds. It names the worker, the operation, the requester, the
organization, the connection and its generation, the approved profile digest and the
selected resource, and the worker refuses one whose fields disagree with its own
identity or the connection record. The grant also carries the namespace, source and
selection generation, which only the issuer can check: it must check them, the
selection and the requester's authority before it issues a grant and again before it
delivers a result. A listing grant names the account in the same way and, in place of
a source, a selection and a resource, carries the query and the cursor. A watch grant
names the account in the same way, with the source, its selection generation, a lease of
at most an hour and the digest of the body's ids. Each kind of
grant is refused on the other's routes. A grant never authorizes a stored write.

## Enrollment

Enrollment links an operator-provisioned connection to a Loom account without the
credential passing through Loom. The issuer signs an enrollment grant with the same
pinned key as read grants, for the audience
`urn:loom:source-worker:<worker_id>:enrollment` and the operation `enroll`, valid at
most 30 seconds. Its binding names the organization, the requester, the worker, the
profile digest, a nonce, the connection and its generation. The worker refuses the grant
unless the profile admits the organization and the connection record, read as for a
read, has that owner, organization, profile digest and generation and a credential that
suits the profile.

The worker then signs a statement with its separate Ed25519 enrollment key: issuer
`urn:loom:source-worker:<worker_id>`, the same audience, the grant's issue and expiry
times, and the grant's binding unchanged. Using the grant's times keeps the statement
inside the issuer's challenge window whatever the worker's clock reads. When the record
declares an operator-chosen `resource_realm`, the binding also carries `resource_space`,
a SHA-256 digest of the realm under the organization and profile digest. The statement
carries no token, realm, upstream endpoint or document data. The issuer verifies it with
the enrollment key's public half, which must differ from its grant key, and consumes the
nonce once. Enrollment has its own four slots, apart from read slots.

Three more grant operations belong to the same family: the same key, audience and
life, and the same binding. They run and end a person's own authorization of an account
through a profile's reviewed authorization block, and they share the four enrollment
slots. A start and a finish name a new connection, so their generation is `1`; a
revocation names the generation the issuer stores for the account.

- `authorize_start` carries Loom's `state`. The worker answers the address the person's
  browser opens: the block's authorization endpoint with the block's client, redirect
  address and scopes, the state unchanged, the profile's `bearer_audience` as
  `resource`, and an S256 challenge. The code verifier behind the challenge is an
  HMAC-SHA256 of the grant's nonce under the worker's state key, so the worker stores
  nothing between the two calls and any replica with the key and the mount finishes
  what another started. The answer also names the key by the first 16 hexadecimal
  characters of its SHA-256.
- `authorize_finish` carries the `code` the browser brought back and that `key_id`; a
  replica with another key answers `denied` before any call. The worker creates the
  binding record, redeems the code at the block's token endpoint with the verifier, and
  stores the token record. Only the call that created the binding record redeems the
  code; a repeat answers `ok` once the token is stored and `unavailable` until then.
  After its token write the finish reads the binding record again, and when that record
  is no longer active it deletes the token it wrote and answers `denied`.
- `authorize_revoke` carries the family's claims alone. The worker answers
  `{"status": "ok", "credential": "deleted"}` once the connection's binding record is
  revoked and no version of its token record is left, and `"kept"` for a record an
  operator wrote or one of another binding, which it leaves as it is
  ([credentials](#credentials)). It needs no state key and no client secret, and calls
  no endpoint.

The worker stores a token reply only when it is a bearer token with a positive life and
no scope outside the block's. A token endpoint that refuses the code, or answers `200`
with a reply that fails the check, has spent the code, so the worker revokes the binding
record and answers `denied`. A redirect, another status, a connection failure or a mount
failure answers `unavailable`, and a slow endpoint or mount `timeout`; the binding
record then stays active with no token record, and the person starts again under a new
connection. A grant of one operation is refused on every other route, and the worker
takes the organization and the owner from the grant, never from the authorization
server. The [README](../../source_worker/README.md#a-persons-own-authorization) gives
the claims, the request and the reply check.

## Credentials

The worker reads each connection's record from a KV v2 credential backend, under the
worker id and the opaque connection id. The record binds the owner, organization,
profile and generation, and the generation must equal the secret's current version, so
rotating or revoking the secret ends every grant made for the old one. A deleted or
destroyed version, a missing record and an expired bearer token answer `reconnect`; a
revoked or mismatched record answers `denied`. Credentials are rotated and revoked at
the backend, never copied into a Loom registration.

There are two kinds of record. An operator writes a record by hand, with the account's
token in it (`bearer`) or none (`anonymous`). A worker whose profile has an
`authorization` block writes the other kind itself, as two records under its own id: a
binding record with `auth: "oauth"` and no token, created only where the path holds
nothing, and a token record beside it at `<connection id>/token`. An `oauth` record that
holds a token or lacks its audience answers `denied`.

A read and an enrollment of an `oauth` record load the token record after the binding
record. The profile must carry an authorization block and have the record's audience,
else the answer is `denied` and the token record is not read. A token record that is
missing, deleted or destroyed answers `reconnect`, and so does one past its `expires_at`
that holds no refresh token. The bearer is the stored access token with that audience,
under the same checks as an operator's token: a resource id or a reply that holds it is
refused. The check before each upstream request reads the binding record alone.

A token record that holds a refresh token and has 60 seconds or less to its `expires_at`
is refreshed at the profile's reviewed token endpoint before it is used. A grant that
names another organization or profile than the binding record answers `denied` before
the token record is loaded, so no other profile's block refreshes it. A refresh rewrites the token record, over the version the load read, and never the binding record:
the generation stays, so every grant, the account and its sources hold. A reply that
passes the check of the first token is stored and used. A grant the endpoint refuses as
`invalid_grant` is recorded by rewriting the token record expired and without its refresh
token, so that load and every later one answer `reconnect` and none presents the refused
token again. Any other failure of the endpoint writes nothing: a token that has not
expired is used and an expired one answers `unavailable`. A refresh whose write the
mount refuses uses the record another replica stored, and answers `reconnect` when that
record has expired or is gone. Each process runs one refresh a connection at a time,
apart from the read that started it, so a token the endpoint rotated is stored even when
that read has ended.

Every record write names the version it replaces, so a path that already holds a record,
of any binding, is never overwritten by a create, and of two writers over one version of
a token record one is refused. A token record whose current version is deleted or
destroyed is replaced the same way: the read names that version's number and the write
is a check-and-set over it, so of two writers recovering it at once one is refused and
the record that was answered as stored is the one the path holds. The token delete names
no version and removes whatever the path holds, a record another writer stored since
included, so it is never a step of that recovery. The worker writes only under its own
id, deletes only token records, and revokes a binding record it wrote by rewriting it with `state: "revoked"`; it leaves a
record an operator wrote as it is. It sets no deletion time and no other metadata. A
write the mount refuses changes nothing. A write that timed out or got no answer may
have landed, so its caller reads the path again. The mount is the one store that holds
state outside Loom's own
([storage authority](storage-authority.md#the-source-workers-secret-mount)).

A revocation changes a connection the worker wrote in two writes, in this order: the
binding record is rewritten with `state: "revoked"`, then every version of the token
record is deleted. A read loads the binding record before the token and refuses a
revoked one, and a refresh in flight writes with a check-and-set on a version the delete
removed, so its write is refused and no token is left. For a connection with no record,
a worker whose profile carries a block and admits the grant's organization creates the
binding record a finish would create and revokes it, so a finish still on its way
redeems nothing; that record holds no credential. A second revocation answers the same
word and writes nothing.

## Reads

A profile fixes the endpoint, its HTTPS citation origins, the bearer audience, the
transport limits and how a read maps onto MCP: `resources/read`, or one operator-approved
tool whose arguments and result paths the profile declares. Tool descriptions and
annotations are not trusted, and no model chooses an operation. The worker resolves the
endpoint itself, refuses non-global addresses and pins the connection to the address it
checked.

The worker checks the connection record when a read starts, before each upstream HTTP
request, around each MCP operation and once more after any read that did not time out:
after a completed read before it replies, and after a failed one so that a revocation
that landed during the read is reported as the refusal it is, not as the upstream error
it caused. A byte, request, page, count or parser limit ends the read as `unsupported`,
the deadline as `timeout` and a full read slot as `overloaded`, with no upstream text.

A listing is one more read of the account, under the same record checks, credential,
deadline, limits and read slots. `list` sends one `resources/list` where the server
advertises resources and the profile reads by `resources/read`, so that a listed id is
an id a read takes. `search` calls the one tool the profile's `search` mapping names,
after the discovery and schema comparison a mapped read makes, with the grant's query
and cursor. Each call asks for one upstream page and answers the id and the title of
each row, the next cursor and whether the page is complete: the upstream named no
further page and no row was left out. A row whose id no selection could name is left
out without hiding the others. Returned content selects no tool, endpoint or identity.
The upstream's 403 to a listing call is a plain `denied`: the `upstream_access` reason
is a verdict about one resource, and a listing names none.

A capability read is the lightest read of the account, under the same record checks,
credential, deadline and read slots. It sends `initialize`, and tool discovery where the
profile maps a read tool, or maps a search tool on a server that advertises tools; it
lists no resource, reads none and calls no tool. The worker answers eight words from what
the server advertised and what the profile maps: `listing`, `search`, `revisions`,
`subscriptions` and `list_changes` are `supported` or `unsupported`, `removal_evidence`
and `document_permissions` are always `unsupported`, and `complete_enumeration` is
`unknown` for a server that lists and `unsupported` for any other. A tool counts when its
name and schemas equal the reviewed mapping; its description, annotations and hints are
not read, and a listed tool past the profile's data bounds counts as not listed, as a
search refuses it. The
[boundary page](mcp-source-worker-boundary.md#what-a-server-supports) has the rule for
each word.

A watch keeps one session a connection open to hear the server's change notices, for
the sources Loom names and at most an hour. It is opened with the credential a read
resolves and under the same pinned address, header allowlist and record check before
every request, the keep-alive `ping` every 30 seconds included, so a revoked, replaced
or expired record ends it at the next keep-alive at the latest. Its transport refuses
every request but `initialize`, `ping`, `resources/subscribe` and
`resources/unsubscribe` before it is sent: a watching session reads no resource, lists
none and calls no tool, whatever the code above it asks. It may send 4,096 HTTP requests
and receive the profile's `max_wire_bytes` in its whole life, and a session past either
is closed. A resource-updated notification is remembered for each
source that holds exactly that address and dropped otherwise; a list-changed
notification sets one flag a source. The
[boundary page](mcp-source-worker-boundary.md#change-notices) has the call and the ends
of a session.

A profile digest covers every parsed field and default, so a worker version that adds a
profile field or changes a profile default, like a profile edit, can change a profile's
digest. Each record and grant names one digest, so only the records of a profile whose
digest changed are rewritten: the old version refuses them as `denied` once rewritten
and the new one until then, which the README's procedure keeps short by switching
straight after the rewrite. An absent `authorization` block and an absent `search`
mapping are not part of a profile's digest, and neither is a read mapping's absent field
profile: only a profile that carries one hashes it, with every field and default, so a
profile without one has the same digest under a build that knows none of them.

## Field profiles

A field profile names which fields of an upstream record may leave the worker, and how
the kept ones are redacted first:

```json
{
  "keep": ["id", "status", "contact.email", "items[].sku"],
  "redact": { "contact.email": "domain" }
}
```

A path names object keys joined by `.`, and a key followed by `[]` steps into each
element of the array it holds. A path holds at most 8 keys, each 1 to 128 characters
with no space, dot or bracket. `keep` holds 1 to 500 paths and `redact` at most 500,
each inside `keep` and none inside another redaction's path, so the order they are
written in changes nothing. A refusal names a path by its entry, `keep[<n>]` or
`redact[<n>]` counted from 0 in the order written, never by its text, and a key beside
`keep` and `redact` by `fields`, the object that holds it. `drop` deletes the
value, `mask` replaces it with `"masked"`, and `domain` replaces an email address of at
most 254 characters with its lower-cased domain and any other value with `"masked"`.
Over the record above,

```json
{
  "id": "r-1",
  "status": "open",
  "contact": { "email": "pat@example.com", "phone": "+1 555 0100" },
  "notes": "call back"
}
```

leaves as `{"id": "r-1", "status": "open", "contact": {"email": "example.com"}}`, with two
fields dropped and one value redacted.

The worker copies what the keep paths reach into a new object and redacts the copy,
before any other path reads the record; the record itself is not changed. A key no keep
path names, and a value of another type than a keep path needs below it, is left out and
counted; a kept field that is absent is skipped. A record that is not an object is
refused whole, and so is one in which a value kept whole has another type than a
redaction's path needs inside it, since that value may hold the field the redaction is
for. Nothing of a refused record leaves.

A profile applies wherever a record leaves the worker:

- A read mapping's `fields` (`readers/mcp_mapped.py`) reads every fetched record. Every
  path the fetch reads lies inside `keep`, and no redaction lies at, above or inside the
  id, revision, date or access paths, or the mapping is refused at load. Without a
  `text_path` the document's text is the record's rendering, one `path: value` line per
  kept value (`field_profile.render`). The listing gives the document only its id,
  revision and modified time: a listed title, link, author or creation time did not pass
  the profile and fills nothing. A refused record counts `profile_refused`, and the turn
  goes on.
- A resource profile's `read.fields` (`mcp_client.py`) reads the document object a live
  read returns, under the same rules. An empty `text_path` reads the object's rendering,
  and a refused object answers `unsupported`. A search row is not read through it, so
  under one each row answers its id as its title.
- A table profile's `fields` (`readers/table.py`) makes a row the record of the columns
  its keep paths name, and the row's statement selects no other content column. The
  copy's title, link, tags and text are the record's columns of those names, the text
  its rendering when the body column is not kept as text. A row whose kept columns take
  more than the text bound together as JSON, as ClickHouse's `toJSONString` writes them,
  is read with none of them and counts `too_large`. The answer writes the same JSON with
  the indentation of nested values added, so it passes the statement's result bound,
  sixteen times the text bound, only for a value nested more than twenty levels deep.
  The row's id, times and revision are read whatever the profile keeps.

A rendering that passes the reader's text bound is refused as soon as its lines so far
pass it, and so is a record nested deeper than 64 objects and arrays: a mapping or a
table row counts that document `too_large`, and a live read answers `unsupported`. A
rendering that would write NaN or an infinity, which JSON has no number for, is refused
too: a mapping or a table row counts that document `failed`, and a live read answers
`unsupported`.

A document read through a profile is put at a revision that folds in the profile's
digest (`<revision>~f<16 hex of the digest>`), so a changed profile sends each document
again at the next pass that lists it, and the sync engine puts no document a reader
built through another profile. Each commit of a turn carries what the profile did:
`fields_dropped`, `redactions_domain`, `redactions_mask`, `redactions_drop` and
`profile_refused`. Loom shows the last turn's in the source's sync block as `fields`
(`dropped`, `redactions` by form, `refused`), adds a refused document to
`unconverted_reasons`, and counts them in `loom.source.fields_dropped`,
`loom.source.redactions` and `loom.source.profile_refused`, with no source label.

A field profile is part of the digest of the mapping, resource profile or table profile
that holds it, so a profile that gains or changes one is approved again, and one without
it keeps its digest. Each commit of a turn whose reader is bound names the digest of its
field profile (`fields_digest`, '' for none), and Loom keeps the last one in the source's
sync state. A commit that names another marks the state `profile_changed` at the turn's
claim, and `sync.profile_changed` says that some copies may hold what the earlier field
profile let leave (`server/knowledge/domain/source_worker_schedule.py`, `fields_read`).
A profile digest that changed with the field profile as it was sets no mark and sends
nothing again, since a revision folds in the field profile alone. Each commit of a full
turn claimed after the mark notes on it a document it sent no put for that may hold a
copy (`profile_refused`, `failed`, `too_large`, `over_budget`, `access_missing`,
`withheld_n1`, or `over_cap_moved`: a document the source's limit kept out that moved,
whose copy stays at the id listed, or at the id it moved to when the id listed holds
none), so a listing that spans turns is judged whole (`profile_noted`). The full listing
that completes clears the mark when none of its turns noted one and its last commit
says its absence check ran to its end (`absence_checked`) and retired every copy it
found absent. A listing that ran no check keeps it: one resumed from a checkpoint, as a
rewrite of more documents than a turn sends is, names only the rest, and one that names
no document reports nothing absent. So does one whose check the turn's time cut, or
whose retirement the share guard holds, and either way the note is cleared for the next
listing. A `selected` source names each document it holds and has no absence check to
run.

`loom-source-sync spec-check` checks the field profile of a mapping or a table profile
as the worker loads it, and `qualify` runs the same checks first; the credential rule
does not read `fields`, whose paths are the upstream record's. `qualify --offline` then
prints the first recorded record of a spec with a field profile as it would leave the
worker, control characters written as `\xNN` and half of a surrogate pair as `\uNNNN`,
and `loom-source-sync --check` prints how many paths each profile keeps and redacts.
The worker's configuration is the only place a profile is enforced; the routes file may
state it for an administrator to read
([worker provisioning](mcp-source-worker-boundary.md#worker-provisioning)).

## What it does not do

The worker runs no local server commands and keeps no copy of a document after it
replies. It acquires an OAuth grant only through a profile's reviewed authorization
block, at Loom's signed request, and refreshes only a token a person authorized through
such a block, at that block's token endpoint: it reads no authorization server's
metadata, registers no client and calls no address a server names. It refreshes no token
an operator provisioned and none ahead of a read. It does not index,
store or cache what it reads, and it does not log request or document content. A
listing is held to the same rule: no page, cursor, query, id or title is stored,
indexed or logged, and nothing is kept in memory between two calls. Neither is a
capability answer: each call asks the server again.

A watch is the one thing the worker keeps in memory between two calls, and it holds no
document: for each watched source its ids, which of them the server named since the
source's last call and whether the resource list changed, for at most the source's
lease. None of it is written to a disk, the credential backend or Loom, and a restart
loses it. The worker pushes nothing to Loom and reopens no session on its own: Loom asks
at its next call.
