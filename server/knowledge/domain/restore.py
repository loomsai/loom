"""What a restore may show of why it refused."""

from __future__ import annotations


class RestoreRefused(RuntimeError):
    """A restore refusal: a fixed message that quotes no stored value, so it may be shown."""
