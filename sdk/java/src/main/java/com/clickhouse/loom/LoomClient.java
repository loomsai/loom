package com.clickhouse.loom;

import com.clickhouse.loom.Results.ConversationAppendResult;
import com.clickhouse.loom.Results.ConversationCreateResult;
import com.clickhouse.loom.Results.ConversationDeleteResult;
import com.clickhouse.loom.Results.ConversationGetResult;
import com.clickhouse.loom.Results.ConversationThreadsResult;
import com.clickhouse.loom.Results.DeleteResult;
import com.clickhouse.loom.Results.GetResult;
import com.clickhouse.loom.Results.SearchResult;
import com.clickhouse.loom.Results.SetResult;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.net.ProtocolException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpHeaders;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.regex.Pattern;

/**
 * A minimal Loom client for the memory ops ({@code memory.set}, {@code get}, {@code search} and
 * {@code delete}) and the conversation ops a chat memory needs ({@code conversation.append},
 * {@code get}, {@code create}, {@code delete}, {@code threads} and {@code set_logging}).
 *
 * <p>Every op is {@code POST <baseUrl>/v1/<op>} with a JSON body and, when a token is set,
 * {@code Authorization: Bearer <token>}. The identity {@code (org, namespace, agent)} is bound
 * once and stamped on every call. A non-2xx answer throws {@link LoomException}. Any other op is
 * reached through {@link #call(String, Map)}.
 *
 * <pre>{@code
 * LoomClient loom = LoomClient.builder().baseUrl("http://localhost:7777")
 *     .org("dev").namespace("local").agent("java-demo").build();
 * loom.set("seat_pref", "Prefers an aisle seat.");
 * }</pre>
 */
public final class LoomClient {
  static final String USER_AGENT = "loom-java/0.1.0";
  private static final ObjectMapper JSON = new ObjectMapper();

  /** The {@link LoomException#code()} of an answer for another time that carries no coverage. */
  public static final String PAST_TIME_NOT_ANSWERED = "PAST_TIME_NOT_ANSWERED";

  /**
   * The reads whose {@code agent} defaults to every agent's rows ({@code OpFacts.every_agent} on
   * the server): sent with {@code "*"} there unless the call names an agent.
   */
  private static final Set<String> EVERY_AGENT_OPS =
      Set.of(
          "conversation.threads",
          "decision.precedents",
          "memory.ask",
          "memory.demonstrate",
          "memory.extraction_status",
          "memory.search",
          "memory.search_trace",
          "procedure.list",
          "procedure.match");

  /**
   * Each op whose answer carries the coverage block, with the request fields that ask it for
   * another time. The block is {@code coverage}, and {@code history_coverage} on {@code
   * knowledge.get}, whose {@code coverage} says how much of the text was returned.
   */
  private static final Map<String, List<String>> PAST_TIME_OPS =
      Map.ofEntries(
          Map.entry("memory.get", List.of("known_as_of", "as_of", "version")),
          Map.entry("memory.get_by_id", List.of("known_as_of", "as_of")),
          Map.entry("memory.bulk_get", List.of("known_as_of", "as_of")),
          Map.entry("memory.list", List.of("known_as_of", "as_of")),
          Map.entry("memory.search", List.of("known_as_of", "as_of")),
          Map.entry("memory.ask", List.of("known_as_of", "as_of")),
          Map.entry("search.query", List.of("known_as_of", "as_of")),
          Map.entry("namespace.history_coverage", List.of("known_as_of", "as_of")),
          Map.entry("namespace.guide_get", List.of("known_as_of")),
          Map.entry("skill.get", List.of("known_as_of")),
          Map.entry("knowledge.get", List.of("known_as_of", "revision")),
          Map.entry("knowledge.search", List.of("known_as_of")),
          Map.entry("memory.record.query", List.of("known_as_of", "as_of")),
          Map.entry("memory.definitions.list", List.of("known_as_of")),
          Map.entry("facts.list", List.of("as_of")),
          Map.entry("facts.related", List.of("as_of")),
          Map.entry("facts.traverse", List.of("as_of")),
          Map.entry("facts.path", List.of("as_of")));

