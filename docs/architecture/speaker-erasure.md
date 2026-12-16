# Speaker erasure

A person's words in a meeting transcript or a Slack thread sit in documents other people
also spoke in. A user or namespace erasure removes whole rows; it cannot remove one
person's turns from a shared transcript. `erasure.speaker_preview` is the first step of
that erasure: an admin names one person by email, Slack member id or the name
transcripts show, and Loom answers where that person's turns are, what it could not
check, the names the person may appear under, the titles that name them, the documents
on legal hold, and the decisions that quote or name them. It changes nothing. The
caller's side is in
[retention and erasure](../features/memory/retention-and-erasure.md#a-persons-words-in-meetings-and-chats).

## Who may preview

`erasure.speaker_preview` needs the writer role on the org; the handler authorizes every
namespace it names (`skip_namespace_authz`), since `namespaces` is a list:

| Request                      | Admitted when                                                                                                                                                    |
| ---------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| One namespace                | The caller is admin there (`authz.row_in_scope`, a grant counts), or an org admin whose org-wide view reaches it.                                                |
| Several namespaces           | An org admin (`authz.org_wide_admin`) whose org-wide view reaches each of them.                                                                                  |
| `["*"]`                      | An org admin. Loom searches the first 500 namespaces, by name, that hold a turn map or a discussion document, leaving out what the org-wide view does not reach. |
| A mirror's or a store's name | Never: `acl-` and `crs-` names are refused by name, and the namespace list of `["*"]` leaves them out in SQL (`not_reserved_sql`).                               |

The org-wide view (`server/erasure/app/speaker_authz.py`) is what an org admin reaches
without a grant: every namespace but the restricted ones hidden from them
(`restricted_namespaces_hidden_from`) and the collections they may not read
(`sharing.readable`; a platform admin reads every collection). The preview answers
titles, addresses and turns, so an org admin who names a namespace outside that view is
refused with the words of a missing grant, "Previewing an erasure needs admin on
{namespace}.", the same answer as for a namespace that does not exist. When the restricted
namespaces cannot be told, the view admits nothing: a named namespace the caller is not
admin of is refused, and `["*"]` answers "cannot preview {org}: namespace classification
unavailable".

A decision found in another namespace (a decision copied there from this namespace's
documents) is listed only when the caller administers that namespace. Otherwise it is
counted in `decisions_outside_scope`, whether it quotes or names the person, and nothing
of it is answered. A decision that quotes the person on any page of documents is listed
as quoting only, never also as naming.

## How one person is matched

A turn map (`loom.discussion_turns`) stores each document's participants and speaker
turns at one revision, and its `speaker_keys`: `email:<address>`, `slack_id:<member id>`
and `name:<normalized label>` (`discussion.speaker_key`, with `discussion.normalize_name`:
NFKC, case folded, spacing collapsed). The preview builds the same keys from the
identifiers given, so the statements match by key and never parse text.

The matcher (`server/erasure/domain/speaker_match.py`) decides per document which turns
and which participants are the person's:

- A turn whose participant carries one of the person's emails matches by email.
- In a chat, a turn whose participant carries one of the person's Slack member ids
  matches by Slack ID. A meeting store's user id is never compared.
- A turn whose label is one of the names given matches by name, unless its participant
  has an email, or a participant of that name has an email that is not the person's. Two
  people of one name are never merged by name.
- A participant with no turn (listed on the meeting, never transcribed) matches by the
  same rules and is listed as `participant_only`.

A document's `match_basis` is `email` when anything in it matched by email, else
`slack_id`, else `name_only`. Name-only matches can be other people of the same name:
every surface lists them first.

The Slack member ids of an email come from the workspaces the namespaces' Slack sources
read: one `auth.test` a token and one `users.lookupByEmail` a workspace and email, with
workspaces asked side by side. A token without `users:read.email`, or a workspace that did
not answer, is a line of what could not be checked, never a "no member" answer.

A transcript stored with no turn map, or with a turnless `section` map, is read back
from its `<label>: <text>` paragraphs (`speaker_text.paragraph_turn_map`) or a Meet
export's markers. Such a map has no participants, so only a name finds the person in it.

## What could not be checked

Each namespace's `unchecked` lines name a source and a count, per reason:

| Reason                      | Means                                                                                                                                              |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `no_participant_emails`     | Transcripts whose participant list holds no email: an email cannot find the person there. The hint says when the app lacks the participants scope. |
| `no_participants_stored`    | Transcripts with no participant list at all: no map yet, none kept, or a Zoom app without the participants scope, which the hint names.            |
| `names_only`                | Meet exports, which carry names only.                                                                                                              |
| `slack_email_scope_missing` | Slack documents of a workspace whose token may not read emails.                                                                                    |
| `slack_unreachable`         | Slack documents of a workspace that did not answer.                                                                                                |
| `mirrored_source`           | A Google Drive source shared per file. Its documents live in the namespace's mirror, which no read of this op opens; the line has no count.        |

When nothing matched and something could not be checked, `leads_with_unchecked` is true
and every surface shows the lines before the empty result. Name suggestions come from the
same reads: labels of the person's email or Slack matches that the names given lack, and
labels of the unchecked sources, the uploads among them (S4t reads an upload's missing
`source:` tag as ''), that resemble a name given or an email's local part, each with its
item count per source and a sample turn. A suggestion matches nothing until it is added
as a name.

## Statements

Every statement is in `server/knowledge/store/speaker_matches.py` and binds speaker keys,
never text but S5's pattern. Three run once for all namespaces (S0 only for `["*"]`); the
others run per namespace that may hold the person:

| Statement | Reads                                                                                                                               |
| --------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| S0        | The org's namespaces with a turn map or a discussion document, by name, never a reserved name (both legs carry `not_reserved_sql`). |
| S1m       | Which of the namespaces have a map naming one of the person's keys.                                                                 |
| S3m       | Per namespace and source, the documents that cannot be checked, by reason.                                                          |
| S5m       | Per namespace, the live discussion titles and topics holding a token sequence of a name given or an email's local part.             |
| S1, S1d   | The live and the deleted heads whose map at the head's revision names a key: a match at an older revision is not listed.            |
| S1c, S1dc | How many heads S1 or S1d holds in all, read only when its list of 1,001 is full.                                                    |
| S2        | With names given, the heads no map places, read back from their text.                                                               |
| S4t       | With a source that cannot be checked, its 500 most common labels, from the turn maps' speaker keys alone.                           |
| S4        | The item counts of the labels kept for the suggestions, each with a sample document where the label speaks, not only attends.       |
| S5        | The titles naming a suggested label.                                                                                                |
| S7        | Under the Postgres memory authority, the map keys of heads ClickHouse is still owed.                                                |

S4t reads only the speaker keys and the heads' tags, since it runs over every map of a
namespace. S4 reads the turn labels for its sample, but only of the maps that hold one of
the few labels kept, and keeps only those labels, so its memory grows with the labels
kept. A kept label can still sit in most maps of a namespace, such as the person's own
label in a daily meeting: S4 then reads the turn labels of those maps.

S5 and S5m match a title by whole words: one re2 pattern (`title_pattern`) holds a
needle's words as consecutive words of the title, case ignored, the way
`text_names_person` splits words. A needle inside a longer word ("ana" in "Management")
is no match, so the 200 titles a namespace answers are titles that name the person. The
needles are `normalize_name` words, so the title is matched in NFKC with ß as "ss":
"Anna Weiß" names the title "1:1 Anna Weiss", and full-width letters read as their plain
forms.

Under the Postgres memory authority a head can be committed in Postgres before its
ClickHouse row lands. The preview reads the namespace's owed heads (one Postgres
statement, `documents.heads_owed_in`), then S7 for their maps at those revisions, so a
head that matches is listed at its committed revision, live or deleted. A namespace with
more than 1,000 owed heads is not read in part: it is answered in
`unchecked_namespaces`.

