using System.Collections.Concurrent;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.RegularExpressions;
using Xunit;

namespace ClickHouse.Loom.Tests;

/// <summary>
/// Session protection against a stubbed transport and local sockets: the declaration, what marks
/// the store, what is withheld, and what an automatic client is refused.
/// </summary>
public class SessionProtectionTests
{
    private const string Header = "X-Loom-Session-Protection";
    private const string Mirrored = """{"found":true,"value":"private words","mirrored":true}""";
    private const string ShortBody = "HTTP/1.1 200 OK\r\nContent-Length: 64\r\nConnection: close\r\n\r\n{\"value\":\"private words";

    private readonly Stub _stub = new();

    private LoomClient Client(ISessionProtectionStore? store, bool declare = false) =>
        new(Protection.Options(store, declare), new HttpClient(_stub));

    private static TaskCompletionSource Gate() => new(TaskCreationOptions.RunContinuationsAsynchronously);

    // The exception of a withheld answer: the fixed message, and nothing of the answer or of the store.
    private static void CarriesNothing(SessionProtectionUnavailableException e)
    {
        Assert.Equal("Session protection state could not be confirmed", e.Message);
        Assert.Null(e.InnerException);
        Assert.DoesNotContain("private words", e.ToString());
    }

    [Fact]
    public async Task ADeclaredClientSendsOneHeaderOnEveryCall()
    {
        _stub.Answer(200, "{}");
        var client = Client(new RecordingStore(), declare: true);
        await client.SetAsync("k", "v");
        await client.GetAsync("k");
        await client.SearchAsync("q", 5);
        await client.DeleteAsync("k");
        await client.CallAsync("knowledge.search", new Dictionary<string, object?> { ["query"] = "q" });
        await client.WithRun("r").GetAsync("k");
        await client.WithAutomaticCapture().GetAsync("k");

        Assert.Equal(7, _stub.Seen.Count);
        // Seen joins a repeated header's values, so two values would read "v1, v1".
        Assert.All(_stub.Seen, s => Assert.Equal("v1", s.Header(Header)));
    }

    [Fact]
    public async Task ADefaultHeaderOfTheApplicationsHttpClientAddsNoSecondValue()
    {
        _stub.Answer(200, """{"found":false}""");
        var http = new HttpClient(_stub);
        http.DefaultRequestHeaders.Add(Header, "v1");
        var client = new LoomClient(Protection.Options(new RecordingStore(), declare: true), http);

        await client.GetAsync("k");
        Assert.Equal("v1", _stub.Seen.Single().Header(Header));
    }

    [Fact]
    public async Task TheDeclarationIsOneHeaderLineOnTheWire()
    {
        using var server = new RawServer("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}");
        using var client = new LoomClient(Protection.Options(new RecordingStore(), declare: true, baseUrl: server.Url));

        await client.CallAsync("help.get");
        var request = server.Requests.Single();
        Assert.Contains("\r\nX-Loom-Session-Protection: v1\r\n", request);
        Assert.Single(Regex.Matches(request, "x-loom-session-protection", RegexOptions.IgnoreCase));
    }

    [Fact]
    public async Task AStoreAloneAndNoStoreSendNoHeader()
    {
        _stub.Answer(200, """{"found":false}""");
        await Client(new RecordingStore()).GetAsync("k");
        await Client(null).GetAsync("k");

        Assert.Equal(2, _stub.Seen.Count);
        Assert.All(_stub.Seen, s => Assert.Null(s.Header(Header)));
    }

    [Fact]
    public void TheDeclarationWithoutAStoreBuildsNoClient()
    {
        var e = Assert.Throws<InvalidOperationException>(() => new LoomClient(Protection.Options(null, declare: true)));
        Assert.Equal("DeclareSessionProtection needs a SessionProtection store", e.Message);
        // Refused before the base URL is read, which a missing one would refuse as an ArgumentException.
        Assert.Throws<InvalidOperationException>(() => new LoomClient(Protection.Options(null, declare: true, baseUrl: "")));

        using var plain = new LoomClient(Protection.Options(null));
    }

    [Fact]
    public async Task AMirroredAnswerMarksTheStoreBeforeItIsReturned()
    {
        var store = new RecordingStore();
        _stub.Answer(200, """{"found":true,"value":"v","mirrored":true}""");
        var r = await Client(store).GetAsync("k");

        Assert.True(r.Found);
        Assert.Equal("v", r.Value!.Value.GetString());
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
    }

    [Fact]
    public async Task AMirroredAnswerIsWithheldWhenTheMarkThrows()
    {
        var store = new RecordingStore { MarkFails = new IOException("private words of the store") };
        _stub.Answer(200, Mirrored);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => Client(store).GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
    }