  /** The longest op name the op-name refusal repeats: a line of a log holds it whole. */
  private static final int MAX_OP_NAME_SHOWN = 64;

  /**
   * An op name: two or more parts joined by a dot, each an ASCII letter followed by ASCII
   * letters, digits and underscores. Possessive: a greedy group recurses once for each part.
   */
  private static final Pattern OP_NAME =
      Pattern.compile("[A-Za-z][A-Za-z0-9_]*+(?:\\.[A-Za-z][A-Za-z0-9_]*+)++");

  private final URI baseUrl;
  private final String token;
  private final String org;
  private final String namespace;
  private final String agent;
  private final Duration timeout;
  private final HttpClient http;
  /** Sent as {@code X-Loom-Run-Id} on every call; null sends no header. */
  private final String runLabel;
  /** The latch over the application's store; null without one. */
  private final SessionProtection protection;
  /** Sends {@code X-Loom-Session-Protection: v1} on every call; true only with a store. */
  private final boolean declareProtection;
  /** Marks every call as one the application sends on its own. */
  private final boolean automatic;

  private LoomClient(LoomClient parent, String runLabel, boolean automatic) {
    this.baseUrl = parent.baseUrl;
    this.token = parent.token;
    this.org = parent.org;
    this.namespace = parent.namespace;
    this.agent = parent.agent;
    this.timeout = parent.timeout;
    this.http = parent.http;
    this.runLabel = runLabel;
    this.protection = parent.protection;
    this.declareProtection = parent.declareProtection;
    this.automatic = automatic;
  }

