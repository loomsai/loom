package com.clickhouse.loom;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.clickhouse.loom.Results.ConversationAppendResult;
import com.clickhouse.loom.Results.ConversationCreateResult;
import com.clickhouse.loom.Results.ConversationDeleteResult;
import com.clickhouse.loom.Results.ConversationGetResult;
import com.clickhouse.loom.Results.ConversationThreadsResult;
import com.clickhouse.loom.Results.DeleteResult;
import com.clickhouse.loom.Results.GetResult;
import com.clickhouse.loom.Results.SearchResult;
import com.clickhouse.loom.Results.SetResult;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.io.OutputStream;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;

/** Against a local fake server: what each call sends, what it reads back, and the errors. */
class LoomClientTest {
  private static final ObjectMapper JSON = new ObjectMapper();

  /** One recorded request. */
  record Seen(String method, String path, Map<String, List<String>> headers, JsonNode body) {
    String header(String name) {
      return headers.entrySet().stream()
          .filter(e -> e.getKey().equalsIgnoreCase(name))
          .map(e -> e.getValue().get(0))
          .findFirst()
          .orElse(null);
    }
  }

  private HttpServer server;
  private final List<Seen> seen = new ArrayList<>();
  private volatile int status = 200;
  private volatile String answer = "{}";
  private volatile Map<String, String> answerHeaders = Map.of();

  @BeforeEach
  void start() throws IOException {
    server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
    server.createContext(
        "/",
        ex -> {
          byte[] in = ex.getRequestBody().readAllBytes();
          seen.add(
              new Seen(
                  ex.getRequestMethod(),
                  ex.getRequestURI().getPath(),
                  Map.copyOf(ex.getRequestHeaders()),
                  JSON.readTree(in)));
          answerHeaders.forEach((k, v) -> ex.getResponseHeaders().add(k, v));
          ex.getResponseHeaders().add("Content-Type", "application/json");
          byte[] out = answer.getBytes(StandardCharsets.UTF_8);
          ex.sendResponseHeaders(status, out.length == 0 ? -1 : out.length);
          try (OutputStream os = ex.getResponseBody()) {
            os.write(out);
          }
        });
    server.start();
  }

  @AfterEach
  void stop() {
    server.stop(0);
  }

  private String url() {
    return "http://127.0.0.1:" + server.getAddress().getPort();
  }

  /** A client with {@code token}, or with none: an empty option never reads LOOM_API_KEY. */
  private LoomClient client(String token) {
    return LoomClient.builder()
        .baseUrl(url() + "/")
        .token(token == null ? "" : token)
        .org("dev")
        .namespace("local")
        .agent("java-test")
        .build();
  }

  private void answer(int status, String body) {
    this.status = status;
    this.answer = body;
  }

  @Test
  void setSendsTheIdentityKeyAndValueAndReadsTheVersion() {
    answer(200, "{\"version\":1731888000000000001,\"memory_id\":\"m-1\",\"content_sha256\":\"ab\","
        + "\"status\":\"active\",\"pinned\":false}");
    SetResult r =
        client("tok").set("seat_pref", Map.of("seat", "aisle"), Map.of("tags", List.of("travel")));

    Seen s = seen.get(0);
    assertEquals("POST", s.method());
    assertEquals("/v1/memory.set", s.path());
    assertEquals("Bearer tok", s.header("Authorization"));
    assertEquals("application/json", s.header("Content-Type"));
    assertEquals(LoomClient.USER_AGENT, s.header("User-Agent"));
    assertTrue(s.header("X-Request-Id").matches("[0-9a-f-]{36}"));
    assertEquals("dev", s.body().get("org").asText());
    assertEquals("local", s.body().get("namespace").asText());
    assertEquals("java-test", s.body().get("agent").asText());
    assertEquals("seat_pref", s.body().get("memory_key").asText());
    assertEquals("aisle", s.body().get("value").get("seat").asText());
    assertEquals("travel", s.body().get("tags").get(0).asText());

    assertEquals(1731888000000000001L, r.version()); // above 2^53, exact as a long
    assertEquals("m-1", r.memoryId());
    assertEquals("active", r.status());
  }

  @Test
  void noTokenSendsNoAuthorizationHeader() {
    answer(200, "{\"found\":false}");
    client(null).get("k");
    assertNull(seen.get(0).header("Authorization"));
    // A token of whitespace alone is no token.
    client(" \n").get("k");
    assertNull(last().header("Authorization"));
    assertEquals(2, seen.size());
  }

  @Test
  void aTokenIsSentWithItsEndsTrimmed() {
    answer(200, "{\"found\":false}");
    client("sk-madeup-key\n").get("k");
    assertEquals("Bearer sk-madeup-key", last().header("Authorization"));
    // A copy carries the built client's token.
    client(" \tsk-madeup-key\r\n").withRun("run-1").get("k");
    assertEquals("Bearer sk-madeup-key", last().header("Authorization"));
    assertEquals(2, seen.size());
  }

  @Test
  void aTokenWithASpaceInsideIsSentAsGiven() {
    answer(200, "{\"found\":false}");
    client("word-a word-b").get("k");
    assertEquals("Bearer word-a word-b", seen.get(0).header("Authorization"));
  }

