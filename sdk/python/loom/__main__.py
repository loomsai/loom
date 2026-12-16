"""`python -m loom <command>`: the commands of `loom.cli`, with only the SDK installed."""

import sys

from loom.cli import main

if __name__ == "__main__":
    sys.exit(main())
