"""Unit tests of `run --stage skill` of the knowledge factory example: a skill revision
is saved, published and updated, and each run that fetches it holds the receipt of the
revision it was served, on a scripted server that also plays the skill operations and
the context pack. No ClickHouse and no server."""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest

from server.identity.domain.skill_format import (
    LISTING_DESCRIPTION_CHARS,
    check_package,
    code_spans,
)
from server.operations.registry import OPERATIONS_BY_NAME
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid
from tests.knowledge_factory_scripted import (
    CURATOR,
    MODEL_WRITTEN,
    ORG,
    RANK,
    READS,
    REPORTER,
    REVIEWER,
    TEAM,
    ScriptedLoom,
    actor,
    checks,
    cleanup,
    coded,
    follow_stages,
    garbled,
    lost,
    misses,
    not_routed,
    patched_example,
    read,
    refusal,
    run,
    scripted_server,
    stage,
    tokens,
)
from tests.unit.clock_fake import ManualClock

MODULE = "knowledge_factory_stage_skill.py"
STAGE = "skill"
SELECTED = ("--stage", STAGE)
SAVE, GET, DECIDE, USAGE = (f"skill.{name}" for name in ("save", "get", "decide", "usage"))
PACK, BEGIN, COMPLETE, RELIANCE = "context.pack", "run.begin", "run.complete", "run.reliance"
# The calls of one passing stage, in order, with the role that sends each.
CALLS = [
    (SAVE, CURATOR),
    (GET, REPORTER),
    (PACK, REPORTER),
    (DECIDE, CURATOR),
    (GET, REVIEWER),
    (DECIDE, REVIEWER),
    (GET, REPORTER),
    (PACK, REPORTER),
    (BEGIN, REPORTER),
    (GET, REPORTER),
    (COMPLETE, REPORTER),
    (RELIANCE, REPORTER),
    (SAVE, CURATOR),
    (GET, REPORTER),
    (GET, REVIEWER),
    (DECIDE, REVIEWER),
    (GET, REPORTER),
    (BEGIN, REPORTER),
    (GET, REPORTER),
    (COMPLETE, REPORTER),
    (RELIANCE, REPORTER),
    (USAGE, REPORTER),
]
# Each fetch a run labels, as the script names it: the fourth and the eighth `skill.get`.
LABELLED = [(STAGE, GET, 4), (STAGE, GET, 8)]
# The reads of the skill operations and the context pack: a lag serves them, as the
# reads of the shared server, from the state before the last write.
OWN_READS = frozenset({GET, USAGE, PACK})
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id"}
NAME = "weekly-report-checks"
Fault = Callable[[ScriptedLoom], Any]


def frontmatter(text: str) -> dict[str, str]:
    """The keys of a `SKILL.md` frontmatter of one `key: value` per line."""
    _, head, _ = text.split("---\n", 2)
    return dict(line.split(": ", 1) for line in head.splitlines())