  @Test
  void aTokenOfEveryPrintableCharacterIsSentAsGiven() {
    answer(200, "{\"found\":false}");
    // U+0021 to U+007E in order, with one space inside: every character the client's rule passes.
    StringBuilder visible = new StringBuilder();
    for (char c = 0x21; c <= 0x7e; c++) {
      visible.append(c);
    }
    String token = visible.substring(0, 47) + " " + visible.substring(47);
    assertEquals(95, token.length());

    client(token).get("k");

    // The JDK's HTTP client sends it whole, as one value.
    assertEquals(List.of("Bearer " + token), authorizationValues(seen.get(0)));
  }

  private static List<String> authorizationValues(Seen request) {
    return request.headers().entrySet().stream()
        .filter(e -> e.getKey().equalsIgnoreCase("Authorization"))
        .flatMap(e -> e.getValue().stream())
        .toList();
  }

  @Test
  void aTokenAHeaderCannotCarryIsRefusedWhenTheClientIsBuilt() {
    List<String> tokens =
        List.of(
            "sk-made\nup-key",
            "sk-made\rup-key",
            "sk-made\0up-key",
            "sk-made\tup-key",
            "sk-made\u0001up-key",
            "sk-made\u007fup-key",
            "sk-made\u00e9up-key",
            "sk-made\u20acup-key",
            "sk-madeup-key\0",
            // A byte order mark, which the trim leaves.
            "\ufeffsk-madeup-key");
    for (String token : tokens) {
      String which = "token " + tokens.indexOf(token);
      IllegalArgumentException e =
          assertThrows(IllegalArgumentException.class, () -> client(token), which);
      assertEquals(
          "token (or LOOM_API_KEY) must be printable ASCII: it holds a line break or another"
              + " character a header cannot carry",
          e.getMessage(),
          which);
      assertNull(e.getCause(), which);
      assertEquals(0, e.getSuppressed().length, which);
      // The printed trace, which lists causes and suppressed exceptions, holds no part of it.
      StringWriter trace = new StringWriter();
      e.printStackTrace(new PrintWriter(trace));
      assertFalse(trace.toString().contains("sk-made"), which);
      assertFalse(trace.toString().contains("up-key"), which);
    }
  }

  @Test
  void getReadsTheValueAsWrittenOrNotFound() {
    answer(200, "{\"found\":true,\"memory_id\":\"m-2\",\"value\":\"Prefers an aisle seat.\","
        + "\"memory_type\":\"semantic\",\"version\":42,\"version_text\":\"42\"}");
    GetResult r = client(null).get("seat_pref");
    assertEquals("/v1/memory.get", seen.get(0).path());
    assertEquals("seat_pref", seen.get(0).body().get("memory_key").asText());
    assertTrue(r.found());
    assertEquals("Prefers an aisle seat.", r.value().asText());
    assertEquals(42L, r.version());

    answer(200, "{\"found\":false,\"value\":null,\"version\":null}");
    GetResult missing = client(null).get("nope");
    assertFalse(missing.found());
    assertNull(missing.version());
  }

  @Test
  void clientRaisesWhenCoverageMissing() {
    // An older build serves today's row and names the field in ignored_args.
    answer(200, "{\"found\":true,\"value\":\"today's text\",\"ignored_args\":[\"known_as_of\"]}");
    Instant at = Instant.parse("2030-01-01T00:00:00Z");
    LoomException e =
        assertThrows(LoomException.class, () -> client(null).get("seat_pref", at, null));
    assertEquals(LoomClient.PAST_TIME_NOT_ANSWERED, e.code());
    assertEquals("dependency", e.category());
    assertTrue(e.retryable());
    assertTrue(e.getMessage().contains("known_as_of"));
    assertEquals("2030-01-01T00:00:00Z", seen.get(0).body().get("known_as_of").asText());
    assertFalse(seen.get(0).body().has("as_of"));

    answer(200, "{\"found\":false,\"verdict\":\"no_recorded_assertion\","
        + "\"coverage\":{\"clock\":\"record\",\"complete\":true}}");
    GetResult r = client(null).get("seat_pref", null, at);
    assertFalse(r.found());
    assertEquals("no_recorded_assertion", r.raw().get("verdict").asText());
    assertEquals("2030-01-01T00:00:00Z", seen.get(1).body().get("as_of").asText());
  }

  @Test
  void aPresentTimeBlockDoesNotAnswerATimeField() {
    // search.query answers a coverage block on every request; with no clock it is today's.
    answer(200, "{\"results\":[],\"coverage\":{\"complete\":true,\"summary\":\"x\"}}");
    LoomException e =
        assertThrows(
            LoomException.class,
            () ->
                client(null)
                    .call("search.query", Map.of("query", "q", "as_of", "2030-01-01T00:00:00Z")));
    assertEquals(LoomClient.PAST_TIME_NOT_ANSWERED, e.code());
  }

  @Test
  void opWithoutCoverageDoesNotRaise() {
    answer(200, "{\"found\":true}");
    assertTrue(client(null).get("seat_pref").found());
    // An op whose answer has no coverage block keeps its as_of, through the generic call.
    answer(200, "{\"results\":[]}");
    JsonNode listed =
        client(null)
            .call("memory.search_trace", Map.of("query", "q", "as_of", "2030-01-01T00:00:00Z"));
    assertEquals(0, listed.get("results").size());
    assertEquals("/v1/memory.search_trace", seen.get(1).path());
    assertEquals("dev", seen.get(1).body().get("org").asText());
  }

