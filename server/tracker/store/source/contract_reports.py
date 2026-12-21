"""The process-wide cache of each source's contract report: what a read
consults to project the contract's columns onto the source's own spelling,
and what the admission gate checks before it describes the schema again.
A passing report lives `tracker_contract_ttl_s`; a failing one, or one whose
feature sample could not be read, a minute.
"""

from __future__ import annotations

from server.core.ttl_cache import TtlCache
from server.settings import settings
from server.tracker.domain.contract import ContractReport

_FAILED_TTL_S = 60.0  # a fixed view is picked up within a minute


def _ttl_s() -> float:
    return max(1.0, float(settings.tracker_contract_ttl_s))


# credential -> its source's report
_reports: TtlCache[str, ContractReport] = TtlCache(
    _ttl_s, name="tracker.contract_reports", maxsize=10_000
)


def cached(credential: str) -> ContractReport | None:
    return _reports.get(credential)


def reset_for_tests() -> None:
    _reports.clear()


def remember(credential: str, report: ContractReport) -> None:
    """Cache a verdict: a fresh check's, or one obtained outside it (the
    onboarding probe just described this source with the credential being
    registered)."""
    kept = report.ok and not report.unsampled
    _reports.put(credential, report, ttl_s=None if kept else _FAILED_TTL_S)


def mark_for_tests(credential: str, report: ContractReport, ttl_s: float = 3600.0) -> None:
    _reports.put(credential, report, ttl_s=ttl_s)