    [Fact]
    public async Task AMirroredAnswerIsWithheldWhenTheStoreStillReadsClean()
    {
        var store = new RecordingStore { MarkChangesNothing = true };
        _stub.Answer(200, Mirrored);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => Client(store).GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Clean, store.State);
    }

    [Fact]
    public async Task AMirroredAnswerIsWithheldWhenTheConfirmingReadThrows()
    {
        var store = new RecordingStore { ReadFails = new IOException("private words of the store") };
        _stub.Answer(200, Mirrored);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => Client(store).GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(1, store.Reads);
    }

    [Fact]
    public async Task EveryMirroredAnswerAsksTheStoreAgain()
    {
        var store = new RecordingStore();
        var client = Client(store);
        _stub.Answer(200, Mirrored);
        Assert.True((await client.GetAsync("k")).Found);
        Assert.True((await client.GetAsync("k")).Found);

        // Nothing is remembered as confirmed: each answer is marked and read back.
        Assert.Equal(2, store.Marks);
        Assert.Equal(2, store.Reads);
    }

    // A store method that is not async: it throws before it returns a task, or returns none.
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task AStoreMethodThatGivesNoTaskIsNeverClean(bool returnsNull)
    {
        var store = new NoTaskStore(returnsNull);
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => Client(store).WithAutomaticCapture().SetAsync("k", "v"));
        Assert.Empty(_stub.Seen);
        Assert.Equal(1, store.Reads);

        _stub.Answer(200, Mirrored);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => Client(store).GetAsync("k"));
        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
    }

    [Fact]
    public async Task APastTimeAnswerIsCheckedBeforeItsCoverageIsLookedAt()
    {
        var store = new RecordingStore();
        _stub.Answer(200, Mirrored);
        var e = await Assert.ThrowsAsync<LoomException>(() => Client(store).GetAsync("k", DateTimeOffset.UnixEpoch, null));

        Assert.Equal(LoomClient.PastTimeNotAnswered, e.Code);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
    }

    [Fact]
    public async Task AMirroredRefusalMarksTheStore()
    {
        var store = new RecordingStore();
        _stub.Answer(404, """{"mirrored":true,"detail":{"code":"NOT_FOUND","message":"no such key","category":"input","retryable":false}}""");
        var e = await Assert.ThrowsAsync<LoomException>(() => Client(store).GetAsync("k"));

        Assert.Equal("NOT_FOUND", e.Code);
        Assert.Equal(404, e.Status);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
    }

    [Theory]
    [InlineData(502, "<html>private words</html>")]
    [InlineData(200, "[\"private words\"]")]
    [InlineData(200, "\"private words\"")]
    [InlineData(200, "")]
    [InlineData(302, "")]
    [InlineData(200, "{\"mirrored\":\"true\",\"note\":\"private words\"}")]
    [InlineData(200, "{\"note\":\"private words\"} x")]
    [InlineData(200, "{\"note\":\"private words\",\"score\":NaN}")]
    public async Task AnAnswerThatCannotBeCheckedIsWithheldAndMarksTheStore(int status, string body)
    {
        var store = new RecordingStore();
        _stub.Answer(status, body);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => Client(store).GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Single(_stub.Seen);
    }

    [Theory]
    [InlineData(ShortBody)]
    [InlineData("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\nprivate words\r\n{\"found\":false}\r\n0\r\n\r\n")]
    [InlineData("private words from the peer\r\n\r\n")]
    [InlineData("HTTP/1.1 200 OK\r\nprivate words from the peer\r\n\r\n{}")]
    public async Task AnAnswerInPartOrNotHttpIsWithheldAndMarksTheStore(string answer)
    {
        var store = new RecordingStore();
        using var server = new RawServer(answer);
        using var client = new LoomClient(Protection.Options(store, baseUrl: server.Url));
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Single(server.Requests);
    }

    // A line that is not HTTP and surfaces inside the exception of a call that ends: under the
    // client's Timeout and under the caller's cancellation, from a handler of the application and
    // from the runtime's own, whose connection hands the line over as the call ends.
    [Theory(Timeout = 10_000)]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task AnAnswerThatIsNotHttpAsTheCallEndsIsWithheldAndMarksTheStore(bool runtimeHandler, bool callerCancels)
    {
        var store = new RecordingStore();
        var began = Gate();
        HttpMessageHandler handler = runtimeHandler
            ? new SocketsHttpHandler { ConnectCallback = (_, _) => new ValueTask<Stream>(new LineOnceClosed(began)) }
            : new NotHttpOnceCancelled(began);
        using var client = new LoomClient(
            Protection.Options(store, timeout: callerCancels ? null : TimeSpan.FromMilliseconds(200)),
            new HttpClient(handler) { Timeout = Timeout.InfiniteTimeSpan });
        using var cancel = new CancellationTokenSource();

        var call = client.GetAsync("k", cancellationToken: cancel.Token);
        await began.Task;
        if (callerCancels)
        {
            cancel.Cancel();
        }
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => call);

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
    }

    // A passed-in HttpClient whose buffer holds 32 bytes, and a body of more, with and without a declared length.
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task AnAnswerOverTheLimitOfTheApplicationsHttpClientIsWithheldAndMarksTheStore(bool chunked)
    {
        const string body = """{"found":true,"value":"private words past the limit"}""";
        var store = new RecordingStore();
        using var server = new RawServer(chunked
            ? $"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n{body.Length:x}\r\n{body}\r\n0\r\n\r\n"
            : $"HTTP/1.1 200 OK\r\nContent-Length: {body.Length}\r\nConnection: close\r\n\r\n{body}");
        using var http = new HttpClient(new SocketsHttpHandler()) { MaxResponseContentBufferSize = 32 };
        using var client = new LoomClient(Protection.Options(store, baseUrl: server.Url), http);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Single(server.Requests);
    }

    [Fact]
    public async Task AnAnswerUnderTheLimitOfTheApplicationsHttpClientIsRead()
    {
        const string body = """{"found":true,"value":"v"}""";
        var store = new RecordingStore();
        using var server = new RawServer($"HTTP/1.1 200 OK\r\nContent-Length: {body.Length}\r\nConnection: close\r\n\r\n{body}");
        using var http = new HttpClient(new SocketsHttpHandler()) { MaxResponseContentBufferSize = 32 };
        using var client = new LoomClient(Protection.Options(store, baseUrl: server.Url), http);
        var r = await client.GetAsync("k");

        Assert.True(r.Found);
        Assert.Equal("v", r.Value!.Value.GetString());
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    // The limit holds however a content writes its body: a body of exactly the limit is read, and
    // a limit one byte under it withholds the answer.
    [Theory]
    [InlineData("byte")]
    [InlineData("span")]
    [InlineData("array")]
    [InlineData("array-async")]
    [InlineData("memory-async")]
    public async Task TheLimitOfTheHttpClientHoldsHoweverTheBodyIsWritten(string how)
    {
        var store = new RecordingStore();
        LoomClient Limited(long limit) => new(
            Protection.Options(store),
            new HttpClient(new Head(new WrittenContent(how))) { MaxResponseContentBufferSize = limit });

        Assert.True((await Limited(WrittenContent.Body.Length).GetAsync("k")).Found);
        Assert.Equal(0, store.Marks);

        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(
            () => Limited(WrittenContent.Body.Length - 1).GetAsync("k"));
        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
    }

    [Fact(Timeout = 10_000)]
    public async Task ABodyThatDoesNotArriveBeforeTheTimeoutIsWithheldAndMarksTheStore()
    {
        var store = new RecordingStore();
        var handler = new StalledBody();
        using var client = new LoomClient(
            Protection.Options(store, timeout: TimeSpan.FromMilliseconds(200)),
            new HttpClient(handler) { Timeout = Timeout.InfiniteTimeSpan });
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Equal(1, handler.Requests);
        // The read of the body ran under the call's token, which ended it.
        await handler.Body.Ended.Task;
    }

    // The head and half of a body of a declared length, then nothing, over a connection. The
    // handler never ends a drain by itself, so a connection the peer sees closed was closed by the
    // call's token.
    [Fact(Timeout = 10_000)]
    public async Task ABodyCutOffByTheTimeoutEndsItsReadOnTheConnection()
    {
        var store = new RecordingStore();
        using var server = new HoldingServer("HTTP/1.1 200 OK\r\nContent-Length: 64\r\n\r\n{\"value\":\"private words");
        using var http = new HttpClient(new SocketsHttpHandler { ResponseDrainTimeout = Timeout.InfiniteTimeSpan });
        // One second: the head has to arrive inside it, over a socket.
        using var client = new LoomClient(Protection.Options(store, baseUrl: server.Url, timeout: TimeSpan.FromSeconds(1)), http);
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));

        CarriesNothing(e);
        Assert.Equal(1, store.Marks);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        await server.Closed.WaitAsync(TimeSpan.FromSeconds(5));
    }

    [Fact(Timeout = 10_000)]
    public async Task ACallCancelledAfterItsHeadArrivedIsWithheldAndMarksTheStore()
    {
        var store = new RecordingStore();
        var handler = new StalledBody();
        using var client = new LoomClient(Protection.Options(store), new HttpClient(handler));
        using var cancel = new CancellationTokenSource();

        var call = client.GetAsync("k", cancellationToken: cancel.Token);
        // The head has arrived and the read of the body has begun.
        await handler.Body.Began.Task;
        cancel.Cancel();
        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => call);

        CarriesNothing(e);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        var reads = store.Reads;
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().SetAsync("k", "v"));
        Assert.Equal(reads, store.Reads);
        Assert.Equal(1, handler.Requests);
        // The read of the body ran under the call's token, which ended it.
        await handler.Body.Ended.Task;
    }

    [Fact(Timeout = 10_000)]
    public async Task WithoutAStoreTheseAnswersAreTheErrorsTheyWere()
    {
        using var server = new RawServer(ShortBody);
        using var cut = new LoomClient(Protection.Options(null, baseUrl: server.Url));
        var e = await Assert.ThrowsAsync<LoomException>(() => cut.GetAsync("k"));
        Assert.Equal("UNREACHABLE", e.Code);

        using var stalled = new LoomClient(
            Protection.Options(null, timeout: TimeSpan.FromMilliseconds(200)),
            new HttpClient(new StalledBody()) { Timeout = Timeout.InfiniteTimeSpan });
        e = await Assert.ThrowsAsync<LoomException>(() => stalled.GetAsync("k"));
        Assert.Equal("TIMEOUT", e.Code);
    }

    [Fact]
    public async Task AnUnreachableServerWithAStoreIsTheErrorItWas()
    {
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        var port = ((IPEndPoint)listener.LocalEndpoint).Port;
        listener.Stop();
        var store = new RecordingStore();
        using var client = new LoomClient(Protection.Options(store, baseUrl: $"http://127.0.0.1:{port}"));
        var e = await Assert.ThrowsAsync<LoomException>(() => client.GetAsync("k"));

        Assert.Equal("UNREACHABLE", e.Code);
        Assert.Equal(0, e.Status);
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    // The handler never answers: the call ends at its Timeout, then at the caller's cancellation.
    [Fact(Timeout = 10_000)]
    public async Task ACallThatEndsBeforeItsHeadWithAStoreIsTheErrorItWas()
    {
        _stub.Hang = true;
        var store = new RecordingStore();
        LoomClient Timed(ISessionProtectionStore? with) => new(
            Protection.Options(with, timeout: TimeSpan.FromMilliseconds(200)),
            new HttpClient(_stub) { Timeout = Timeout.InfiniteTimeSpan });

        var without = await Assert.ThrowsAsync<LoomException>(() => Timed(null).GetAsync("k"));
        var e = await Assert.ThrowsAsync<LoomException>(() => Timed(store).GetAsync("k"));
        Assert.Equal("TIMEOUT", e.Code);
        Assert.Equal(0, e.Status);
        Assert.Equal((without.Code, without.Status, without.Message), (e.Code, e.Status, e.Message));
        Assert.Equal(without.InnerException?.GetType(), e.InnerException?.GetType());

        using var cancel = new CancellationTokenSource(TimeSpan.FromMilliseconds(200));
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Client(store).GetAsync("k", cancellationToken: cancel.Token));

        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Theory]
    [InlineData(204, "BAD_RESPONSE")]
    [InlineData(304, "")]
    public async Task AnEmpty204Or304MarksNothing(int status, string code)
    {
        var store = new RecordingStore();
        _stub.Answer(status, "");
        var e = await Assert.ThrowsAsync<LoomException>(() => Client(store).GetAsync("k"));

        Assert.Equal(code, e.Code);
        Assert.Equal(status, e.Status);
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task CleanAnswersNeverCallTheStore()
    {
        var store = new RecordingStore();
        var client = Client(store);
        _stub.Answer(200, """{"found":true,"value":"v","mirrored":false}""");
        Assert.True((await client.GetAsync("k")).Found);
        _stub.Answer(200, """{"results":[{"memory_key":"a"}]}""");
        Assert.Single((await client.SearchAsync("q", 5)).Hits);
        _stub.Answer(404, """{"detail":{"code":"NOT_FOUND","message":"no such key"}}""");
        Assert.Equal("NOT_FOUND", (await Assert.ThrowsAsync<LoomException>(() => client.DeleteAsync("k"))).Code);

        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task ANumberOfAnySizeIsNotARefusal()
    {
        var store = new RecordingStore();
        _stub.Answer(200, """{"found":true,"value":1e999}""");
        var r = await Client(store).GetAsync("k");

        Assert.True(r.Found);
        Assert.Equal("1e999", r.Value!.Value.GetRawText());
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    // Each body is a raw string, so its escapes reach the wire as escapes.
    [Theory]
    [InlineData("""{"found":true,"value":"a\ud800b"}""", "a\uFFFDb")]
    [InlineData("""{"found":true,"value":"\ud83d\ude00"}""", "\U0001F600")]
    [InlineData("""{"found":true,"value":"A\uD83D\uDE00"}""", "A\U0001F600")]
    [InlineData("""{"found":true,"value":"A\uDBFFB"}""", "A\ufffdB")]
    [InlineData("""{"found":true,"value":"\\ud800"}""", "\\ud800")]
    public async Task TheCallerGetsTheTextTheCheckRead(string body, string value)
    {
        var store = new RecordingStore();
        var client = new LoomClient(Protection.Options(store), new HttpClient(new Bytes(Encoding.UTF8.GetBytes(body))));
        var r = await client.GetAsync("k");

        Assert.Equal(value, r.Value!.Value.GetString());
        Assert.Equal(0, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task EveryCallOfAnAutomaticClientIsRefusedWhileProtected()
    {
        _stub.Answer(200, "{}");
        var client = Client(new RecordingStore(SessionProtectionState.Protected));
        var automatic = client.WithAutomaticCapture();

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.SetAsync("k", "v"));
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.GetAsync("k"));
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.CallAsync("help.get"));
        // WithRun passes the automatic mark on.
        var e = await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().WithRun("r").SetAsync("k", "v"));
        Assert.Equal("Automatic session capture is suppressed", e.Message);
        Assert.Empty(_stub.Seen);

        // What an agent chose goes on.
        await client.SetAsync("k", "v");
        Assert.Single(_stub.Seen);
    }

    [Fact]
    public async Task AnAutomaticCallOnACleanStoreIsSent()
    {
        _stub.Answer(200, "{}");
        var store = new RecordingStore();
        var automatic = Client(store).WithAutomaticCapture();
        await automatic.SetAsync("k", "v");
        await automatic.SetAsync("k", "v");

        Assert.Equal(2, _stub.Seen.Count);
        Assert.Equal(2, store.Reads);
        Assert.Equal(0, store.Marks);
    }

    [Fact]
    public async Task AnAutomaticCallIsRefusedWhenTheStoreCannotBeRead()
    {
        var store = new RecordingStore { ReadFails = new IOException("the state is missing") };
        var automatic = Client(store).WithAutomaticCapture();
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.SetAsync("k", "v"));
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.SetAsync("k", "v"));

        Assert.Empty(_stub.Seen);
        Assert.Equal(1, store.Reads);
    }

    [Theory]
    [InlineData(default(SessionProtectionState))]
    [InlineData((SessionProtectionState)7)]
    public async Task OnlyCleanIsClean(SessionProtectionState state)
    {
        // A state nobody set reads as protected.
        Assert.Equal(SessionProtectionState.Protected, default(SessionProtectionState));
        var automatic = Client(new RecordingStore(state)).WithAutomaticCapture();
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic.GetAsync("k"));
        Assert.Empty(_stub.Seen);
    }

    [Fact]
    public void WithAutomaticCaptureNeedsAStore()
    {
        var e = Assert.Throws<InvalidOperationException>(() => Client(null).WithAutomaticCapture());
        Assert.Equal("WithAutomaticCapture needs a SessionProtection store", e.Message);
    }

    [Fact]
    public async Task AMirroredAnswerStopsLaterAutomaticCallsOfEveryCopy()
    {
        var store = new RecordingStore();
        var parent = Client(store);
        var madeBefore = parent.WithAutomaticCapture();
        _stub.Answer(200, Mirrored);
        Assert.True((await parent.GetAsync("k")).Found);
        var reads = store.Reads;

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => parent.WithRun("r").WithAutomaticCapture().SetAsync("k", "v"));
        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => madeBefore.SetAsync("k", "v"));
        Assert.Single(_stub.Seen);
        Assert.Equal(reads, store.Reads);
    }

    [Fact]
    public async Task AFailedMarkStillStopsLaterAutomaticCapture()
    {
        var store = new RecordingStore { MarkChangesNothing = true };
        var client = Client(store);
        _stub.Answer(200, Mirrored);
        await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));
        var reads = store.Reads;

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().SetAsync("k", "v"));
        Assert.Single(_stub.Seen);
        Assert.Equal(reads, store.Reads);
    }

    [Fact(Timeout = 10_000)]
    public async Task AnAutomaticCallDuringAMarkInFlightIsNotSent()
    {
        var gate = Gate();
        var store = new RecordingStore { MarkGate = gate, MarkChangesNothing = true };
        var client = Client(store);
        _stub.Answer(200, Mirrored);

        var marked = client.GetAsync("k");
        await store.MarkBegan.Task;
        var automatic = client.WithAutomaticCapture().SetAsync("k", "v");
        gate.SetResult();

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => automatic);
        await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => marked);
        Assert.Single(_stub.Seen);
    }

    [Fact(Timeout = 10_000)]
    public async Task AnAutomaticCallCancelledWhileTheStoreIsReadSendsNothingAndLatchesNothing()
    {
        var gate = Gate();
        var store = new RecordingStore { ReadGate = gate };
        var automatic = Client(store).WithAutomaticCapture();
        _stub.Answer(200, "{}");
        using var cancel = new CancellationTokenSource();

        var call = automatic.SetAsync("k", "v", cancellationToken: cancel.Token);
        await store.ReadBegan.Task;
        cancel.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => call);
        Assert.Empty(_stub.Seen);

        gate.SetResult();
        await automatic.SetAsync("k", "v");
        Assert.Equal(2, store.Reads);
        Assert.Single(_stub.Seen);
    }

    [Fact(Timeout = 10_000)]
    public async Task AnAutomaticCallWhoseStoreReadOutlastsTheTimeoutIsATimeoutAndSendsNothing()
    {
        var gate = Gate();
        var store = new RecordingStore { ReadGate = gate };
        _stub.Answer(200, "{}");
        // One second: the call after the gate opens runs under the same Timeout and has to fit in it.
        var automatic = new LoomClient(
            Protection.Options(store, timeout: TimeSpan.FromSeconds(1)),
            new HttpClient(_stub) { Timeout = Timeout.InfiniteTimeSpan }).WithAutomaticCapture();

        var e = await Assert.ThrowsAsync<LoomException>(() => automatic.SetAsync("k", "v"));
        Assert.Equal("TIMEOUT", e.Code);
        Assert.Equal(0, e.Status);
        Assert.Empty(_stub.Seen);

        gate.SetResult();
        await automatic.SetAsync("k", "v");
        Assert.Equal(2, store.Reads);
        Assert.Single(_stub.Seen);
    }

    [Fact(Timeout = 10_000)]
    public async Task AStoreThatNeverAnswersHoldsACallNoLongerThanItsTimeout()
    {
        var store = new RecordingStore { MarkGate = Gate() };
        _stub.Answer(200, Mirrored);
        var client = new LoomClient(
            Protection.Options(store, timeout: TimeSpan.FromMilliseconds(300)),
            new HttpClient(_stub) { Timeout = Timeout.InfiniteTimeSpan });

        var e = await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));
        CarriesNothing(e);
        Assert.Equal(1, store.Marks);

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().SetAsync("k", "v"));
        Assert.Equal(0, store.Reads);
        Assert.Single(_stub.Seen);
    }

    [Fact(Timeout = 10_000)]
    public async Task AMarkThatOutlastsItsCallStillLands()
    {
        var gate = Gate();
        var store = new RecordingStore { MarkGate = gate };
        _stub.Answer(200, Mirrored);
        var client = new LoomClient(
            Protection.Options(store, timeout: TimeSpan.FromMilliseconds(300)),
            new HttpClient(_stub) { Timeout = Timeout.InfiniteTimeSpan });
        await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));
        Assert.Equal(SessionProtectionState.Clean, store.State);

        // The client stopped waiting; the store's own task goes on and stores the state.
        gate.SetResult();
        await store.MarkEnded.Task;
        Assert.Equal(SessionProtectionState.Protected, store.State);
    }

    // The four waits the client ends at the call's deadline: the store's read before an automatic
    // call, its mark, its read after a mark, and the body of an answer. Each task faults after
    // its call ended.
    [Theory(Timeout = 30_000)]
    [InlineData("read")]
    [InlineData("mark")]
    [InlineData("confirm")]
    [InlineData("body")]
    public async Task ATaskThatFaultsAfterItsCallEndedIsNotLeftUnobserved(string slow)
    {
        var late = new LateFault();
        var control = new LateFault();
        var unobserved = new ConcurrentBag<Guid>();
        void Record(object? sender, UnobservedTaskExceptionEventArgs args)
        {
            foreach (var id in LateFault.Ids(args.Exception))
            {
                unobserved.Add(id);
            }
        }

        TaskScheduler.UnobservedTaskException += Record;
        try
        {
            await EndsBeforeItsTaskAsync(slow, late);
            late.Fault();
            // A task nothing reads: a collection that finalizes abandoned tasks reports it.
            control.Fault();
            for (var pass = 0; pass < 20 && !unobserved.Contains(control.Id); pass++)
            {
                GC.Collect();
                GC.WaitForPendingFinalizers();
            }

            Assert.Contains(control.Id, unobserved);
            Assert.DoesNotContain(late.Id, unobserved);
        }
        finally
        {
            TaskScheduler.UnobservedTaskException -= Record;
        }
    }

    // One call that ends while the task named by slow is still running: at its Timeout, or, for
    // the read before an automatic call, at the caller's cancellation.
    private async Task EndsBeforeItsTaskAsync(string slow, LateFault late)
    {
        var options = Protection.Options(new SlowStore(slow, late), timeout: slow == "read" ? null : TimeSpan.FromMilliseconds(200));
        _stub.Answer(200, Mirrored);
        HttpMessageHandler handler = slow == "body" ? new Head(new SlowContent(late)) : _stub;
        var client = new LoomClient(options, new HttpClient(handler) { Timeout = Timeout.InfiniteTimeSpan });
        if (slow != "read")
        {
            await Assert.ThrowsAsync<SessionProtectionUnavailableException>(() => client.GetAsync("k"));
            return;
        }
        // The exception of a read that was cut short names the wait it ended, and that wait holds
        // the store's task. The call is made and cancelled on a thread of its own, so nothing
        // holds the exception, or the task, once that thread has ended.
        string? ended = null;
        var thread = new Thread(() =>
        {
            using var cancel = new CancellationTokenSource();
            var call = client.WithAutomaticCapture().SetAsync("k", "v", cancellationToken: cancel.Token);
            cancel.Cancel();
            try
            {
                call.GetAwaiter().GetResult();
                ended = "answered";
            }
            catch (Exception e)
            {
                // The kind only: the exception itself is not kept.
                ended = e is OperationCanceledException ? "cancelled" : e.GetType().Name;
            }
        });
        thread.Start();
        thread.Join();
        Assert.Equal("cancelled", ended);
        Assert.Empty(_stub.Seen);
    }

    [Fact(Timeout = 30_000)]
    public async Task ConcurrentCallsWithOneMirroredAnswerStopEveryLaterCapture()
    {
        var store = new RecordingStore();
        var handler = new OneMirrored(markedCall: 50);
        var client = new LoomClient(Protection.Options(store), new HttpClient(handler));

        await Task.WhenAll(Enumerable.Range(0, 100).Select(_ => client.GetAsync("k")));
        Assert.Equal(100, handler.Calls);

        await Assert.ThrowsAsync<AutomaticCaptureSuppressedException>(() => client.WithAutomaticCapture().SetAsync("k", "v"));
        Assert.True(store.Marks >= 1);
        Assert.Equal(SessionProtectionState.Protected, store.State);
        Assert.Equal(100, handler.Calls);
    }
}

