#!/usr/bin/env python3
"""Reads the per-session rows of the Loom long-task issue-fix benchmark and prints its result.

    python3 read.py rows.tsv tasks.json [--unplaced-dollars X]
    python3 read.py --selftest

rows.tsv: one line a counted session under a header of exactly these nine tab-separated columns
(one JSON object a line with the same keys is read too): task, repository, arm (N = No Loom,
L = Loom), repetition (1 to 5), dollars, wall_seconds, answered_requests, graded (yes or no),
resolved (yes or no; blank where the session is not graded). A task's repetition holds one row an
arm.
tasks.json: a list of {"id", "repository", "group" ("older" or "newer"), "graded" (true or false),
"source"}.
--unplaced-dollars: the server's model dollars that no session took. They are printed, and added
to Loom in the reading of both groups together alone.

The rule was fixed before any session ran. Each group is read alone, over its own distinct tasks:
  older   dollars per resolved issue at -10% and seconds per resolved issue at -20%;
  newer   seconds a session at -10%; dollars a session is worded lower, higher or level by its
          interval alone.
A measure with a line is "shown" when its point estimate is at or below the line and the upper end
of its interval is below 0; at or below the line with an interval that reaches 0 it "reads more
than N%, not resolved"; else "not shown".
Intervals: 2.5% and 97.5% of 10000 draws of the reading's distinct tasks with replacement, seed
20261215.
Beside each verdict: an exact paired sign-flip p over tasks. It is not part of the rule. Standard
library only.
"""

import json
import math
import random
import sys

ARMS, REPS, GROUPS = ("N", "L"), (1, 2, 3, 4, 5), ("older", "newer")
DRAWS, DRAW_SEED = 10000, 20261215
COLUMNS = (
    "task",
    "repository",
    "arm",
    "repetition",
    "dollars",
    "wall_seconds",
    "answered_requests",
    "graded",
    "resolved",
)
MEASURES = (
    "dollars_per_resolved",
    "seconds_per_resolved",
    "dollars_a_session",
    "seconds_a_session",
    "requests_a_session",
)
RULE = {
    "older": {"dollars_per_resolved": -0.10, "seconds_per_resolved": -0.20},
    "newer": {"seconds_a_session": -0.10},
}
LEVEL = {"newer": ("dollars_a_session",)}  # no line: worded by the interval alone
SAID = {
    "dollars_per_resolved": "dollars per resolved issue",
    "seconds_per_resolved": "seconds per resolved issue",
    "seconds_a_session": "seconds a session",
    "dollars_a_session": "dollars a session",
}
HEADS = {
    "older": "THE OLDER GROUP (fixes merged before 2026-07-01), read alone",
    "newer": "THE NEWER GROUP (fixes merged on or after 2026-07-01), read alone",
}
STAGE_PAIRS = tuple(
    (("N", k), ("L", k)) for k in REPS
)  # a task's repetition is read when both arms hold a session of it
FLOOR_PAIRS = (
    (("N", 1), ("N", 3)),
    (("N", 2), ("N", 4)),
)  # the noise floor: No Loom against itself
FEW = (
    "a percentile interval over five tasks is narrower than a true 95% interval "
    '(roughly 85% coverage): "shown" for the older group is read together with its '
    "noise floor (shown apart, below) "
    "and with the count of its tasks in which arm L's dollars a session are lower"
)
NO_VERDICT = (
    "the newer group's dollars and seconds per resolved issue carry NO verdict: "
    "the measure rests on a handful of resolves"
)