  @Test
  void searchSendsQueryAndTopKAndReadsHitsInOrder() {
    answer(200, "{\"results\":[{\"memory_key\":\"a\",\"memory_type\":\"semantic\","
        + "\"content_excerpt\":\"aisle\",\"similarity\":0.91,\"rank_score\":0.8},"
        + "{\"memory_key\":\"b\",\"memory_type\":\"preference\",\"content_excerpt\":\"window\","
        + "\"similarity\":0.5,\"rank_score\":0.4}]}");
    SearchResult r = client(null).search("which seat?", 5);
    JsonNode body = seen.get(0).body();
    assertEquals("/v1/memory.search", seen.get(0).path());
    assertEquals("which seat?", body.get("query").asText());
    assertEquals(5, body.get("top_k").asInt());
    assertEquals(List.of("a", "b"), r.hits().stream().map(Results.SearchHit::memoryKey).toList());
    assertEquals(0.91, r.hits().get(0).similarity(), 1e-9);
  }

  @Test
  void deleteSendsTheKeyAndReadsTheTombstone() {
    answer(200, "{\"tombstoned\":true,\"found\":true,\"version\":7}");
    DeleteResult r = client(null).delete("seat_pref");
    assertEquals("/v1/memory.delete", seen.get(0).path());
    assertEquals("seat_pref", seen.get(0).body().get("memory_key").asText());
    assertTrue(r.tombstoned());
    assertEquals(7L, r.version());
  }

  @ParameterizedTest(name = "{0} {1}")
  @CsvSource({
    "422, VALIDATION_ERROR, input, false",
    "403, NAMESPACE_NOT_ACCESSIBLE, auth, false",
    "429, RATE_LIMITED, capacity, true",
    "503, BACKEND_UNAVAILABLE, dependency, true",
    "503, SCHEMA_PENDING, configuration, false",
    "500, INTERNAL_ERROR, internal, false",
  })
  void anErrorCarriesTheEnvelopesCodeCategoryAndRetryable(
      int status, String code, String category, boolean retryable) {
    answer(status, "{\"detail\":{\"code\":\"" + code + "\",\"message\":\"m\",\"category\":\""
        + category + "\",\"retryable\":" + retryable + ",\"retry_after_s\":2}}");
    answerHeaders = Map.of("X-Request-Id", "req-1");
    LoomException e = assertThrows(LoomException.class, () -> client(null).get("k"));
    assertEquals(status, e.status());
    assertEquals(code, e.code());
    assertEquals(category, e.category());
    assertEquals(retryable, e.retryable());
    assertEquals(2.0, e.retryAfterSeconds());
    assertEquals("req-1", e.requestId());
    assertEquals("memory.get", e.op());
    assertEquals("m", e.getMessage());
  }

  @Test
  void requestsAreHttp11WithoutAnH2cUpgrade() {
    // uvicorn rejects an "Upgrade: h2c" request with 400; the default HTTP/2 client sends one.
    answer(200, "{\"deleted\":true}");
    client(null).delete("k");
    assertNull(seen.get(0).header("Upgrade"));
    assertNull(seen.get(0).header("HTTP2-Settings"));
  }

  @Test
  void notFoundIsMatchedByCode() {
    answer(404, "{\"detail\":{\"code\":\"NOT_FOUND\",\"message\":\"no such key\","
        + "\"category\":\"input\",\"retryable\":false}}");
    LoomException e = assertThrows(LoomException.class, () -> client(null).delete("k"));
    assertEquals("NOT_FOUND", e.code());
    assertFalse(e.retryable());
  }

  @ParameterizedTest(name = "HTTP {0} without an envelope is {1}")
  @CsvSource({
    "400, input, false",
    "401, auth, false",
    "408, capacity, true",
    "429, capacity, true",
    "502, dependency, true",
    "500, internal, false",
  })
  void aBodyWithoutAnEnvelopeIsClassedByStatus(int status, String category, boolean retryable) {
    answer(status, "<html>proxy error</html>");
    answerHeaders = Map.of("Retry-After", "30");
    LoomException e = assertThrows(LoomException.class, () -> client(null).set("k", "v"));
    assertEquals("", e.code());
    assertEquals(category, e.category());
    assertEquals(retryable, e.retryable());
    assertEquals(30.0, e.retryAfterSeconds());
    assertEquals("<html>proxy error</html>", e.getMessage());
  }

  @Test
  void anUnreachableServerIsARetryableDependencyError() throws Exception {
    String dead = url();
    server.stop(0);
    LoomClient c =
        LoomClient.builder().baseUrl(dead).token("").org("dev").namespace("local").agent("a")
            .timeout(Duration.ofSeconds(2)).build();
    LoomException e = assertThrows(LoomException.class, () -> c.get("k"));
    assertEquals(0, e.status());
    assertEquals("dependency", e.category());
    assertTrue(e.retryable());
    server = HttpServer.create(); // so stop() in @AfterEach has a server
  }

  @Test
  void conversationAppendSendsTheTurnAndReadsTheAnswer() {
    answer(200, "{\"msg_id\":\"c1:ab:0\",\"ts\":\"2026-01-01T00:00:00.123456\",\"stored\":true,"
        + "\"reason\":\"\"}");
    ConversationAppendResult r =
        client(null).conversationAppend(
            "c1", "user", "hello", Map.of("msg_id", "c1:ab:0", "metadata", Map.of("k", 1)));
    JsonNode body = seen.get(0).body();
    assertEquals("/v1/conversation.append", seen.get(0).path());
    assertEquals("java-test", body.get("agent").asText());
    assertEquals("c1", body.get("thread_id").asText());
    assertEquals("user", body.get("role").asText());
    assertEquals("hello", body.get("content").asText());
    assertEquals("c1:ab:0", body.get("msg_id").asText());
    assertEquals(1, body.get("metadata").get("k").asInt());
    assertTrue(r.stored());
    assertEquals("c1:ab:0", r.msgId());
    assertEquals("", r.reason());
    assertEquals(r, r.requireStored());
  }

