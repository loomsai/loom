"""A command line a `loom` command printed, read back as a shell and the SDK's parser
read it: the words a run of the printed line would be given."""

from __future__ import annotations

import argparse
import shlex

from loom import cli


def parsed(line: str) -> argparse.Namespace:
    """The arguments a run of `line` parses: the line split as a POSIX shell splits it,
    less its program words (`loom`, `python -m loom`). A line the parser refuses exits."""
    words = shlex.split(line)
    parser = cli.build_parser()
    args, extra = parser.parse_known_args(words[words.index("loom") + 1 :])
    cli._take_tokens(parser, args, extra)
    return args


def session_of(line: str) -> tuple[str | None, str | None, str | None]:
    """The `--org`, `--server` and `--profile` the printed command carries."""
    args = parsed(line)
    return args.org, args.server, args.profile
