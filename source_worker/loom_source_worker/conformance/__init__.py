"""The conformance harness: it proves the capability words a reader's spec claims on the
spec's recorded fixtures, bound to the spec's digest, and live against its upstream."""

from .fake_upstream import Fault, Faults, FixtureMiss, Recorded
from .fixtures import FixtureRefused, FixtureSet, Manifest, fixtures_digest, load_fixtures
from .harness import (
    CapabilityResult,
    CheckResult,
    IdentityReader,
    LiveOperation,
    ReaderFactory,
    Subject,
    WordResult,
    qualify,
    run,
)
from .spec import WORDS, Conformance, Word

__all__ = [
    "WORDS",
    "CapabilityResult",
    "CheckResult",
    "Conformance",
    "Fault",
    "Faults",
    "FixtureMiss",
    "FixtureRefused",
    "FixtureSet",
    "IdentityReader",
    "LiveOperation",
    "Manifest",
    "ReaderFactory",
    "Recorded",
    "Subject",
    "Word",
    "WordResult",
    "fixtures_digest",
    "load_fixtures",
    "qualify",
    "run",
]