  @Test
  void aDuplicateAppendIsStored() {
    answer(200, "{\"msg_id\":\"m\",\"ts\":\"t\",\"stored\":true,\"reason\":\"duplicate\"}");
    ConversationAppendResult r = client(null).conversationAppend("c1", "assistant", "hi");
    assertEquals("duplicate", r.reason());
    assertEquals(r, r.requireStored());
  }

  @Test
  void anAppendThatWasNotStoredThrowsOnlyWhenRequired() {
    answer(200, "{\"msg_id\":\"m\",\"ts\":\"t\",\"stored\":false,\"reason\":\"logging_disabled\"}");
    ConversationAppendResult r = client(null).conversationAppend("c1", "user", "hi");
    assertFalse(r.stored());
    LoomException e = assertThrows(LoomException.class, r::requireStored);
    assertEquals("LOGGING_DISABLED", e.code());
    assertEquals("configuration", e.category());
    assertFalse(e.retryable());
    assertEquals("conversation.append", e.op());
    assertTrue(e.getMessage().contains("conversation.set_logging"), e.getMessage());

    answer(200, "{\"msg_id\":\"m\",\"ts\":\"t\",\"stored\":false,\"reason\":\"deleted\"}");
    LoomException deleted =
        assertThrows(
            LoomException.class,
            () -> client(null).conversationAppend("c1", "user", "hi").requireStored());
    assertEquals("DELETED", deleted.code());
  }

  @Test
  void conversationGetPagesMessagesAndReadsTheThread() {
    answer(200, "{\"found\":true,\"thread_id\":\"c1\",\"title\":\"Order\",\"metadata\":"
        + "{\"loom_window_start\":2},\"run_id\":\"-\",\"user_id\":\"u-1\",\"agent\":\"java-test\","
        + "\"msg_count\":5,\"messages\":[{\"msg_id\":\"c1:ab:2\",\"agent\":\"java-test\","
        + "\"role\":\"tool\",\"content\":\"42\",\"reasoning\":\"\",\"user_id\":\"u-1\","
        + "\"run_id\":\"-\",\"metadata\":{\"tool\":\"lookup\"},\"tokens\":3,"
        + "\"ts\":\"2026-01-01T00:00:00.123000\"}],\"next_cursor\":\"abc\"}");
    ConversationGetResult r = client(null).conversationGet("c1", 50, 2);
    JsonNode body = seen.get(0).body();
    assertEquals("/v1/conversation.get", seen.get(0).path());
    assertEquals("c1", body.get("thread_id").asText());
    assertTrue(body.get("include_messages").asBoolean());
    assertEquals(50, body.get("limit").asInt());
    assertEquals(2, body.get("offset").asInt());

    assertTrue(r.found());
    assertEquals("Order", r.title());
    assertEquals(2, r.metadata().get("loom_window_start").asInt());
    assertEquals("u-1", r.userId());
    assertEquals(5, r.msgCount());
    assertEquals("abc", r.nextCursor());
    Results.ConversationMessage m = r.messages().get(0);
    assertEquals("c1:ab:2", m.msgId());
    assertEquals("tool", m.role());
    assertEquals("42", m.content());
    assertEquals("lookup", m.metadata().get("tool").asText());
    assertEquals(3, m.tokens());
  }

  @Test
  void conversationGetWithoutMessagesAndForAMissingThread() {
    answer(200, "{\"found\":false,\"thread_id\":\"c9\",\"title\":\"\",\"metadata\":{},"
        + "\"run_id\":\"-\",\"user_id\":\"-\",\"agent\":\"\",\"msg_count\":0,\"messages\":[],"
        + "\"next_cursor\":null}");
    ConversationGetResult r = client(null).conversationGet("c9");
    assertTrue(seen.get(0).body().path("include_messages").isMissingNode());
    assertFalse(r.found());
    assertEquals(List.of(), r.messages());
    assertNull(r.nextCursor());
  }

  @Test
  void conversationCreateSendsTitleAndMetadata() {
    answer(200, "{\"thread_id\":\"c1\",\"created_at\":\"2026-01-01T00:00:00\"}");
    ConversationCreateResult r =
        client(null).conversationCreate(
            "c1", Map.of("title", "Order", "metadata", Map.of("loom_window_start", 3)));
    JsonNode body = seen.get(0).body();
    assertEquals("/v1/conversation.create", seen.get(0).path());
    assertEquals("Order", body.get("title").asText());
    assertEquals(3, body.get("metadata").get("loom_window_start").asInt());
    assertEquals("c1", r.threadId());
  }

