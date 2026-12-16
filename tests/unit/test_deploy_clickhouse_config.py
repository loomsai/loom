"""The ClickHouse config files the dev/CI stack mounts from deploy/: each one
parses, and none grants or carries more than Loom needs."""

from __future__ import annotations

import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

CFG = Path(__file__).resolve().parents[2] / "deploy" / "clickhouse-config"


@pytest.mark.parametrize("path", sorted(CFG.glob("*.xml*")), ids=lambda p: p.name)
def test_every_config_file_parses(path: Path) -> None:
    assert ET.parse(path).getroot().tag == "clickhouse"


def test_the_loom_user_resolves_named_collections_without_reading_secrets() -> None:
    loom = ET.parse(CFG / "nlp_user_settings.xml").getroot().find("users/loom")
    assert loom is not None
    assert loom.findtext("named_collection_control") == "1"
    assert loom.find("show_named_collections_secrets") is None


def test_the_named_collections_template_carries_no_key() -> None:
    """As shipped the template defines no collection; its example reads the
    key from the environment, so no copy of it ever holds a key literal."""
    path = CFG / "named_collections.xml.template"
    assert ET.parse(path).getroot().find("named_collections") is None
    text = path.read_text(encoding="utf-8")
    assert '<api_key from_env="OPENAI_API_KEY"/>' in text
    assert "<api_key>" not in text and "REPLACE_WITH" not in text


def test_the_reader_user_can_only_select() -> None:
    """Caller-shaped reads run as loom_reader: no access management, read-only
    profile, and grants of SELECT alone."""
    root = ET.parse(CFG / "nlp_user_settings.xml").getroot()
    reader = root.find("users/loom_reader")
    assert reader is not None
    assert reader.find("access_management") is None
    assert reader.find("named_collection_control") is None
    assert reader.find("password").get("from_env") == "CLICKHOUSE_PASSWORD"
    assert root.findtext(f"profiles/{reader.findtext('profile')}/readonly") == "2"
    assert reader.findtext("quota") == "loom_tenant"
    grants = [q.text for q in reader.findall("grants/query")]
    assert grants and all(g.startswith("GRANT SELECT ON ") for g in grants)
    assert not any(" system." in g for g in grants)  # system.query_log holds every tenant's SQL


@pytest.mark.parametrize(
    ("ch_setting", "field"),
    [
        ("max_execution_time", "ch_caller_shaped_max_execution_s"),
        ("max_memory_usage", "ch_caller_shaped_max_memory_bytes"),
        ("max_rows_to_read", "ch_caller_shaped_max_rows_to_read"),
    ],
)
def test_the_reader_profile_caps_equal_the_caller_shaped_defaults(
    ch_setting: str, field: str
) -> None:
    """No statement may raise the reader's caps past Loom's own ceilings, so the
    two must not drift apart; nor lower one to 0, which ClickHouse reads as none.
    The time min is code.grep's statement floor, so its sub-second limits pass."""
    from server.code.domain.deadline import STATEMENT_FLOOR_S
    from server.settings import Settings

    root = ET.parse(CFG / "nlp_user_settings.xml").getroot()
    profile = root.find("profiles/loom_reader")
    assert profile is not None
    default = Settings.model_fields[field].default
    assert float(profile.findtext(f"constraints/{ch_setting}/max") or "nan") == default
    assert float(profile.findtext(ch_setting) or "nan") == default
    min_ = STATEMENT_FLOOR_S if ch_setting == "max_execution_time" else 1
    assert float(profile.findtext(f"constraints/{ch_setting}/min") or "nan") == min_


# The logs the file bounds: two that can quote a statement's values, and others that
# grow while the server runs, which the image also keeps with no TTL.
SYSTEM_LOGS = (
    "query_log",
    "query_views_log",
    "query_metric_log",
    "text_log",
    "trace_log",
    "part_log",
    "metric_log",
    "asynchronous_metric_log",
    "error_log",
)