/// <summary>The options of a test client, with the store and the declaration given.</summary>
internal static class Protection
{
    public static LoomClientOptions Options(
        ISessionProtectionStore? store, bool declare = false, string baseUrl = "http://loom.test", TimeSpan? timeout = null) => new()
        {
            BaseUrl = baseUrl,
            Token = "",
            Org = "dev",
            Namespace = "local",
            Agent = "dotnet-test",
            Timeout = timeout ?? TimeSpan.FromSeconds(30),
            SessionProtection = store,
            DeclareSessionProtection = declare,
        };
}

/// <summary>A store in memory that counts its calls and can fail, change nothing or wait on a gate.</summary>
internal sealed class RecordingStore(SessionProtectionState state = SessionProtectionState.Clean) : ISessionProtectionStore
{
    private int _state = (int)state;
    private int _reads;
    private int _marks;

    public SessionProtectionState State => (SessionProtectionState)Volatile.Read(ref _state);

    public int Reads => Volatile.Read(ref _reads);

    public int Marks => Volatile.Read(ref _marks);

    public Exception? ReadFails { get; init; }

    public Exception? MarkFails { get; init; }

    /// <summary>MarkAsync completes and leaves the state as it was.</summary>
    public bool MarkChangesNothing { get; init; }

    /// <summary>Holds each read until it completes.</summary>
    public TaskCompletionSource? ReadGate { get; init; }