  @Test
  void conversationDeleteConfirmsTheThreadId() {
    answer(200, "{\"thread_id\":\"c1\",\"erasure_id\":\"e1\",\"status\":\"completed\","
        + "\"deleted_at\":\"2026-01-01T00:00:00\","
        + "\"rows_affected\":{\"conversations.tombstone\":4,\"raw_evidence.delete\":1},\"total\":5}");
    ConversationDeleteResult r = client(null).conversationDelete("c1");
    JsonNode body = seen.get(0).body();
    assertEquals("/v1/conversation.delete", seen.get(0).path());
    assertEquals("c1", body.get("thread_id").asText());
    assertEquals("c1", body.get("confirm_thread_id").asText());
    assertEquals(5, r.total());
    assertEquals("e1", r.erasureId());
    assertEquals("completed", r.status());
    assertEquals("2026-01-01T00:00:00", r.deletedAt());
    assertEquals(4, r.raw().get("rows_affected").get("conversations.tombstone").asInt());
  }

  @Test
  void conversationDeleteOfAPartWrittenSessionIsA403() {
    answer(403, "{\"detail\":{\"code\":\"FORBIDDEN\",\"message\":\"part of session c1\"}}");
    LoomException e = assertThrows(LoomException.class, () -> client("w").conversationDelete("c1"));
    assertEquals(403, e.status());
    assertEquals("auth", e.category());
    assertEquals("conversation.delete", e.op());
  }

  @Test
  void conversationThreadsSendsThePageAndReadsTheThreads() {
    answer(200, "{\"threads\":[{\"thread_id\":\"c2\",\"agent\":\"java-test\",\"msg_count\":4,"
        + "\"first_seen\":\"2026-01-01T00:00:00\",\"last_seen\":\"2026-01-02T00:00:00\","
        + "\"last_role\":\"user\",\"last_content_excerpt\":\"hi\",\"title\":\"\"}]}");
    ConversationThreadsResult r = client(null).conversationThreads(365, 200, 400);
    JsonNode body = seen.get(0).body();
    assertEquals("/v1/conversation.threads", seen.get(0).path());
    assertEquals(365, body.get("window_days").asInt());
    assertEquals(200, body.get("limit").asInt());
    assertEquals(400, body.get("offset").asInt());
    assertEquals("c2", r.threads().get(0).threadId());
    assertEquals(4, r.threads().get(0).msgCount());
    // Both forms list every agent's threads unless the call names an agent.
    assertEquals("*", body.get("agent").asText());
    client(null).conversationThreads(Map.of("limit", 5));
    assertEquals("*", last().body().get("agent").asText());
    client(null).conversationThreads(Map.of("limit", 5, "agent", "planner"));
    assertEquals("planner", last().body().get("agent").asText());
  }

  @Test
  void everyAgentReadsSendEveryAgentUnlessTheCallNamesOne() {
    answer(200, "{\"results\":[]}");
    client(null).search("which seat?", 5);
    assertEquals("*", last().body().get("agent").asText());
    client(null).search("which seat?", 5, Map.of("agent", "planner"));
    assertEquals("planner", last().body().get("agent").asText());
    client(null).call("procedure.list", Map.of());
    assertEquals("*", last().body().get("agent").asText());
    // A read of the caller's own rows keeps the bound agent.
    client(null).call("memory.list", Map.of());
    assertEquals("java-test", last().body().get("agent").asText());
  }

  @Test
  void conversationSetLoggingSendsTheSwitchWithoutAnAgent() {
    answer(200, "{\"namespace\":\"local\",\"enabled\":true}");
    assertTrue(client(null).conversationSetLogging(true));
    JsonNode body = seen.get(0).body();
    assertEquals("/v1/conversation.set_logging", seen.get(0).path());
    assertTrue(body.get("enabled").asBoolean());
    assertEquals("local", body.get("namespace").asText());
    assertTrue(body.path("agent").isMissingNode());
  }

  @Test
  void theIdentityAndBaseUrlAreRequired() {
    assertThrows(
        IllegalArgumentException.class,
        () -> LoomClient.builder().baseUrl(url()).token("").namespace("n").agent("a").build());
    assertThrows(
        IllegalArgumentException.class,
        () ->
            LoomClient.builder()
                .baseUrl(url())
                .token("")
                .org("o")
                .namespace("n")
                .agent(" ")
                .build());
  }

  private static final String ADDRESS_REFUSED =
      "baseUrl (or LOOM_BASE_URL) must be an http(s) URL with a host";

  /** What follows the op name, or the words that stand for it, in the op-name refusal. */
  private static final String OP_REFUSED = ": not an op name a request can carry";

  private static final String USER_INFORMATION_REFUSED =
      "baseUrl (or LOOM_BASE_URL) must be an http(s) URL without user:password@";

  private static final String AT_IN_PATH_REFUSED =
      USER_INFORMATION_REFUSED + "; an @ in its path is written %40";

  private static final String REDIRECT_SENTENCE =
      "the server answered a redirect, which the client does not follow: set baseUrl to the"
          + " address it redirects to";

  /** The fake server's address with made-up user information. */
  private String urlWithUser() {
    return "http://ci:made-up@127.0.0.1:" + server.getAddress().getPort();
  }

  /** The fake server's address with a made-up path, query and fragment. */
  private String urlWithQueryAndFragment() {
    return url() + "/base?key=word#frag";
  }

  /** A builder on {@code address} with no token: an empty option never reads LOOM_API_KEY. */
  private static LoomClient.Builder onAddress(String address) {
    return LoomClient.builder()
        .baseUrl(address)
        .token("")
        .org("dev")
        .namespace("local")
        .agent("java-test");
  }

  /** {@code text} holds no user information, query or fragment of the made-up addresses. */
  private static void assertNoUserInformationQueryOrFragment(String text, String which) {
    for (String part : List.of("ci:", "made-up", "key=word", "#frag")) {
      assertFalse(text.contains(part), which);
    }
  }

