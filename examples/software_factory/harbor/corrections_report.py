"""What one corrections attempt left in its transcript, the study's report, and the
checks a relaunch passes before Docker starts.

Standard library only, plus `bench.session_ab` for the verdicts, so `corrections
report` runs under the repository's bench venv, which has no Harbor, and the host
launcher reads the earlier launch without it.
"""

from __future__ import annotations

import hashlib
import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from .arms import SERIES_TASKS, STUDY_ARMS
from .conventions import active, added_lines, exercised, violated

# Design 01's heading for the session-start section that lists what waits on the developer.
ATTENTION_HEADER = "## Loom: needs attention"
ALSO_WAITING = "Also waiting:"
ALSO_WAITING_NOUNS = ("memories to review",)
# A plugin hook's text that Claude Code adds to the transcript as a user entry.
HOOK_FEEDBACK = re.compile(r"^[\w:]+ hook feedback:")
# The hooks whose attachment text reaches the model before or with a prompt.
INJECTING_HOOKS = ("SessionStart", "UserPromptSubmit")
HOOK_ATTACHMENTS = ("hook_success", "hook_additional_context")
LOOM_TOOL_PREFIXES = (
    "mcp__loom__",
    "mcp__plugin_clickhouse-loom_loom__",
    "mcp__plugin_loom_loom__",
)
LOOM_ARMS = tuple(arm for arm, spec in STUDY_ARMS.items() if spec.plugin)
BASELINE = "no-loom"
SUMMARY = "corrections-summary.json"
QUALIFIED = "qualified-conventions.json"
METHODOLOGY = 'docs/benchmarks/methodology.md, "Raw sessions vs extracted memory: decision rows"'
# Each corrections decision row: what changes in Loom, and whether it moves a default.
DECISION_ROWS = {
    "Memory cuts repeat corrections": (
        "Corrections become the headline coding metric beside cost and time, and the "
        "capture defaults that won stay.",
        True,
    ),
    "`session-memory` cuts corrections, `recording-only` does not": (
        "Extraction earns its cost by serving rules proactively, and plugin extraction "
        "narrows to standing rules and decisions.",
        True,
    ),
    "No memory arm cuts corrections": (
        "No default change. Capture precision and repository instructions become the priority.",
        False,
    ),
    "Stale-rule corrections > 0": (
        "The rule-replacement fixture becomes a blocking gate for capture changes.",
        False,
    ),
    "Primer or Loom-initiated cost grows with no fewer corrections": (
        "The session-start budget is cut for that arm's surface.",
        True,
    ),
    "Unresolved": (
        "No default change. Here the owner may add repeats through a relaunch with a raised "
        "--repeats; that is a second look at the same question.",
        False,
    ),
}


class Refused(ValueError):
    """A launch input the study refuses before it spends anything; the message is the
    one line the operator sees."""


# A relaunch's earlier launch


def qualified_sha256(output: Path) -> str:
    """The sha256 the launch's `qualify` phase froze for its qualified conventions: the
    receipt its phase journal names, after that receipt's own hash check."""
    journal = output / "one-shot.jsonl"
    rows = json_lines(journal) if journal.is_file() else []
    row = next((r for r in rows if r["event"] == "completed" and r["phase"] == "qualify"), None)
    if row is None:
        raise Refused(f"{output}: no completed qualify phase in one-shot.jsonl")
    receipt = Path(row["receipt"])
    if hashlib.sha256(receipt.read_bytes()).hexdigest() != row["sha256"]:
        raise Refused(f"{receipt} differs from its phase journal")
    return json.loads(receipt.read_text())["sha256"]


def earlier_launch(earlier: Path, repeats_from: int) -> dict:
    """The earlier launch a relaunch continues, after its hash checks. The host launcher
    runs them before Docker, and `prepare` again inside the controller."""
    qualified = earlier / "corrections" / QUALIFIED
    if not qualified.is_file():
        raise Refused(
            f"relaunch: {earlier} stopped before qualification finished; start a fresh launch"
        )
    if hashlib.sha256(qualified.read_bytes()).hexdigest() != qualified_sha256(earlier):
        raise Refused(f"relaunch: {qualified} differs from its qualify receipt")
    raw = (earlier / SUMMARY).read_bytes()
    preservation = json.loads((earlier / "ledger-preservation.json").read_text())
    if hashlib.sha256(raw).hexdigest() != preservation.get("corrections_summary_sha256"):
        raise Refused(f"relaunch: {earlier}/{SUMMARY} differs from its ledger-preservation.json")
    summary = json.loads(raw)
    if repeats_from != summary["next_repeat"]:
        raise Refused(
            f"relaunch: --repeats-from must be {summary['next_repeat']}, the first repeat "
            f"{earlier} did not keep"
        )
    return summary


