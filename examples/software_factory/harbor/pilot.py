"""Select the primary study's issues, or its pilot issue, in a frozen schedule."""

from .arms import PRIMARY, validate_schedule
from .live_support import schedule
from .runtime import read, write
from .source import sha


def select_primary(prepared, task_ids, output, *, seed):
    """Only the five-arm study's issues, scheduled with the suite lock's seed over those
    issues alone: the tasks a profile holds for the corrections study leave the
    primary schedule as it would be without them."""
    wanted = set(task_ids)
    if not wanted or not wanted <= set(prepared["tasks"]):
        raise ValueError("The primary tasks must name frozen evaluation scenarios")
    kept = [task_id for task_id in prepared["tasks"] if task_id in wanted]
    families = {task_id: prepared["tasks"][task_id]["scenario_family"] for task_id in kept}
    rows = schedule(sorted(kept), seed=seed, task_families=families)
    return _restrict(prepared, kept, rows, output)


def select(prepared, task_id, output, *, repeats=1):
    validate_schedule(prepared["schedule"])
    if type(repeats) is not int or repeats not in (1, 3):
        raise ValueError("Choose one or three repeats for the pilot issue")
    if task_id not in prepared["tasks"]:
        raise ValueError("The pilot task must name a frozen evaluation scenario")
    selected = {
        (row["repeat"], row["arm"]): row
        for row in prepared["schedule"]
        if row["task_id"] == task_id and row["repeat"] < repeats
    }
    arms = tuple(PRIMARY)
    rows = [
        {**selected[repeat, arm], "order": repeat * len(arms) + position, "pilot": True}
        for repeat in range(repeats)
        for position, arm in enumerate(arms)
    ]
    return _restrict(prepared, [task_id], rows, output)


def _restrict(prepared, task_ids, rows, output):
    """`prepared` holding only `task_ids` and the schedule `rows`; the issue manifest and
    reference controls are copied with only those tasks, never rewritten in place."""
    validate_schedule(rows)
    output.mkdir(parents=True, exist_ok=False)
    manifest = read(prepared["historical_manifest"])
    manifest["tasks"] = [row for row in manifest["tasks"] if row["task_id"] in task_ids]
    historical = output / "historical-manifest.json"
    controls = output / "reference-controls.json"
    write(historical, manifest)
    write(
        controls,
        [
            row
            for row in read(prepared["reference_controls_file"])
            if row["instance_id"] in task_ids
        ],
    )
    result = {
        **prepared,
        "tasks": {task_id: prepared["tasks"][task_id] for task_id in task_ids},
        "memory_histories": {
            task_id: prepared["memory_histories"][task_id] for task_id in task_ids
        },
        "schedule": rows,
        "historical_manifest": str(historical),
        "reference_controls_file": str(controls),
        "public_inputs": {
            **prepared["public_inputs"],
            str(historical): sha(historical),
            str(controls): sha(controls),
        },
    }
    write(output / "inputs.json", result)
    return result