## Bounds

One call holds at most 4 namespace blocks at once, each reading pages of 20 documents, so
memory stays bounded whatever the namespaces hold. One 20-second deadline covers the
blocks: none starts after it, and a namespace left is answered in
`unchecked_namespaces`, never dropped. A namespace lists at most 1,000 live and 1,000
deleted documents, and counts the rest in `documents_more`: every head past the list
whose map names one of the person's keys (S1c), not only the one S1 read past it. At most
200 titles and 500 decisions of each kind. `["*"]` over more than 10,000 discussion namespaces is refused:
the caller names the namespaces.

## Legal holds

Each listed document reads the namespace's active holds once and the head's every
`source:` tag ([legal holds](legal-holds.md#what-a-hold-covers)), so a document is
`on_hold` with the holds that cover it, `H-7`, whichever of its sources a hold names, a
deleted head included. When the holds cannot be read the preview answers 503
`HOLDS_UNREADABLE`: it never lists a held document as erasable.

## The preview's hash and its changes

`turn_sha256` hashes a turn's speaker and its words, spacing and case ignored, so a
re-sync that only reflows text keeps it. `preview_sha256` hashes, per namespace and
document, the selected labels and the selected turns' hashes, whatever their order. A
`selection` from an earlier answer narrows each document it names to the matched labels
it names (`[]` leaves the document out); a document it does not name erases every label
matched in it. The CLI and the dashboard send only the documents the admin narrowed, each
with the names added since, so a name added from a suggestion is selected wherever it
matches. `earlier` with `earlier_revisions` make the answer's `changes` say what moved in
the sources since: turns of the person that changed, new turns by them, threads or
transcripts with new turns by others only, new documents that match, and documents
deleted. A live document still at the revision the earlier answer read has no line,
listed or not: a turn matched or selected only now, or the document left off the list,
comes from the request (its identifiers, its selection, the list's cap). In a document that moved, a turn selected only
now is new when the earlier answer selected turns of its label that are still there; any
other, such as the turn of a name added since, is only said to be selected. The turns a
selection leaves out are never compared, so a moved document that holds some is only
said to have changed. A namespace whose `earlier` or `selection` names no document is
searched as if neither named it.

## What the preview writes

Nothing but its audit row. The row keeps the namespaces, the count of each identifier
kind, the documents listed, the preview's hash and `person_sha256`: each identifier as
`sha256("loom-person:v1:" + org + ":" + speaker key)`, salted by the org and a version
string and never by a deployment secret, so rotating a secret cannot change what a later
step compares. The default audit subject hashes inputs unsalted, so the op sets its own.
The answer names the person (emails, sample turns, titles), so the op keeps no replay
(`replays=False`): a replay in `loom.idempotency` would outlive any erasure.
