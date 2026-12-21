"""A redirect as the answer of an HTTP client that follows none.

Such a client reads a redirect as an answer with its status. The HTTP library still
builds the request a redirect names once the response hooks ran, and raises for a
`Location` it builds none from, with part of that header in its text. `drop_location`
is a response hook for such a client: with it the library finds no `Location` to read,
so a redirect is an answer with its status.

The module is here because `server.cli` and `server.memory`, which builds the client of
`loom reextract`, may both import `server.core`. The SDK's transport holds the same rule
(`loom.transport.drop_location`): the SDK imports nothing of this package, and this
package installs without it. A test holds the two equal.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    import httpx

# The statuses an HTTP library answers with a second request, to the address the first
# one's `Location` names.
REDIRECTS: Final = frozenset({301, 302, 303, 307, 308})


async def drop_location(response: httpx.Response) -> None:
    """Remove the `Location` header of an answer whose status is one of `REDIRECTS`.
    Any other answer keeps its headers. A response hook of an `httpx.AsyncClient`."""
    if response.status_code in REDIRECTS:
        response.headers.pop("location", None)