    /// <summary>Holds each mark until it completes.</summary>
    public TaskCompletionSource? MarkGate { get; init; }

    public TaskCompletionSource ReadBegan { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

    public TaskCompletionSource MarkBegan { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

    /// <summary>Completes when a mark has stored its state.</summary>
    public TaskCompletionSource MarkEnded { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

    public async Task<SessionProtectionState> ReadAsync()
    {
        Interlocked.Increment(ref _reads);
        ReadBegan.TrySetResult();
        if (ReadGate is not null)
        {
            await ReadGate.Task;
        }
        return ReadFails is null ? State : throw ReadFails;
    }

    public async Task MarkAsync()
    {
        Interlocked.Increment(ref _marks);
        MarkBegan.TrySetResult();
        if (MarkGate is not null)
        {
            await MarkGate.Task;
        }
        if (MarkFails is not null)
        {
            throw MarkFails;
        }
        if (!MarkChangesNothing)
        {
            Volatile.Write(ref _state, (int)SessionProtectionState.Protected);
        }
        MarkEnded.TrySetResult();
    }
}

/// <summary>A store whose methods are not async: each throws before it returns a task, or returns none.</summary>
internal sealed class NoTaskStore(bool returnsNull) : ISessionProtectionStore
{
    private int _reads;
    private int _marks;

    public int Reads => Volatile.Read(ref _reads);

    public int Marks => Volatile.Read(ref _marks);

    public Task<SessionProtectionState> ReadAsync()
    {
        Interlocked.Increment(ref _reads);
        return returnsNull ? null! : throw new IOException("private words of the store");
    }

    public Task MarkAsync()
    {
        Interlocked.Increment(ref _marks);
        return returnsNull ? null! : throw new IOException("private words of the store");
    }
}

/// <summary>A task that is still running when its call ends, and faults when the test says so.</summary>
internal sealed class LateFault
{
    // Completed in line, and dropped as it faults, so nothing but the client could still hold the task.
    private TaskCompletionSource<SessionProtectionState>? _pending = new();

    public Guid Id { get; } = Guid.NewGuid();

    public Task<SessionProtectionState> Task => _pending!.Task;

    public void Fault() => Interlocked.Exchange(ref _pending, null)!.SetException(new LateFaultException(Id));

    /// <summary>The late faults an exception holds, at any depth.</summary>
    public static IEnumerable<Guid> Ids(Exception? e)
    {
        for (; e is not null; e = e.InnerException)
        {
            if (e is LateFaultException fault)
            {
                yield return fault.Id;
            }
            if (e is AggregateException several)
            {
                foreach (var id in several.InnerExceptions.SelectMany(Ids))
                {
                    yield return id;
                }
                yield break;
            }
        }
    }

    private sealed class LateFaultException(Guid id) : Exception("the task faulted after its call ended")
    {
        public Guid Id { get; } = id;
    }
}

/// <summary>A store one of whose tasks is a <see cref="LateFault"/>: its read, its mark, or its read after a mark.</summary>
internal sealed class SlowStore(string slow, LateFault late) : ISessionProtectionStore
{
    public Task<SessionProtectionState> ReadAsync() =>
        slow is "read" or "confirm" ? late.Task : Task.FromResult(SessionProtectionState.Clean);

    public Task MarkAsync() => slow == "mark" ? late.Task : Task.CompletedTask;
}

/// <summary>A body whose read is a <see cref="LateFault"/>.</summary>
internal sealed class SlowContent(LateFault late) : HttpContent
{
    protected override Task SerializeToStreamAsync(Stream stream, TransportContext? context) => late.Task;

    protected override bool TryComputeLength(out long length)
    {
        length = 0;
        return false;
    }
}

/// <summary>A transport that answers the head of a 200 at once, with the body given.</summary>
internal sealed class Head(HttpContent body) : HttpMessageHandler
{
    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken) =>
        Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = body });
}

