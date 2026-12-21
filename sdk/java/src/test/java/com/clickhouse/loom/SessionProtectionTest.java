package com.clickhouse.loom;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTimeoutPreemptively;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.clickhouse.loom.Results.GetResult;
import com.clickhouse.loom.SessionProtectionStore.State;
import com.sun.net.httpserver.HttpServer;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.Authenticator;
import java.net.CookieHandler;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ProtocolException;
import java.net.ProxySelector;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.http.HttpClient;
import java.net.http.HttpHeaders;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.net.http.HttpTimeoutException;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Optional;
import java.util.Queue;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executor;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Flow;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Stream;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLParameters;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.function.Executable;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import org.junit.jupiter.params.provider.ValueSource;

/**
 * Against a local server: the declaration, what marks the store, which answers are withheld,
 * which sends are refused and what a call's timeout ends.
 */
class SessionProtectionTest {
  private static final String UNAVAILABLE = "Session protection state could not be confirmed";
  private static final String SUPPRESSED = "Automatic session capture is suppressed";
  private static final String MIRRORED = "{\"found\":true,\"value\":\"v\",\"mirrored\":true}";
  private static final String HEADER = "X-Loom-Session-Protection";
  private static final Answer UTF16 =
      new Answer(
          200,
          Map.of("Content-Type", "application/json; charset=utf-16"),
          "{\"found\":true}".getBytes(StandardCharsets.UTF_16));
  private static final byte[] SHORT_BODY =
      bytes(
          "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n"
              + "{\"found\":");
  private static final byte[] HALF_A_BODY =
      bytes(
          "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 64\r\n\r\n"
              + "{\"found\":true,\"value\":\"aaaaaaaaa");
  private static final byte[] HALF_A_CHUNK =
      bytes(
          "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
              + "Transfer-Encoding: chunked\r\n\r\n40\r\n{\"found\":true,\"value\":\"aaaaaaaaa");

  /** One queued answer. */
  record Answer(int status, Map<String, String> headers, byte[] body) {}

  /** One recorded request: its op and every header with all of its values. */
  record Seen(String op, Map<String, List<String>> headers) {
    List<String> values(String name) {
      return headers.entrySet().stream()
          .filter(e -> e.getKey().equalsIgnoreCase(name))
          .map(Map.Entry::getValue)
          .findFirst()
          .orElse(List.of());
    }
  }

  /** Hands each call to a real client and lets a test see when the body handler ran. */
  private static final class Delegating extends HttpClient {
    private static final HttpResponse.ResponseInfo HEAD =
        new HttpResponse.ResponseInfo() {
          @Override
          public int statusCode() {
            return 200;
          }

          @Override
          public HttpHeaders headers() {
            return HttpHeaders.of(Map.of(), (name, value) -> true);
          }

          @Override
          public HttpClient.Version version() {
            return HttpClient.Version.HTTP_1_1;
          }
        };

    private final HttpClient real =
        HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(10)).build();

    /** Counted down once the client's body handler was applied to an answer's head. */
    final CountDownLatch applied = new CountDownLatch(1);

    /** When set, {@code send} throws it before anything is sent. */
    volatile Throwable failsBeforeTheHead;

    /** When set, {@code send} applies the body handler and then throws it. */
    volatile Throwable failsAfterTheHead;

    /**
     * When set, the body handler waits longer than the request's timeout once the answer's head
     * arrived, and applies the client's handler then: the body is left no time.
     */
    volatile boolean appliesTheHandlerLate;

    /**
     * When set, {@code send} applies the body handler, gives the read a subscription, waits
     * until the read cancels it and throws what the runtime throws for a read that was
     * cancelled.
     */
    volatile boolean reportsACancelledRead;

