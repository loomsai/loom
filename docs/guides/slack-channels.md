# Read Slack channels into a namespace

A `slack` source reads named public channels of one Slack workspace into a shared
namespace, so the people and agents who read the namespace can search and cite them. It
reads through the bot token of an internal app that you create in your own workspace for
your own Loom. This guide creates the app, invites it, tells each channel's members, and
adds the source on the dashboard, the server CLI, HTTP and the SDKs.

## What is read

| Read                                                                                                     | Never read                                             |
| -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------ |
| Public channels of your workspace that you name and invite the app to                                    | Private channels, direct messages and group messages   |
| Threads started in each channel from the time you add it, and those started up to `backfill_days` before | A channel you did not name, even when the app is in it |
| Names and email addresses of members, when the app has `users:read` and `users:read.email`               | File contents                                          |
|                                                                                                          | A channel shared with another organisation             |

A thread started before a channel's window is never read, even when people reply to it
later. The window is fixed once the source is added.

## 1. Create an internal app

Create the app in your workspace from this manifest (**Create New App → From an app
manifest**), then install it in the workspace:

```yaml
display_information:
  name: Loom
  description: Reads the public channels it is invited to, so Loom can cite their decisions.
features:
  bot_user:
    display_name: Loom
    always_online: false
oauth_config:
  scopes:
    bot:
      - channels:history
      - channels:read
      - users:read # optional: names instead of member ids
      - users:read.email # optional: match people exactly, participant review, erasure by email
      - reactions:read # optional: the opt-out reaction
settings:
  org_deploy_enabled: false
  socket_mode_enabled: false
  token_rotation_enabled: false
```

- The app is internal: you create it for your own organisation's Loom. Loom does not
  support a distributed app, which Slack limits to one history request a minute.
  Publishing an app for a hosted product is outside this guide and needs its own legal
  review.
- Install it in one workspace. Loom refuses an app installed for a whole Enterprise org.
- Leave token rotation off. Loom refuses a rotating token (`xoxe.`), since it stores one
  token and cannot refresh it.
- Copy the **Bot User OAuth Token** (`xoxb-…`). Loom refuses a user token (`xoxp-…`).

Loom checks the token's scopes on every probe and every sync turn. It accepts a token
that holds `channels:history` and `channels:read`, and any of `users:read`,
`users:read.email` and `reactions:read`; a token holding any other scope is refused,
so a stored token can never read a private channel or a direct message, or write.

## 2. Invite the app to each channel

In each channel, send:

```text
/invite @Loom
```

Loom reads a channel only while the app is in it. A check names every channel the app is
not in.

## 3. Tell the channels

Before a channel is read, its members are told. Loom writes the notice; nobody fills in a
template. The person adding a channel posts it in every channel, then confirms that they
did (`members_notified`). Loom records who confirmed and when, with the SHA-256 of the
notice, not its text.

For a source of the namespace titled Engineering, read back 30 days, the notice reads:

```text
Loom now reads the public messages of this channel, including threads started in the
30 days before today, so that people and agents with access to Engineering in Loom can
search and cite them. A language model reads them to find decisions. Loom keeps the
messages while they are in Slack, and removes any message deleted here. To have a
thread excluded or your words removed, reply to the person who posted this.
```

The notice follows the source's options:

- With `backfill_days` 0, the first sentence reads "Loom now reads the public messages
  of this channel posted from now on, so that …".
- With decision mining off (`mine_decisions: false`), the sentence about the language
  model is left out.
- Without a retention period, Loom keeps the messages while they are in Slack, as above.

A contact typed in the dashboard's form ("Contact for removal requests") is added to the
end of the text and not stored. Post the notice in every channel before you confirm.
Switching decision mining on or off changes the notice: the update's answer, `list` and
Source details give the new text, so post it again in each channel.

Where the notice is shown:

- The dashboard shows it above the confirmation box after **Check**, in Add a source and
  Edit items, and in Source details, with **Copy notice**.
- The server CLI prints it after `add --dry-run`, and when `add` or `update` lacks
  `--members-notified`.
- The API answers it as `notice` on a dry run, `add`, `update` and `list`, and in
  `detail.notice` of the `members_not_notified` refusal.

## 4. Add the source