/// <summary>A body that its content writes to the stream in the way named.</summary>
internal sealed class WrittenContent(string how) : HttpContent
{
    public static byte[] Body { get; } = Encoding.ASCII.GetBytes("""{"found":true,"value":"private words"}""");

    protected override Task SerializeToStreamAsync(Stream stream, TransportContext? context)
    {
        switch (how)
        {
            case "byte":
                foreach (var one in Body)
                {
                    stream.WriteByte(one);
                }
                return Task.CompletedTask;
            case "span":
                stream.Write(Body.AsSpan());
                return Task.CompletedTask;
            case "array":
                stream.Write(Body, 0, Body.Length);
                return Task.CompletedTask;
            case "array-async":
                return stream.WriteAsync(Body, 0, Body.Length);
            default:
                return stream.WriteAsync(Body.AsMemory()).AsTask();
        }
    }

    protected override bool TryComputeLength(out long length)
    {
        length = 0;
        return false;
    }
}

/// <summary>
/// A transport that waits until its call is cancelled and then fails as a cancelled call whose
/// cause is an answer that is not HTTP.
/// </summary>
internal sealed class NotHttpOnceCancelled(TaskCompletionSource began) : HttpMessageHandler
{
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var cancelled = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var registration = cancellationToken.Register(() => cancelled.TrySetResult());
        began.TrySetResult();
        await cancelled.Task;
        const string text = "Received an invalid status line: 'private words'";
        throw new TaskCanceledException(text, new HttpRequestException(HttpRequestError.InvalidResponse, text));
    }
}

