using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace ClickHouse.Loom;

/// <summary>
/// Decodes one answer and looks for <c>"mirrored": true</c> at each place an answer can carry it.
/// </summary>
internal static class SessionProtectionEnvelope
{
    /// <summary>The nodes one answer's walk visits.</summary>
    internal const int NodeLimit = 10_000;

    /// <summary>The UTF-8 bytes of text blocks one answer's walk reads.</summary>
    internal const int TextByteLimit = 4 * 1024 * 1024;

    // An answer is UTF-8 or it is refused: an invalid byte throws, and a byte order mark is not
    // stripped, so it reaches the parse, which refuses it.
    private static readonly UTF8Encoding Strict = new(encoderShouldEmitUTF8Identifier: false, throwOnInvalidBytes: true);

    // What a text block may carry around the object it holds: Unicode white space, U+001C to
    // U+001F, U+FEFF and NUL. The list is explicit, so it does not follow the runtime's Trim().
    private static readonly char[] Padding =
        ("\u0000\u0009\u000A\u000B\u000C\u000D\u001C\u001D\u001E\u001F\u0020\u0085\u00A0\u1680"
        + "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200A"
        + "\u2028\u2029\u202F\u205F\u3000\uFEFF").ToCharArray();

    // Each escape of a JSON text, left to right: a high and a low surrogate written as two escapes
    // stay a pair, any other surrogate escape is group 1, and every other escape is consumed whole,
    // so the backslash of an escaped backslash never starts a match.
    private static readonly Regex Escape = new(
        @"\\(?:u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|(u[dD][89a-fA-F][0-9a-fA-F]{2})|.)",
        RegexOptions.Singleline | RegexOptions.CultureInvariant | RegexOptions.NonBacktracking);

    /// <summary>The one JSON value <paramref name="body"/> holds. Throws when it is not strict UTF-8 or not one strict JSON value.</summary>
    internal static JsonElement Decode(byte[] body) => Parse(Strict.GetString(body));

    /// <summary>
    /// Whether a decoded answer carries the mark: at the top level, under <c>result</c>,
    /// <c>structuredContent</c> or <c>error.data</c>, in a row of <c>items</c>, or in the JSON object
    /// a text block of <c>content</c> holds. Throws for a mark that is not a Boolean, a text block
    /// that starts an object after its padding and is not one, and an answer past the limits.
    /// </summary>
    internal static bool IsMarked(JsonElement envelope)
    {
        var stack = new Stack<JsonElement>();
        stack.Push(envelope);
        var remaining = NodeLimit;
        var textBytes = TextByteLimit;
        while (stack.Count > 0)
        {
            remaining--;
            if (remaining < 0)
            {
                throw new SessionProtectionUnavailableException();
            }
            var item = stack.Pop();
            if (item.ValueKind != JsonValueKind.Object)
            {
                continue;
            }
            if (item.TryGetProperty("mirrored", out var mirrored))
            {
                if (mirrored.ValueKind == JsonValueKind.True)
                {
                    return true;
                }
                if (mirrored.ValueKind != JsonValueKind.False)
                {
                    throw new SessionProtectionUnavailableException();
                }
            }
            if (item.TryGetProperty("result", out var result) && result.ValueKind == JsonValueKind.Object)
            {
                stack.Push(result);
            }
            if (item.TryGetProperty("structuredContent", out var structured) && structured.ValueKind == JsonValueKind.Object)
            {
                stack.Push(structured);
            }
            if (item.TryGetProperty("error", out var failure) && failure.ValueKind == JsonValueKind.Object
                && failure.TryGetProperty("data", out var data) && data.ValueKind == JsonValueKind.Object)
            {
                stack.Push(data);
            }
            if (item.TryGetProperty("items", out var items) && items.ValueKind == JsonValueKind.Array)
            {
                if (stack.Count + items.GetArrayLength() > remaining)
                {
                    throw new SessionProtectionUnavailableException();
                }
                foreach (var row in items.EnumerateArray())
                {
                    stack.Push(row);
                }
            }
            if (!item.TryGetProperty("content", out var content) || content.ValueKind != JsonValueKind.Array)
            {
                continue;
            }
            var blocks = content.GetArrayLength();
            if (stack.Count + blocks > remaining)
            {
                throw new SessionProtectionUnavailableException();
            }
            remaining -= blocks;
            foreach (var block in content.EnumerateArray())
            {
                if (block.ValueKind != JsonValueKind.Object
                    || !block.TryGetProperty("type", out var kind) || kind.ValueKind != JsonValueKind.String || !kind.ValueEquals("text")
                    || !block.TryGetProperty("text", out var value) || value.ValueKind != JsonValueKind.String)
                {
                    continue;
                }
                var text = value.GetString()!;
                textBytes -= Encoding.UTF8.GetByteCount(text);
                if (textBytes < 0)
                {
                    throw new SessionProtectionUnavailableException();
                }
                var held = text.Trim(Padding);
                // Only a brace as the first character starts a parse, compared by its value and not by culture.
                if (held.Length > 0 && held[0] == '{')
                {
                    stack.Push(Parse(held));
                }
            }
        }
        return false;
    }

    // Strict JSON: no comment, no trailing comma, nothing after the value. A number is kept as its
    // text, so one of any size parses.
    private static JsonElement Parse(string text)
    {
        if (text.Contains("\\ud", StringComparison.OrdinalIgnoreCase))
        {
            // System.Text.Json cannot read a string that holds half of a surrogate pair, so each
            // such escape is read as U+FFFD.
            text = Escape.Replace(text, match => match.Groups[1].Success ? "\\ufffd" : match.Value);
        }
        using var doc = JsonDocument.Parse(text, Json.Document);
        return doc.RootElement.Clone();
    }
}