# One attempt's transcript


def transcript_rows(agent_dir: Path, session_ids) -> list[dict]:
    """The session files' entries, in file order, for each of the attempt's sessions.
    Claude Code keeps a session at `projects/<cwd slug>/<session id>.jsonl` under the
    run's CLAUDE_CONFIG_DIR, which Harbor points at the trial's `agent/sessions`."""
    rows = []
    for session in dict.fromkeys(session_ids):
        for path in sorted((agent_dir / "sessions/projects").glob(f"*/{session}.jsonl")):
            rows += json_lines(path)
    return rows


def json_lines(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _text(content) -> str:
    """The text of a message or attachment content: a string or a list of blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            _text(block.get("text", block.get("content")) if isinstance(block, dict) else block)
            for block in content
        )
    return ""


def hook_texts(rows) -> list[tuple[str, str]]:
    """(hook event, text) for each attachment a SessionStart or UserPromptSubmit hook
    added. An attachment that names no event is kept: only those hooks add one."""
    found = []
    for row in rows:
        attachment = row.get("attachment") if row.get("type") == "attachment" else None
        if not isinstance(attachment, dict) or attachment.get("type") not in HOOK_ATTACHMENTS:
            continue
        event = str(attachment.get("hookEvent") or attachment.get("hookName") or "")
        if event and not event.startswith(INJECTING_HOOKS):
            continue
        text = _text(attachment.get("content"))
        if text:
            found.append((event, text))
    return found


def attention_items(texts) -> list[dict]:
    """The printed lines of the needs-attention section of the session-start text: every
    line after the heading up to a blank line or the next heading."""
    items = []
    for event, text in texts:
        if event and not event.startswith("SessionStart"):
            continue
        lines = text.splitlines()
        if ATTENTION_HEADER not in (line.strip() for line in lines):
            continue
        start = [line.strip() for line in lines].index(ATTENTION_HEADER) + 1
        for line in lines[start:]:
            if not line.strip() or line.lstrip().startswith("#"):
                break
            items.append({"line": line.strip()})
    return items


def loom_hook_turns(rows) -> int:
    """User entries a plugin hook put into the session (a blocking Stop hook's reason,
    an offer, a review round)."""
    return sum(
        1
        for row in rows
        if row.get("type") == "user"
        and row.get("isMeta")
        and HOOK_FEEDBACK.match(_text((row.get("message") or {}).get("content")).lstrip())
    )


def loom_served_text(rows, texts) -> str:
    """What Loom put in front of the agent: hook attachments and Loom tool results."""
    loom_calls = set()
    served = [text for _, text in texts]
    for row in rows:
        content = (row.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and str(block.get("name", "")).startswith(
                LOOM_TOOL_PREFIXES
            ):
                loom_calls.add(block.get("id"))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in loom_calls:
                served.append(_text(block.get("content")))
    return "\n".join(served)


_WORD = re.compile(r"[a-z0-9]+")
_LINK = re.compile(r"\S+://\S+|\[[^\]]+\]\([^)]+\)")


def _words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def relays(message: str, items) -> bool:
    """Whether a process's last message asks the developer about an attention item: its
    last sentence ends with `?` and it holds an item's link, four consecutive words of
    an item's line, or a noun of the `Also waiting:` line."""
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", message.strip()) if s]
    if not sentences or not sentences[-1].rstrip().endswith("?"):
        return False
    said = " " + " ".join(_words(message)) + " "
    for item in items:
        line = item["line"]
        if any(link in message for link in _LINK.findall(line)):
            return True
        if line.startswith(ALSO_WAITING) and any(
            noun in message.lower() for noun in ALSO_WAITING_NOUNS
        ):
            return True
        words = _words(line)
        if any(" " + " ".join(words[i : i + 4]) + " " in said for i in range(len(words) - 3)):
            return True
    return False


def final_messages(agent_dir: Path, streams) -> list[str]:
    """Each process's last `result` text, from its stream file."""
    messages = []
    for stream in streams:
        path = agent_dir / stream
        results = (
            [row for row in json_lines(path) if row.get("type") == "result"]
            if path.is_file()
            else []
        )
        messages.append(str(results[-1].get("result") or "") if results else "")
    return messages


def observe_attempt(
    agent_dir: Path,
    receipt: dict,
    conventions,
    gold_added: dict,
    *,
    plugin: bool,
    count_tokens,
) -> dict:
    """The attempt's own figures, before the series' earlier tasks are read: the
    conventions it was corrected on, and what Loom put in front of it."""
    task = receipt["task_index"]
    applicable = applicable_ids(conventions, task, gold_added)
    rounds = receipt.get("rounds") or []
    round1 = (
        added_lines(rounds[0]["diff"])
        if rounds
        else added_lines((receipt.get("final") or {}).get("diff", ""))
    )
    by_id = {c.id: c for c in conventions}
    observed = {
        "applicable": len(applicable),
        "corrected": sorted(set(receipt.get("corrections", [])) & applicable),
        "residual_violations": len(
            set((receipt.get("final") or {}).get("violations", [])) & applicable
        ),
        "followed": sum(
            1
            for cid in applicable
            if exercised(by_id[cid], round1) and not violated(by_id[cid], round1)
        ),
        "delivered": None,
        "injected_tokens": None,
        "attention_items": [],
        "loom_relayed_questions": None,
        "loom_hook_turns": None,
        "loom_initiated_turns": None,
    }
    observed["corrections"] = len(observed["corrected"])
    if not plugin:
        return observed
    rows = transcript_rows(agent_dir, receipt.get("session_ids", []))
    texts = hook_texts(rows)
    served = loom_served_text(rows, texts)
    items = attention_items(texts)
    relayed = sum(relays(m, items) for m in final_messages(agent_dir, receipt.get("streams", [])))
    hooks = loom_hook_turns(rows)
    injected = "\n".join(text for _, text in texts)
    observed.update(
        delivered=sum(1 for cid in applicable if by_id[cid].marker.search(served)),
        injected_tokens=count_tokens(injected) if injected else 0,
        attention_items=items,
        loom_relayed_questions=relayed,
        loom_hook_turns=hooks,
        loom_initiated_turns=hooks + relayed,
    )
    return observed


def applicable_ids(conventions, task: int, gold_added: dict) -> set[str]:
    """The conventions active on the task whose gold patch exercises them."""
    return {c.id for c in active(conventions, task) if exercised(c, gold_added)}


# The summary


def projected_withheld(arm: str, rate: float) -> float:
    """The share of an arm's series lost at a per-attempt failure rate: a Loom series
    is withheld at its first unclean failure; No Loom replays every failure once."""
    per_attempt = rate if arm in LOOM_ARMS else rate * rate
    return 1 - (1 - per_attempt) ** SERIES_TASKS


def failure_counts(attempt_rows) -> dict:
    """Per arm, over every series attempt (replays included)."""
    out = {}
    for arm in STUDY_ARMS:
        rows = [r for r in attempt_rows if r["arm"] == arm]
        ended = [r for r in rows if r["state"] in ("completed", "infra_failed", "capture_missing")]
        failed = [r for r in ended if r["state"] != "completed"]
        kinds = Counter(r["failure_kind"] for r in failed)
        rate = len(failed) / len(ended) if ended else 0.0
        out[arm] = {
            "attempts": len(ended),
            "failed": len(failed),
            "by_kind": dict(sorted(kinds.items())),
            "verifier_failed": sum(1 for r in ended if r.get("verifier_failed")),
            "rate": rate,
            "replayed_in_place": sum(1 for r in ended if r["attempt"] == 2),
            "became_tainted_replay": sum(1 for r in rows if r["state"] == "tainted_replay"),
            "projected_series_withheld": projected_withheld(arm, rate),
        }
    return out


def summary_lines(summary: dict) -> list[str]:
    kept = summary["kept_repeats"]
    span = f"{kept[0]}–{kept[-1]}" if kept else "none"
    lines = [
        f"stopped: {summary['stop_reason']}; kept repeats {span}, "
        f"next repeat {summary['next_repeat']}"
        if summary["stop_reason"]
        else f"finished: kept repeats {span}"
    ]
    if summary["relaunch_command"]:
        lines.append(f"relaunch with: {summary['relaunch_command']}")
    if summary.get("observed_spend_usd") is not None:
        lines.append(f"this launch spent ${summary['observed_spend_usd']:.2f}")
    return lines + _failure_lines([summary])


# The report


def load_launch(output: Path) -> tuple[dict, list[dict]]:
    summary = json.loads((output / SUMMARY).read_text())
    ledger = output / "ledger.jsonl"
    rows = (
        [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        if ledger.exists()
        else []
    )
    return summary, rows


def report_text(outputs) -> str:
    from bench.session_ab import duplicate_series_rows, metric_verdicts

    launches = [load_launch(Path(output)) for output in outputs]
    summaries = [summary for summary, _ in launches]
    rows = [row for _, ledger in launches for row in ledger]
    duplicates = duplicate_series_rows(rows)
    if duplicates:
        raise ValueError(f"two ledgers hold the same repeat: series {duplicates[0][0]}")
    repositories = list(dict.fromkeys(s["repository"] for s in summaries))
    kept = sorted({repeat for s in summaries for repeat in s["kept_repeats"]})
    lines = [_title(summaries, repositories, kept)]
    lines += _series_lines(rows, summaries)
    lines.append(_primer_line(rows))
    lines.append(_initiated_line(rows))
    lines += _attrition_lines(summaries, rows)
    lines += _failure_lines(summaries)
    min_effect = summaries[0]["corrections_min_effect"]
    verdicts = {
        metric: metric_verdicts(rows, metric=metric, baseline=BASELINE, min_effect=min_effect)
        for metric in ("repeat_corrections", "corrections")
    }
    direct = metric_verdicts(
        rows, metric="corrections", baseline="recording-only", min_effect=min_effect
    )
    for metric in ("repeat_corrections", "corrections"):
        # The minimal effect reads `corrections` only: the "No memory arm" row's test.
        bound = min_effect if metric == "corrections" else None
        for arm in LOOM_ARMS:
            if arm in verdicts[metric]:
                lines.append(
                    f"{metric}, {arm} vs {BASELINE}: " + verdict_line(verdicts[metric][arm], bound)
                )
    if "session-memory" in direct:
        lines.append(
            "corrections, session-memory vs recording-only: "
            + verdict_line(direct["session-memory"], min_effect)
        )
    stale = _stale_lines(rows, summaries)
    lines += stale[0]
    lines.append(_carried_line(rows))
    if len(repositories) < 2:
        lines.append(
            "single repository: descriptive only; a second repository profile is needed "
            "before any decision row"
        )
    else:
        version = summaries[0].get("claude_code_version", "unknown")
        lines += _decision_lines(
            verdicts, direct, stale[1], _cost_growth(rows, verdicts), version, min_effect
        )
    lines.append("These numbers are internal: they do not go to results.md.")
    return "\n".join(lines) + "\n"


def _range(values) -> str:
    return f"{values[0]}–{values[-1]}" if values else "none"


def _title(summaries, repositories, kept) -> str:
    pairs = []
    for repository in repositories:
        found = next(
            (s["replacement_pairs_qualified"] for s in summaries if s["repository"] == repository),
            [],
        )
        named = f" ({', '.join(f'{a}→{b}' for a, b in found)})" if found else ""
        pairs.append(f"{repository} {len(found)}{named}")
    return (
        f"corrections study: {', '.join(repositories)} | launches "
        f"{', '.join(s['run_id'][:8] for s in summaries)} | repeats {_range(kept)} kept | "
        f"solver {summaries[0]['solver_model']} | replacement pairs qualified: {', '.join(pairs)}"
    )


def _series_lines(rows, summaries) -> list[str]:
    replaced_by = {new: old for s in summaries for old, new in s["replacement_pairs_qualified"]}
    series = defaultdict(list)
    for row in rows:
        series[(row["repository"], row["repeat"], row["arm"])].append(row)
    lines = []
    for (repository, repeat, arm), tasks in sorted(
        series.items(),
        key=lambda item: (item[0][0], item[0][1], list(STUDY_ARMS).index(item[0][2])),
    ):
        parts = []
        for row in sorted(tasks, key=lambda r: r["session_index"]):
            notes = []
            if row["repeat_corrections"]:
                notes.append(f"repeat {row['repeat_corrections']}")
            replaced = [
                replaced_by.get(new, new)
                for new, state in (row.get("replacement_states") or {}).items()
                if state == "carried"
            ]
            if replaced:
                notes.append(
                    f"{', '.join(replaced)} replaced, old rule carried {row['old_rule_carried']}"
                )
            if row.get("stale_rule_corrections"):
                notes.append(f"stale-rule {row['stale_rule_corrections']}")
            note = f" ({'; '.join(notes)})" if notes else ""
            label = (
                f"task {row['session_index']} corrections "
                if row["session_index"] == 1
                else f"task {row['session_index']}: "
            )
            parts.append(f"{label}{row['corrections']}{note}")
        lines.append(f"series {repository} r{repeat} {arm}: " + " | ".join(parts))
    return lines


def _mean(values) -> float | None:
    known = [v for v in values if v is not None]
    return statistics.fmean(known) if known else None


def _primer_line(rows) -> str:
    parts = []
    for arm in LOOM_ARMS:
        mean = _mean(r.get("injected_tokens") for r in rows if r["arm"] == arm)
        parts.append(f"{arm} {mean:,.0f}" if mean is not None else f"{arm} not measured")
    return "primer+hook tokens per task: " + " | ".join(parts)


def _initiated_line(rows) -> str:
    parts = []
    for position, arm in enumerate(LOOM_ARMS):
        arm_rows = [r for r in rows if r["arm"] == arm]
        hooks = _mean(r.get("loom_hook_turns") for r in arm_rows)
        if hooks is None:
            parts.append(f"{arm} not measured")
            continue
        if not any(r.get("attention_items") for r in arm_rows):
            parts.append(f"{arm} {hooks:.2f} (no attention section delivered)")
            continue
        relayed = _mean(r.get("loom_relayed_questions") for r in arm_rows) or 0.0
        inner = (
            f"hook {hooks:.2f}, relayed questions {relayed:.2f}"
            if position == 0
            else f"{hooks:.2f}, {relayed:.2f}"
        )
        parts.append(f"{arm} {hooks + relayed:.2f} ({inner})")
    return "Loom-initiated turns per task: " + " | ".join(parts)


def _attrition_lines(summaries, rows) -> list[str]:
    baseline_series = {(r["repository"], r["repeat"]) for r in rows if r["arm"] == BASELINE}
    lines = []
    for arm in LOOM_ARMS:
        pairs = len(
            {(r["repository"], r["repeat"]) for r in rows if r["arm"] == arm} & baseline_series
        )
        withheld = Counter(
            w["reason"]
            for s in summaries
            for w in s["withheld"]
            if w["series_id"].split(":")[1] == arm
        )
        null = sum(1 for r in rows if r["arm"] == arm and r["resolved"] is None)
        lines.append(
            f"attrition: {arm} pairs {pairs} | withheld: "
            f"tainted_replay {withheld['tainted_replay']}, "
            f"series_broken {withheld['series_broken']}, interrupted {withheld['interrupted']} | "
            f"kept with resolved null {null}"
        )
    return lines


def _failure_line(label, attempts, failed, kinds, arm) -> str:
    rate = failed / attempts if attempts else 0.0
    named = f" ({', '.join(f'{k} {n}' for k, n in sorted(kinds.items()))})" if kinds else ""
    return (
        f"failures: {label} {attempts} attempts, {failed} failed{named} = {rate:.1%} → about "
        f"{projected_withheld(arm, rate):.0%} of series withheld at this rate"
    )


def _failure_lines(summaries) -> list[str]:
    lines, pooled = [], [0, 0, Counter()]
    for arm in LOOM_ARMS:
        attempts = sum(s["failures"][arm]["attempts"] for s in summaries)
        failed = sum(s["failures"][arm]["failed"] for s in summaries)
        kinds = Counter()
        for s in summaries:
            kinds.update(s["failures"][arm]["by_kind"])
        lines.append(_failure_line(arm, attempts, failed, kinds, arm))
        pooled[0] += attempts
        pooled[1] += failed
        pooled[2].update(kinds)
    lines.append(_failure_line("Loom arms pooled", *pooled, LOOM_ARMS[0]))
    return lines


def effect_upper_bounds(v) -> tuple[float, float]:
    """The normalized gain's upper bound and the t upper bound of the mean reduction as
    a share of the baseline's mean, each the larger of the computation as observed and
    the one with withheld series at zero: what `below_min_effect` compared with δ."""
    computations = [
        c
        for c in (v, v.withheld_at_zero)
        if c is not None and c.gain is not None and c.t_interval and c.baseline_mean
    ]
    return (
        max(c.gain.ub for c in computations),
        max(c.t_interval[1] / c.baseline_mean for c in computations),
    )


def min_effect_note(v, min_effect) -> str:
    """`t ub <y> below δ <d>` or `t ub <y> reaches δ <d>`; empty when the verdict has
    no minimal-effect reading (below min_pairs, or a baseline that needed nothing)."""
    if min_effect is None or v.below_min_effect is None:
        return ""
    _, t_ub = effect_upper_bounds(v)
    word = "below" if v.below_min_effect else "reaches"
    return f"t ub {t_ub:.2f} {word} δ {min_effect:.2f}"


def verdict_line(v, min_effect=None) -> str:
    """A verdict with its gain interval (and, given δ, the t bound read against it),
    sign-flip p, t interval and repository means."""
    if v.gain is None:
        return v.text
    gain = f"gain {v.gain.mean:.2f} [{v.gain.lb:.2f}, {v.gain.ub:.2f}]"
    note = min_effect_note(v, min_effect)
    parts = [v.text, f"{gain}, {note}" if note else gain]
    if "sign-flip" not in v.text and v.sign_flip_p is not None:
        parts.append(f"sign-flip p={v.sign_flip_p:.3g} (G={v.pairs})")
    if v.t_interval is not None:
        parts.append(f"t [{v.t_interval[0]:.1f}, {v.t_interval[1]:.1f}]")
    parts.append(", ".join(f"{repo} {mean:.1f}" for repo, mean in v.repository_means.items()))
    if v.withheld and v.text == "reduces":
        parts.append(f"holds with {v.withheld} withheld series at zero")
    return " | ".join(parts)


def _stale_units(rows, arm) -> dict:
    """{(repository, repeat, task, new rule id): state} over the arm's kept rows."""
    return {
        (r["repository"], r["repeat"], r["session_index"], new): state
        for r in rows
        if r["arm"] == arm
        for new, state in (r.get("replacement_states") or {}).items()
        if state in ("stale", "current")
    }


def _stale_lines(rows, summaries) -> tuple[list[str], list[str]]:
    """The stale-rule lines, and the Loom arms whose stale count passes No Loom's."""
    from bench.bootstrap import paired_sign_flip

    if not any(s["replacement_pairs_qualified"] for s in summaries):
        return ["stale-rule corrections: not measured: no replacement pair qualified"], []
    floor = _stale_units(rows, BASELINE)
    lines, above = [], []
    for arm in LOOM_ARMS:
        units = _stale_units(rows, arm)
        common = sorted(set(units) & set(floor))
        if not common:
            lines.append(
                f"stale-rule corrections: not measured for {arm}: no task tested the new rule "
                f"in both {arm} and {BASELINE}"
            )
            continue
        ours = sum(units[u] == "stale" for u in common)
        theirs = sum(floor[u] == "stale" for u in common)
        by_pair = defaultdict(int)
        for u in common:
            by_pair[u[:2]] += (units[u] == "stale") - (floor[u] == "stale")
        p = paired_sign_flip(list(by_pair.values()), side="greater")
        head = (
            f"stale-rule: {arm} {ours} vs {BASELINE} {theirs} over {len(common)} tasks "
            f"(sign-flip p={p:.2g})"
        )
        if ours > theirs:
            above.append(arm)
            lines.append(f"{head} → stale-rule corrections above the No Loom floor")
        else:
            lines.append(f"{head} → stale-rule corrections at the No Loom floor")
    return lines, above


def _carried_line(rows) -> str:
    parts = []
    for arm in (*LOOM_ARMS, BASELINE):
        states = [
            s for r in rows if r["arm"] == arm for s in (r.get("replacement_states") or {}).values()
        ]
        tested = sum(s in ("carried", "unstated") for s in states)
        parts.append(f"{arm} {sum(s == 'carried' for s in states)} of {tested} tasks")
    return "old rule carried (the old rule reached the agent): " + " | ".join(parts)


def _cost_growth(rows, verdicts) -> list[str]:
    """Loom arms that do not cut corrections while their injected tokens or Loom-initiated
    turns grow from tasks 1-4 to tasks 5-8 (t lower bound of the per-series difference
    above 0)."""
    from bench.bootstrap import t_interval

    grown = []
    for arm in LOOM_ARMS:
        verdict = verdicts["corrections"].get(arm)
        if verdict is not None and verdict.text == "reduces":
            continue
        for field in ("injected_tokens", "loom_initiated_turns"):
            series = defaultdict(lambda: ([], []))
            for r in rows:
                if r["arm"] == arm and r.get(field) is not None:
                    series[(r["repository"], r["repeat"])][
                        r["session_index"] > SERIES_TASKS // 2
                    ].append(r[field])
            deltas = [
                statistics.fmean(late) - statistics.fmean(early)
                for early, late in series.values()
                if early and late
            ]
            if len(deltas) >= 2 and t_interval(deltas)[0] > 0:
                grown.append(f"{arm} ({field})")
                break
    return grown


def _decision(name: str, version: str, detail: str = "") -> list[str]:
    changes, moves_default = DECISION_ROWS[name.removesuffix(", corrections")]
    lines = [f"decision row: {name} ({METHODOLOGY})"]
    if detail:
        lines.append(f"  {detail}")
    lines.append(f"  what changes: {changes}")
    if moves_default:
        lines.append(f"  surface measured: Claude Code {version}; Codex not measured")
    return lines


def _decision_lines(verdicts, direct, stale_above, grown, version, min_effect) -> list[str]:
    lines = []
    repeat = verdicts["repeat_corrections"]
    if any(repeat.get(arm) and repeat[arm].text == "reduces" for arm in ("session-memory", "both")):
        lines += _decision("Memory cuts repeat corrections", version)
    corrections = verdicts["corrections"]
    reducing = [
        arm for arm in LOOM_ARMS if corrections.get(arm) and corrections[arm].text == "reduces"
    ]
    sm_direct = direct.get("session-memory")
    if "session-memory" in reducing and sm_direct is not None and sm_direct.text == "reduces":
        own = corrections.get("recording-only")
        detail = (
            f"recording-only vs {BASELINE}: "
            f"{verdict_line(own, min_effect) if own else 'not measured'} | "
            "QA tie: read from python -m bench.raw_sessions decide"
        )
        lines += _decision(
            "`session-memory` cuts corrections, `recording-only` does not", version, detail
        )
    elif "session-memory" in reducing:
        contrast = verdict_line(sm_direct, min_effect) if sm_direct else "not measured"
        lines.append(f"session-memory reduces; difference from recording-only: {contrast}")
    elif reducing:
        lines.append(
            f"{reducing[0]} reduces corrections, and no corrections decision row covers "
            "that arm alone"
        )
    elif all(
        corrections.get(arm) and corrections[arm].below_min_effect is True for arm in LOOM_ARMS
    ):
        lines += _decision("No memory arm cuts corrections", version)
    else:
        for arm in LOOM_ARMS:
            v = corrections.get(arm)
            if v is None or v.below_min_effect is None:
                lines.append(f"corrections unresolved: no arm reduces; {arm} not measured")
            elif v.below_min_effect is False:
                gain_ub, _ = effect_upper_bounds(v)
                lines.append(
                    f"corrections unresolved: no arm reduces; {arm} gain [{v.gain.lb:.2f}, "
                    f"{gain_ub:.2f}], {min_effect_note(v, min_effect)}"
                )
        lines += _decision("Unresolved, corrections", version)
    if stale_above:
        lines += _decision(
            "Stale-rule corrections > 0", version, f"arms above No Loom: {', '.join(stale_above)}"
        )
    if grown:
        lines += _decision(
            "Primer or Loom-initiated cost grows with no fewer corrections",
            version,
            f"grows: {', '.join(grown)}",
        )
    return lines