    @Override
    public <T> HttpResponse<T> send(HttpRequest request, HttpResponse.BodyHandler<T> handler)
        throws IOException, InterruptedException {
      if (failsBeforeTheHead != null) {
        throw raised(failsBeforeTheHead);
      }
      if (failsAfterTheHead != null) {
        handler.apply(HEAD);
        throw raised(failsAfterTheHead);
      }
      if (reportsACancelledRead) {
        CountDownLatch cancelled = new CountDownLatch(1);
        handler
            .apply(HEAD)
            .onSubscribe(
                new Flow.Subscription() {
                  @Override
                  public void request(long n) {}

                  @Override
                  public void cancel() {
                    cancelled.countDown();
                  }
                });
        if (!cancelled.await(10, TimeUnit.SECONDS)) {
          throw new AssertionError("the read of the body did not end");
        }
        throw new IOException("subscription cancelled");
      }
      return real.send(
          request,
          info -> {
            if (appliesTheHandlerLate) {
              try {
                Thread.sleep(request.timeout().orElseThrow().plusMillis(200).toMillis());
              } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
              }
            }
            HttpResponse.BodySubscriber<T> subscriber = handler.apply(info);
            applied.countDown();
            return subscriber;
          });
    }

    /**
     * Throws {@code failure} when it is an I/O failure or an {@link Error}, and returns it when it
     * is unchecked.
     */
    private static RuntimeException raised(Throwable failure) throws IOException {
      if (failure instanceof IOException io) {
        throw io;
      }
      if (failure instanceof Error error) {
        throw error;
      }
      return (RuntimeException) failure;
    }

    @Override
    public <T> CompletableFuture<HttpResponse<T>> sendAsync(
        HttpRequest request, HttpResponse.BodyHandler<T> handler) {
      return real.sendAsync(request, handler);
    }

    @Override
    public <T> CompletableFuture<HttpResponse<T>> sendAsync(
        HttpRequest request,
        HttpResponse.BodyHandler<T> handler,
        HttpResponse.PushPromiseHandler<T> pushPromiseHandler) {
      return real.sendAsync(request, handler, pushPromiseHandler);
    }

    @Override
    public Optional<CookieHandler> cookieHandler() {
      return real.cookieHandler();
    }

    @Override
    public Optional<Duration> connectTimeout() {
      return real.connectTimeout();
    }

    @Override
    public Redirect followRedirects() {
      return real.followRedirects();
    }

    @Override
    public Optional<ProxySelector> proxy() {
      return real.proxy();
    }

    @Override
    public SSLContext sslContext() {
      return real.sslContext();
    }

    @Override
    public SSLParameters sslParameters() {
      return real.sslParameters();
    }

    @Override
    public Optional<Authenticator> authenticator() {
      return real.authenticator();
    }

    @Override
    public Version version() {
      return real.version();
    }

    @Override
    public Optional<Executor> executor() {
      return real.executor();
    }
  }

  private HttpServer server;
  private final List<Seen> seen = new CopyOnWriteArrayList<>();
  /** The client's port of each request, in the order of {@code seen}. */
  private final List<Integer> ports = new CopyOnWriteArrayList<>();
  private final Queue<Answer> answers = new ConcurrentLinkedQueue<>();
  private final List<ServerSocket> peers = new ArrayList<>();
  private final List<Socket> held = new CopyOnWriteArrayList<>();
  private final List<CountDownLatch> holds = new ArrayList<>();

  @BeforeEach
  void start() throws IOException {
    server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
    server.createContext(
        "/",
        ex -> {
          ex.getRequestBody().readAllBytes();
          Map<String, List<String>> headers = new HashMap<>();
          ex.getRequestHeaders().forEach((name, values) -> headers.put(name, List.copyOf(values)));
          seen.add(new Seen(ex.getRequestURI().getPath().substring("/v1/".length()), headers));
          ports.add(ex.getRemoteAddress().getPort());
          Answer queued = answers.poll();
          Answer a = queued != null ? queued : json(200, "{}");
          a.headers().forEach((name, value) -> ex.getResponseHeaders().add(name, value));
          if (!a.headers().containsKey("Content-Type")) {
            ex.getResponseHeaders().add("Content-Type", "application/json");
          }
          ex.sendResponseHeaders(a.status(), a.body().length == 0 ? -1 : a.body().length);
          try (OutputStream os = ex.getResponseBody()) {
            os.write(a.body());
          }
        });
    server.start();
  }

  @AfterEach
  void stop() throws IOException {
    server.stop(0);
    holds.forEach(CountDownLatch::countDown);
    for (ServerSocket peer : peers) {
      peer.close();
    }
    for (Socket connection : held) {
      connection.close();
    }
  }

  private String url() {
    return "http://127.0.0.1:" + server.getAddress().getPort();
  }

  private static byte[] bytes(String text) {
    return text.getBytes(StandardCharsets.UTF_8);
  }

  private static Answer json(int status, String body) {
    return new Answer(status, Map.of(), bytes(body));
  }

  private static LoomClient.Builder builder(String baseUrl) {
    return LoomClient.builder()
        .baseUrl(baseUrl)
        .token("")
        .org("dev")
        .namespace("local")
        .agent("java-test");
  }

  private LoomClient withStore(RecordingStore store) {
    return builder(url()).sessionProtection(store).build();
  }

  private LoomClient declared(RecordingStore store) {
    return builder(url()).sessionProtection(store).declareSessionProtection(true).build();
  }

  /**
   * A peer on the loopback that reads one request and writes {@code answer} as it is: what an
   * {@link HttpServer} cannot write. It closes after the write, or once {@code hold} is released.
   */
  private String rawPeer(byte[] answer, CountDownLatch hold) throws IOException {
    ServerSocket socket = new ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"));
    peers.add(socket);
    if (hold != null) {
      holds.add(hold);
    }
    Thread peer =
        new Thread(
            () -> {
              try (Socket s = socket.accept()) {
                readRequest(s.getInputStream());
                OutputStream out = s.getOutputStream();
                out.write(answer);
                out.flush();
                if (hold != null) {
                  hold.await();
                }
              } catch (IOException | InterruptedException e) {
                // The client went away: the test asserts on what the client threw.
              }
            });
    peer.setDaemon(true);
    peer.start();
    return "http://127.0.0.1:" + socket.getLocalPort();
  }

  /**
   * A peer on the loopback that reads the one request of each connection, waits {@code
   * beforeTheHead}, writes {@code first} and, when it has one, {@code rest} after {@code
   * beforeTheRest}. Then it writes nothing and reads until the client's end closes. It never
   * closes first, so a connection it saw closed was closed by the client.
   */
  private final class HoldingPeer {
    private final ServerSocket socket = new ServerSocket(0, 8, InetAddress.getByName("127.0.0.1"));
    private final Duration beforeTheHead;
    private final byte[] first;
    private final Duration beforeTheRest;
    private final byte[] rest;

    /** The requests read, over every connection. */
    final AtomicInteger requests = new AtomicInteger();

    /** Counted down once the client's end of a connection closed. */
    final CountDownLatch closed = new CountDownLatch(1);

    HoldingPeer(Duration beforeTheHead, byte[] first, Duration beforeTheRest, byte[] rest)
        throws IOException {
      this.beforeTheHead = beforeTheHead;
      this.first = first;
      this.beforeTheRest = beforeTheRest;
      this.rest = rest;
      peers.add(socket);
      Thread accepting =
          new Thread(
              () -> {
                try {
                  while (true) {
                    Socket connection = socket.accept();
                    held.add(connection);
                    Thread serving = new Thread(() -> serve(connection));
                    serving.setDaemon(true);
                    serving.start();
                  }
                } catch (IOException e) {
                  // The test ended and closed the socket.
                }
              });
      accepting.setDaemon(true);
      accepting.start();
    }

    /** A peer that writes {@code answer} at once and then nothing. */
    HoldingPeer(byte[] answer) throws IOException {
      this(Duration.ZERO, answer, Duration.ZERO, null);
    }

    String url() {
      return "http://127.0.0.1:" + socket.getLocalPort();
    }

    private void serve(Socket connection) {
      try {
        InputStream in = connection.getInputStream();
        readRequest(in);
        requests.incrementAndGet();
        Thread.sleep(beforeTheHead.toMillis());
        OutputStream out = connection.getOutputStream();
        out.write(first);
        out.flush();
        if (rest != null) {
          Thread.sleep(beforeTheRest.toMillis());
          out.write(rest);
          out.flush();
        }
        while (in.read() >= 0) {
          // The client sends nothing more: the read ends when its end closes.
        }
      } catch (IOException e) {
        // A reset closes the connection too.
      } catch (InterruptedException e) {
        return;
      }
      closed.countDown();
    }
  }

  /** Reads a request's head and the body its Content-Length names. */
  private static void readRequest(InputStream in) throws IOException {
    ByteArrayOutputStream head = new ByteArrayOutputStream();
    String end = "\r\n\r\n";
    int matched = 0;
    while (matched < end.length()) {
      int b = in.read();
      if (b < 0) {
        return;
      }
      head.write(b);
      matched = b == end.charAt(matched) ? matched + 1 : (b == '\r' ? 1 : 0);
    }
    Matcher length =
        Pattern.compile("(?i)content-length: *(\\d+)")
            .matcher(head.toString(StandardCharsets.ISO_8859_1));
    if (length.find()) {
      in.readNBytes(Integer.parseInt(length.group(1)));
    }
  }

  /** The fixed message, no cause and nothing suppressed: no text of an answer or of the store. */
  private static void assertWithheld(Executable call) {
    SessionProtectionUnavailableException e =
        assertThrows(SessionProtectionUnavailableException.class, call);
    assertEquals(UNAVAILABLE, e.getMessage());
    assertNull(e.getCause());
    assertEquals(0, e.getSuppressed().length);
  }

  /** Whether {@code thread} is parked where an automatic call takes the latch's lock. */
  private static boolean waitsOnTheLatch(Thread thread) {
    if (thread.getState() != Thread.State.WAITING) {
      return false;
    }
    for (StackTraceElement frame : thread.getStackTrace()) {
      if (frame.getClassName().equals(SessionProtection.class.getName())
          && frame.getMethodName().equals("isProtected")) {
        return true;
      }
    }
    return false;
  }

  private static void assertSuppressed(Executable call) {
    AutomaticCaptureSuppressedException e =
        assertThrows(AutomaticCaptureSuppressedException.class, call);
    assertEquals(SUPPRESSED, e.getMessage());
    assertNull(e.getCause());
  }

  @Test
  void aDeclaredClientSendsOneHeaderOnEveryCall() {
    LoomClient client = declared(new RecordingStore());
    client.set("k", "v");
    client.get("k");
    client.search("q", 3);
    client.conversationAppend("t", "user", "hello");
    client.conversationSetLogging(true);
    client.call("knowledge.search", Map.of("query", "q"));
    client.withRun("r").get("k");
    client.withAutomaticCapture().get("k");

    assertEquals(
        List.of(
            "memory.set",
            "memory.get",
            "memory.search",
            "conversation.append",
            "conversation.set_logging",
            "knowledge.search",
            "memory.get",
            "memory.get"),
        seen.stream().map(Seen::op).toList());
    for (Seen s : seen) {
      assertEquals(List.of("v1"), s.values(HEADER), s.op());
    }
    assertEquals(List.of("r"), seen.get(6).values("X-Loom-Run-Id"));
  }

  @Test
  void aStoreAloneAndNoStoreSendNoHeader() {
    withStore(new RecordingStore()).get("k");
    builder(url()).build().get("k");

    assertEquals(2, seen.size());
    for (Seen s : seen) {
      assertEquals(List.of(), s.values(HEADER));
    }
  }

  @Test
  void theDeclarationWithoutAStoreBuildsNoClient() {
    IllegalStateException e =
        assertThrows(
            IllegalStateException.class,
            () -> builder(url()).declareSessionProtection(true).build());
    assertEquals("declareSessionProtection needs a sessionProtection store", e.getMessage());
    // Refused before the base URL and the identity are read.
    assertThrows(
        IllegalStateException.class,
        () -> LoomClient.builder().token("").declareSessionProtection(true).build());
    assertTrue(seen.isEmpty());

    builder(url()).declareSessionProtection(false).build().get("k");
    assertEquals(List.of(), seen.get(0).values(HEADER));
  }

  @Test
  void aMirroredAnswerMarksTheStoreBeforeItIsReturned() {
    RecordingStore store = new RecordingStore();
    answers.add(json(200, MIRRORED));

    GetResult r = declared(store).get("k");

    assertTrue(r.found());
    assertEquals("v", r.value().asText());
    assertEquals(1, store.marks.get());
    assertEquals(State.PROTECTED, store.state);
  }

  @Test
  void aMirroredAnswerIsWithheldWhenTheMarkThrows() {
    RecordingStore store = new RecordingStore();
    store.markFails = new IllegalStateException("the store is down");
    answers.add(json(200, MIRRORED));

    assertWithheld(() -> withStore(store).get("k"));
    assertEquals(1, store.marks.get());
  }

  @Test
  void aMirroredAnswerIsWithheldWhenTheStoreStillReadsClean() {
    RecordingStore store = new RecordingStore();
    store.markChangesNothing = true;
    answers.add(json(200, MIRRORED));

    assertWithheld(() -> withStore(store).get("k"));
    assertEquals(1, store.marks.get());
  }

  @Test
  void everyMirroredAnswerAsksTheStoreAgain() {
    RecordingStore store = new RecordingStore();
    store.markChangesNothing = true;
    LoomClient client = withStore(store);
    answers.add(json(200, MIRRORED));
    answers.add(json(200, MIRRORED));
    answers.add(json(200, MIRRORED));

    assertWithheld(() -> client.get("k"));
    assertWithheld(() -> client.get("k"));
    assertEquals(2, store.marks.get());

    // Nothing is remembered as confirmed: the third answer is returned once the store marks.
    store.markChangesNothing = false;
    assertTrue(client.get("k").found());
    assertEquals(3, store.marks.get());
    assertEquals(State.PROTECTED, store.state);
  }

  @Test
  void aMirroredRefusalMarksTheStore() {
    RecordingStore store = new RecordingStore();
    answers.add(
        json(
            404,
            "{\"mirrored\":true,\"detail\":{\"code\":\"RESOURCE_NOT_FOUND\","
                + "\"message\":\"not found\"}}"));

    LoomException e = assertThrows(LoomException.class, () -> withStore(store).get("k"));

    assertEquals(404, e.status());
    assertEquals("RESOURCE_NOT_FOUND", e.code());
    assertEquals(1, store.marks.get());
    assertEquals(State.PROTECTED, store.state);
  }

  static Stream<Arguments> answersThatCannotBeChecked() {
    return Stream.of(
        Arguments.of(
            "an HTML page with 502",
            new Answer(502, Map.of("Content-Type", "text/html"), bytes("<html>upstream</html>")),
            null),
        Arguments.of("an array", json(200, "[]"), null),
        Arguments.of("a string", json(200, "\"text\""), null),
        Arguments.of("an empty 200", json(200, ""), null),
        Arguments.of("an empty 302", json(302, ""), null),
        Arguments.of("a mark that is not a Boolean", json(200, "{\"mirrored\":\"true\"}"), null),
        Arguments.of("data after the object", json(200, "{\"found\":true} x"), null),
        Arguments.of(
            "a byte order mark",
            new Answer(
                200,
                Map.of(),
                SessionProtectionVectorsTest.join(List.of(0xef, 0xbb, 0xbf, "{\"found\":true}"))),
            null),
        Arguments.of(
            "a byte that is not UTF-8",
            new Answer(
                200,
                Map.of(),
                SessionProtectionVectorsTest.join(List.of("{\"note\":\"", 0xff, "\"}"))),
            null),
        Arguments.of("UTF-16 under its charset", UTF16, null),
        Arguments.of("a body shorter than its Content-Length", null, SHORT_BODY),
        Arguments.of(
            "a chunked body cut off",
            null,
            bytes(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + "Transfer-Encoding: chunked\r\n\r\n5\r\n{\"fou")),
        Arguments.of(
            "a first line that is not HTTP", null, bytes("the peer's own first line\r\n\r\n")));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("answersThatCannotBeChecked")
  void anAnswerThatCannotBeCheckedIsWithheldAndMarksTheStore(String name, Answer answer, byte[] raw)
      throws IOException {
    RecordingStore store = new RecordingStore();
    String base = raw != null ? rawPeer(raw, null) : url();
    if (answer != null) {
      answers.add(answer);
    }
    LoomClient client = builder(base).sessionProtection(store).build();

    assertWithheld(() -> client.get("k"));
    assertEquals(1, store.marks.get());
    assertEquals(State.PROTECTED, store.state);
  }

  @Test
  void anEmpty204MarksNothing() {
    RecordingStore store = new RecordingStore();
    answers.add(json(204, ""));

    LoomException e = assertThrows(LoomException.class, () -> withStore(store).get("k"));

    assertEquals("BAD_RESPONSE", e.code());
    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
  }

  @Test
  void anEmpty304MarksNothing() {
    RecordingStore store = new RecordingStore();
    answers.add(json(304, ""));

    LoomException e = assertThrows(LoomException.class, () -> withStore(store).get("k"));

    assertEquals(304, e.status());
    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
  }

  @Test
  void cleanAnswersNeverCallTheStore() {
    RecordingStore store = new RecordingStore();
    LoomClient client = declared(store);
    answers.add(json(200, "{\"found\":true,\"value\":\"v\",\"mirrored\":false}"));
    answers.add(json(200, "{\"version\":1,\"memory_id\":\"m\"}"));
    answers.add(json(200, "{\"results\":[{\"memory_key\":\"k\"}]}"));
    answers.add(json(404, "{\"detail\":{\"code\":\"RESOURCE_NOT_FOUND\",\"message\":\"none\"}}"));

    assertTrue(client.get("k").found());
    client.set("k", "v");
    assertEquals(1, client.search("q", 3).hits().size());
    assertThrows(LoomException.class, () -> client.get("k"));

    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
  }

  @Test
  void aNumberOfAnySizeIsNotARefusal() {
    RecordingStore store = new RecordingStore();
    LoomClient client = withStore(store);
    String digits = "7".repeat(4301);
    answers.add(json(200, "{\"found\":true,\"value\":1e999}"));
    answers.add(json(200, "{\"found\":true,\"value\":" + digits + "}"));

    assertTrue(client.get("k").value().isNumber());
    assertEquals(digits, client.get("k").value().bigIntegerValue().toString());

    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
  }

  @Test
  void anUnreachableServerWithAStoreMarksNothing() throws IOException {
    RecordingStore store = new RecordingStore();
    String dead = url();
    server.stop(0);
    LoomClient client =
        builder(dead).timeout(Duration.ofSeconds(2)).sessionProtection(store).build();

    LoomException e = assertThrows(LoomException.class, () -> client.get("k"));

    assertEquals("UNREACHABLE", e.code());
    assertEquals(0, e.status());
    assertTrue(e.retryable());
    assertNull(e.getCause());
    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
    server = HttpServer.create(); // so stop() in @AfterEach has a server
  }

  static Stream<Arguments> answersThatEndInsideTheirHead() {
    return Stream.of(
        Arguments.of("a first line with no line end", bytes("the peer's own first line")),
        Arguments.of(
            "a header line cut off", bytes("HTTP/1.1 200 OK\r\nX-The-Peer's-Own-Header")),
        Arguments.of(
            "a 204 whose Content-Length is not a number",
            bytes("HTTP/1.1 204 No Content\r\nContent-Length: the peer's own value\r\n\r\n")));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("answersThatEndInsideTheirHead")
  void aFailureBeforeTheBodyCarriesNothingThePeerSent(String name, byte[] raw) throws IOException {
    RecordingStore store = new RecordingStore();
    LoomClient client = builder(rawPeer(raw, null)).sessionProtection(store).build();

    LoomException e = assertThrows(LoomException.class, () -> client.get("k"));

    assertEquals("UNREACHABLE", e.code());
    assertEquals(0, e.status());
    assertTrue(e.retryable());
    assertNull(e.getCause());
    assertEquals(0, e.getSuppressed().length);
    assertTrue(e.getMessage().startsWith("memory.get: no answer: "), e.getMessage());
    assertFalse(e.getMessage().toLowerCase(Locale.ROOT).contains("peer"), e.getMessage());
    assertFalse(e.toString().toLowerCase(Locale.ROOT).contains("peer"), e.toString());
    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
  }

  @Test
  void withoutAStoreAnAnswerCutOffIsTheErrorItWas() throws IOException {
    LoomClient client = builder(rawPeer(SHORT_BODY, null)).build();

    LoomException e = assertThrows(LoomException.class, () -> client.get("k"));

    assertEquals("UNREACHABLE", e.code());
    assertEquals(0, e.status());
    assertTrue(e.getCause() instanceof IOException);
  }

  @Test
  void withoutAStoreABodyInAnotherCharsetIsReadAsItWas() {
    answers.add(UTF16);

    assertTrue(builder(url()).build().get("k").found());
  }

  @Test
  void anInterruptedCallAfterTheHeadMarksTheStoreAndStaysInterrupted() throws Exception {
    RecordingStore store = new RecordingStore();
    Delegating http = new Delegating();
    // The peer sends the head and part of the body, then waits.
    String base = rawPeer(SHORT_BODY, new CountDownLatch(1));
    LoomClient client = builder(base).httpClient(http).sessionProtection(store).build();
    AtomicReference<Throwable> thrown = new AtomicReference<>();
    AtomicBoolean interruptedAfterTheThrow = new AtomicBoolean();
    Thread caller =
        new Thread(
            () -> {
              try {
                client.get("k");
              } catch (Throwable t) {
                thrown.set(t);
              }
              interruptedAfterTheThrow.set(Thread.currentThread().isInterrupted());
            });

    caller.start();
    assertTrue(http.applied.await(30, TimeUnit.SECONDS));
    caller.interrupt();
    caller.join(30_000);

    assertFalse(caller.isAlive());
    assertWithheld(
        () -> {
          throw thrown.get();
        });
    assertEquals(1, store.marks.get());
    assertFalse(store.interruptedInMark);
    assertTrue(interruptedAfterTheThrow.get());
  }

  @Test
  void anInterruptedCallStaysInterruptedWhenTheStoreThrowsAnError() throws Exception {
    RecordingStore store = new RecordingStore();
    Error died = new Error("the store died");
    store.markDies = died;
    Delegating http = new Delegating();
    String base = rawPeer(SHORT_BODY, new CountDownLatch(1));
    LoomClient client = builder(base).httpClient(http).sessionProtection(store).build();
    AtomicReference<Throwable> thrown = new AtomicReference<>();
    AtomicBoolean interruptedAfterTheThrow = new AtomicBoolean();
    Thread caller =
        new Thread(
            () -> {
              try {
                client.get("k");
              } catch (Throwable t) {
                thrown.set(t);
              }
              interruptedAfterTheThrow.set(Thread.currentThread().isInterrupted());
            });

    caller.start();
    assertTrue(http.applied.await(30, TimeUnit.SECONDS));
    caller.interrupt();
    caller.join(30_000);

    assertFalse(caller.isAlive());
    assertSame(died, thrown.get());
    assertEquals(1, store.marks.get());
    assertFalse(store.interruptedInMark);
    assertTrue(interruptedAfterTheThrow.get());
  }

  @Test
  void anInterruptBeforeTheAnswerMarksNothing() {
    RecordingStore store = new RecordingStore();
    LoomClient client = withStore(store);

    Thread.currentThread().interrupt();
    try {
      LoomException e = assertThrows(LoomException.class, () -> client.get("k"));
      assertEquals("INTERRUPTED", e.code());
      assertTrue(Thread.currentThread().isInterrupted());
    } finally {
      Thread.interrupted(); // the next test starts on a thread that is not interrupted
    }
    assertEquals(0, store.reads.get());
    assertEquals(0, store.marks.get());
  }

  @Test
  void anotherFailureAfterTheHeadMarksTheStore() {
    RecordingStore store = new RecordingStore();
    Delegating late = new Delegating();
    late.failsAfterTheHead = new IllegalStateException("the exchange failed");
    LoomClient client = builder(url()).httpClient(late).sessionProtection(store).build();

    assertWithheld(() -> client.get("k"));
    assertEquals(1, store.marks.get());

    // Before the head the failure marks nothing, and its own text and object stay behind.
    RecordingStore untouched = new RecordingStore();
    Delegating early = new Delegating();
    early.failsBeforeTheHead = new IllegalStateException("the exchange's own text");
    LoomClient other = builder(url()).httpClient(early).sessionProtection(untouched).build();

    LoomException e = assertThrows(LoomException.class, () -> other.get("k"));
    assertEquals("UNREACHABLE", e.code());
    assertEquals("memory.get: no answer: IllegalStateException", e.getMessage());
    assertNull(e.getCause());
    assertEquals(0, untouched.marks.get());
  }

  @Test
  void withoutAStoreAnUncheckedFailureIsThrownAsItIs() {
    Delegating early = new Delegating();
    IllegalStateException before = new IllegalStateException("nothing was sent");
    early.failsBeforeTheHead = before;
    LoomClient client = builder(url()).httpClient(early).build();

    assertSame(before, assertThrows(IllegalStateException.class, () -> client.get("k")));
  }

  @Test
  void anErrorAfterTheHeadMarksTheStoreAndIsThrownAgain() {
    RecordingStore store = new RecordingStore();
    Delegating late = new Delegating();
    Error died = new InternalError("the exchange died");
    late.failsAfterTheHead = died;
    LoomClient client = builder(url()).httpClient(late).sessionProtection(store).build();

    assertSame(died, assertThrows(Error.class, () -> client.get("k")));
    assertEquals(1, store.marks.get());
    assertEquals(State.PROTECTED, store.state);
    assertSuppressed(() -> client.withAutomaticCapture().get("k"));

    // Before the head the error marks nothing.
    RecordingStore untouched = new RecordingStore();
    Delegating early = new Delegating();
    Error before = new InternalError("nothing was sent");
    early.failsBeforeTheHead = before;
    LoomClient other = builder(url()).httpClient(early).sessionProtection(untouched).build();

    assertSame(before, assertThrows(Error.class, () -> other.get("k")));
    assertEquals(0, untouched.marks.get());
    assertEquals(State.CLEAN, untouched.state);
  }

  @Test
  void aTimeoutAfterTheHeadMarksTheStore() {
    RecordingStore store = new RecordingStore();
    Delegating late = new Delegating();
    late.failsAfterTheHead = new HttpTimeoutException("request timed out");
    LoomClient client = builder(url()).httpClient(late).sessionProtection(store).build();

    assertWithheld(() -> client.get("k"));
    assertEquals(1, store.marks.get());

    RecordingStore untouched = new RecordingStore();
    Delegating early = new Delegating();
    early.failsBeforeTheHead = new HttpTimeoutException("request timed out");
    LoomClient other = builder(url()).httpClient(early).sessionProtection(untouched).build();

    LoomException e = assertThrows(LoomException.class, () -> other.get("k"));
    assertEquals("TIMEOUT", e.code());
    assertEquals(0, untouched.marks.get());
  }

  /**
   * A row: its name, what the peer sends, whether the client has a store, whether it is built on
   * an {@link HttpClient} of the application's, and whether the call goes through a copy of it.
   */
  static Stream<Arguments> bodiesThatStall() {
    return Stream.of(
        Arguments.of(
            "a fixed length, a store, the application's client", HALF_A_BODY, true, true, false),
        Arguments.of(
            "a fixed length, no store, a copy of the client", HALF_A_BODY, false, false, true),
        Arguments.of("a chunk and a store", HALF_A_CHUNK, true, false, false),
        Arguments.of("a chunk and no store", HALF_A_CHUNK, false, false, false));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("bodiesThatStall")
  void aBodyThatStallsAfterItsHeadEndsAtTheTimeout(
      String name, byte[] sent, boolean stored, boolean ownHttpClient, boolean throughACopy)
      throws Exception {
    RecordingStore store = new RecordingStore();
    HoldingPeer peer = new HoldingPeer(sent);
    // One second: the head has to arrive inside it, over a socket.
    LoomClient.Builder built = builder(peer.url()).timeout(Duration.ofSeconds(1));
    if (stored) {
      built.sessionProtection(store);
    }
    if (ownHttpClient) {
      built.httpClient(new Delegating());
    }
    LoomClient client = throughACopy ? built.build().withRun("r") : built.build();
    AtomicReference<Throwable> thrown = new AtomicReference<>();
    AtomicBoolean interruptedAfterTheThrow = new AtomicBoolean();

    assertTimeoutPreemptively(
        Duration.ofSeconds(10),
        () -> {
          try {
            client.get("k");
          } catch (Throwable t) {
            thrown.set(t);
          }
          interruptedAfterTheThrow.set(Thread.currentThread().isInterrupted());
        });

    if (stored) {
      assertWithheld(
          () -> {
            throw thrown.get();
          });
      assertEquals(1, store.marks.get());
      assertEquals(State.PROTECTED, store.state);
      assertSuppressed(() -> client.withAutomaticCapture().get("k"));
    } else {
      LoomException e =
          assertThrows(
              LoomException.class,
              () -> {
                throw thrown.get();
              });
      assertEquals("TIMEOUT", e.code());
      assertEquals(0, e.status());
      assertTrue(e.retryable());
      assertTrue(e.getMessage().endsWith("timed out after PT1S"), e.getMessage());
    }
    // The peer never closes first: the read ended on the connection.
    assertTrue(peer.closed.await(5, TimeUnit.SECONDS));
    assertEquals(1, peer.requests.get());
    assertFalse(interruptedAfterTheThrow.get());
  }

  @Test
  void theTimeoutCoversTheHeadAndTheBodyTogether() throws IOException {
    HoldingPeer peer =
        new HoldingPeer(Duration.ofMillis(1200), HALF_A_BODY, Duration.ZERO, null);
    RecordingStore store = new RecordingStore();
    LoomClient client =
        builder(peer.url()).timeout(Duration.ofSeconds(2)).sessionProtection(store).build();

    long began = System.nanoTime();
    assertTimeoutPreemptively(Duration.ofSeconds(10), () -> assertWithheld(() -> client.get("k")));
    long tookMillis = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - began);

    // A mark is made only for an answer that began: the head arrived inside the timeout.
    assertEquals(1, store.marks.get());
    // A body with two seconds of its own would end 3.2 seconds after the call began.
    assertTrue(tookMillis < 3000, "the call took " + tookMillis + " ms");
    assertEquals(1, peer.requests.get());
  }

  @Test
  void aHeadLaterThanTheTimeoutEndsTheCallAndMarksNothing() throws Exception {
    HoldingPeer peer = new HoldingPeer(Duration.ofSeconds(3), HALF_A_BODY, Duration.ZERO, null);
    RecordingStore store = new RecordingStore();
    LoomClient client =
        builder(peer.url()).timeout(Duration.ofSeconds(1)).sessionProtection(store).build();

    long began = System.nanoTime();
    LoomException e =
        assertTimeoutPreemptively(
            Duration.ofSeconds(10), () -> assertThrows(LoomException.class, () -> client.get("k")));
    long tookMillis = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - began);

    assertEquals("TIMEOUT", e.code());
    assertEquals(0, e.status());
    // The peer sends its head three seconds after it read the request.
    assertTrue(tookMillis < 3000, "the call took " + tookMillis + " ms");
    assertEquals(0, store.marks.get());
    assertEquals(State.CLEAN, store.state);
    // The peer never closes first: it found its connection closed.
    assertTrue(peer.closed.await(5, TimeUnit.SECONDS));
    assertEquals(1, peer.requests.get());
  }

  @ParameterizedTest(name = "a store: {0}")
  @ValueSource(booleans = {true, false})
  void aHeadThatLeavesTheBodyNoTimeEndsTheCallAndItsRead(boolean stored) throws Exception {
    RecordingStore store = new RecordingStore();
    HoldingPeer peer = new HoldingPeer(HALF_A_BODY);
    Delegating http = new Delegating();
    http.appliesTheHandlerLate = true;
    LoomClient.Builder built = builder(peer.url()).httpClient(http).timeout(Duration.ofSeconds(1));
    if (stored) {
      built.sessionProtection(store);
    }
    LoomClient client = built.build();

    if (stored) {
      assertTimeoutPreemptively(
          Duration.ofSeconds(10), () -> assertWithheld(() -> client.get("k")));
      assertEquals(1, store.marks.get());
      assertEquals(State.PROTECTED, store.state);
    } else {
      LoomException e =
          assertTimeoutPreemptively(
              Duration.ofSeconds(10),
              () -> assertThrows(LoomException.class, () -> client.get("k")));
      assertEquals("TIMEOUT", e.code());
      assertEquals(0, e.status());
      assertTrue(e.getMessage().endsWith("timed out after PT1S"), e.getMessage());
    }
    // The read has no timer: its subscription is cancelled as it arrives, inside the runtime.
    assertTrue(peer.closed.await(5, TimeUnit.SECONDS));
    assertEquals(1, peer.requests.get());
  }

  @Test
  void aCancelledReadTheRuntimeReportsItselfIsStillTheTimeout() {
    Delegating http = new Delegating();
    http.reportsACancelledRead = true;
    LoomClient.Builder built = builder(url()).httpClient(http).timeout(Duration.ofMillis(50));

    LoomException e = assertThrows(LoomException.class, () -> built.build().get("k"));
    assertEquals("TIMEOUT", e.code());
    assertEquals(0, e.status());
    assertTrue(e.getMessage().endsWith("timed out after PT0.05S"), e.getMessage());

    RecordingStore store = new RecordingStore();
    LoomClient stored = built.sessionProtection(store).build();
    assertWithheld(() -> stored.get("k"));
    assertEquals(1, store.marks.get());
  }

  @Test
  void aBodyThatArrivesInsideTheTimeoutIsRead() throws IOException {
    String body = "{\"found\":true,\"value\":\"v\"}";
    String head =
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + body.length()
            + "\r\n\r\n";
    HoldingPeer peer =
        new HoldingPeer(
            Duration.ZERO,
            bytes(head + body.substring(0, 13)),
            Duration.ofMillis(300),
            bytes(body.substring(13)));
    LoomClient.Builder built = builder(peer.url()).timeout(Duration.ofSeconds(5));

    assertEquals("v", built.build().get("k").value().asText());

    RecordingStore store = new RecordingStore();
    assertEquals("v", built.sessionProtection(store).build().get("k").value().asText());
    assertEquals(0, store.marks.get());
    assertEquals(2, peer.requests.get());
  }

  @Test
  void aCallAfterTheTimeoutOfAFinishedCallStillAnswers() throws InterruptedException {
    LoomClient client = builder(url()).timeout(Duration.ofSeconds(1)).build();
    answers.add(json(200, "{\"found\":true}"));
    answers.add(json(200, "{\"found\":true}"));

    assertTrue(client.get("k").found());
    Thread.sleep(1500); // the first call's timeout passes
    assertTrue(client.get("k").found());

    // The first call's connection was kept and carried the second.
    assertEquals(2, ports.size());
    assertEquals(ports.get(0), ports.get(1));
  }

  @Test
  void aTimeoutTooLongToCountStillSendsTheCall() {
    answers.add(json(200, "{\"found\":true}"));

    assertTrue(builder(url()).timeout(Duration.ofDays(365_000)).build().get("k").found());
  }

  static Stream<Arguments> formsOfAnAnswerThatIsNotHttp() {
    String line = "Invalid status line: \"the peer's own first line\"";
    return Stream.of(
        Arguments.of("the exception itself", new ProtocolException(line)),
        Arguments.of(
            "the cause of an I/O failure", new IOException(line, new ProtocolException(line))));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("formsOfAnAnswerThatIsNotHttp")
  void anAnswerThatIsNotHttpIsWithheldInEitherForm(String name, IOException failure) {
    RecordingStore store = new RecordingStore();
    Delegating early = new Delegating();
    early.failsBeforeTheHead = failure;
    LoomClient client = builder(url()).httpClient(early).sessionProtection(store).build();

    assertWithheld(() -> client.get("k"));
    assertEquals(1, store.marks.get());
    assertEquals(State.PROTECTED, store.state);
  }

  @Test
  void anAutomaticCallIsRefusedWhileProtected() {
    RecordingStore store = new RecordingStore();
    store.state = State.PROTECTED;
    LoomClient client = withStore(store);

    // The rule reads no op: a write, a read and an op the client has no method for.
    assertSuppressed(() -> client.withAutomaticCapture().set("k", "v"));
    assertSuppressed(() -> client.withAutomaticCapture().get("k"));
    assertSuppressed(() -> client.withAutomaticCapture().call("memory.list", Map.of()));
    assertTrue(seen.isEmpty());

    client.set("k", "v");
    client.get("k");
    assertEquals(List.of("memory.set", "memory.get"), seen.stream().map(Seen::op).toList());
  }

  @Test
  void anAutomaticCallOnACleanStoreIsSent() {
    RecordingStore store = new RecordingStore();

    withStore(store).withAutomaticCapture().set("k", "v");

    assertEquals(List.of("memory.set"), seen.stream().map(Seen::op).toList());
    assertEquals(1, store.reads.get());
  }

  @Test
  void anAutomaticCallIsRefusedWhenTheStoreCannotBeRead() {
    RecordingStore store = new RecordingStore();
    store.readFails = new IllegalStateException("no state was found");
    LoomClient automatic = withStore(store).withAutomaticCapture();

    assertSuppressed(() -> automatic.set("k", "v"));
    assertSuppressed(() -> automatic.set("k", "v"));

    assertTrue(seen.isEmpty());
    assertEquals(1, store.reads.get());
  }

  @Test
  void onlyCleanIsClean() {
    RecordingStore store = new RecordingStore();
    store.state = null;

    assertSuppressed(() -> withStore(store).withAutomaticCapture().set("k", "v"));
    assertTrue(seen.isEmpty());
  }

  @Test
  void anAutomaticCallOnAClientWithoutAStoreIsRefused() {
    LoomClient client = builder(url()).build();

    assertWithheld(() -> client.withAutomaticCapture().set("k", "v"));
    assertWithheld(() -> client.withAutomaticCapture().get("k"));
    assertTrue(seen.isEmpty());

    client.set("k", "v");
    client.get("k");
    assertEquals(List.of("memory.set", "memory.get"), seen.stream().map(Seen::op).toList());
  }

  @Test
  void aMirroredAnswerStopsLaterAutomaticCallsOfEveryCopy() {
    RecordingStore store = new RecordingStore();
    LoomClient parent = withStore(store);
    answers.add(json(200, MIRRORED));
    parent.get("k");
    int reads = store.reads.get();

    assertSuppressed(() -> parent.withRun("r").withAutomaticCapture().set("k", "v"));
    assertSuppressed(() -> parent.withAutomaticCapture().withRun("r").set("k", "v"));

    assertEquals(1, seen.size());
    assertEquals(reads, store.reads.get());
  }

  @Test
  void aFailedMarkStillStopsLaterAutomaticCapture() {
    RecordingStore store = new RecordingStore();
    store.markChangesNothing = true;
    LoomClient client = withStore(store);
    answers.add(json(200, MIRRORED));
    assertWithheld(() -> client.get("k"));
    int reads = store.reads.get();

    assertSuppressed(() -> client.withAutomaticCapture().set("k", "v"));

    assertEquals(1, seen.size());
    assertEquals(reads, store.reads.get());
  }

  @Test
  void aMarkThatThrowsStillStopsLaterAutomaticCapture() {
    RecordingStore store = new RecordingStore();
    store.markFails = new IllegalStateException("the store is down");
    LoomClient client = withStore(store);
    answers.add(json(200, MIRRORED));
    assertWithheld(() -> client.get("k"));

    assertSuppressed(() -> client.withAutomaticCapture().set("k", "v"));

    assertEquals(1, seen.size());
    assertEquals(0, store.reads.get());
  }

  @Test
  void anAutomaticCallDuringAMarkInFlightIsNotSent() throws Exception {
    RecordingStore store = new RecordingStore();
    store.markChangesNothing = true;
    store.insideMark = new CountDownLatch(1);
    store.releaseMark = new CountDownLatch(1);
    LoomClient client = withStore(store);
    answers.add(json(200, MIRRORED));
    AtomicReference<Throwable> first = new AtomicReference<>();
    AtomicReference<Throwable> second = new AtomicReference<>();
    Thread reader =
        new Thread(
            () -> {
              try {
                client.get("k");
              } catch (Throwable t) {
                first.set(t);
              }
            });
    Thread capture =
        new Thread(
            () -> {
              try {
                client.withAutomaticCapture().set("k", "v");
              } catch (Throwable t) {
                second.set(t);
              }
            });

    reader.start();
    assertTrue(store.insideMark.await(30, TimeUnit.SECONDS));
    capture.start();
    // The mark is released only once the automatic call waits on the latch the mark holds.
    long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(30);
    while (!waitsOnTheLatch(capture) && System.nanoTime() < deadline) {
      Thread.yield();
    }
    assertTrue(waitsOnTheLatch(capture));
    store.releaseMark.countDown();
    reader.join(30_000);
    capture.join(30_000);

    assertTrue(first.get() instanceof SessionProtectionUnavailableException);
    assertTrue(second.get() instanceof AutomaticCaptureSuppressedException);
    assertEquals(1, seen.size());
  }

  @Test
  void concurrentCallsWithOneMirroredAnswerStopEveryLaterCapture() throws Exception {
    RecordingStore store = new RecordingStore();
    LoomClient client = withStore(store);
    for (int i = 0; i < 100; i++) {
      answers.add(json(200, i == 37 ? MIRRORED : "{\"found\":false}"));
    }
    ExecutorService pool = Executors.newFixedThreadPool(8);
    try {
      List<Future<GetResult>> calls = new ArrayList<>();
      for (int i = 0; i < 100; i++) {
        calls.add(pool.submit(() -> client.get("k")));
      }
      for (Future<GetResult> call : calls) {
        call.get(60, TimeUnit.SECONDS);
      }
    } finally {
      pool.shutdownNow();
    }

    assertEquals(100, seen.size());
    assertTrue(store.marks.get() >= 1);
    assertSuppressed(() -> client.withAutomaticCapture().set("k", "v"));
    assertEquals(100, seen.size());
  }

  @Test
  void theWalkFollowsErrorData() {
    RecordingStore store = new RecordingStore();
    answers.add(json(200, "{\"error\":{\"data\":{\"mirrored\":true}}}"));

    withStore(store).call("memory.list", Map.of());

    assertEquals(1, store.marks.get());
    assertEquals(State.PROTECTED, store.state);
  }
}
