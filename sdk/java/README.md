# Loom Java client

A minimal client for Loom's memory ops (`memory.set`, `memory.get`, `memory.search` and
`memory.delete`) and the conversation ops a chat memory needs (`conversation.append`,
`get`, `create`, `delete`, `threads` and `set_logging`). It is a step towards a full Java
SDK ([#53](https://github.com/ClickHouse/loom/issues/53)); the Python and TypeScript SDKs
cover every op.

The client holds no knowledge operation. A deployment with mirrored sources on refuses
the session-content calls (`memory.set`, `memory.search`, `conversation.append` and
`conversation.create`) of a client that sends no declaration with 409
`SESSION_PROTECTION_REQUIRED`. A client built with a store and the declaration sends it
([session protection](#session-protection)).

Two chat memory modules build on it, each its own Maven project so the client keeps no
framework dependency:

- [`langchain4j/`](langchain4j/README.md): a LangChain4j `ChatMemoryStore`.
- [`spring-ai/`](spring-ai/README.md): a Spring AI `ChatMemoryRepository`.

Requires Java 17+. Dependencies: `java.net.http.HttpClient` and Jackson. A client built with a
session protection store needs Jackson 2.16 or later: on an older one `build()` throws
`IllegalStateException` and nothing is sent.

## Example

Against a single-user install on this machine (`http://localhost:7777`, `dev/local`,
no token):

```java
LoomClient loom = LoomClient.builder().baseUrl("http://localhost:7777")
    .org("dev").namespace("local").agent("java-demo").build();
loom.set("seat_pref", "Prefers an aisle seat on long flights.");
System.out.println(loom.get("seat_pref").value());
loom.search("which seat should I book?", 5).hits().forEach(h -> System.out.println(h.memoryKey()));
loom.delete("seat_pref");
```

For a team server, pass `.token(...)` and your org and namespace, or build with
`LoomClient.fromEnv(org, namespace, agent)` to read `LOOM_BASE_URL` and `LOOM_API_KEY`.

Writes carry the client's agent. A read whose `agent` defaults to every agent's rows, such
as `search(...)` and `call("procedure.list", ...)`, sends `"*"` unless the call names an
`agent`, and so does `conversationThreads(windowDays, limit, offset)`: name an `agent` with
`conversationThreads(Map)` for one agent's threads. `ConversationWindow` lists its agent's.

The server's address is an http(s) URL with a host: an IP address, or a name of ASCII
letters, digits, hyphens and dots; a name with an underscore or a non-ASCII letter is not
read as a host. Any other address is refused: `build()` throws `IllegalArgumentException`,
whose message names the option and holds no part of the address. So is an address that
holds an `@`: it carries no `user:password@`, and an `@` in its path is written `%40`.

The client follows no redirect. An answer with status 301, 302, 303, 307 or 308 throws a
`LoomException` with that status, not retryable, whose message is one fixed sentence that
names `baseUrl`: no code, category or retry is read from the answer's body, and no part of
the body or of the `Location` header is in the exception. An `HttpClient` passed to
`Builder.httpClient` keeps its own redirect policy.

The token is trimmed with `String.strip()`. A token that then holds a character outside
printable ASCII, such as a line break inside it, is refused: `build()` throws
`IllegalArgumentException`, whose message names the option and holds no part of the token.

A key that holds nothing is not an error: `get` returns a result whose `found()` is false.

`get(key, knownAsOf, asOf)` reads what the key held at another time: `knownAsOf` is the
record time, `asOf` the date in the world, and either may be null. The answer's `raw()`
carries the `verdict` and the `coverage` block
([past-time reads](../../docs/features/memory/past-time-reads.md)). An answer whose block
has no `clock` throws `LoomException` with code `PAST_TIME_NOT_ANSWERED`: the server
that answered did not read the time field and served today's state, as an older build
does during a rolling upgrade.

`call(op, input)` reaches any op by name, for the ops this client has no typed method
for: `input` is a `Map` of the op's input fields and the answer is its JSON object. An op
name is two or more parts joined by a dot, each an ASCII letter followed by ASCII letters,
digits and underscores. Any other name is refused with an `IllegalArgumentException` and
nothing is sent; the message repeats the name only when it is 1 to 64 characters of
printable ASCII.

Each method has an overload taking a `Map` of the op's other input fields (`tags`,
`memory_type`, `user_id`, `session_id`, …), named as the operations reference
([memory](../../docs/reference/operations/memory.md),
[conversation](../../docs/reference/operations/conversation.md)) names them. Each
result keeps the whole response as `raw()`.

## Conversations

```java
loom.conversationSetLogging(true);                  // an admin, or a writer in their own namespace
loom.conversationAppend("order-1234", "user", "Where is my order?");
ConversationGetResult t = loom.conversationGet("order-1234", 100, 0); // a page of messages
t.messages().forEach(m -> System.out.println(m.role() + ": " + m.content()));
loom.conversationDelete("order-1234");             // its writer or an admin; for good
```

An append the server did not keep (recording is off, or the turn was deleted meanwhile) is
not an error: `stored()` is false and `reason()` says why. `requireStored()` turns that into
a `LoomException` with `code()` `LOGGING_DISABLED` or `DELETED`.

`ConversationWindow` keeps a chat memory's message list in one thread for the modules
above: the log stays append-only and a window pointer in the thread's metadata says which
turns the memory holds.

## Runs

`loom.withRun(runId)` returns a client that sends the `X-Loom-Run-Id` header on every call
it makes, so Loom lists what the run read. The header adds nothing to a call's body and
filters no read. The returned client shares the original's `HttpClient` and settings; the
original stays unlabelled.

The client has no run methods: the application opens the run with `POST /v1/run.begin`,
which answers the `run_id`, and closes it with `POST /v1/run.complete`
([run operations](../../docs/reference/operations/run.md)).

```java
HttpClient http = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).build();
HttpRequest begin = HttpRequest.newBuilder(URI.create("http://localhost:7777/v1/run.begin"))
    .header("Content-Type", "application/json")
    .POST(HttpRequest.BodyPublishers.ofString(
        "{\"org\":\"dev\",\"namespace\":\"local\",\"agent\":\"java-demo\",\"goal\":\"book a flight\"}"))
    .build();
String runId = new ObjectMapper()
    .readTree(http.send(begin, HttpResponse.BodyHandlers.ofString()).body())
    .get("run_id").asText();

LoomClient labelled = loom.withRun(runId);
labelled.search("which seat should I book?", 5);   // listed under the run

HttpRequest complete = HttpRequest.newBuilder(URI.create("http://localhost:7777/v1/run.complete"))
    .header("Content-Type", "application/json")
    .POST(HttpRequest.BodyPublishers.ofString(
        "{\"org\":\"dev\",\"namespace\":\"local\",\"run_id\":\"" + runId + "\",\"status\":\"completed\"}"))
    .build();
http.send(complete, HttpResponse.BodyHandlers.ofString());
```

The id is trimmed with `String.strip()`. An id that is then empty, or that holds a character
outside printable ASCII, sends no header: the calls run unlabelled, and none fails because
of the label.

## Session protection

`.declareSessionProtection(true)` sends `X-Loom-Session-Protection: v1` with every
request, a `withRun` copy's included. The header is a promise: text of a mirrored source
reaches nothing the client sends later on its own
([the session rule](../../docs/architecture/document-sources.md#the-session-rule)). The
store keeps the promise, so the declaration without a store throws
`IllegalStateException` from `build()`, and a store alone sends no header.

The application owns the store and gives the same one to every client of a conversation.
`read()` throws for a state it did not find. `mark()` returns after the state is durable,
and also runs for an answer the client cannot check, so it succeeds on a protected state.
The state never goes back to clean. The client's timeout does not bound the store: a
store call that blocks holds that call and every other call of the client and its copies
that reads or marks the store.

```java
final class ConversationProtection implements SessionProtectionStore {
  private final DataSource db;
  private final String conversationId;

  ConversationProtection(DataSource db, String conversationId) {
    this.db = db;
    this.conversationId = conversationId;
  }

  @Override
  public State read() {
    try (Connection c = db.getConnection();
        PreparedStatement q =
            c.prepareStatement("SELECT protected FROM conversation_state WHERE id = ?")) {
      q.setString(1, conversationId);
      try (ResultSet row = q.executeQuery()) {
        if (!row.next()) { // never CLEAN for a row that is not there
          throw new IllegalStateException("the conversation has no protection state");
        }
        boolean stored = row.getBoolean(1);
        if (row.wasNull()) { // getBoolean answers false for NULL: never CLEAN for it
          throw new IllegalStateException("the conversation has no protection state");
        }
        return stored ? State.PROTECTED : State.CLEAN;
      }
    } catch (SQLException e) {
      throw new IllegalStateException("the protection state could not be read", e);
    }
  }

  @Override
  public void mark() {
    try (Connection c = db.getConnection();
        PreparedStatement u =
            c.prepareStatement("UPDATE conversation_state SET protected = TRUE WHERE id = ?")) {
      c.setAutoCommit(false);
      u.setString(1, conversationId);
      if (u.executeUpdate() != 1) {
        throw new IllegalStateException("the conversation has no protection state");
      }
      c.commit(); // returns only after the commit
    } catch (SQLException e) {
      throw new IllegalStateException("the protection state could not be stored", e);
    }
  }
}

LoomClient loom = LoomClient.builder().baseUrl("http://localhost:7777")
    .org("dev").namespace("local").agent("java-demo")
    .sessionProtection(new ConversationProtection(db, conversationId))
    .declareSessionProtection(true)
    .build();
```

With a store, the client:

- marks the store before it returns a `mirrored: true` answer, and withholds the answer
  when the mark cannot be confirmed;
- withholds an answer it cannot check and marks the store: a body that is not one JSON
  object, that is not UTF-8 or starts with a byte order mark, whose arrays and objects
  nest more than 512 deep, that passes the walk's limits (10,000 nodes, 4 MiB of text
  blocks), whose text block starts a JSON object and is not one, whose mark is not a
  Boolean, or that did not arrive whole (a call interrupted, or past the client's
  timeout, once the answer began included), and an answer whose first line is not HTTP;
- refuses what the application sends on its own once the store reads anything but
  `CLEAN`. Such calls go through `loom.withAutomaticCapture()`: each call of that client,
  a read included, throws `AutomaticCaptureSuppressedException`, and
  `SessionProtectionUnavailableException` when the client has no store. A read the
  application sends on its own that carries nothing of the session goes through the plain
  client;
- treats the chat memory modules' writes as such calls whenever their client holds a
  store: after protection `updateMessages` and `saveAll` throw, and the application keeps
  the rest of the conversation elsewhere. A chat memory checks the one store of its
  client for every memory id, so build one chat memory per conversation on that
  conversation's client, or give every client the same store.

Calls of the plain client go on after protection. The two exceptions are not
`LoomException` and carry no text of an answer. With a store, a call that fails before an
answer began marks nothing and throws `LoomException` with `status()` 0; the error of an
I/O failure other than a timeout, and of an unchecked exception of the `HttpClient`, has
the code `UNREACHABLE`, names the failure's class and holds neither the runtime's message
nor a cause.

The client has one route and reads each answer whole, so it reads no event stream,
downloads no document and sends no call twice. A request the application sends with its
own `HttpClient`, as the run example above does, carries no declaration and its answer is
not checked.

## Errors

A non-2xx answer throws `LoomException`. Match on `code()` (`NOT_FOUND`,
`RATE_LIMITED`, …), not on the message. `category()` says whose move it is (`input`,
`auth`, `capacity`, `dependency`, `configuration`, `internal`) and `retryable()` whether
resending can succeed later, after `retryAfterSeconds()` when set. When the body names
neither, both follow the HTTP status, as [the errors reference](../../docs/reference/errors.md)
describes. A call that got no answer (connection refused, timeout) has `status()` 0 and
is a retryable `dependency` error.

`.timeout(Duration)` (30 s by default) bounds one call from the request sent to the last
byte of the answer. A call past it throws `LoomException` with code `TIMEOUT`, whether
the answer had not begun or its body had not arrived whole, and its read is cancelled,
which closes the connection on the JDK's `HttpClient`; with a
[session protection](#session-protection) store, a call past it once its answer began is
withheld and marks the store. A timeout does not say whether a write ran.

```java
try {
  loom.get("seat_pref");
} catch (LoomException e) {
  if (e.code().equals("RATE_LIMITED")) { /* wait e.retryAfterSeconds() */ }
}
```

## Tests

The tests run against a local fake HTTP server; they need no running Loom. The two vector
tests, of session protection and of op names, read `sdk/testdata/` of this repository, so
the tests run from a checkout that holds it.

```bash
mvn -f sdk/java verify
```

`mvn -f sdk/java install` also installs a test jar holding that fake server, which the
chat memory modules' tests use.