def load(rows_path, tasks_path):
    lines = [x for x in open(rows_path, encoding="utf-8").read().splitlines() if x.strip()]
    if lines and lines[0].split("\t")[0] == "task":
        if any(len(x.split("\t")) != len(COLUMNS) for x in lines):
            sys.exit("a line of the rows does not hold nine tab-separated cells")
        raw = [dict(zip(lines[0].split("\t"), x.split("\t"), strict=True)) for x in lines[1:]]
    else:
        raw = [json.loads(x) for x in lines]
    doc = json.load(open(tasks_path, encoding="utf-8"))
    tasks = {t["id"]: t for t in (doc["tasks"] if isinstance(doc, dict) else doc)}
    yes = lambda v: v is True or str(v).strip().lower() == "yes"  # noqa: E731
    for r in raw:  # a row with another column, or of a task the manifest does not hold, is not read
        if set(r) != set(COLUMNS) or r["task"] not in tasks or r["arm"] not in ARMS:
            sys.exit(
                f"not a row of the nine columns for a task of the manifest: {json.dumps(r)[:200]}"
            )
    S = [
        {
            "task": r["task"],
            "arm": r["arm"],
            "rep": int(r["repetition"]),
            "usd": float(r["dollars"]),
            "sec": float(r["wall_seconds"]),
            "req": int(r["answered_requests"]),
            "graded": yes(r["graded"]),
            "resolved": yes(r["resolved"]),
        }
        for r in raw
    ]
    cells = [(s["task"], s["arm"], s["rep"]) for s in S]
    if len(set(cells)) != len(cells) or any(s["rep"] not in REPS for s in S):
        sys.exit(
            "a task's repetition (1 to 5) holds one row an arm: a row is repeated or out of it"
        )
    return S, tasks


def sums(S, tasks, pairs=STAGE_PAIRS):
    """One entry a task, in the order of the ids. `below` and `above` are the two sides of a
    reading: [dollars, seconds, requests, sessions] over the task's pairs that hold both sessions,
    and [dollars, seconds, resolved, sessions] over those pairs in which the task is graded and
    both sessions hold a grade."""
    cell = {(s["task"], s["arm"], s["rep"]): s for s in S}
    out = []
    for task in sorted({s["task"] for s in S}):
        row = {
            "task": task,
            "repository": tasks[task]["repository"],
            "below": {"session": [0.0, 0.0, 0, 0], "resolved": [0.0, 0.0, 0, 0]},
            "above": {"session": [0.0, 0.0, 0, 0], "resolved": [0.0, 0.0, 0, 0]},
        }
        for lower, upper in pairs:
            both = [cell.get((task, *lower)), cell.get((task, *upper))]
            if None in both:
                continue
            for side, s in zip(("below", "above"), both, strict=True):
                a = row[side]["session"]
                a[0] += s["usd"]
                a[1] += s["sec"]
                a[2] += s["req"]
                a[3] += 1
                if tasks[task]["graded"] and all(x["graded"] for x in both):
                    b = row[side]["resolved"]
                    b[0] += s["usd"]
                    b[1] += s["sec"]
                    b[2] += int(s["resolved"])
                    b[3] += 1
        if row["below"]["session"][3]:
            out.append(row)
    return out


def _flat(t):
    return (
        *t["below"]["session"][:3],
        *t["above"]["session"][:3],
        *t["below"]["resolved"][:3],
        *t["above"]["resolved"][:3],
    )


def _measures(c, extra=0.0):
    """The five measures of the column sums: the side above over the side below, less one. None
    where a sum below is 0 or a side resolved nothing. `extra`: dollars added to the side above."""
    c = (*c[:3], c[3] + extra, *c[4:9], c[9] + extra, *c[10:]) if extra else c

    def per(up, res_up, low, res_low):
        return (up / res_up) / (low / res_low) - 1 if res_up and res_low and low else None

    return {
        "dollars_per_resolved": per(c[9], c[11], c[6], c[8]),
        "seconds_per_resolved": per(c[10], c[11], c[7], c[8]),
        "dollars_a_session": c[3] / c[0] - 1 if c[0] else None,
        "seconds_a_session": c[4] / c[1] - 1 if c[1] else None,
        "requests_a_session": c[5] / c[2] - 1 if c[2] else None,
    }


def point(tasks, extra=0.0):
    return (
        _measures(tuple(sum(c) for c in zip(*map(_flat, tasks), strict=True)), extra)
        if tasks
        else dict.fromkeys(MEASURES)
    )


def _at(values, q):
    k = q * (len(values) - 1)
    f = int(k)
    return values[f] + (values[min(f + 1, len(values) - 1)] - values[f]) * (k - f)


