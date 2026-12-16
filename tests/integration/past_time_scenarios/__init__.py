"""The past-time scenarios U01 to U25: one module a scenario that has a fixture, the
worked example (`oracle`), and the reviewed list of what has none (`not_applicable`)."""

from __future__ import annotations

from tests.integration.past_time_scenarios import (
    u01_employer,
    u02_late_evidence,
    u03_future_change,
    u04_same_content_twice,
    u05_temporary_override,
    u08_attribution,
    u09_unstated_dates,
    u10_what_changed,
    u11_evidence_first,
    u12_extracted_again,
    u14_a_person_decides,
    u18_event_snapshot_rule_state,
    u20_what_a_run_saw,
    u21_acting_today,
    u22_removed_content,
    u23_two_writers,
    u24_a_read_changes_no_belief,
    u25_gaps_are_said,
)
from tests.integration.past_time_scenarios._harness import Scenario

MODULES = (
    u01_employer,
    u02_late_evidence,
    u03_future_change,
    u04_same_content_twice,
    u05_temporary_override,
    u08_attribution,
    u09_unstated_dates,
    u10_what_changed,
    u11_evidence_first,
    u12_extracted_again,
    u14_a_person_decides,
    u18_event_snapshot_rule_state,
    u20_what_a_run_saw,
    u21_acting_today,
    u22_removed_content,
    u23_two_writers,
    u24_a_read_changes_no_belief,
    u25_gaps_are_said,
)
SCENARIOS: dict[str, Scenario] = {module.SCENARIO.id: module.SCENARIO for module in MODULES}