Adding a source needs `admin` on the namespace. The credential is the bot token, bare or
as `{"bot_token": "xoxb-…"}`.

**On the dashboard**, open the namespace's **Sources**, choose **Add a source**, then the
kind **Slack channels**. Paste the channel links or ids, one per line, and the bot
token, and choose **Check**. Once the check passes, post the notice it shows in each
channel, tick the box, and choose **Add**.

**With the server CLI**, a dry run checks every channel and prints the notice and the
command that adds the source:

```bash
loom knowledge source add --namespace eng --name eng-slack --kind slack \
  --link https://acme.slack.com/archives/C0123ABCD --credential-file app-token.txt --dry-run
```

Post the notice, then run the printed command, which ends in `--members-notified`.

**Over HTTP**, send `knowledge.source.add` with `dry_run: true` first, then with
`members_notified: true`:

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/knowledge.source.add" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "eng", "name": "eng-slack", "kind": "slack",
       "links": ["https://acme.slack.com/archives/C0123ABCD"],
       "credential": "xoxb-…", "backfill_days": 30, "members_notified": true}'
```

**With the Python SDK**:

```python
added = await agent.client.knowledge.source_add(
    {
        "namespace": "eng",
        "name": "eng-slack",
        "kind": "slack",
        "links": ["https://acme.slack.com/archives/C0123ABCD"],
        "credential": token,
        "backfill_days": 30,
        "members_notified": True,
    }
)
```

**With the TypeScript SDK**, `loom.knowledge.sourceAdd({...})` takes the same body. An
older server that does not know `members_notified` names it in `ignored_args`; both SDKs
then raise `NotAppliedError`, and the CLI and the dashboard say it was not applied.
Retry once every Loom process runs the new build: until then `add` answers 503
`OVERLOADED`.

`backfill_days` is how many days before each channel is added its threads are also read,
0 to 365, 30 by default. It applies to channels added later too, and is fixed once the
source is added. A source holds 1 to 50 channels.

An agent on MCP can check a source but cannot confirm that members were told: MCP
refuses `members_notified: true` with `OP_NOT_ON_MCP`.

## Add or remove a channel

Adding a channel to a source asks for the notice the same way. On the dashboard, **Edit
items** takes the new links, checks them, shows the notice, and saves once the box is
ticked. With the server CLI:

```bash
loom knowledge source update --namespace eng --name eng-slack \
  --link https://acme.slack.com/archives/C0456EFGH