def intervals(tasks, extra=0.0):
    """measure -> (2.5%, 97.5%, draws with a value). One draw of the tasks gives every measure its
    value, and the generator starts anew for each reading, so a reading's interval does not depend
    on what was read before it."""
    rows, n, rng = [_flat(t) for t in tasks], len(tasks), random.Random(DRAW_SEED)
    seen = {m: [] for m in MEASURES}
    for _ in range(DRAWS):
        drawn = [rows[rng.randrange(n)] for _ in range(n)]
        got = _measures(tuple(sum(c) for c in zip(*drawn, strict=True)), extra)
        for m, v in got.items():
            if v is not None:
                seen[m].append(v)
    return {
        m: (_at(sorted(v), 0.025), _at(sorted(v), 0.975), len(v)) if v else (None, None, 0)
        for m, v in seen.items()
    }


def figure(tasks, sides=ARMS, extra=0.0):
    """A reading of a list of distinct tasks: each measure's point estimate and interval
    (fractions; no interval under three tasks), the sessions, the resolved counts and each side's
    own averages."""
    low, up = sides if sides[0] != sides[1] else ("first half", "second half")
    side = {low: "below", up: "above"}
    out = {
        "distinct_tasks": len(tasks),
        "graded_tasks": sum(bool(t["below"]["resolved"][3]) for t in tasks),
        "sessions": {a: sum(t[k]["session"][3] for t in tasks) for a, k in side.items()},
        "sessions_of_the_per_resolved_measures": {
            a: sum(t[k]["resolved"][3] for t in tasks) for a, k in side.items()
        },
        "resolved": {a: sum(t[k]["resolved"][2] for t in tasks) for a, k in side.items()},
    }
    at, ends = point(tasks, extra), intervals(tasks, extra) if len(tasks) >= 3 else {}
    for m in MEASURES:
        lo, hi, n = ends.get(m, (None, None, 0)) if at[m] is not None else (None, None, 0)
        out[m] = {"point": at[m], "low": lo, "high": hi, "draws_with_a_value": n}
    for a, k in side.items():
        n, g, res = (
            out["sessions"][a],
            out["sessions_of_the_per_resolved_measures"][a],
            out["resolved"][a],
        )
        more = extra if k == "above" else 0.0
        out[f"side_{a}"] = {
            "dollars_a_session": (sum(t[k]["session"][0] for t in tasks) + more) / n if n else None,
            "seconds_a_session": sum(t[k]["session"][1] for t in tasks) / n if n else None,
            "requests_a_session": sum(t[k]["session"][2] for t in tasks) / n if n else None,
            "dollars_per_resolved": (sum(t[k]["resolved"][0] for t in tasks) + more) / res
            if res
            else None,
            "seconds_per_resolved": sum(t[k]["resolved"][1] for t in tasks) / res if res else None,
            "resolved_of_graded_sessions": [res, g],
        }
    return out


def verdict(v, line):
    if v["point"] is None or v["point"] > line:
        return "not shown"
    return (
        "shown"
        if v["high"] is not None and v["high"] < 0
        else f"reads more than {-100 * line:.0f}%, not resolved"
    )


def level(v):
    if v["high"] is not None and v["high"] < 0:
        return "lower"
    return "higher" if v["low"] is not None and v["low"] > 0 else "level"


def decided(group, g):
    out = {m: {"line": line, "verdict": verdict(g[m], line)} for m, line in RULE[group].items()}
    out.update({m: {"line": None, "verdict": level(g[m])} for m in LEVEL.get(group, ())})
    return out


