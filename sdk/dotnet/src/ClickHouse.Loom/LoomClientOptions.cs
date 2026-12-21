namespace ClickHouse.Loom;

/// <summary>The server a <see cref="LoomClient"/> calls and the identity it stamps on every call.</summary>
public sealed class LoomClientOptions
{
    /// <summary>
    /// The server, for example <c>http://localhost:7777</c>; else <c>LOOM_BASE_URL</c>. An address
    /// that is no http(s) URL with a host, or that holds an <c>@</c>, is refused: the
    /// <see cref="LoomClient"/> constructor throws <see cref="ArgumentException"/>, whose message
    /// names the option and holds no part of the address. An <c>@</c> in a path is written
    /// <c>%40</c>.
    /// </summary>
    public string? BaseUrl { get; init; }

    /// <summary>
    /// The bearer token; else <c>LOOM_API_KEY</c>. Blank means none, as on a single-user local server.
    /// Its ends are trimmed with <see cref="string.Trim()"/>. A token that then holds a character
    /// outside printable ASCII, such as a line break inside it, is refused: the
    /// <see cref="LoomClient"/> constructor throws <see cref="ArgumentException"/>, whose message
    /// names the option and holds no part of the token.
    /// </summary>
    public string? Token { get; init; }

    public required string Org { get; init; }

    public required string Namespace { get; init; }

    public required string Agent { get; init; }

    /// <summary>How long one call may take, its answer read included (default 30 s).</summary>
    public TimeSpan Timeout { get; init; } = TimeSpan.FromSeconds(30);

    /// <summary>
    /// The application's store of whether this conversation has received mirrored content. With one,
    /// the client checks every answer before it returns it, and
    /// <see cref="LoomClient.WithAutomaticCapture"/> gives a client whose calls are refused once the
    /// store reads protected. A store alone sends no declaration.
    /// </summary>
    public ISessionProtectionStore? SessionProtection { get; init; }

    /// <summary>
    /// Sends <c>X-Loom-Session-Protection: v1</c> with every request. It needs
    /// <see cref="SessionProtection"/>: without a store the constructor throws
    /// <see cref="InvalidOperationException"/>.
    /// </summary>
    public bool DeclareSessionProtection { get; init; }
}