  private LoomClient(Builder b) {
    this.runLabel = null;
    String base = b.baseUrl != null ? b.baseUrl : env("LOOM_BASE_URL");
    if (base == null || base.isBlank()) {
      throw new IllegalArgumentException("baseUrl is required (or set LOOM_BASE_URL)");
    }
    this.baseUrl = serverAddress(base);
    this.token = bearerToken(b.token != null ? b.token : env("LOOM_API_KEY"));
    this.org = required(b.org, "org");
    this.namespace = required(b.namespace, "namespace");
    this.agent = required(b.agent, "agent");
    this.timeout = b.timeout;
    this.http =
        b.httpClient != null
            ? b.httpClient
            : HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(10)).build();
    this.protection = b.protectionStore != null ? new SessionProtection(b.protectionStore) : null;
    this.declareProtection = b.declareProtection && this.protection != null;
    this.automatic = false;
  }

  public static Builder builder() {
    return new Builder();
  }

  /** A client from {@code LOOM_BASE_URL} and {@code LOOM_API_KEY}, with the identity given. */
  public static LoomClient fromEnv(String org, String namespace, String agent) {
    return builder().org(org).namespace(namespace).agent(agent).build();
  }

  /**
   * A client that labels every call it makes with a run: each request carries {@code
   * X-Loom-Run-Id}, and the server lists the call under that run. The label adds nothing to a
   * call's body, so a read is not filtered by it. The returned client shares this client's
   * {@link HttpClient} and settings, its session protection included; this client stays
   * unlabelled.
   *
   * <p>{@code runId} is trimmed with {@link String#strip()}. An id that is then empty, or that
   * holds a character outside printable ASCII, cannot be a header value: the returned client
   * sends no header and its calls are made unlabelled.
   */
  public LoomClient withRun(String runId) {
    return new LoomClient(this, runLabel(runId), automatic);
  }

  /**
   * A client for what the application sends on its own (a framework callback, a scheduled job, a
   * retriever that sends the user's message), not what an agent chose. The returned client
   * shares this client's session protection, run label and settings.
   *
   * <p>Every call of the returned client, a read included, throws {@link
   * AutomaticCaptureSuppressedException} once the store reads anything but {@link
   * SessionProtectionStore.State#CLEAN}, and {@link SessionProtectionUnavailableException} when
   * this client was built without a store; nothing is sent. A read the application sends on its
   * own that carries nothing of the session goes through this client, not the returned one.
   */
  public LoomClient withAutomaticCapture() {
    return new LoomClient(this, runLabel, true);
  }

  /** Whether this client was built with a session protection store. */
  boolean holdsSessionProtection() {
    return protection != null;
  }

  /** Refuses a call of an automatic client that has no store or whose store is not clean. */
  private void requireAutomaticAllowed() {
    if (!automatic) {
      return;
    }
    if (protection == null) {
      throw new SessionProtectionUnavailableException();
    }
    if (protection.isProtected()) {
      throw new AutomaticCaptureSuppressedException();
    }
  }

  /** {@code runId} as an {@code X-Loom-Run-Id} value, or null when it cannot be one. */
  private static String runLabel(String runId) {
    String label = runId == null ? "" : runId.strip();
    boolean sendable = !label.isEmpty() && printableAscii(label);
    return sendable ? label : null;
  }

  /** Whether every character is U+0020 to U+007E, which a header value can always carry. */
  private static boolean printableAscii(String value) {
    return value.chars().allMatch(c -> c >= 0x20 && c <= 0x7e);
  }

  /**
   * {@code given} as the server's address, one last {@code /} dropped, once the runtime reads it
   * as a URI and its request builder takes it: an http(s) URL with a host. Such an address that
   * holds an {@code @} is refused too: user information, or an {@code @} in a path, which is
   * written {@code %40}. Each refusal's message is a constant and it has no cause: it holds no
   * part of the address.
   */
  private static URI serverAddress(String given) {
    String base = given.endsWith("/") ? given.substring(0, given.length() - 1) : given;
    URI address;
    try {
      address = URI.create(base);
      HttpRequest.newBuilder(address);
    } catch (IllegalArgumentException e) {
      throw new IllegalArgumentException(
          "baseUrl (or LOOM_BASE_URL) must be an http(s) URL with a host");
    }
    if (base.contains("@")) {
      throw new IllegalArgumentException(
          "baseUrl (or LOOM_BASE_URL) must be an http(s) URL without user:password@"
              + (address.getRawUserInfo() == null ? "; an @ in its path is written %40" : ""));
    }
    return address;
  }

  /**
   * {@code given} as the token of {@code Authorization}, its ends stripped, or null when it is
   * then empty. The refusal's message is a constant: it holds no part of the token.
   */
  private static String bearerToken(String given) {
    String token = given == null ? "" : given.strip();
    if (!printableAscii(token)) {
      throw new IllegalArgumentException(
          "token (or LOOM_API_KEY) must be printable ASCII: it holds a line break or another"
              + " character a header cannot carry");
    }
    return token.isEmpty() ? null : token;
  }

  /** Save a fact under {@code memoryKey}; a key that holds a row gains a new version. */
  public SetResult set(String memoryKey, Object value) {
    return set(memoryKey, value, Map.of());
  }

  /**
   * {@code memory.set} with more input fields ({@code tags}, {@code memory_type}, {@code
   * user_id}, …), named as docs/reference/operations/memory.md names them.
   */
  public SetResult set(String memoryKey, Object value, Map<String, ?> extra) {
    ObjectNode body = body("memory.set", extra);
    body.put("memory_key", Objects.requireNonNull(memoryKey, "memoryKey"));
    body.set("value", JSON.valueToTree(Objects.requireNonNull(value, "value")));
    return SetResult.of(call("memory.set", body));
  }

  /** Read one memory by its exact key. */
  public GetResult get(String memoryKey) {
    return get(memoryKey, Map.of());
  }

  public GetResult get(String memoryKey, Map<String, ?> extra) {
    ObjectNode body = body("memory.get", extra);
    body.put("memory_key", Objects.requireNonNull(memoryKey, "memoryKey"));
    return GetResult.of(call("memory.get", body));
  }

  /**
   * Read what {@code memoryKey} held at another time: {@code knownAsOf} is the record time (what
   * a read at that instant would have returned), {@code asOf} the world time (what held on that
   * date); either may be null, not both. The answer's {@code raw()} carries the {@code verdict}
   * and the {@code coverage} block. An answer without the block throws {@link LoomException}
   * with code {@link #PAST_TIME_NOT_ANSWERED}: that server served today's state.
   */
  public GetResult get(String memoryKey, Instant knownAsOf, Instant asOf) {
    if (knownAsOf == null && asOf == null) {
      throw new IllegalArgumentException("knownAsOf or asOf is required");
    }
    Map<String, Object> extra = new LinkedHashMap<>();
    if (knownAsOf != null) {
      extra.put("known_as_of", knownAsOf.toString());
    }
    if (asOf != null) {
      extra.put("as_of", asOf.toString());
    }
    return get(memoryKey, extra);
  }

  /**
   * Call any op by name: {@code input} holds the op's input fields, named as its page under
   * docs/reference/operations/ names them, over the bound identity. The answer is the op's JSON
   * object. This is how to reach an op this client has no typed method for.
   *
   * @throws IllegalArgumentException when {@code op} is no op name: two or more parts joined by a
   *     dot, each an ASCII letter followed by ASCII letters, digits and underscores. Nothing is
   *     sent. Its message holds no part of the server's address and repeats {@code op} only when
   *     it is 1 to 64 characters of printable ASCII
   */
  public JsonNode call(String op, Map<String, ?> input) {
    Objects.requireNonNull(op, "op");
    return call(op, body(op, Objects.requireNonNull(input, "input")));
  }

  /**
   * Semantic search over every agent's memories in the namespace, or one agent's when {@code
   * extra} names an {@code agent}; at most {@code topK} hits.
   */
  public SearchResult search(String query, int topK) {
    return search(query, topK, Map.of());
  }

  public SearchResult search(String query, int topK, Map<String, ?> extra) {
    ObjectNode body = body("memory.search", extra);
    body.put("query", Objects.requireNonNull(query, "query"));
    body.put("top_k", topK);
    return SearchResult.of(call("memory.search", body));
  }

  /** Tombstone a memory by key (recoverable from the dashboard for 14 days). */
  public DeleteResult delete(String memoryKey) {
    return delete(memoryKey, Map.of());
  }

  public DeleteResult delete(String memoryKey, Map<String, ?> extra) {
    ObjectNode body = body("memory.delete", extra);
    body.put("memory_key", Objects.requireNonNull(memoryKey, "memoryKey"));
    return DeleteResult.of(call("memory.delete", body));
  }

  /** Log one chat turn; {@code role} is {@code user}, {@code assistant}, {@code system} or {@code tool}. */
  public ConversationAppendResult conversationAppend(String threadId, String role, String content) {
    return conversationAppend(threadId, role, content, Map.of());
  }

  /**
   * {@code conversation.append} with more input fields ({@code msg_id}, {@code metadata}, {@code
   * reasoning}, {@code user_id}, …), named as docs/reference/operations/conversation.md names
   * them. A turn the server did not keep is not an error: check {@link
   * ConversationAppendResult#stored()}, or call {@link ConversationAppendResult#requireStored()}.
   */
  public ConversationAppendResult conversationAppend(
      String threadId, String role, String content, Map<String, ?> extra) {
    ObjectNode body = body("conversation.append", extra);
    body.put("thread_id", Objects.requireNonNull(threadId, "threadId"));
    body.put("role", Objects.requireNonNull(role, "role"));
    body.put("content", Objects.requireNonNull(content, "content"));
    return ConversationAppendResult.of(call("conversation.append", body));
  }

  /** A thread's title, metadata and live message count, without its messages. */
  public ConversationGetResult conversationGet(String threadId) {
    return conversationGet(threadId, Map.of());
  }

  /**
   * A thread with one page of its messages, oldest first: at most {@code limit} (1-1000) after
   * skipping {@code offset}.
   */
  public ConversationGetResult conversationGet(String threadId, int limit, int offset) {
    return conversationGet(
        threadId, Map.of("include_messages", true, "limit", limit, "offset", offset));
  }

  /** {@code conversation.get} with more input fields ({@code include_messages}, {@code order}, …). */
  public ConversationGetResult conversationGet(String threadId, Map<String, ?> extra) {
    ObjectNode body = body("conversation.get", extra);
    body.put("thread_id", Objects.requireNonNull(threadId, "threadId"));
    return ConversationGetResult.of(call("conversation.get", body));
  }

  /** Open a thread; re-creating the same id replaces its title, metadata and run. */
  public ConversationCreateResult conversationCreate(String threadId) {
    return conversationCreate(threadId, Map.of());
  }

  /**
   * {@code conversation.create} with more input fields ({@code title}, {@code metadata}, {@code
   * run_id}, {@code user_id}).
   */
  public ConversationCreateResult conversationCreate(String threadId, Map<String, ?> extra) {
    ObjectNode body = body("conversation.create", extra);
    body.put("thread_id", Objects.requireNonNull(threadId, "threadId"));
    return ConversationCreateResult.of(call("conversation.create", body));
  }

  /**
   * Delete a session for good: every agent's turns, its thread row, their embeddings and the turns
   * kept for memory extraction; memories learned from it stay. An admin of the namespace may delete
   * any session, any other writer only one they wrote all of (403 when they wrote part of it, 404
   * when none). The call sends {@code confirm_thread_id} equal to {@code threadId}.
   */
  public ConversationDeleteResult conversationDelete(String threadId) {
    return conversationDelete(threadId, Map.of());
  }

  public ConversationDeleteResult conversationDelete(String threadId, Map<String, ?> extra) {
    ObjectNode body = body("conversation.delete", extra);
    body.put("thread_id", Objects.requireNonNull(threadId, "threadId"));
    body.put("confirm_thread_id", threadId);
    return ConversationDeleteResult.of(call("conversation.delete", body));
  }

  /**
   * Every agent's threads with a live message in the last {@code windowDays} days (1-365), most
   * recently active first: at most {@code limit} (1-200) after skipping {@code offset}. One
   * agent's threads: {@link #conversationThreads(Map)} with an {@code agent}.
   */
  public ConversationThreadsResult conversationThreads(int windowDays, int limit, int offset) {
    return conversationThreads(Map.of("window_days", windowDays, "limit", limit, "offset", offset));
  }

  /**
   * {@code conversation.threads} with its input fields: every agent's threads unless they name
   * an {@code agent}.
   */
  public ConversationThreadsResult conversationThreads(Map<String, ?> extra) {
    return ConversationThreadsResult.of(
        call("conversation.threads", body("conversation.threads", extra)));
  }

  /** The agent this client writes as. */
  String agent() {
    return agent;
  }

  /**
   * Turn transcript recording on or off for this client's namespace; returns the switch as it now
   * stands. Needs the {@code admin} role. While it is off, {@code conversation.append} answers
   * {@code stored: false}.
   */
  public boolean conversationSetLogging(boolean enabled) {
    ObjectNode body = JSON.createObjectNode();
    body.put("org", org);
    body.put("namespace", namespace);
    body.put("enabled", enabled);
    return call("conversation.set_logging", body).path("enabled").asBoolean(false);
  }

  /**
   * The bound identity and {@code extra}. A read of {@code EVERY_AGENT_OPS} sends {@code "*"} as
   * its agent, the op's own default: the bound agent would narrow it to that agent's rows.
   */
  private ObjectNode body(String op, Map<String, ?> extra) {
    ObjectNode body = JSON.createObjectNode();
    body.put("org", org);
    body.put("namespace", namespace);
    body.put("agent", EVERY_AGENT_OPS.contains(op) ? "*" : agent);
    for (Map.Entry<String, ?> e : extra.entrySet()) {
      body.set(e.getKey(), JSON.valueToTree(e.getValue()));
    }
    return body;
  }

  /**
   * The refusal of an {@code op} that is no op name. It has no cause and repeats the op name only
   * when that is short printable ASCII.
   */
  private static IllegalArgumentException opNameRefused(String op) {
    boolean shown = !op.isEmpty() && op.length() <= MAX_OP_NAME_SHOWN && printableAscii(op);
    return new IllegalArgumentException(
        (shown ? op : "the op name given") + ": not an op name a request can carry");
  }

  private JsonNode call(String op, ObjectNode body) {
    requireAutomaticAllowed();
    if (!OP_NAME.matcher(op).matches()) {
      throw opNameRefused(op);
    }
    String requestId = UUID.randomUUID().toString();
    HttpRequest.Builder req = HttpRequest.newBuilder(URI.create(baseUrl + "/v1/" + op));
    // HTTP/1.1: the default HTTP/2 sends an h2c upgrade on http:// URLs, which
    // uvicorn answers with 400 "Invalid HTTP request received".
    req.version(HttpClient.Version.HTTP_1_1)
        .timeout(timeout)
        .header("Content-Type", "application/json")
        .header("Accept", "application/json")
        .header("User-Agent", USER_AGENT)
        .header("X-Request-Id", requestId);
    if (token != null) {
      req.header("Authorization", "Bearer " + token);
    }
    if (runLabel != null) {
      req.header("X-Loom-Run-Id", runLabel);
    }
    if (declareProtection) {
      req.header("X-Loom-Session-Protection", "v1");
    }
    int status;
    HttpHeaders headers;
    String text;
    JsonNode parsed;
    if (protection == null) {
      HttpResponse<String> res =
          send(op, requestId, req, body, HttpResponse.BodyHandlers.ofString(), null);
      status = res.statusCode();
      headers = res.headers();
      text = res.body();
      parsed = parse(text);
    } else {
      // The handler runs once the status line and headers are read and before the body. The
      // body is read as bytes: a text decoded by the HTTP client no longer shows what arrived.
      AtomicBoolean answered = new AtomicBoolean();
      HttpResponse<byte[]> res =
          send(
              op,
              requestId,
              req,
              body,
              info -> {
                answered.set(true);
                return HttpResponse.BodySubscribers.ofByteArray();
              },
              answered);
      status = res.statusCode();
      headers = res.headers();
      text = null;
      parsed = protection.observe(res.body(), status);
    }
    String echoed = headers.firstValue("X-Request-Id").orElse(requestId);
    if (status / 100 != 2) {
      Double retryAfter = headers.firstValue("Retry-After").map(LoomClient::seconds).orElse(null);
      if (parsed == null && text != null && !text.isEmpty()) {
        String excerpt = text.length() > 200 ? text.substring(0, 200) : text;
        parsed = JSON.createObjectNode().put("detail", excerpt);
      }
      throw LoomException.fromResponse(op, status, parsed, echoed, retryAfter);
    }
    if (parsed == null || !parsed.isObject()) {
      throw new LoomException(
          op, status, "BAD_RESPONSE", op + ": the answer is not a JSON object",
          "internal", false, null, echoed, null, null);
    }
    requireCoverage(op, body, parsed, echoed);
    return parsed;
  }

  /**
   * Sends the request and reads the answer with {@code handler}. {@code answered} is set by the
   * handler of a client with a store once an answer began, and is null without a store. With a
   * store, an answer that began and did not arrive whole, and an answer that is not HTTP, mark
   * the store and are withheld, and an {@link Error} thrown once the answer began marks the store
   * and is thrown again. Every other failure marks nothing. With a store, an I/O failure
   * other than a timeout, or an unchecked exception, before the answer began is a
   * {@link LoomException} that names the failure's class and holds neither its message nor a
   * cause, since the runtime's message can quote what the peer sent; without a store it keeps
   * both.
   *
   * <p>The call's timeout runs from here to the last byte of the answer. The runtime's request
   * timeout ends with the answer's head, so the body is read by a {@link TimedBody} with the
   * time the head left.
   */
  private <T> HttpResponse<T> send(
      String op,
      String requestId,
      HttpRequest.Builder req,
      ObjectNode body,
      HttpResponse.BodyHandler<T> handler,
      AtomicBoolean answered) {
    // Set by the body's read when the call's time is up before the body is whole.
    AtomicBoolean late = new AtomicBoolean();
    try {
      req.POST(HttpRequest.BodyPublishers.ofString(JSON.writeValueAsString(body)));
      HttpRequest request = req.build();
      // The start and the budget are kept apart: their sum overflows for the longest budget.
      // convert saturates for a timeout too long to count (past about 292 years); toNanos() throws.
      long budget = TimeUnit.NANOSECONDS.convert(timeout);
      long start = System.nanoTime();
      return http.send(
          request,
          info -> {
            HttpResponse.BodySubscriber<T> reader = handler.apply(info);
            return new TimedBody<>(reader, budget - (System.nanoTime() - start), late);
          });
    } catch (HttpTimeoutException e) {
      if (began(answered)) {
        throw protection.refused();
      }
      throw noAnswer(op, "TIMEOUT", "timed out after " + timeout, requestId, e);
    } catch (IOException e) {
      // The message of a ProtocolException quotes the peer's first line.
      if (began(answered) || (protection != null && notHttp(e))) {
        throw protection.refused();
      }
      if (late.get()) {
        // The runtime can report a read the timeout cancelled as its own I/O failure.
        throw noAnswer(op, "TIMEOUT", "timed out after " + timeout, requestId, e);
      }
      if (protection != null) {
        throw noAnswerByClass(op, requestId, e);
      }
      throw noAnswer(op, "UNREACHABLE", "no answer: " + e.getMessage(), requestId, e);
    } catch (InterruptedException e) {
      if (began(answered)) {
        // The store is called before the interrupt is set again, so a store that does
        // interruptible I/O is not failed by it. The interrupt is set again whatever the store
        // throws.
        SessionProtectionUnavailableException refused;
        try {
          refused = protection.refused();
        } finally {
          Thread.currentThread().interrupt();
        }
        throw refused;
      }
      Thread.currentThread().interrupt();
      throw noAnswer(op, "INTERRUPTED", "interrupted", requestId, e);
    } catch (RuntimeException e) {
      if (began(answered)) {
        throw protection.refused();
      }
      if (protection != null) {
        throw noAnswerByClass(op, requestId, e);
      }
      throw e;
    } catch (Error e) {
      if (began(answered)) {
        // The answer was not checked: the store is marked before the error goes on.
        protection.refused();
      }
      throw e;
    }
  }

  private static boolean began(AtomicBoolean answered) {
    return answered != null && answered.get();
  }

  /** An answer whose first line is not HTTP: the exception or its cause, by JDK update. */
  private static boolean notHttp(IOException e) {
    return e instanceof ProtocolException || e.getCause() instanceof ProtocolException;
  }

  /**
   * Throws when the request asked the op for another time and the answer has no past-time
   * coverage block, one whose {@code clock} is set: a server that did not read the time field
   * served today's state. Some ops answer a present-time block on every request, so the block
   * alone proves nothing.
   */
  private static void requireCoverage(String op, ObjectNode body, JsonNode answer, String requestId) {
    List<String> sent = new ArrayList<>();
    for (String field : PAST_TIME_OPS.getOrDefault(op, List.of())) {
      if (body.hasNonNull(field)) {
        sent.add(field);
      }
    }
    JsonNode block =
        "knowledge.get".equals(op) ? answer.path("history_coverage") : answer.path("coverage");
    if (sent.isEmpty() || block.hasNonNull("clock")) {
      return;
    }
    String message =
        op + " was sent " + String.join(", ", sent) + " and its answer carries no coverage for"
            + " that time: the server that answered did not read the time field and served"
            + " today's state. Send the request again; during a rolling upgrade an older build"
            + " answers this way.";
    throw new LoomException(
        op, 200, PAST_TIME_NOT_ANSWERED, message, "dependency", true, null, requestId, null, null);
  }

  private static LoomException noAnswer(
      String op, String code, String message, String requestId, Throwable cause) {
    return new LoomException(
        op, 0, code, op + ": " + message, "dependency", true, null, requestId, null, cause);
  }

  /** The no-answer error of a client with a store: the failure's class, not its text or itself. */
  private static LoomException noAnswerByClass(String op, String requestId, Exception failure) {
    String message = "no answer: " + failure.getClass().getSimpleName();
    return noAnswer(op, "UNREACHABLE", message, requestId, null);
  }

  private static JsonNode parse(String text) {
    if (text == null || text.isEmpty()) {
      return null;
    }
    try {
      return JSON.readTree(text);
    } catch (JsonProcessingException e) {
      return null;
    }
  }

  private static Double seconds(String header) {
    try {
      return Double.parseDouble(header.trim());
    } catch (NumberFormatException e) {
      return null; // an HTTP date: left to the caller's backoff
    }
  }

  private static String required(String v, String name) {
    if (v == null || v.isBlank()) {
      throw new IllegalArgumentException(name + " is required");
    }
    return v;
  }

  private static String env(String name) {
    return System.getenv(name);
  }

  /** Builds a {@link LoomClient}. */
  public static final class Builder {
    private String baseUrl;
    private String token;
    private String org;
    private String namespace;
    private String agent;
    private Duration timeout = Duration.ofSeconds(30);
    private HttpClient httpClient;
    private SessionProtectionStore protectionStore;
    private boolean declareProtection;

    private Builder() {}

    /**
     * The server, an http(s) URL with a host, for example {@code http://localhost:7777}; else
     * {@code LOOM_BASE_URL}. A host is an IP address or a name of ASCII letters, digits, hyphens
     * and dots; a name with an underscore or a non-ASCII letter is not read as one. Any other
     * address is refused: {@link #build()} throws {@link IllegalArgumentException}, whose message
     * names the option and holds no part of the address.
     */
    public Builder baseUrl(String baseUrl) {
      this.baseUrl = baseUrl;
      return this;
    }

    /**
     * The bearer token; else {@code LOOM_API_KEY}; none for a single-user local server. Its ends
     * are trimmed with {@link String#strip()}. A token that then holds a character outside
     * printable ASCII, such as a line break inside it, is refused: {@link #build()} throws {@link
     * IllegalArgumentException}, whose message names the option and holds no part of the token.
     */
    public Builder token(String token) {
      this.token = token;
      return this;
    }

    public Builder org(String org) {
      this.org = org;
      return this;
    }

    public Builder namespace(String namespace) {
      this.namespace = namespace;
      return this;
    }

    public Builder agent(String agent) {
      this.agent = agent;
      return this;
    }

    /**
     * How long one call may take, from the request sent to the last byte of the answer (default
     * 30 s). A call past it throws {@link LoomException} with the code {@code TIMEOUT} and its
     * read is cancelled, which closes the connection on the JDK's {@link HttpClient}. With a
     * {@link #sessionProtection} store, a call past it once its answer began is withheld and marks
     * the store. It does not bound the store's own calls.
     */
    public Builder timeout(Duration timeout) {
      this.timeout = Objects.requireNonNull(timeout, "timeout");
      return this;
    }

    /**
     * A preconfigured {@link HttpClient} (proxy, TLS, executor). It keeps its own redirect policy;
     * the client built without one follows no redirect.
     */
    public Builder httpClient(HttpClient httpClient) {
      this.httpClient = httpClient;
      return this;
    }

    /**
     * The application's store for the conversation this client serves. With a store the client
     * checks every answer for the mirrored mark before it returns it, marks the store for a
     * flagged answer and for one it cannot check, and refuses the calls of {@link
     * LoomClient#withAutomaticCapture()} once the store reads anything but clean. A store alone
     * sends no declaration.
     */
    public Builder sessionProtection(SessionProtectionStore store) {
      this.protectionStore = store;
      return this;
    }

    /**
     * Whether every request carries {@code X-Loom-Session-Protection: v1}. The header promises
     * that text of a mirrored source reaches nothing the client sends later on its own, which a
     * store keeps: {@code true} without {@link #sessionProtection} makes {@link #build()} throw.
     */
    public Builder declareSessionProtection(boolean declare) {
      this.declareProtection = declare;
      return this;
    }

    /**
     * @throws IllegalArgumentException when the server is missing or is no http(s) URL with a
     *     host, a part of the identity is missing, or the token, its ends trimmed, holds a
     *     character outside printable ASCII
     * @throws IllegalStateException when the declaration is set and no store was given, or when
     *     a store was given and the Jackson on the class path is older than 2.16
     */
    public LoomClient build() {
      if (declareProtection && protectionStore == null) {
        throw new IllegalStateException("declareSessionProtection needs a sessionProtection store");
      }
      return new LoomClient(this);
    }
  }
}