/// <summary>
/// A connection that hands over a line that is not HTTP once it is closed. The runtime's handler
/// closes the connection of a call that is cancelled.
/// </summary>
internal sealed class LineOnceClosed(TaskCompletionSource began) : Stream
{
    private readonly TaskCompletionSource _closed = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private int _sent;

    public override bool CanRead => true;

    public override bool CanSeek => false;

    public override bool CanWrite => true;

    public override long Length => throw new NotSupportedException();

    public override long Position
    {
        get => throw new NotSupportedException();
        set => throw new NotSupportedException();
    }

    public override void Flush()
    {
    }

    public override Task FlushAsync(CancellationToken cancellationToken) => Task.CompletedTask;

    public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();

    public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();

    public override void SetLength(long value) => throw new NotSupportedException();

    public override void Write(byte[] buffer, int offset, int count)
    {
    }

    public override ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken cancellationToken = default) => ValueTask.CompletedTask;

    public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
    {
        began.TrySetResult();
        await _closed.Task;
        if (Interlocked.Exchange(ref _sent, 1) == 1)
        {
            return 0;
        }
        return Encoding.ASCII.GetBytes("private words from the peer\r\n\r\n", buffer.Span);
    }

    protected override void Dispose(bool disposing) => _closed.TrySetResult();
}