```

prints the notice and the command to run once it is posted, ending in
`--members-notified`. Removing a channel needs no notice: give its link with
`--remove-link`.

## Refusals

| Answer                                           | Why                                                                                                                                                         |
| ------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `BAD_CONFIG`, `reason` `members_not_notified`    | `members_notified` is missing: post `detail.notice` in each channel, then send it as `true`.                                                                |
| `BACKEND_UNAVAILABLE`                            | The namespace's title could not be read, so the notice could not be built and the confirmed call wrote nothing: retry.                                      |
| `CREDENTIAL_REFUSED`, `reason` `scope_refused`   | The token holds a scope Loom does not allow (`detail.scope`).                                                                                               |
| `CREDENTIAL_REFUSED`, `reason` `scope_missing`   | The token lacks `channels:history` or `channels:read` (`detail.scope`).                                                                                     |
| `CREDENTIAL_REFUSED`, `reason` `scopes_unknown`  | Slack did not say which scopes the token holds.                                                                                                             |
| `CREDENTIAL_REFUSED`, `reason` `org_install`     | The app is installed for a whole Enterprise org.                                                                                                            |
| `CREDENTIAL_REFUSED`, `reason` `rotating_token`  | Token rotation is on for the app.                                                                                                                           |
| `CREDENTIAL_REFUSED`, `reason` `not_a_bot_token` | The credential is not an `xoxb-` token.                                                                                                                     |
| `CREDENTIAL_REFUSED`, `reason` `other_workspace` | The token belongs to another workspace than the source's.                                                                                                   |
| `SOURCE_UNREACHABLE`, `detail.channels`          | Each channel that cannot be read: `not_in_channel` (invite `@<detail.bot_name>`), `channel_private`, `channel_external`, `channel_not_found` or `archived`. |
| `SOURCE_UNREACHABLE`, `reason` `rate_limited`    | Slack limited the requests: retry after `detail.retry_after_s`.                                                                                             |
| 503 `OVERLOADED`                                 | Not every Loom process runs the build that knows Slack sources yet.                                                                                         |

## Sync

The sync worker runs only where `LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED=true`. Each turn
checks the token's scopes, then each channel, then reads it: a thread with replies
becomes one document, and a day's other messages one channel-day document, each with a
link to every message in Slack. New messages and threads appear at the next sync; a
reply to a thread started more than two days ago appears at the channel's next daily
read, within about a day. Decisions are mined from a document once it has been quiet for
six hours.

A message, thread or day of the last two days that is deleted or edited in Slack leaves
Loom, or is rewritten, at the next sync; an older one at the channel's next daily read.
Edits of replies are read again within about 20 hours for threads with a message in the
last 7 days, and within 7 days for older threads. The dashboard's source details, and
`loom knowledge source list` on standard error, say up to when Slack's deletions and
edits are reflected; the Sources row warns once that time is more than 26 hours old.
`knowledge.source.list` and `knowledge.source.inspect` answer the same times in the
source's `sync` block, each '' until it is first known:

| Field                                | Every change made in Slack before it is reflected                        |
| ------------------------------------ | ------------------------------------------------------------------------ |
| `slack_changes_reflected_at`         | deletions and edits a channel's history shows, in every readable channel |
| `slack_reply_edits_reflected_at`     | reply edits in threads with a message in the last 7 days                 |
| `slack_old_reply_edits_reflected_at` | reply edits in older threads                                             |

When Slack asks Loom to wait, the turn ends `rate_limited`, the source shows the time
its next request goes out, and the next turn sends nothing before then.

## When a channel changes

| What happened in Slack                          | What Loom does                                                                                       |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| The channel became private                      | Stops reading it and removes the threads it read from it; read it again once it is public.           |
| The channel is shared with another organisation | Stops reading it and removes the threads it read from it; read it again once it is no longer shared. |
| The app was removed from the channel            | Stops reading it and removes nothing; invite the app back, then read it again.                       |
| The channel was deleted                         | Removes the threads it read from it; remove the channel from the source.                             |
| The channel was archived                        | Keeps its threads and reads nothing new.                                                             |

Removal runs up to 500 documents a turn, and a document under a legal hold waits for the
hold's end.

### Read a channel again

Reading a channel again starts it from now, with the threads of the source's
`backfill_days`, and tells its members first, as adding a channel does. On the dashboard,
open the source's details (or **Read a channel again…** in the row's menu), press **Read
again…** on the channel, **Check**, post the notice, tick the box and press **Read
again**. With the server CLI:

```bash
loom knowledge source update --namespace eng --name eng-slack --read-again C0123ABCD
```

prints the notice and the command to run once it is posted, ending in
`--members-notified`. Over HTTP, send `read_again: ["C0123ABCD"]` with
`members_notified: true` to `knowledge.source.update`. A channel still private, shared,
deleted, archived or without the app is refused with `SOURCE_UNREACHABLE`, naming it.
After Read again, Loom still follows deletions in Slack of the threads it kept from
before.

## Sizing

A Slack turn's calls take at most a quarter of a sync pass's 450-second start window, and
the sources on one Slack app token turn one after another, up to 16 tokens side by side.
At the default settings that is about 5 typical sources (20 channels, about 500 messages
a day) per token, and about 80 in all. Past that, each source turns less often than once
a pass, its follow times fall behind, and the alert `LoomSlackFollowBehind` fires:

- split the sources over more Slack apps, each with its own token and its own Slack
  limits;
- raise `knowledge_source_sync_max_pass_seconds`: each 600 seconds more turns about 5
  more sources per token;
- lower `knowledge_source_sync_full_interval_seconds`, so each channel's daily read
  starts sooner.

A channel's daily read lists every message since the channel was added, so an old, busy
source needs more turns for it as it ages. Writes count against
`knowledge_source_sync_documents_per_pass` (40 by default) with every other source's: a
busy thread is rewritten at most once an hour, and the first reading of a channel's
earlier threads writes them all. Set it to what the other sources need plus about 20
for each busy Slack source, and about N / 60 more while the first reading of N earlier
threads and days runs. When sources stop at the per-pass document limit (`cut_reason`
`documents`), raise it.