def sign_flip(tasks, measure):
    """(p, tasks): the exact two-sided paired sign-flip test over tasks on the per-task log of
    Loom's figure over No Loom's. Under no effect a task's log ratio is as likely negative as
    positive, so every pattern of signs is weighed equally; p is the share of the 2^n patterns
    whose sum is at least as far from 0 as the one seen. A per-session measure uses the task's
    sums; a per-resolved measure uses the tasks in which both arms resolved a session."""
    kind, i = (
        ("resolved" if measure.endswith("per_resolved") else "session"),
        (0 if measure.startswith("dollars") else 1),
    )
    logs = []
    for t in tasks:
        lo, up = t["below"][kind], t["above"][kind]
        if lo[i] > 0 and up[i] > 0 and (kind == "session" or (lo[2] and up[2])):
            logs.append(
                math.log((up[i] / up[2]) / (lo[i] / lo[2]))
                if kind == "resolved"
                else math.log(up[i] / lo[i])
            )
    totals = [0.0]
    for x in logs:
        totals = [s + x for s in totals] + [s - x for s in totals]
    seen = abs(sum(logs))
    return (sum(abs(s) >= seen - 1e-12 for s in totals) / len(totals) if logs else None), len(logs)


def largest_effect(tasks, measure):
    """The one task whose removal moves a measure's point estimate most, and the tasks without
    it."""
    whole, best = point(tasks)[measure], None
    for k, t in enumerate(tasks):
        v = point(tasks[:k] + tasks[k + 1 :])[measure]
        if whole is not None and v is not None and (best is None or abs(v - whole) > best[0]):
            best = (abs(v - whole), t["task"], tasks[:k] + tasks[k + 1 :])
    return (best[1], best[2]) if best else None


def read(S, tasks, unplaced=0.0):
    """The result: each group read alone, and what is shown apart, which carries no verdict."""
    mine, floor = sums(S, tasks), sums(S, tasks, FLOOR_PAIRS)
    of = lambda rows, group: [t for t in rows if tasks[t["task"]]["group"] == group]  # noqa: E731
    out = {"sessions": {a: sum(s["arm"] == a for s in S) for a in ARMS}, "groups": {}}
    out["unplaced_dollars"] = unplaced
    for group in GROUPS:
        g = figure(of(mine, group))
        out["groups"][group] = {"reading": g, "decision": decided(group, g)}
        out["groups"][group]["sign_flip"] = {
            m: sign_flip(of(mine, group), m) for m in out["groups"][group]["decision"]
        }
    older, newer = of(mine, "older"), of(mine, "newer")
    out["groups"]["older"]["tasks_in_which_arm_L_dollars_a_session_are_lower"] = [
        sum(t["above"]["session"][0] < t["below"]["session"][0] for t in older),
        len(older),
    ]
    most = (
        max(
            {t["repository"] for t in newer},
            key=lambda r: (sum(t["repository"] == r for t in newer), r),
        )
        if newer
        else None
    )
    sources = list(dict.fromkeys(tasks[t["task"]]["source"] for t in newer))
    apart = {
        "both_groups_together": figure(mine, extra=unplaced),
        "by_repository": {
            r: figure([t for t in mine if t["repository"] == r])
            for r in sorted({t["repository"] for t in mine})
        },
        "the_older_group_without_the_task_of_the_largest_effect": {},
        "the_newer_group_without_its_repository_with_the_most_tasks": {
            "repository": most,
            **figure([t for t in newer if t["repository"] != most]),
        },
        "noise_floor": {group: figure(of(floor, group), ("N", "N")) for group in GROUPS},
        "the_newer_group_by_source": {
            src: figure([t for t in newer if tasks[t["task"]]["source"] == src]) for src in sources
        },
    }
    for m in RULE["older"]:
        got = largest_effect(older, m)
        if got:
            rest = figure(got[1])
            apart["the_older_group_without_the_task_of_the_largest_effect"][m] = {
                "task": got[0],
                m: rest[m],
                "resolved": rest["resolved"],
            }
    out["apart"] = apart
    return out


def _f(v):
    if v is None or v["point"] is None:
        return "not read"
    return f"{100 * v['point']:+.1f}%" + (
        f" [{100 * v['low']:+.1f}, {100 * v['high']:+.1f}]"
        if v["low"] is not None
        else " (no interval)"
    )