  /** The message, the string form and the printed trace, which lists causes and suppressed. */
  private static void assertShowsNoUserInformationQueryOrFragment(Throwable thrown, String which) {
    StringWriter trace = new StringWriter();
    thrown.printStackTrace(new PrintWriter(trace));
    assertNoUserInformationQueryOrFragment(String.valueOf(thrown.getMessage()), which);
    assertNoUserInformationQueryOrFragment(thrown.toString(), which);
    assertNoUserInformationQueryOrFragment(trace.toString(), which);
  }

  /** {@code e} is the client's own refusal: its text, no cause and no suppressed exception. */
  private static void assertRefusedWith(String message, IllegalArgumentException e, String which) {
    assertEquals(message, e.getMessage(), which);
    assertNull(e.getCause(), which);
    assertEquals(0, e.getSuppressed().length, which);
    assertShowsNoUserInformationQueryOrFragment(e, which);
  }

  @Test
  void anAddressThatIsNoHttpUrlWithAHostIsRefusedWhenTheClientIsBuilt() {
    List<String> addresses =
        List.of(
            "https://ci:made-up^@loom.example/base?key=word#frag",
            "https://ci:made-up@loom.example/a b?key=word#frag",
            "https://ci:made-up@loom.example/base%?key=word#frag",
            "https://ci:made-up@loom.example/base?key=word#frag\n",
            "http://ci:made-up@loom_server:7777/base?key=word#frag",
            "http://ci:made-up@l\u00f6\u00f6m.example/base?key=word#frag",
            "http://ci:made-up@loom.example:port",
            "ci:made-up@loom.example",
            "ftp://ci:made-up@loom.example/base",
            "http://ci%40127.0.0.1:7777",
            "loom.example/base?key=word#frag",
            "localhost:7777",
            "http://",
            "https://");
    for (String address : addresses) {
      String which = "address " + addresses.indexOf(address);
      IllegalArgumentException e =
          assertThrows(IllegalArgumentException.class, () -> onAddress(address).build(), which);
      assertRefusedWith(ADDRESS_REFUSED, e, which);
    }
    // The address is checked before the token and the identity.
    LoomClient.Builder allRefused =
        LoomClient.builder()
            .baseUrl("ftp://ci:made-up@loom.example/base")
            .token("sk-made\nup-key")
            .namespace("local")
            .agent("java-test");
    assertRefusedWith(
        ADDRESS_REFUSED,
        assertThrows(IllegalArgumentException.class, allRefused::build),
        "the address before the token and the identity");
  }

  @Test
  void anOpNameARequestCannotCarryIsRefusedAndNothingIsSent() {
    RecordingStore store = new RecordingStore();
    List<LoomClient> clients =
        List.of(
            onAddress(url()).build(),
            onAddress(url() + "/base?key=word").build(),
            onAddress(url() + "/base#frag").build(),
            onAddress(urlWithQueryAndFragment()).sessionProtection(store).build());
    for (LoomClient client : clients) {
      for (String op : List.of("memory get", "memory.get%")) {
        String which = "client " + clients.indexOf(client) + ", op " + op;
        IllegalArgumentException e =
            assertThrows(IllegalArgumentException.class, () -> client.call(op, Map.of()), which);
        assertRefusedWith(op + OP_REFUSED, e, which);
      }
    }
    assertEquals(List.of(), seen);
    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
    // An automatic client with no store is refused before its op name is read.
    assertThrows(
        SessionProtectionUnavailableException.class,
        () -> clients.get(0).withAutomaticCapture().call("memory get", Map.of()));
  }

  /** What is wrong with {@code thrown} as the op-name refusal {@code text}, or null. */
  private static String wrongRefusal(RuntimeException thrown, String text) {
    if (thrown.getClass() != IllegalArgumentException.class) {
      return "threw " + thrown.getClass().getSimpleName();
    }
    if (!text.equals(thrown.getMessage())) {
      return "said another text";
    }
    if (thrown.getCause() != null || thrown.getSuppressed().length != 0) {
      return "has a cause";
    }
    return null;
  }

  /**
   * The shared op name vectors, the file the other clients read: a name the table marks as sent
   * is posted to /v1/&lt;op&gt;, and any other name is refused with the vector's text before a
   * request is built. A failure names the vector, never its op.
   */
  @Test
  void aCallByNameGivesEachSharedOpNameVectorItsOutcome() throws IOException {
    Path file =
        Path.of(System.getProperty("basedir", ".")).resolve("../testdata/op_name_vectors.json");
    JsonNode vectors = JSON.readTree(file.toFile()).get("vectors");
    RecordingStore store = new RecordingStore();
    LoomClient client = onAddress(url()).sessionProtection(store).build();
    List<String> failures = new ArrayList<>();
    int refused = 0;
    for (JsonNode vector : vectors) {
      String op = vector.get("op").asText();
      boolean sent = vector.get("sent").asBoolean();
      refused += sent ? 0 : 1;
      int before = seen.size();
      String wrong;
      try {
        client.call(op, Map.of());
        boolean posted =
            seen.size() == before + 1
                && "POST".equals(seen.get(before).method())
                && ("/v1/" + op).equals(seen.get(before).path());
        wrong = !sent ? "was sent" : posted ? null : "went elsewhere";
      } catch (RuntimeException e) {
        wrong = sent ? "was refused" : wrongRefusal(e, vector.get("text").asText());
        if (wrong == null && seen.size() != before) {
          wrong = "was requested";
        }
      }
      if (wrong != null) {
        failures.add(vector.get("name").asText() + ": " + wrong);
      }
    }
    assertEquals(List.of(), failures);
    // A table without rows of both outcomes would pass the loop.
    assertTrue(refused > 0 && seen.size() > 0);
    assertEquals(vectors.size() - refused, seen.size());
    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
  }

