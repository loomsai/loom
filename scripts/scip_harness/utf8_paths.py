"""Which names of a path list survive: the ones that are UTF-8.

An index document's path is a `string`, so no tier holds a row under a name that is
not UTF-8. Every reader of a path list in the harness takes its names through here:
`scip_to_delta.py` for the lists it is handed and the index's document paths,
`scip_ts_projects.py` for the window it selects members from, and `lib.sh` `git_paths`
(this file run as a filter, `-z` for a NUL-separated list) for every list a harness
script builds from git, before a shell step or a Python step reads it as text.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Iterator


def utf8_names(lines: Iterable[bytes]) -> Iterator[str]:
    """The lines that decode as UTF-8; each one that does not is named once on stderr."""
    for raw in lines:
        try:
            yield raw.decode("utf-8")
        except UnicodeDecodeError:
            print(
                f"scip_to_delta: warning: skipping a path that is not UTF-8: {raw!r}",
                file=sys.stderr,
            )


def main(argv: list[str] | None = None) -> int:
    """stdin to stdout, without the names that are not UTF-8: one per line, or with `-z`
    NUL-terminated, where a name may hold a newline and is carried whole."""
    nul = "-z" in (sys.argv[1:] if argv is None else argv)
    if nul:
        names = (raw for raw in sys.stdin.buffer.read().split(b"\0") if raw)
        end = b"\0"
    else:
        names = (raw.rstrip(b"\n") for raw in sys.stdin.buffer)
        end = b"\n"
    for name in utf8_names(names):
        sys.stdout.buffer.write(name.encode("utf-8") + end)
    return 0


if __name__ == "__main__":
    sys.exit(main())