def _line(name, g, sides=("No Loom", "Loom")):
    a, b = [k[len("side_") :] for k in g if k.startswith("side_")]

    def one(k):
        if not g["sessions"][k]:
            return "no session"
        s = g["side_" + k]
        said = (
            f"{s['dollars_a_session']:.3f} dollars, {s['seconds_a_session']:.0f} s "
            f"and {s['requests_a_session']:.1f} requests a session"
        )
        if g["resolved"][k]:
            said += (
                f", {s['dollars_per_resolved']:.3f} dollars "
                f"and {s['seconds_per_resolved']:.0f} s per resolved issue"
            )
        return said

    return [
        f"{name}: {g['distinct_tasks']} distinct tasks ({g['graded_tasks']} graded), "
        f"{g['sessions'][a]} sessions a side, "
        f"resolved {sides[0]} {g['resolved'][a]} / {sides[1]} {g['resolved'][b]} "
        f"of {g['sessions_of_the_per_resolved_measures'][a]} graded sessions a side",
        f"   dollars per resolved issue {_f(g['dollars_per_resolved'])}; "
        f"seconds per resolved issue {_f(g['seconds_per_resolved'])}",
        f"   dollars a session {_f(g['dollars_a_session'])}; "
        f"seconds a session {_f(g['seconds_a_session'])}; "
        f"requests a session {_f(g['requests_a_session'])}",
        f"   {sides[0]}: {one(a)}; {sides[1]}: {one(b)}",
    ]


def text(j):
    lines = [
        "Loom (arm L) against No Loom (arm N) on long issue-fix tasks, in two groups, "
        "each read alone; five counted repetitions",
        "sessions in the rows: " + ", ".join(f"{a} {n}" for a, n in j["sessions"].items()),
        f"intervals: 2.5% and 97.5% of {DRAWS} draws of a reading's distinct tasks, "
        f"seed {DRAW_SEED}",
    ]
    if j["unplaced_dollars"]:
        lines.append(
            f"the server's model dollars that no session took: {j['unplaced_dollars']:.4f} "
            "(added to Loom in the reading of both groups together alone)"
        )
    for group in GROUPS:
        G = j["groups"][group]
        lines += _line(HEADS[group], G["reading"])
        lower = G.get("tasks_in_which_arm_L_dollars_a_session_are_lower")
        lines.append(
            f"THE DECISION RULE, the {group} group: "
            + "; ".join(f"{SAID[m]}: {d['verdict'].upper()}" for m, d in G["decision"].items())
            + (
                f"; arm L's dollars a session are lower in {lower[0]} of {lower[1]} tasks"
                if lower
                else ""
            )
        )
        for m, (p, n) in G["sign_flip"].items():
            which = " in which both arms resolved a session" if m.endswith("per_resolved") else ""
            lines.append(
                "   exact paired sign-flip p over tasks, two-sided (not part of the rule), "
                f"{SAID[m]}: "
                + (
                    f"p = {p:.4f} over {n} tasks{which}; "
                    f"the smallest p {n} tasks can give is {2 / 2**n:.4f}"
                    if n
                    else f"not read: no task{which}"
                )
            )
        lines.append("   " + (FEW if group == "older" else NO_VERDICT))
    a = j["apart"]
    lines.append("SHOWN APART, never as the result:")
    lines += ["   " + x for x in _line("both groups together", a["both_groups_together"])]
    for r, g in a["by_repository"].items():
        lines += ["   " + x for x in _line(r, g)]
    for m, v in a["the_older_group_without_the_task_of_the_largest_effect"].items():
        lines.append(
            f"   the older group without {v['task']} (its removal moves {SAID[m]} most): "
            f"{SAID[m]} {_f(v[m])}, "
            f"resolved No Loom {v['resolved']['N']} / Loom {v['resolved']['L']}"
        )
    most = a["the_newer_group_without_its_repository_with_the_most_tasks"]
    lines += [
        "   " + x for x in _line(f"the newer group without the tasks of {most['repository']}", most)
    ]
    for group, g in a["noise_floor"].items():
        lines += [
            "   " + x
            for x in _line(
                f"the noise floor of the {group} group, "
                "arm N of repetitions 3 and 4 over arm N of repetitions 1 and 2",
                g,
                ("repetitions 1 and 2", "repetitions 3 and 4"),
            )
        ]
    for src, g in a["the_newer_group_by_source"].items():
        lines += ["   " + x for x in _line(f"the newer group's tasks of source {src}", g)]
    return "\n".join(lines)