  @Test
  void aRefusedOpNameThatIsLongOrHoldsACharacterOutsidePrintableAsciiIsNotRepeated() {
    RecordingStore store = new RecordingStore();
    List<LoomClient> clients =
        List.of(
            onAddress(urlWithQueryAndFragment()).build(),
            onAddress(urlWithQueryAndFragment()).sessionProtection(store).build());
    // 64 characters, the longest op name a refusal repeats.
    String longest = "memory get " + "x".repeat(53);
    List<String> ops = List.of("memory.get\nsecond line", "memory.get\033[0m", longest + "x");
    for (LoomClient client : clients) {
      String named = "client " + clients.indexOf(client);
      assertRefusedWith(
          longest + OP_REFUSED,
          assertThrows(IllegalArgumentException.class, () -> client.call(longest, Map.of()), named),
          named);
      for (String op : ops) {
        String which = named + ", op " + ops.indexOf(op);
        IllegalArgumentException e =
            assertThrows(IllegalArgumentException.class, () -> client.call(op, Map.of()), which);
        assertRefusedWith("the op name given" + OP_REFUSED, e, which);
        for (String part : List.of("memory", "second line", "\n", "\033", "xx")) {
          assertFalse(e.getMessage().contains(part), which);
        }
      }
    }
    assertEquals(List.of(), seen);
    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
  }

  @Test
  void anOpNameOfManyPartsIsRefusedAsAnyOther() {
    String op = "a" + ".a".repeat(100_000) + "-";
    IllegalArgumentException e =
        assertThrows(
            IllegalArgumentException.class,
            () -> onAddress(urlWithQueryAndFragment()).build().call(op, Map.of()));
    assertRefusedWith("the op name given" + OP_REFUSED, e, "many parts");
    assertEquals(List.of(), seen);
  }

  @Test
  void anAddressThatHoldsAnAtIsRefusedWhenTheClientIsBuiltAndNothingIsSent() {
    answer(200, "{\"found\":false}");
    Map<String, String> refusals = new LinkedHashMap<>();
    for (String address :
        List.of(
            urlWithUser(),
            urlWithUser() + "/",
            "https://made-up@loom.example/base",
            "http://@loom.example",
            "http://:@loom.example",
            "HTTPS://ci:made-up@loom.example/base?key=word#frag",
            "https://ci:made-up@loom.example/base/ci@made-up")) {
      refusals.put(address, USER_INFORMATION_REFUSED);
    }
    refusals.put("https://loom.example/base/ci@made-up", AT_IN_PATH_REFUSED);
    refusals.put("https://loom.example/base?key=ci@made-up", AT_IN_PATH_REFUSED);
    refusals.put(url() + "/base#ci@made-up", AT_IN_PATH_REFUSED);
    int row = 0;
    for (Map.Entry<String, String> refusal : refusals.entrySet()) {
      String which = "address " + row++;
      for (String token : List.of("", "tok")) {
        IllegalArgumentException e =
            assertThrows(
                IllegalArgumentException.class,
                () -> onAddress(refusal.getKey()).token(token).build(),
                which);
        assertRefusedWith(refusal.getValue(), e, which);
        for (String part : List.of("loom.example", "127.0.0.1", "/base")) {
          assertFalse(e.getMessage().contains(part), which);
        }
      }
    }
    assertEquals(List.of(), seen);
    // The address alone is sent to, with the same request line and no Authorization.
    assertFalse(onAddress(url()).build().get("k").found());
    assertEquals(1, seen.size());
    assertEquals("POST", seen.get(0).method());
    assertEquals("/v1/memory.get", seen.get(0).path());
    assertNull(seen.get(0).header("Authorization"));
  }

  @Test
  void aPathThatWritesAnAtAsPercent40IsSentTo() {
    answer(200, "{\"found\":false}");
    assertFalse(onAddress(url() + "/%40team").build().get("k").found());
    assertEquals(1, seen.size());
    assertEquals("/@team/v1/memory.get", seen.get(0).path());
  }