def _canonical_system_logs(xml: str | None = None) -> str:
    """The file, or a copy of it, without its comments and layout."""
    if xml is None:
        return ET.canonicalize(from_file=CFG / "system_logs.xml", strip_text=True)
    return ET.canonicalize(xml, strip_text=True)


def test_each_bounded_log_keeps_30_days() -> None:
    """A refused statement's error can quote a metadata value, and erasure reaches
    neither query_log nor text_log; the others grow by the statement, the second or
    the part.
    A block turns its log on where it was off, so the file names no other log."""
    root = ET.parse(CFG / "system_logs.xml").getroot()
    ttls = {log.tag: log.findtext("ttl") for log in root}
    assert ttls == dict.fromkeys(SYSTEM_LOGS, "event_date + INTERVAL 30 DAY DELETE")


def test_the_text_log_keeps_information_and_above() -> None:
    """At the default trace level nearly every row is Trace or Debug; the server's
    log file still keeps them."""
    root = ET.parse(CFG / "system_logs.xml").getroot()
    assert root.findtext("text_log/level") == "information"


def test_the_helm_dev_clickhouse_keeps_the_same_system_logs() -> None:
    templates = CFG.parent / "helm" / "loom" / "templates"
    config = (templates / "dev-clickhouse-config.yaml").read_text(encoding="utf-8")
    pod = (templates / "dev-clickhouse.yaml").read_text(encoding="utf-8")
    block = re.search(r"^  system_logs\.xml: \|\n((?:    .*\n)+)", config, re.M)
    assert block, "the dev ClickHouse ConfigMap has no system_logs.xml"
    assert "mountPath: /etc/clickhouse-server/config.d/system_logs.xml" in pod
    assert "subPath: system_logs.xml" in pod
    assert _canonical_system_logs(block.group(1)) == _canonical_system_logs()


def _dev_clickhouse_checksum(chart: Path) -> str:
    args = ["helm", "template", "loom", str(chart), "-f", str(chart / "values-kind.yaml")]
    args += [
        "--set",
        "secrets.jwtSecret=" + "x" * 32,
        "--show-only",
        "templates/dev-clickhouse.yaml",
    ]
    out = subprocess.run(args, capture_output=True, text=True, timeout=60, check=True).stdout
    (pod,) = [doc for doc in yaml.safe_load_all(out) if doc and doc["kind"] == "StatefulSet"]
    return str(pod["spec"]["template"]["metadata"]["annotations"]["checksum/config"])


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm")
def test_the_helm_dev_clickhouse_rolls_when_its_configuration_changes(tmp_path: Path) -> None:
    """ClickHouse reads its configuration only when it starts, and a subPath mount
    never sees an update: a change to the ConfigMap's data rolls the pod, and a
    release that changes nothing in it does not."""
    chart = tmp_path / "loom"
    shutil.copytree(CFG.parent / "helm" / "loom", chart)
    before = _dev_clickhouse_checksum(chart)
    meta = chart / "Chart.yaml"
    text = meta.read_text(encoding="utf-8")
    version = re.sub(r"^(version|appVersion): .*$", r"\1: 0.0.1", text, flags=re.M)
    meta.write_text(version, encoding="utf-8")
    assert _dev_clickhouse_checksum(chart) == before
    config = chart / "templates" / "dev-clickhouse-config.yaml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("INTERVAL 30 DAY", "INTERVAL 31 DAY", 1), encoding="utf-8")
    assert _dev_clickhouse_checksum(chart) != before


def test_the_deployment_guide_shows_the_same_system_logs() -> None:
    """A self-managed server takes the guide's copy of the file."""
    guide = CFG.parents[1] / "docs" / "operations" / "deployment.md"
    _, heading, section = guide.read_text(encoding="utf-8").partition("\n### Log retention\n")
    assert heading, "the deployment guide has no log retention section"
    block = re.search(r"^```xml\n(.*?)^```$", section, re.M | re.S)
    assert block, "the log retention section shows no system_logs.xml"
    assert _canonical_system_logs(block.group(1)) == _canonical_system_logs()