def selftest():
    """Three older tasks and three newer ones in which Loom costs 0.8 of No Loom and takes 0.7 of
    its time in every session: every ratio is known by hand."""
    tasks = {
        f"{g}-{k}": {
            "id": f"{g}-{k}",
            "repository": f"r/{g}",
            "group": g,
            "graded": k != 3,
            "source": "a",
        }
        for g in GROUPS
        for k in (1, 2, 3)
    }
    S = [
        {
            "task": t,
            "arm": arm,
            "rep": rep,
            "usd": k * (1.0 if arm == "N" else 0.8),
            "sec": 100.0 * k * (1.0 if arm == "N" else 0.7),
            "req": 10 * k,
            "graded": tasks[t]["graded"],
            "resolved": tasks[t]["graded"] and not (t == "older-2" and arm == "L"),
        }
        for t in tasks
        for k in [int(t[-1])]
        for arm in ARMS
        for rep in REPS
    ]
    j = read(S, tasks)
    near = lambda x, y: abs(x - y) < 1e-9  # noqa: E731
    old, new = j["groups"]["older"], j["groups"]["newer"]
    assert near(new["reading"]["dollars_a_session"]["point"], -0.2) and near(
        new["reading"]["seconds_a_session"]["high"], -0.3
    )
    assert new["decision"] == {
        "seconds_a_session": {"line": -0.10, "verdict": "shown"},
        "dollars_a_session": {"line": None, "verdict": "lower"},
    }
    assert new["sign_flip"]["seconds_a_session"] == (
        0.25,
        3,
    )  # three tasks, all lower: 2 of the 8 sign patterns are as far from 0
    # older: task 3 is not graded; Loom resolves task 1 alone, so its dollars per resolved issue
    # are 0.8 * (1 + 2) / 5 over No Loom's (1 + 2) / 10
    assert old["reading"]["resolved"] == {"N": 10, "L": 5} and near(
        old["reading"]["dollars_per_resolved"]["point"], 0.6
    )
    assert old["decision"]["dollars_per_resolved"]["verdict"] == "not shown" and old["sign_flip"][
        "dollars_per_resolved"
    ] == (1.0, 1)
    assert old["tasks_in_which_arm_L_dollars_a_session_are_lower"] == [
        3,
        3,
    ] and "lower in 3 of 3 tasks" in text(j)
    # a session missing in one arm takes its repetition out of both arms; unplaced dollars go to
    # Loom in the reading of both groups alone
    j2 = read(
        [s for s in S if not (s["task"] == "newer-1" and s["arm"] == "L" and s["rep"] == 5)],
        tasks,
        unplaced=6.0,
    )
    assert j2["groups"]["newer"]["reading"]["sessions"] == {"N": 14, "L": 14} and near(
        j2["groups"]["newer"]["reading"]["dollars_a_session"]["point"], -0.2
    )
    assert near(
        j2["apart"]["both_groups_together"]["dollars_a_session"]["point"], (0.8 * 59 + 6.0) / 59 - 1
    )
    assert "no session took: 6.0000" in text(j2) and "no session took" not in text(j)
    assert (
        verdict({"point": -0.15, "high": 0.01}, -0.10) == "reads more than 10%, not resolved"
        and level({"low": 0.01, "high": 0.2}) == "higher"
    )
    # the rule's edges: a point on the line counts, an upper end of exactly 0 reaches 0
    assert verdict({"point": -0.10, "high": -0.01}, -0.10) == "shown"
    assert verdict({"point": -0.0999, "high": -0.01}, -0.10) == "not shown"
    assert verdict({"point": -0.15, "high": 0.0}, -0.10) == "reads more than 10%, not resolved"
    assert level({"low": -0.2, "high": 0.0}) == "level"
    print("read.py selftest: ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif len(sys.argv) < 3:
        sys.exit(__doc__)
    else:
        extra = (
            float(sys.argv[sys.argv.index("--unplaced-dollars") + 1])
            if "--unplaced-dollars" in sys.argv
            else 0.0
        )
        print(text(read(*load(sys.argv[1], sys.argv[2]), unplaced=extra)))