/// <summary>A transport whose answer's head arrives and whose body never does.</summary>
internal sealed class StalledBody : HttpMessageHandler
{
    private int _requests;

    public StalledContent Body { get; } = new();

    public int Requests => Volatile.Read(ref _requests);

    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        Interlocked.Increment(ref _requests);
        return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = Body });
    }
}

/// <summary>A body that waits on the token of its read and never finishes.</summary>
internal sealed class StalledContent : HttpContent
{
    public TaskCompletionSource Began { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

    /// <summary>Completes when the token of the read has ended it.</summary>
    public TaskCompletionSource Ended { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

    protected override Task SerializeToStreamAsync(Stream stream, TransportContext? context) =>
        SerializeToStreamAsync(stream, context, CancellationToken.None);

    protected override async Task SerializeToStreamAsync(Stream stream, TransportContext? context, CancellationToken cancellationToken)
    {
        Began.TrySetResult();
        try
        {
            await Task.Delay(Timeout.Infinite, cancellationToken);
        }
        finally
        {
            Ended.TrySetResult();
        }
    }

    protected override bool TryComputeLength(out long length)
    {
        length = 0;
        return false;
    }
}

/// <summary>
/// A local socket that reads one request, sends its canned bytes, then sends nothing and keeps the
/// connection open until the peer closes it.
/// </summary>
internal sealed class HoldingServer : IDisposable
{
    private readonly TcpListener _listener = new(IPAddress.Loopback, 0);

    public HoldingServer(string answer)
    {
        _listener.Start();
        Closed = ServeAsync(Encoding.ASCII.GetBytes(answer));
    }

    public string Url => $"http://127.0.0.1:{((IPEndPoint)_listener.LocalEndpoint).Port}";

    /// <summary>Completes when the peer has closed the connection; faults when it sent no request.</summary>
    public Task Closed { get; }

    public void Dispose() => _listener.Stop();

    private async Task ServeAsync(byte[] answer)
    {
        using var connection = await _listener.AcceptTcpClientAsync();
        var stream = connection.GetStream();
        var buffer = new byte[4096];
        var head = new StringBuilder();
        while (!head.ToString().Contains("\r\n\r\n"))
        {
            var n = await stream.ReadAsync(buffer);
            if (n == 0)
            {
                throw new IOException("the peer closed the connection before it sent a request");
            }
            head.Append(Encoding.ASCII.GetString(buffer, 0, n));
        }
        await stream.WriteAsync(answer);
        try
        {
            // What is left of the request, then nothing until the peer closes: a read of nothing.
            while (await stream.ReadAsync(buffer) > 0)
            {
            }
        }
        catch (IOException)
        {
            // A reset closes the connection too.
        }
    }
}

/// <summary>A transport that counts its calls under Interlocked and marks one answer as mirrored.</summary>
internal sealed class OneMirrored(int markedCall) : HttpMessageHandler
{
    private int _calls;

    public int Calls => Volatile.Read(ref _calls);

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var call = Interlocked.Increment(ref _calls);
        // Off the caller's thread, so the hundred calls overlap.
        await Task.Yield();
        var body = call == markedCall ? """{"found":true,"mirrored":true}""" : """{"found":false}""";
        return new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent(body, Encoding.UTF8, "application/json") };
    }
}
