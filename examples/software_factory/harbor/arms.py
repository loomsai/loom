"""Treatment identities shared by execution, audits and presentation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Arm:
    index_tier: str | None
    history_seeded: bool
    label: str

    @property
    def memory_enabled(self):
        return self.history_seeded

    @property
    def mode(self):
        return "natural" if self.index_tier else "baseline"

    def identity(self):
        return {
            "mode": self.mode,
            "index_tier": self.index_tier,
            "memory_enabled": self.memory_enabled,
        }


PRIMARY = {
    "baseline": Arm(None, False, "No Loom"),
    "loom-treesitter": Arm("treesitter", False, "Loom + tree-sitter"),
    "loom-treesitter-memory": Arm("treesitter", True, "Loom + tree-sitter + historical memory"),
    "loom-scip": Arm("scip", False, "Loom + SCIP"),
    "loom-scip-memory": Arm("scip", True, "Loom + SCIP + historical memory"),
}
EFFICIENCY_TARGET = 0.20


def validate_schedule(rows):
    """Reject incomplete rounds, reordered arm batches and changed treatments."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("Freeze a nonempty five-arm schedule")
    tasks = sorted({row["task_id"] for row in rows})
    pilot = any("pilot" in row for row in rows)
    if pilot and (len(tasks) != 1 or any(row.get("pilot") is not True for row in rows)):
        raise ValueError("A pilot requires one scenario and an explicit marker on every arm")
    repeats = range(1 if pilot and len(rows) == len(PRIMARY) else 3)
    expected = {(task, repeat, arm) for task in tasks for repeat in repeats for arm in PRIMARY}
    actual = [(row["task_id"], row["repeat"], row["arm"]) for row in rows]
    if len(actual) != len(expected) or set(actual) != expected:
        raise ValueError("Keep every scenario, repeat and arm in the evaluation design")
    for order, row in enumerate(rows):
        if (
            type(row["order"]) is not int
            or type(row.get("memory_enabled")) is not bool
            or row["order"] != order
            or type(row["repeat"]) is not int
            or any(row.get(key) != value for key, value in PRIMARY[row["arm"]].identity().items())
        ):
            raise ValueError("Scheduled treatment identity or order differs")
    batch_size = len(PRIMARY)
    task_order = [row["task_id"] for row in rows[: len(tasks) * batch_size : batch_size]]
    ordered = [(task, repeat, arm) for repeat in repeats for task in task_order for arm in PRIMARY]
    if set(task_order) != set(tasks) or actual != ordered:
        raise ValueError("Every round must follow the same five-arm order for each scenario")
    return tasks


def contrasts():
    """Keep memory's incremental effect separate from the code-index effect."""
    return (
        *((name, "baseline") for name in PRIMARY if name != "baseline"),
        ("loom-treesitter-memory", "loom-treesitter"),
        ("loom-scip-memory", "loom-scip"),
        ("loom-scip", "loom-treesitter"),
        ("loom-scip-memory", "loom-treesitter-memory"),
    )


# The corrections study: one series of tasks per arm and repeat, each attempt
# continuing the series' own memory. Its arms differ in which of the plugin's two
# capture channels write the series namespace.


@dataclass(frozen=True)
class StudyArm:
    label: str
    plugin: bool  # the Loom plugin loaded into every `claude` process
    session_memory: bool  # LOOM_SESSION_MEMORY on: extraction and evidence windows
    recording: bool  # conversation.set_logging on for the series namespace

    @property
    def memory_enabled(self):
        return self.session_memory or self.recording

    @property
    def mode(self):
        return "natural" if self.plugin else "baseline"

    def identity(self):
        return {
            "mode": self.mode,
            "plugin": self.plugin,
            "session_memory": self.session_memory,
            "recording": self.recording,
        }


STUDY_ARMS = {
    "no-loom": StudyArm("No Loom", False, False, False),
    "session-memory": StudyArm("Session memory (default)", True, True, False),
    "recording-only": StudyArm("Recording only", True, False, True),
    "both": StudyArm("Session memory + recording", True, True, True),
}
SERIES_TASKS = 8  # tasks per series, in base-commit order
SERIES_REPEATS = 5  # the default of `launch.py run --study corrections --repeats`


def series_id(repository: str, arm: str, repeat: int) -> str:
    return f"{repository}:{arm}:r{repeat}"


def validate_series_schedule(rows, *, base_order):
    """Refuse a corrections schedule unless its rows run repeat -> task (base-commit
    order) -> arm (STUDY_ARMS order), hold every (repeat, task, arm) once, and
    carry the series id, the task's position and the arm's identity."""
    if not isinstance(rows, list) or not rows or not base_order:
        raise ValueError("Freeze a nonempty corrections schedule")
    repository, first = rows[0].get("repository"), rows[0].get("repeat")
    repeats = sorted({row.get("repeat") for row in rows})
    if not isinstance(repository, str) or type(first) is not int:
        raise ValueError("Every corrections slot names its repository and repeat")
    expected = [
        (repeat, task, arm)
        for repeat in range(first, first + len(repeats))
        for task in base_order
        for arm in STUDY_ARMS
    ]
    actual = [(row.get("repeat"), row.get("task_id"), row.get("arm")) for row in rows]
    if actual != expected:
        raise ValueError("Corrections slots must run repeat, then task in base order, then arm")
    for order, row in enumerate(rows):
        position = base_order.index(row["task_id"]) + 1
        if (
            row.get("order") != order
            or row.get("repository") != repository
            or row.get("session_index") != position
            or row.get("series_id") != series_id(repository, row["arm"], row["repeat"])
            or any(row.get(k) != v for k, v in STUDY_ARMS[row["arm"]].identity().items())
        ):
            raise ValueError("A corrections slot's order, series or treatment differs")
    return list(base_order)
