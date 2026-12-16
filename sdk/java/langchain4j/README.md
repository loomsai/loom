# Loom chat memory store for LangChain4j

`LoomChatMemoryStore` implements LangChain4j's `ChatMemoryStore` on the
[Loom Java client](../README.md): each memory is one Loom conversation thread whose id is
the memory id, so the turns a chat memory keeps are also in Loom's transcript and
`conversation.search`.

Requires Java 17+ and LangChain4j 1.x (built against `langchain4j-core` 1.24.0).

## Example

```java
LoomClient loom = LoomClient.builder().baseUrl("http://localhost:7777")
    .org("dev").namespace("local").agent("support-bot").build();

ChatMemory memory = MessageWindowChatMemory.builder()
    .id("order-1234")
    .maxMessages(20)
    .chatMemoryStore(LoomChatMemoryStore.builder().client(loom).build())
    .build();
```

## Recording must be on

Loom stores conversation turns only in a namespace whose recording switch is on. While it
is off, `conversation.append` answers `stored: false, reason: "logging_disabled"`, and the
store throws `LoomException` with `code()` `LOGGING_DISABLED`: a memory that silently keeps
nothing would lose the conversation on its next read. An admin of the namespace, or a writer
in a namespace of their own, turns recording on once:

```java
loom.conversationSetLogging(true); // conversation.set_logging
```

To log on a best-effort basis instead, build the store with
`.onNotStored(NotStored.IGNORE)`.

## How messages are stored

| LangChain4j message          | Loom `role` | Loom `content`                                        |
| ---------------------------- | ----------- | ----------------------------------------------------- |
| `SystemMessage`              | `system`    | its text                                              |
| `UserMessage`                | `user`      | its text                                              |
| `AiMessage`                  | `assistant` | its text (empty for a reply that only requests tools) |
| `ToolExecutionResultMessage` | `tool`      | its text                                              |
| `CustomMessage`              | `system`    | empty                                                 |

When the role and the text cannot rebuild a message exactly (tool execution requests, a
user name, images, attributes, a custom message), the turn's `metadata` also holds the
message as LangChain4j's `ChatMessageSerializer` writes it, under `langchain4j_message`.

The log stays append-only. `updateMessages` reuses the stored turns the new list starts
with, appends only the rest, and moves a window pointer in the thread's metadata
(`loom_window_start`, plus `loom_window_head` for a system message kept first) instead of
deleting turns. A `MessageWindowChatMemory` that evicts a turn therefore sends one append
per new message, and the evicted turns stay searchable. Each turn's `msg_id` is
`<memoryId>:<log>:<position>`; `loom_log` changes when a deleted memory id is used again,
so its new turns never collide with the deleted ones.

`deleteMessages` (and `ChatMemory.clear()`) calls `conversation.delete`, which deletes the
thread for good when the token wrote all of it. When another writer wrote part of the thread,
the server answers 403 (an admin of the namespace can delete it) and the store throws
`LoomException`. See [the conversation operations](../../../docs/reference/operations/conversation.md).

## Session protection

On a client built with a session protection store, `updateMessages` is automatic capture:
once the store reads anything but clean it reads the thread, sends no write and throws
`AutomaticCaptureSuppressedException`, while reading and deleting messages go on. One
`LoomChatMemoryStore` checks the one session protection store of its client for every
memory id, so build one `LoomChatMemoryStore` per conversation on that conversation's
client, or give every client the same store. See
[session protection](../README.md#session-protection).

## Build and test

```bash
mvn -f sdk/java install && mvn -f sdk/java/langchain4j verify
```

The tests run against a local fake HTTP server. One more test runs against a real Loom
when `LOOM_LIVE_BASE_URL` is set. It turns the namespace's recording on, off for one
refused append, and on again, and deletes its thread, so its token is an admin's, or a
writer's in a namespace of their own:

```bash
LOOM_LIVE_BASE_URL=http://localhost:7777 mvn -f sdk/java/langchain4j verify -Dtest='Live*'
```