class SkillLoom(ScriptedLoom):
    """The scripted server with the skill operations and the context pack's `skills`
    section. A skill is its revisions in order, each a draft until a person who
    administers the namespace and did not save it publishes it by its hash. A fetch
    that answers published text leaves a receipt under the run that labelled it and a
    row in the ledger the usage report reads, which counts a fetch from the second
    after the publication. `wrong` also names what this server gets wrong of a skill."""

    def __init__(self) -> None:
        super().__init__()
        self.state["skills"] = {}
        self.before = copy.deepcopy(self.state)
        # The clock a publication and a fetch are stamped with, in seconds.
        self.seconds: Callable[[], float] = lambda: 0.0
        # For each run that labelled a fetch, the revisions of each skill it was served.
        self.fetched: dict[str, dict[str, set[int]]] = {}
        self.ledger: list[dict[str, Any]] = []
        # This many usage reads do not hold the ledger's newest rows yet.
        self.ledger_late = 0

    def answer(self, op: str, who: dict[str, Any], call: dict[str, Any]) -> Any:
        before = self.before
        answered = super().answer(op, who, call)
        if op in OWN_READS:
            self.before = before
        return answered

    def held(self, body: Any, name: str = "") -> Any:
        return self.state["skills"].get(f"{body['namespace']}|{name or body['name']}")

    def on_skill_save(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """The next draft of the skill the frontmatter names. Files equal to the latest
        revision's answer that revision, and a skill that moved past
        `expected_revision` answers a conflict; neither stores anything."""
        text = {file["path"]: file["text"] for file in body["files"]}["SKILL.md"]
        about = frontmatter(text)
        held = self.held(body, about["name"])
        revisions = held["revisions"] if held else []
        digest = sha256(text.encode()).hexdigest()
        names = {"namespace": body["namespace"], "name": about["name"], "refusals": []}
        latest = {"revision": len(revisions), "content_sha256": digest}
        if revisions and revisions[-1]["sha256"] == digest:
            state = revisions[-1]["state"]
            return 200, {"written": False, **names, **latest, "revision_state": state}
        if body.get("expected_revision", 0) != len(revisions):
            current = {"revision": len(revisions), "content_sha256": revisions[-1]["sha256"]}
            conflict = {"written": False, "conflict": True, "current": current}
            return 200, {**conflict, **names, "revision": len(revisions)}
        if held is None:
            held = {"namespace": body["namespace"], "name": about["name"], "revisions": revisions}
            held.update(served=0, published_at={})
            self.state["skills"][f"{body['namespace']}|{about['name']}"] = held
        saved = {"text": text, "sha256": digest, "state": "draft", "author": actor(who)}
        revisions.append({**saved, "description": about["description"]})
        if "a save is served" in self.wrong:
            self.serve(held, len(revisions))
        answer = {"written": True, "revision": len(revisions), "content_sha256": digest}
        return 200, {**answer, **names, "revision_state": "draft"}

    def serve(self, held: dict[str, Any], number: int) -> None:
        """Make revision `number` the one a fetch without a revision is served."""
        for revision in held["revisions"]:
            if revision["state"] == "published":
                revision["state"] = "superseded"
        held["revisions"][number - 1]["state"] = "published"
        held["served"] = number
        held["published_at"][number] = self.seconds()

    def on_skill_get(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """A writer of the namespace reads every revision and the draft that waits, any
        other reader what was published. Text is under `content` for the served
        revision alone."""
        held = self.held(body)
        writer = self.role(who, body["namespace"]) >= RANK["writer"]
        if held is None or not (writer or held["served"]):
            return 200, {"found": False}
        names = {"found": True, "namespace": body["namespace"], "name": body["name"]}
        names["state"] = "published" if held["served"] else "unpublished"
        latest = held["revisions"][-1]
        if writer and latest["state"] == "draft":
            names["open_draft"] = {
                "revision": len(held["revisions"]),
                "content_sha256": latest["sha256"],
            }
        number = body.get("revision") or held["served"]
        leaked = not number and "a draft is served" in self.wrong
        number = number or (len(held["revisions"]) if leaked else 0)
        if not number:
            return 200, {**names, "revision": 0, "content": "", "revision_state": ""}
        if number > len(held["revisions"]):
            return 200, {"found": False}
        revision = held["revisions"][number - 1]
        published = revision["state"] == "published" or leaked
        if not (writer or revision["state"] in ("published", "superseded")):
            return 200, {"found": False}
        if published:
            self.fetch(call, who, held, number)
        text = revision["text"]
        line = f"- {body['namespace']}/{body['name']}: {revision['description']}"
        served = {"revision": number, "content_sha256": revision["sha256"], "listing_line": line}
        served.update(revision_state=revision["state"], author=revision["author"])
        served.update(content=text if published else "", unserved_content="" if published else text)
        return 200, {**names, **served}

    def fetch(self, call: Any, who: Any, held: dict[str, Any], number: int) -> None:
        """A fetch that answered published text: its receipt under the run that labelled
        it, and its row in the ledger. A lagging fetch leaves both too."""
        if call["run"] and "a fetch writes no receipt" not in self.wrong:
            other = "a receipt names another revision" in self.wrong
            served = self.fetched.setdefault(call["run"], {}).setdefault(held["name"], set())
            served.add(number + 1 if other else number)
        row = {"namespace": held["namespace"], "name": held["name"], "revision": number}
        self.ledger.append({**row, "subject": who["sub"], "at": self.seconds()})

    def on_skill_decide(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """A publish: by a person who did not save the revision, of a draft, by its
        hash. A revision that is published already answers its state."""
        held = self.held(body)
        number = body["revision"]
        if held is None or not 0 < number <= len(held["revisions"]):
            return 404, refusal("RESOURCE_NOT_FOUND")
        assert body["decision"] == "publish", body["decision"]
        revision = held["revisions"][number - 1]
        own = who["sa"] or revision["author"] == actor(who)
        if own and DECIDE not in self.wrong:
            return 403, refusal("AUTH_INSUFFICIENT")
        if revision["state"] == "draft":
            refused = self.stale("stale publish", revision["sha256"])
            if refused and body["approved_sha256"] != revision["sha256"]:
                return refused
            self.serve(held, number)
            self.audited(DECIDE, who, call)
        names = {"namespace": body["namespace"], "name": body["name"], "decision": "publish"}
        decided = {"revision": number, "content_sha256": revision["sha256"], "state": "published"}
        decided.update(revision_state=revision["state"], published_revision=held["served"])
        return 200, {**names, **decided}

    def on_skill_usage(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """For each revision that is or was published, the fetches of it from the second
        after its publication, highest revision first."""
        late = self.ledger_late > 0
        self.ledger_late -= int(late)
        held = self.held(body)
        if held is None:
            return 200, {"window_days": 30, "statement": "", "skills": []}
        fetches = []
        for number in sorted(held["published_at"], reverse=True):
            since = math.floor(held["published_at"][number]) + 1
            rows = [
                row
                for row in ([] if late else self.ledger)
                if (row["namespace"], row["name"]) == (held["namespace"], held["name"])
                and row["revision"] == number
                and row["at"] >= since
            ]
            if rows:
                counted = "usage counts no subject" not in self.wrong
                last = datetime.fromtimestamp(0, UTC) + timedelta(seconds=rows[-1]["at"])
                entry = {"revision": number, "sessions": 0, "inspector_fetches": 0}
                entry["subjects"] = len({row["subject"] for row in rows}) if counted else 0
                entry["content_sha256"] = held["revisions"][number - 1]["sha256"]
                fetches.append({**entry, "last_at": last.isoformat()})
        skill = {"namespace": held["namespace"], "name": held["name"], "fetches": fetches}
        skill.update(published_revision=held["served"], stale=[], statement="", subjects=[])
        return 200, {"window_days": 30, "statement": "", "skills": [skill]}

    def on_context_pack(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """The `skills` section alone: one line for each skill of the namespace that
        serves a revision, and a citation for each line."""
        assert body["only_sections"] == ["skills"], body
        lines, cited = [], []
        for held in self.state["skills"].values():
            listed = held["served"] and "a published skill is not listed" not in self.wrong
            if held["namespace"] != body["namespace"]:
                continue
            if listed or "a draft is listed" in self.wrong:
                revision = held["revisions"][(held["served"] or len(held["revisions"])) - 1]
                lines.append(f"- {held['namespace']}/{held['name']}: {revision['description']}")
                cited.append(f"skill:{held['namespace']}/{held['name']}")
        text = "\n".join(lines)
        block = {"label": "skills", "section": "skills", "rendered": text, "citations": cited}
        blocks = [{**block, "tokens_estimate": len(text) // 4, "source_count": len(cited)}]
        blocks = blocks if lines else []
        pack = {"rendered": text, "sections": {"skills": text} if lines else {}, "blocks": blocks}
        return 200, {**pack, "section_count": len(blocks), "token_budget": 2000}

    def on_run_reliance(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        """The run's items, with one of kind `skill` for each skill a labelled fetch was
        served: each revision is one content, the highest first."""
        late = self.receipts_late > 0
        status, answer = super().on_run_reliance(who, body, call)
        for name, numbers in ({} if late else self.fetched.get(body["run_id"], {})).items():
            revisions = [{"versions": [str(number)]} for number in sorted(numbers, reverse=True)]
            item = {"namespace": body["namespace"], "kind": "skill", "key": name}
            answer["items"].append({**item, "state": "returned", "revisions": revisions})
        return status, answer

    def on_erasure_request(self, who: Any, body: Any, call: Any) -> tuple[int, Any]:
        status, answer = super().on_erasure_request(who, body, call)
        if status == 200:
            kept = self.state["skills"].items()
            self.state["skills"] = {k: v for k, v in kept if v["namespace"] != body["scope_value"]}
        return status, answer


@pytest.fixture
def kf(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return patched_example(monkeypatch)


@pytest.fixture
def module(kf: ModuleType) -> ModuleType:
    """The stage's module as the entry loads it: the one a run of the stage runs."""
    return kf.sibling(MODULE)


@pytest.fixture
def clock(module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The stage reads the time and sleeps through a manual clock: no test waits."""
    held = ManualClock()
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=held.monotonic))
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=held.async_sleep))
    return held


def fresh(kf: ModuleType, patch: pytest.MonkeyPatch, clock: ManualClock) -> SkillLoom:
    loom = scripted_server(patch, SkillLoom)
    assert isinstance(loom, SkillLoom)
    loom.seconds = clock.monotonic
    follow_stages(kf, loom, patch)
    return loom


@pytest.fixture
def server(kf: ModuleType, clock: ManualClock, monkeypatch: pytest.MonkeyPatch) -> SkillLoom:
    return fresh(kf, monkeypatch, clock)


async def run_stage(kf: ModuleType, path: Path) -> tuple[int, dict[str, Any]]:
    return await run(kf, path, flags=SELECTED)


async def clean(kf: ModuleType, loom: ScriptedLoom, path: Path) -> int:
    loom.stage = "cleanup"
    return await cleanup(kf, path)


def staged(loom: ScriptedLoom, op: str = "") -> list[dict[str, Any]]:
    """The calls the stage sent, all of them or those of `op`."""
    return [call for call in loom.calls if call["stage"] == STAGE and op in ("", call["op"])]


def wrong(what: str) -> Fault:
    """Scripted after a call: from here on the server gets `what` wrong."""
    return lambda loom: loom.wrong.add(what)


def answered(**body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def failed(result: dict[str, Any]) -> set[str]:
    return {name for name, passed in checks(result).items() if not passed}


def overlay(kf: ModuleType) -> dict[str, Any]:
    """What the flag adds to the default loop's expected result."""
    name = OVERLAYS[kf.DEFAULT_CASE][" ".join(SELECTED)]
    assert name == kf.sibling(MODULE).FIXTURE_FILES[-1]
    return dict(json.loads((kf.FIXTURE / name).read_text())["result"])


def texts(kf: ModuleType) -> list[str]:
    """The whole `SKILL.md` of each revision of the fixture."""
    return [(kf.FIXTURE / f"stage-skill/revision-{number}.md").read_text() for number in (1, 2)]


# ---- the passing run -------------------------------------------------------------------


async def test_the_skill_stage_passes_and_its_entry_reads_exercised(
    kf: ModuleType,
    clock: ManualClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with monkeypatch.context() as patch:
        server = fresh(kf, patch, clock)
        code, result = await run_stage(kf, tmp_path / "result.json")
    printed = capsys.readouterr()
    expected = json.loads((kf.FIXTURE / "expected.json").read_text())["result"]
    over = overlay(kf)
    assert code == 0 and result["status"] == "passed"
    assert comparable(result) == overlaid(expected, over)
    assert json.loads(printed.out) == result
    said = printed.err.splitlines()
    for number in (1, 2):
        assert f"  skill: returned skill {NAME}: {number}" in said
    assert said[-1] == "16 of 28 coverage entries exercised; qualified: true"
    assert result["stages_selected"] == [STAGE]
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, STAGE]
    entry = stage(result, STAGE)
    assert entry["skill"] == {"namespace": TEAM, "name": NAME}
    # One receipt for each run, read from the run's own reliance answer.
    sessions = [call["body"]["session_id"] for call in staged(server, BEGIN)]
    assert sessions == [f"kf-{result['run']['id']}-skill-{number}" for number in (1, 2)]
    runs = [run_id for run_id, held in server.state["runs"].items() if held["status"] != "active"]
    assert entry["receipts"] == [
        {"run_id": run_id, "kind": "skill", "key": NAME, "revision": revision, "read": RELIANCE}
        for run_id, revision in zip(runs[-2:], ("1", "2"), strict=True)
    ]
    assert [(found["revision"], found["subjects"]) for found in entry["usage"]] == [(1, 1), (2, 1)]
    assert all(found["last_at"] for found in entry["usage"])
    exercised = {"kind": "extension", "exercised": True, "gates_qualified": False}
    assert result["coverage"]["skills"] == exercised
    # The overlay holds what the flag adds and nothing the default result holds as is.
    assert set(over) == {"stages_selected", "stages", "coverage", "checks"}
    assert [found["stage"] for found in over["stages"]] == [STAGE]
    assert {check["stage"] for check in over["checks"]} == {STAGE}
    assert list(over["coverage"]) == ["skills"]
    assert [(call["op"], call["subject"]) for call in staged(server)] == CALLS

    # A run without the flag names the flag, calls no skill operation and loads no module.
    loaded: list[str] = []
    sibling = kf.sibling
    monkeypatch.setattr(kf, "sibling", lambda name: loaded.append(name) or sibling(name))
    server = fresh(kf, monkeypatch, clock)
    code, result = await run(kf, tmp_path / "default.json")
    assert code == 0 and result["stages_selected"] == [] and loaded == []
    assert result["coverage"]["skills"] == {
        **exercised,
        "exercised": False,
        "needs": "--stage skill",
    }
    assert STAGE not in [found["stage"] for found in result["stages"]]
    assert not staged(server) and not server.state["skills"]
    assert not [call["op"] for call in server.calls if call["op"].startswith("skill.")]
    # A run of another case reads it as a flag of the default loop.
    assert kf.coverage("two-source", [])["skills"]["needs"] == "--case correction"


async def test_the_stage_sends_what_the_fixture_holds_and_the_hash_the_reviewer_read(
    kf: ModuleType, module: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0
    first, second = texts(kf)
    saves = [call["body"] for call in staged(server, SAVE)]
    assert [body["files"] for body in saves] == [
        [{"path": "SKILL.md", "text": text}] for text in (first, second)
    ]
    assert [body["expected_revision"] for body in saves] == [0, 1] and all(b["note"] for b in saves)
    held = server.state["skills"][f"{TEAM}|{NAME}"]
    hashes = [revision["sha256"] for revision in held["revisions"]]
    # The curator's publish names the hash its save answered, and each of the reviewer's
    # the hash its own read of the draft by its number answered.
    decides = staged(server, DECIDE)
    assert [(call["subject"], call["body"]["revision"]) for call in decides] == [
        (CURATOR, 1),
        (REVIEWER, 1),
        (REVIEWER, 2),
    ]
    assert [call["body"]["approved_sha256"] for call in decides] == [hashes[0], *hashes]
    assert all(call["body"]["decision"] == "publish" for call in decides)
    drafts = [call["body"] for call in staged(server, GET) if call["subject"] == REVIEWER]
    assert [(body["name"], body["revision"]) for body in drafts] == [(NAME, 1), (NAME, 2)]
    # The reader names no revision: it reads what is served. Its two labelled fetches
    # carry the run they were sent under, and no other call of the stage is labelled.
    reads = [call for call in staged(server, GET) if call["subject"] == REPORTER]
    assert len(reads) == 6 and not [call for call in reads if "revision" in call["body"]]
    runs = [found["run_id"] for found in stage(result, STAGE)["receipts"]]
    assert [call["run"] for call in staged(server) if call["run"]] == runs
    assert [call["run"] for call in reads if call["run"]] == runs
    for call in staged(server, PACK):
        assert call["body"]["only_sections"] == ["skills"]
    closes = [call["body"] for call in staged(server, COMPLETE)]
    assert [(b["run_id"], b["status"], b["outcome"]) for b in closes] == [
        (run_id, "completed", "none") for run_id in runs
    ]
    assert [call["body"]["name"] for call in staged(server, USAGE)] == [NAME]
    assert "by_subject" not in staged(server, USAGE)[0]["body"]
    assert module.GOAL == staged(server, BEGIN)[0]["body"]["goal"]


async def test_the_stage_has_no_mcp_half(kf: ModuleType, server: SkillLoom, tmp_path: Path) -> None:
    flags = ("--transport", "mcp", *SELECTED)
    code, result = await run(kf, tmp_path / "result.json", flags=flags)
    assert code == 0 and result["status"] == "passed"
    assert [entry["stage"] for entry in result["stages"]] == [*kf.STAGES, kf.MCP_STAGE, STAGE]
    # Every post to `/mcp` is the MCP stage's, and no call of this stage went through a tool.
    assert server.posts and {post["stage"] for post in server.posts} == {kf.MCP_STAGE}
    assert not [call for call in staged(server) if call.get("tool")]
    assert [(call["op"], call["subject"]) for call in staged(server)] == CALLS


# ---- failures ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault,failing",
    [
        ("a draft is served", "skill_draft_not_served"),
        ("a draft is listed", "skill_not_listed_before_publication"),
    ],
)
async def test_a_draft_served_before_its_publication_fails_the_stage(
    kf: ModuleType, server: SkillLoom, tmp_path: Path, fault: str, failing: str
) -> None:
    server.wrong.add(fault)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and (result["status"], entry["status"]) == ("failed", "failed")
    assert failed(result) == {failing}
    assert entry["detail"] == f"failed checks: {failing}"


async def test_a_publish_by_the_curator_that_is_accepted_fails_the_stage(
    kf: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    # The role gate of the op is off and the server admits a publish by the saver.
    server.wrong.add(DECIDE)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"curator_skill_publish_refused"}
    assert entry["detail"] == "skill.decide as curator was admitted"
    # The reviewer publishes nothing after it, and no run fetches the text.
    assert [call["subject"] for call in staged(server, DECIDE)] == [CURATOR]
    assert not staged(server, BEGIN) and entry["receipts"] == []


async def test_a_fetch_that_leaves_no_skill_receipt_fails_the_stage(
    kf: ModuleType, server: SkillLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.wrong.add("a fetch writes no receipt")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {
        f"skill_run_{number}_receipt_names_revision_{number}" for number in (1, 2)
    }
    # Nothing is filled in from the fetch, which answered the revision.
    assert entry["receipts"] == ["not_recorded", "not_recorded"]
    assert capsys.readouterr().err.count("  skill: not_recorded\n") == 2
    details = [check["detail"] for check in result["checks"] if check["name"] in failed(result)]
    assert details == ["not_recorded", "not_recorded"]
    # Each run's reliance was read for the whole wait, and the fetch was sent once.
    assert len(staged(server, RELIANCE)) == 2 * kf.VISIBILITY_READS
    assert len([call for call in staged(server, GET) if call["run"]]) == 2


async def test_a_receipt_that_names_another_revision_fails_the_stage(
    kf: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    server.wrong.add("a receipt names another revision")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {
        f"skill_run_{number}_receipt_names_revision_{number}" for number in (1, 2)
    }
    # The entry holds what the answer lists: the revision the fetch was not served.
    assert [found["revision"] for found in entry["receipts"]] == ["2", "3"]


async def test_a_run_that_holds_receipts_of_two_revisions_fails_its_receipt_check(
    kf: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    def and_the_first(loom: SkillLoom) -> None:
        # The second run's label also holds a receipt of revision 1.
        loom.fetched[loom.calls[-1]["run"]][NAME].add(1)

    server.script[LABELLED[1]] = and_the_first
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 1 and failed(result) == {"skill_run_2_receipt_names_revision_2"}
    assert stage(result, STAGE)["receipts"][1]["revision"] == "2, 1"


@pytest.mark.parametrize("lags", [False, True], ids=["read at once", "after a lagging read"])
async def test_the_second_revision_is_served_only_after_its_publication(
    kf: ModuleType, server: SkillLoom, tmp_path: Path, lags: bool
) -> None:
    # From the first run on, the server serves a revision from its save.
    server.script[(STAGE, COMPLETE, 1)] = wrong("a save is served")
    if lags:
        # The reader's first read after the second save reaches a replica without it,
        # which serves revision 1: the check is not judged on that read.
        server.script[(STAGE, SAVE, 2)] = lambda loom: loom.lag(REPORTER, GET, 1)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {
        "skill_revision_2_not_served_before_publication",
        "skill_revision_2_published",
    }
    # The reviewer publishes no revision that is not the draft it read.
    assert entry["detail"] == "revision 2 is not the draft the curator saved"
    assert [call["body"]["revision"] for call in staged(server, DECIDE)] == [1, 1]
    assert len(staged(server, BEGIN)) == 1


async def test_a_usage_read_without_a_subject_for_a_fetched_revision_fails_the_stage(
    kf: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    server.wrong.add("usage counts no subject")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert failed(result) == {"skill_usage_lists_both_fetched_revisions"}
    assert [(found["revision"], found["subjects"]) for found in entry["usage"]] == [(1, 0), (2, 0)]
    assert len(staged(server, USAGE)) == kf.VISIBILITY_READS


async def test_the_labelled_fetch_waits_a_second_after_the_publication(
    kf: ModuleType,
    module: ModuleType,
    clock: ManualClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    labelled: list[float] = []

    def stamped(loom: SkillLoom) -> None:
        labelled.append(loom.ledger[-1]["at"])

    def gaps(loom: SkillLoom) -> list[float]:
        """For each publication, the seconds from it to the fetch its run labelled."""
        published = loom.state["skills"][f"{TEAM}|{NAME}"]["published_at"]
        return [at - published[number] for number, at in zip((1, 2), labelled, strict=True)]

    with monkeypatch.context() as patch:
        server = fresh(kf, patch, clock)
        server.script[LABELLED[0]] = server.script[LABELLED[1]] = stamped
        code, _ = await run_stage(kf, tmp_path / "result.json")
        assert code == 0 and module.PUBLICATION_WAIT_S == 1.1
        assert gaps(server) == [pytest.approx(1.1)] * 2
        assert clock.sleeps == [pytest.approx(1.1)] * 2

    # Without the wait a fetch is in the second of its publication: the usage report
    # counts neither, and the stage fails.
    labelled.clear()
    monkeypatch.setattr(module, "PUBLICATION_WAIT_S", 0)
    server = fresh(kf, monkeypatch, clock)
    server.script[LABELLED[0]] = server.script[LABELLED[1]] = stamped
    code, result = await run_stage(kf, tmp_path / "sooner.json")
    assert code == 1 and gaps(server) == [0, 0]
    assert failed(result) == {"skill_usage_lists_both_fetched_revisions"}
    assert stage(result, STAGE)["usage"] == []


async def test_the_wait_counts_from_the_answer_of_the_publish(
    kf: ModuleType, module: ModuleType, clock: ManualClock, server: SkillLoom, tmp_path: Path
) -> None:
    def half_a_second(loom: SkillLoom) -> None:
        # The reads between the first publication and its run took half a second.
        clock.advance(0.5)

    server.script[(STAGE, PACK, 2)] = half_a_second
    code, _ = await run_stage(kf, tmp_path / "result.json")
    assert code == 0
    # The stage sleeps what is left of the wait, and the whole wait after the second.
    assert clock.sleeps == [pytest.approx(0.6), pytest.approx(1.1)]


async def test_the_wait_counts_from_the_read_that_shows_a_publish_with_no_usable_answer(
    kf: ModuleType, clock: ManualClock, server: SkillLoom, tmp_path: Path
) -> None:
    def recorded_later(loom: SkillLoom) -> None:
        # The server records the publication two seconds after the publish got no
        # response: the read that settles the publish shows it on its second try.
        clock.advance(2.0)
        loom.serve(loom.state["skills"][f"{TEAM}|{NAME}"], 2)

    server.script[(STAGE, DECIDE, 3)] = httpx.ReadError("the publish got no response")
    server.script[(STAGE, GET, 7)] = recorded_later
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert len(staged(server, DECIDE)) == 3
    # The second run opens the whole wait after the read that showed the publication,
    # so its fetch is in a second the usage report counts.
    assert clock.sleeps == [pytest.approx(1.1)] * 2
    published = server.state["skills"][f"{TEAM}|{NAME}"]["published_at"][2]
    counted = math.floor(published) + 1
    fetched = [row["at"] for row in server.ledger if row["revision"] == 2]
    assert [at for at in fetched if at >= counted] == [pytest.approx(published + 1.1)]
    assert [found["revision"] for found in stage(result, STAGE)["usage"]] == [1, 2]


@pytest.mark.parametrize(
    "answer,detail",
    [
        (
            {"written": False, "refusals": [{"code": "frontmatter_value"}, {"code": "file_type"}]},
            "skill.save stored no draft of revision 1: frontmatter_value, file_type",
        ),
        (
            {"written": False, "conflict": True, "revision": 3, "refusals": []},
            "skill.save stored no draft of revision 1: conflict",
        ),
        (
            {"written": True, "revision": 2, "revision_state": "draft", "refusals": []},
            "skill.save stored no draft of revision 1",
        ),
    ],
    ids=["refusals", "a conflict", "another revision"],
)
async def test_a_save_that_stores_no_draft_fails_the_stage_with_its_codes(
    kf: ModuleType, server: SkillLoom, tmp_path: Path, answer: dict[str, Any], detail: str
) -> None:
    server.script[(STAGE, SAVE, 1)] = answered(**answer)
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed" and entry["detail"] == detail
    assert failed(result) == {"skill_draft_saved"}
    saved = next(check for check in result["checks"] if check["name"] == "skill_draft_saved")
    assert saved["detail"] == detail.partition(": ")[2]
    # The save is sent once and nothing follows it.
    assert [call["op"] for call in staged(server)] == [SAVE]


async def test_a_skill_of_the_same_name_found_in_the_namespace_fails_the_first_save(
    kf: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    def held(loom: SkillLoom) -> None:
        # Another writer saved a skill of the name while the default loop ran.
        text = texts(kf)[1]
        saved = {"text": text, "sha256": "0" * 64, "state": "draft", "author": "process:other"}
        skill = {"namespace": TEAM, "name": NAME, "served": 0, "published_at": {}}
        skill["revisions"] = [{**saved, "description": frontmatter(text)["description"]}]
        loom.state["skills"][f"{TEAM}|{NAME}"] = skill

    server.script[("evidence", "run.get", 1)] = held
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 1 and failed(result) == {"skill_draft_saved"}
    assert stage(result, STAGE)["detail"].endswith(": conflict")
    assert len(server.state["skills"][f"{TEAM}|{NAME}"]["revisions"]) == 1


async def test_a_fixture_file_that_does_not_load_fails_the_stage_before_its_first_call(
    kf: ModuleType,
    module: ModuleType,
    server: SkillLoom,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "FOLDER", tmp_path / "absent")
    code, result = await run_stage(kf, tmp_path / "result.json")
    entry = stage(result, STAGE)
    assert code == 1 and entry["status"] == "failed"
    assert entry["detail"] == "the fixture of the stage did not load: FileNotFoundError"
    assert not staged(server) and all(e["status"] == "passed" for e in result["stages"][:-1])


# ---- every check has a fault -----------------------------------------------------------


def another_hash(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after a publish: the server published and answers another hash."""
    decided = {"state": "published", "published_revision": 1, "content_sha256": "0" * 64}
    return answered(namespace=TEAM, name=NAME, decision="publish", revision=1, **decided)


def not_published(loom: ScriptedLoom) -> httpx.Response:
    """Scripted after a publish: the answer says that no revision is served."""
    decided = {"state": "unpublished", "published_revision": 0, "content_sha256": ""}
    return answered(namespace=TEAM, name=NAME, decision="publish", revision=2, **decided)


def other_text(number: int) -> Fault:
    """Scripted after a labelled fetch, which left its receipt: another text is served."""
    served = {"found": True, "revision": number, "revision_state": "published"}
    return lambda loom: answered(**served, content="another text")


REFUSED_SAVE = answered(written=False, refusals=[{"code": "frontmatter_value"}])
FAULTS: list[tuple[str, tuple[str, str, int], Any, set[str]]] = [
    ("a save that is refused", (STAGE, SAVE, 1), REFUSED_SAVE, {"skill_draft_saved"}),
    (
        "a draft that a fetch is served",
        ("evidence", "run.get", 1),
        wrong("a draft is served"),
        {"skill_draft_not_served"},
    ),
    (
        "a draft that a context lists",
        ("evidence", "run.get", 1),
        wrong("a draft is listed"),
        {"skill_not_listed_before_publication"},
    ),
    (
        "a publish a writer is admitted to",
        ("evidence", "run.get", 1),
        wrong(DECIDE),
        {"curator_skill_publish_refused"},
    ),
    (
        "a publish that answers another hash",
        (STAGE, DECIDE, 2),
        another_hash,
        {"skill_revision_1_published"},
    ),
    (
        "a published skill no context lists",
        ("evidence", "run.get", 1),
        wrong("a published skill is not listed"),
        {"skill_listed_after_publication"},
    ),
    (
        "a first fetch served another text",
        LABELLED[0],
        other_text(1),
        {"skill_run_1_served_revision_1"},
    ),
    (
        "a fetch that leaves no receipt",
        ("evidence", "run.get", 1),
        wrong("a fetch writes no receipt"),
        {f"skill_run_{number}_receipt_names_revision_{number}" for number in (1, 2)},
    ),
    (
        "a second save that conflicts",
        (STAGE, SAVE, 2),
        answered(written=False, conflict=True, revision=1, refusals=[]),
        {"skill_draft_2_saved"},
    ),
    (
        "a revision served from its save",
        (STAGE, COMPLETE, 1),
        wrong("a save is served"),
        {"skill_revision_2_not_served_before_publication", "skill_revision_2_published"},
    ),
    (
        "a second publish that serves nothing",
        (STAGE, DECIDE, 3),
        not_published,
        {"skill_revision_2_published"},
    ),
    (
        "a second fetch served the first revision",
        LABELLED[1],
        other_text(1),
        {"skill_run_2_served_revision_2"},
    ),
    (
        "a usage report that counts no subject",
        ("evidence", "run.get", 1),
        wrong("usage counts no subject"),
        {"skill_usage_lists_both_fetched_revisions"},
    ),
]


@pytest.mark.parametrize("fault,after,change,failing", FAULTS, ids=[row[0] for row in FAULTS])
async def test_a_stage_skill_check_fails_when_the_server_gets_its_property_wrong(
    kf: ModuleType,
    server: SkillLoom,
    tmp_path: Path,
    fault: str,
    after: tuple[str, str, int],
    change: Any,
    failing: set[str],
) -> None:
    path = tmp_path / "result.json"
    server.script[after] = change
    code, result = await run_stage(kf, path)
    assert failed(result) == failing, fault
    assert code == 1 and stage(result, STAGE)["status"] == "failed"
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    # A write is sent once whatever the server got wrong.
    assert len(staged(server, SAVE)) <= 2 and len(staged(server, DECIDE)) <= 3
    assert await clean(kf, server, path) == 0 and not server.state["skills"]


def test_every_check_of_the_stage_skill_expected_result_has_a_fault(kf: ModuleType) -> None:
    over = overlay(kf)
    checked = {check["name"] for check in over["checks"]}
    assert set().union(*(failing for *_, failing in FAULTS)) == checked
    assert all(check["passed"] for check in over["checks"])
    assert len(checked) == len(over["checks"]) == 14


# ---- what every module of the example keeps --------------------------------------------


async def test_every_op_stage_skill_calls_is_registered_and_is_in_its_needs(
    kf: ModuleType, module: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    code, _ = await run_stage(kf, tmp_path / "result.json")
    sent = staged(server)
    assert code == 0 and {call["op"] for call in sent} == set(module.NEEDS)
    assert set(module.NEEDS) == {op for op, _ in CALLS}
    # What the SDK puts under the fields of a call.
    identity = set(server.ops("namespace.list_mine")[0]["body"])
    assert IDENTITY <= identity
    for op, fields in module.NEEDS.items():
        assert set(fields) <= set(OPERATIONS_BY_NAME[op].input_model.model_fields), op
        # Every field a call sends beside the identity is one preflight asked for, and
        # every field preflight asked for is one a call of the stage sends.
        named = {name for call in sent if call["op"] == op for name in call["body"]}
        assert named - identity <= set(fields) <= named, op
    # The probe asked for the stage's operations beside the loop's, with every field
    # either names of the three they share.
    asked = kf.merged(kf.NEEDS, module.NEEDS)
    assert asked.keys() == {*kf.NEEDS, *module.NEEDS}
    for op in (BEGIN, COMPLETE, RELIANCE):
        assert set(module.NEEDS[op]) <= set(kf.NEEDS[op]) and asked[op] == kf.NEEDS[op]
    assert set(module.NEEDS) - set(kf.NEEDS) == {SAVE, GET, DECIDE, USAGE, PACK}
    assert server.ops("ops.capabilities")


async def test_every_call_of_stage_skill_stays_in_the_runs_org_and_named_scopes(
    kf: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    path = tmp_path / "result.json"
    code, result = await run_stage(kf, path)
    assert code == 0
    sessions = {f"kf-{result['run']['id']}-skill-{number}" for number in (1, 2)}
    for call in staged(server):
        body, op = call["body"], call["op"]
        # Every call is in the team namespace of the run's org and is no one user's.
        assert (body["org"], body["namespace"], body["user_id"]) == (ORG, TEAM, "-"), op
        assert call["subject"] in (REVIEWER, CURATOR, REPORTER), op
        # Only a run's own two calls carry its session.
        in_a_run = op in (BEGIN, COMPLETE)
        assert (body["session_id"] in sessions) == in_a_run, op
        assert in_a_run or body["session_id"] == "-", op
        # Every call that names a skill names the fixture's.
        assert body.get("name", NAME) == NAME, op
    assert server.state["skills"] and list(server.state["skills"]) == [f"{TEAM}|{NAME}"]
    # The cleanup erased the skill, its two runs and their receipts with the namespace.
    assert await clean(kf, server, path) == 0
    assert not server.state["skills"] and not server.state["runs"]


async def test_stage_skill_calls_no_model_written_op_and_every_search_is_fast_and_unreranked(
    kf: ModuleType, module: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    await run_stage(kf, tmp_path / "result.json")
    assert MODEL_WRITTEN <= set(OPERATIONS_BY_NAME)
    assert not MODEL_WRITTEN & ({call["op"] for call in server.calls} | set(module.NEEDS))
    # The stage sends no search of any kind, and its context pack names no query.
    searches = {"memory.search", "search.query", "knowledge.search"}
    assert not searches & ({call["op"] for call in staged(server)} | set(module.NEEDS))
    for call in staged(server, PACK):
        assert not {"query", "situation", "include_knowledge"} & set(call["body"])


def lacking() -> list[tuple[str, str]]:
    needs = load_example(MODULE).NEEDS
    return [(op, "") for op in needs] + [
        (op, name) for op, names in needs.items() for name in names
    ]


@pytest.mark.parametrize(
    "op,name", lacking(), ids=[f"{op} {name}".strip() for op, name in lacking()]
)
async def test_an_op_or_field_of_stage_skill_missing_in_preflight_ends_unavailable_before_any_write(
    kf: ModuleType, server: SkillLoom, tmp_path: Path, op: str, name: str
) -> None:
    if name:
        server.lacks_fields.add((op, name))
    else:
        server.lacks_ops.add(op)
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 4 and result["status"] == "unavailable"
    assert misses(result) == {("field", f"{op}.{name}") if name else ("op", op)}
    assert not [call["op"] for call in server.calls if call["op"] not in READS]
    assert stage(result, STAGE)["status"] == "not_run" and not staged(server)


AFTER_THE_PROBE = [
    (STAGE, op, 1 + sum(1 for found, _ in CALLS[:at] if found == op))
    for at, (op, _) in enumerate(CALLS)
]


@pytest.mark.parametrize(
    "at", AFTER_THE_PROBE, ids=[" ".join(map(str, at)) for at in AFTER_THE_PROBE]
)
async def test_an_op_of_stage_skill_missing_after_a_passing_probe_ends_unavailable_at_its_stage(
    kf: ModuleType, server: SkillLoom, tmp_path: Path, at: tuple[str, str, int]
) -> None:
    path = tmp_path / "result.json"
    # A build that does not serve the op: a 404 without a code.
    server.script[at] = not_routed()
    code, result = await run_stage(kf, path)
    entry, op = stage(result, STAGE), at[1]
    assert code == 4 and (result["status"], entry["status"]) == ("unavailable", "unavailable")
    assert entry["detail"].startswith(f"{op} as ") and entry["detail"].endswith("404")
    assert all(found["status"] == "passed" for found in result["stages"][:-1])
    # The result file lists what the run created, and `cleanup` removes it.
    assert await clean(kf, server, path) == 0 and read(path)["cleanup"] == "completed"
    assert not server.state["rows"] and not server.state["skills"]


async def test_the_default_run_passes_when_only_an_op_of_stage_skill_is_missing(
    kf: ModuleType, module: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    only = set(module.NEEDS) - set(kf.NEEDS)
    assert only == {SAVE, GET, DECIDE, USAGE, PACK}
    server.lacks_ops |= only
    code, result = await run(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed" and not misses(result)


async def test_stage_skill_passes_when_the_first_read_after_each_write_lags(
    kf: ModuleType, server: SkillLoom, tmp_path: Path
) -> None:
    def after_a_save(loom: SkillLoom) -> None:
        # The first read of each role reaches a replica without the draft.
        loom.lag(REPORTER, GET, 1)
        loom.lag(REVIEWER, GET, 1)

    def after_a_publish(loom: SkillLoom) -> None:
        # The reader's first fetch and its first context reach a replica that serves
        # what was served before, and the run's first reliance read has no receipt.
        loom.lag(REPORTER, GET, 1)
        loom.lag(REPORTER, PACK, 1)
        loom.receipts_late = 1

    for number in (1, 2):
        server.script[(STAGE, SAVE, number)] = after_a_save
        server.script[(STAGE, DECIDE, number + 1)] = after_a_publish
    server.ledger_late = 1
    code, result = await run_stage(kf, tmp_path / "result.json")
    assert code == 0 and result["status"] == "passed"
    assert all(check["passed"] for check in result["checks"])
    # One more read for each lag that hid a write, and each write once. The lag of the
    # second context is not spent: the stage reads no context after the second publish.
    assert server.lagging[(REPORTER, GET)][1] == server.lagging[(REVIEWER, GET)][1] == 0
    assert server.lagging[(REPORTER, PACK)][1] == 1 and server.ledger_late == 0
    counts = {op: len(staged(server, op)) for op in module_ops()}
    passing = {op: sum(1 for found, _ in CALLS if found == op) for op in module_ops()}
    assert counts == {**passing, GET: passing[GET] + 6, PACK: 3, RELIANCE: 4, USAGE: 2}
    # A fetch a run labels is sent once, after a read without a label showed the
    # publication: no run holds a receipt of the revision served before.
    assert len([call for call in staged(server, GET) if call["run"]]) == 2
    assert [found["revision"] for found in stage(result, STAGE)["receipts"]] == ["1", "2"]


def module_ops() -> list[str]:
    return list(load_example(MODULE).NEEDS)


# Each write of a skill, as the script names it, with whether the server acts on it:
# the curator's publish is refused, so an answer of it that is lost settles nothing.
WRITES = [
    ((STAGE, SAVE, 1), True),
    ((STAGE, DECIDE, 1), False),
    ((STAGE, DECIDE, 2), True),
    ((STAGE, SAVE, 2), True),
    ((STAGE, DECIDE, 3), True),
]


@pytest.mark.parametrize(
    "at,acts",
    WRITES,
    ids=["the save", "the curator's publish", "the publish", "the next save", "the next publish"],
)
@pytest.mark.parametrize("how", ["lost", "a page", "a 503"])
async def test_stage_skill_never_resends_a_write_that_got_no_usable_answer(
    kf: ModuleType,
    server: SkillLoom,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    at: tuple[str, str, int],
    acts: bool,
    how: str,
) -> None:
    path = tmp_path / "result.json"
    ends = {"lost": lost, "a page": garbled, "a 503": coded(503, "BACKEND_UNAVAILABLE")}
    server.script[at] = ends[how]
    code, result = await run_stage(kf, path)
    entry, (_, op, number) = stage(result, STAGE), at
    passing = sum(1 for found, _ in CALLS if found == op)
    # A write the server made is read by its revision's number: the read settles it, and
    # the stage goes on. A 503 here is an answer of a server that did not act.
    settled = acts and how != "a 503"
    assert (code, result["status"], entry["status"]) == (
        (0, "passed", "passed") if settled else (1, "failed", "failed")
    )
    assert len(staged(server, op)) == (passing if settled else number)
    sent = [(call["subject"], json.dumps(call["body"])) for call in staged(server, op)]
    assert len(sent) == len(set(sent))
    said = f"  {op} got no usable answer; the read of the revision shows the write\n"
    assert (said in capsys.readouterr().err) == settled
    if not settled:
        assert entry["detail"].startswith(f"{op} as ")
        # The read that settles a write is repeated for the whole wait, by the role that
        # sent the write and with the revision's number.
        later = server.calls[server.calls.index(staged(server, op)[-1]) + 1 :]
        reads = [call for call in later if call["stage"] == STAGE]
        role = staged(server, op)[-1]["subject"]
        assert [call["op"] for call in reads] == [GET] * (kf.VISIBILITY_READS if acts else 0)
        assert all(call["subject"] == role and call["body"]["revision"] for call in reads)
    assert await clean(kf, server, path) == 0 and not server.state["skills"]


async def test_a_failure_at_each_call_of_stage_skill_leaves_a_result_cleanup_can_finish(
    kf: ModuleType, clock: ManualClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        passing = fresh(kf, patch, clock)
        code, _ = await run_stage(kf, tmp_path / "passing.json")
        assert code == 0
    # Each call of the stage in a passing run, as the script names it.
    each: list[tuple[str, str, int]] = []
    for call in staged(passing):
        key = (STAGE, call["op"])
        each.append((*key, 1 + sum(1 for found in each if found[:2] == key)))
    assert each == AFTER_THE_PROBE and len(each) == len(set(each)) == len(CALLS)
    for number, failing in enumerate(each):
        with monkeypatch.context() as patch:
            loom = fresh(kf, patch, clock)
            loom.script[failing] = coded(503, "BACKEND_UNAVAILABLE")
            path = tmp_path / f"result-{number}.json"
            code, result = await run_stage(kf, path)
            assert code == 1 and result["status"] == "failed", failing
            assert stage(result, STAGE)["status"] == "failed", failing
            assert await clean(kf, loom, path) == 0, failing
            assert read(path)["cleanup"] == "completed", failing
            assert not loom.state["rows"] and not loom.state["skills"], failing


async def test_no_token_reaches_the_result_or_a_stream_in_stage_skill(
    kf: ModuleType, server: SkillLoom, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "result.json"
    code, _ = await run_stage(kf, path)
    assert code == 0 and await clean(kf, server, path) == 0
    printed = capsys.readouterr()
    for secret in tokens().values():
        assert secret not in path.read_text() and secret not in printed.out + printed.err


# ---- the fixture -------------------------------------------------------------------------


def test_each_revision_of_the_fixture_is_a_whole_skill_file_the_server_accepts(
    kf: ModuleType, module: ModuleType
) -> None:
    about = json.loads((kf.FIXTURE / "stage-skill/skill.json").read_text())
    assert set(about) == {"name", "description"} and about["name"] == NAME
    # A listing line carries the description whole, and the name is a skill's name.
    assert len(about["description"]) <= LISTING_DESCRIPTION_CHARS
    assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", NAME) and len(NAME) <= 64
    first, second = texts(kf)
    for text in (first, second):
        # A frontmatter of exactly the name and the description of `skill.json`.
        assert frontmatter(text) == about and len(text) < 2000
        report = check_package([("SKILL.md", text)], TEAM)
        assert report.ok and not report.refusals and not report.findings
        assert (report.name, report.description) == (about["name"], about["description"])
        # No operation name in a code span, so a save stores no name to judge.
        assert not list(code_spans(text))
    assert first.split("---\n", 2)[2] != second.split("---\n", 2)[2]
    assert module.FIXTURE_FILES == (
        "stage-skill/skill.json",
        "stage-skill/revision-1.md",
        "stage-skill/revision-2.md",
        "stage-skill/expected.json",
    )


def test_the_fixture_of_the_stage_names_no_namespace_person_or_figure(kf: ModuleType) -> None:
    fixture, _ = kf.load_fixture()
    figures = {
        str(value)
        for name in fixture
        if name.startswith("numbers/")
        for value in fixture[name].values()
    }
    reports = fixture["expected.json"]["reports"].values()
    figures |= {str(value) for report in reports for value in report.values() if value != ""}
    figures -= {report["title"] for report in reports}
    assert len(figures) >= 6
    for name in ("skill.json", "revision-1.md", "revision-2.md"):
        text = (kf.FIXTURE / "stage-skill" / name).read_text()
        assert not [figure for figure in figures if figure in text], name
        # No namespace of a run, no subject of a token and no address.
        assert not re.search(r"kf-|sa:|@|https?://|personal-", text), name