  @ParameterizedTest
  @CsvSource({"301", "302", "303", "307", "308"})
  void aRedirectIsNamedInAFixedSentenceAndSentOnce(int redirect) {
    answerHeaders = Map.of("Location", "https://other.example/x", "Retry-After", "7");
    RecordingStore store = new RecordingStore();
    List<String> bodies =
        List.of(
            "moved to https://other.example/x",
            "{\"detail\":{\"code\":\"RATE_LIMITED\",\"message\":\"word-a\",\"category\":\"capacity\","
                + "\"retryable\":true,\"retry_after_s\":9,\"current_sha256\":\"key-1\"}}",
            "{\"detail\":\"word-a\"}",
            "");
    for (String body : bodies) {
      String which = "body " + bodies.indexOf(body);
      answer(redirect, body);
      LoomException e =
          assertThrows(LoomException.class, () -> client("tok").set("k", "word-b"), which);
      assertEquals(REDIRECT_SENTENCE, e.getMessage(), which);
      assertEquals("memory.set", e.op(), which);
      assertEquals(redirect, e.status(), which);
      assertEquals("", e.code(), which);
      assertEquals("input", e.category(), which);
      assertFalse(e.retryable(), which);
      assertEquals(7.0, e.retryAfterSeconds(), which);
      assertTrue(e.detail().isEmpty(), which);
      assertNull(e.getCause(), which);
      StringWriter trace = new StringWriter();
      e.printStackTrace(new PrintWriter(trace));
      for (String part : List.of("word-a", "moved", "other.example", "RATE_LIMITED", "key-1")) {
        assertFalse(trace.toString().contains(part), which);
      }
    }
    assertEquals(bodies.size(), seen.size());
    // With a store, a redirect whose body is a JSON object is observed and then named the same.
    answer(redirect, "{\"detail\":{\"code\":\"RATE_LIMITED\",\"message\":\"word-a\"}}");
    LoomClient stored = onAddress(url()).sessionProtection(store).build();
    LoomException e = assertThrows(LoomException.class, () -> stored.set("k", "word-b"));
    assertEquals(REDIRECT_SENTENCE, e.getMessage());
    assertEquals("", e.code());
    assertEquals(0, store.marks.get());
  }

  @Test
  void anAnswerThatIsNoRedirectKeepsItsBody() {
    for (int other : List.of(300, 400)) {
      answer(other, "{\"detail\":{\"code\":\"VALIDATION\",\"message\":\"word-a\"}}");
      LoomException e = assertThrows(LoomException.class, () -> client(null).get("k"));
      assertEquals("VALIDATION", e.code());
      assertEquals("word-a", e.getMessage());
    }
  }

  @Test
  void aClientOnAnAddressWithAnUpperCaseSchemeSendsItsCalls() {
    answer(200, "{\"found\":false}");
    String address = "HTTP://127.0.0.1:" + server.getAddress().getPort();
    assertFalse(onAddress(address).build().get("k").found());
    assertEquals(1, seen.size());
    assertEquals("POST", seen.get(0).method());
    assertEquals("/v1/memory.get", seen.get(0).path());
  }

  @Test
  void aClientOnAnAddressWithAnIpv6LiteralIsBuilt() {
    assertNotNull(onAddress("http://[::1]:1").build());
  }

  @Test
  void theErrorOfARefusedConnectionHoldsNoQueryOrFragmentOfTheAddress() throws Exception {
    List<String> dead = List.of(url() + "/base?key=word", urlWithQueryAndFragment());
    server.stop(0);
    for (String address : dead) {
      String which = "address " + dead.indexOf(address);
      LoomClient c = onAddress(address).timeout(Duration.ofSeconds(2)).build();
      LoomException e = assertThrows(LoomException.class, () -> c.get("k"), which);
      assertEquals("UNREACHABLE", e.code(), which);
      assertShowsNoUserInformationQueryOrFragment(e, which);
    }
    server = HttpServer.create(); // so stop() in @AfterEach has a server
  }

  @Test
  void theStringFormOfAClientAndOfItsBuilderHoldsNoUserInformationQueryOrFragmentOfTheAddress() {
    LoomClient.Builder builder = onAddress(urlWithUser() + "/base?key=word#frag");
    assertNoUserInformationQueryOrFragment(String.valueOf(builder), "the builder");
    LoomClient client = onAddress(urlWithQueryAndFragment()).build();
    assertNoUserInformationQueryOrFragment(String.valueOf(client), "the client");
  }

  private static final String RUN_HEADER = "X-Loom-Run-Id";

  private Seen last() {
    return seen.get(seen.size() - 1);
  }

  @Test
  void withRunSendsTheRunHeader() {
    answer(200, "{\"results\":[]}");
    Map<String, String> labels =
        Map.of(" run-1 ", "run-1", "\trun-1\r\n", "run-1", "run 1 ~ {a=b}", "run 1 ~ {a=b}");
    labels.forEach(
        (id, label) -> {
          client(null).withRun(id).search("which seat?", 5);
          assertEquals(label, last().header(RUN_HEADER), "id <" + id + ">");
          // The label is a header only: a body run_id would filter the search.
          assertTrue(last().body().path("run_id").isMissingNode());
          assertEquals("which seat?", last().body().get("query").asText());
        });
    assertEquals(labels.size(), seen.size());
  }

  @Test
  void withRunLeavesTheParentUnlabelled() {
    answer(200, "{\"found\":false}");
    LoomClient parent = client("tok");
    LoomClient bound = parent.withRun("run-1");

    bound.get("k");
    assertEquals("run-1", last().header(RUN_HEADER));
    // The bound client keeps the parent's server, token and identity.
    assertEquals("Bearer tok", last().header("Authorization"));
    assertEquals("java-test", last().body().get("agent").asText());

    parent.get("k");
    assertNull(last().header(RUN_HEADER));
    assertEquals(2, seen.size());
  }

  @Test
  void anUnsendableRunIdSendsNoHeader() {
    answer(200, "{\"found\":false}");
    List<String> ids = new ArrayList<>(List.of("", "   ", "rün", "a\nb", "a\tb", "a\u007fb"));
    ids.add(null);
    for (String id : ids) {
      // From a labelled client: the id given replaces its label.
      GetResult r = client(null).withRun("run-1").withRun(id).get("k");
      assertFalse(r.found());
      assertNull(last().header(RUN_HEADER), "id <" + id + ">");
    }
    assertEquals(ids.size(), seen.size());
  }
}
