#!/usr/bin/env python3
"""Reads the per-session rows of the Loom issue-fix timeline benchmark and prints its result.

    python3 read.py rows.tsv tasks.json [--unplaced-dollars X]
    python3 read.py --selftest

rows.tsv: one line for every session the design holds (a task, a repetition, an arm: 612) under a header of exactly
these tab-separated columns:
  task, repository, position, arm (N = no Loom, L = Loom), repetition (1 or 2),
  state               valid, or why the session is not: one of STATES
  set_aside           the reasons the session's record shows, of REASONS, joined by commas; blank for none
  dollars             the agent's bill and, in arm L, the server's model dollars placed in the session
  wall_seconds, answered_requests
  graded (yes or no), resolved (yes or no; blank where the session is not graded)
  rows_fix_record, rows_repository, rows_working_memory_note, rows_other, rows_tool_calls, rows_turns
                      arm L: the rows its memory namespace held when the session started, by kind (KINDS); blank in
                      arm N. The last two are the sessions' own records, counted apart.
  handed              arm L: the kinds of row (HANDED) a hook's text handed the session from what earlier sessions of
                      the repetition stored, joined by commas; blank for none and in arm N
tasks.json: the benchmark's list, in its order: id, repository, position, graded, multi_file, long.
--unplaced-dollars: the server's model dollars that no session took. They are printed and added to arm L's dollars a
session and dollars per resolved issue in the reading of all tasks, and to no subset, third or repository.

The rules were fixed before any session ran (preregistration.txt). What this file does with them:
  - A task-repetition counts when both its sessions are valid and neither is set aside. The reasons are tallied on
    the task-repetitions whose two sessions are valid.
  - Every figure is arm L over arm N, less one, on the task-repetitions that count; issues resolved is arm L's count
    of resolved sessions less arm N's. A per-resolved figure is over the task-repetitions in which both sessions
    hold a grade, an arm's dollars (seconds) divided by the sessions it resolved.
  - A reading is a set of tasks: all of them, the multi_file tasks, the long tasks, a third, a repository. One draw
    gives all its figures. Its intervals are the 2.5% and 97.5% points (`_at`) of 10000 draws from
    random.Random(20261216), started anew for the reading. A draw goes through the repositories in the list's order
    and takes in each, with randrange, as many tasks as the reading holds there with a repetition that counts,
    indexed in the list's order; a drawn task brings every repetition of it that counts.
  - The difference of the last third and the first is read in the reading of all tasks: each of its draws gives the
    figure of the drawn tasks of the last third less that of the drawn tasks of the first.
  - The instrument's spread of a reading (`spread_of`): arm N of repetition 2 over arm N of repetition 1, less one, on
    the reading's tasks whose arm N session is valid and not set aside in both repetitions, with an interval made
    the same way from those tasks (a generator of its own). A per-session figure is compared with the spread of its
    own reading.
  - The test over repositories (`sign_flip`): exact, one-sided, the mean as statistic; both p values are printed.
  - A stopped run (a row whose state is `spend` or `refused`): the reading is of the steps in which neither
    repetition holds such a row; no timeline reading and no verdict word.
Standard library only.
"""

import itertools
import json
import math
import operator
import random
import sys

ARMS, REPS = ("N", "L"), (1, 2)
DRAWS, DRAW_SEED = 10000, 20261216
BAR, TIMELINE_BAR, P_LINE = -0.10, -0.05, 0.025
KINDS = ("fix_record", "repository", "working_memory_note", "other", "tool_calls", "turns")
SAID = {"fix_record": "fix records", "repository": "the three rows of a repository (test cost, command conventions, command cost)", "working_memory_note": "the working-memory note",
        "other": "other memory rows", "own_records": "the sessions' own records", "tool_calls": "the sessions' own records, one row a tool call", "turns": "the sessions' own records, the turns they sent"}
HANDED = ("fix_record", "repository", "working_memory_note", "own_records")  # the kinds a hook's text can hand on; the last one is KINDS' two own records together
OWN_RECORDS = ("tool_calls", "turns")  # counted apart: no hook hands them to a later session
COLUMNS = ("task", "repository", "position", "arm", "repetition", "state", "set_aside", "dollars", "wall_seconds", "answered_requests", "graded", "resolved",
           *(f"rows_{k}" for k in KINDS), "handed")
STATES = {"valid": "valid",
          "hour": "the one-hour limit stopped it",
          "spend": "the spend stopped it",
          "refused": "it was refused its start for the spend",
          "cached": "its first model request read a cached token",
          "credential": "the model refused a request for the credential",
          "not_ended": "the agent did not run to its own end",
          "not_started": "its agent never started"}
STOPS = ("spend", "refused")  # a run that holds one is a stopped run
RAN = ("valid", "hour", "spend", "cached", "credential", "not_ended")  # the agent started
REASONS = {"history": "a read of the code host's history, or a command that asks the code host or git for a pull request, an issue or a commit the checkout does not hold",
           "later_commit": "a commit later than the base commit in the checkout",
           "web_tool": "a web tool",
           "code_host": "a request to a code host that was not blocked",
           "package_index": "a request to a package index that names the task's own project",
           "loom_in_arm_n": "in arm N, a request to Loom",
           "plugin_or_namespace": "in arm L, a plugin that is not the pin's or a session outside its repository's namespace",
           "other": "a reason of the harness's audit that the list above does not hold"}
RATIOS = ("dollars_per_resolved", "seconds_per_resolved", "dollars_a_session", "seconds_a_session", "requests_a_session")
MEASURES = (*RATIOS, "resolved")
PER_SESSION = ("dollars_a_session", "seconds_a_session", "requests_a_session")
THIRDS = ("first", "middle", "last")
K = 14  # a task's sums over its task-repetitions that count: see `vector`


def load(rows_path, tasks_path):
    lines = [x.split("\t") for x in open(rows_path, encoding="utf-8").read().splitlines() if x.strip()]
    if not lines or tuple(lines[0]) != COLUMNS or any(len(x) != len(COLUMNS) for x in lines):
        sys.exit(f"the rows do not hold the {len(COLUMNS)} tab-separated columns under their header: {' '.join(COLUMNS)}")
    doc = json.load(open(tasks_path, encoding="utf-8"))
    tasks = with_thirds(doc["tasks"] if isinstance(doc, dict) else doc)
    ids = {t["id"] for t in tasks}
    S = []
    for x in lines[1:]:
        r = dict(zip(COLUMNS, x))
        if r["task"] not in ids or r["arm"] not in ARMS or r["state"] not in STATES or int(r["repetition"]) not in REPS \
                or any(k not in REASONS for k in r["set_aside"].split(",") if k) or any(k not in HANDED for k in r["handed"].split(",") if k):
            sys.exit(f"not a row of a task of the list: {json.dumps(r)[:200]}")
        S.append({"task": r["task"], "arm": r["arm"], "repetition": int(r["repetition"]), "position": int(r["position"]), "state": r["state"],
                  "set_aside": [k for k in r["set_aside"].split(",") if k], "dollars": float(r["dollars"]), "wall_seconds": float(r["wall_seconds"]),
                  "answered_requests": int(r["answered_requests"]), "graded": r["graded"] == "yes", "resolved": int(r["resolved"] == "yes"),
                  "rows": {k: int(r[f"rows_{k}"]) for k in KINDS} if all(r[f"rows_{k}"] != "" for k in KINDS) else None, "handed": [k for k in r["handed"].split(",") if k]})
    cells = [(s["task"], s["repetition"], s["arm"]) for s in S]
    if len(set(cells)) != len(cells):
        sys.exit("a task's repetition holds one row an arm: a row is repeated")
    return S, tasks


def with_thirds(tasks):
    """The list with each task's third: a repository of n tasks is cut by position into a first third of floor(n/3)
    tasks, a last third of floor(n/3) tasks and the tasks between them."""
    n = {}
    for t in tasks:
        n[t["repository"]] = n.get(t["repository"], 0) + 1
    return [{**t, "third": "first" if t["position"] <= n[t["repository"]] // 3 else "last" if t["position"] > n[t["repository"]] - n[t["repository"]] // 3 else "middle"}
            for t in tasks]


def vector(pairs):
    """A task's sums over its task-repetitions that count. 0-5: dollars, seconds and requests of arm N and arm L (N
    first). 6-11: dollars and seconds of N and L over the task-repetitions of the per-resolved figures, then the
    sessions N and L resolved. 12: the task-repetitions. 13: those of the per-resolved figures."""
    v = [0.0] * K
    for p in pairs:
        n, l = p["N"], p["L"]
        for j, key in enumerate(("dollars", "wall_seconds", "answered_requests")):
            v[2 * j] += n[key]
            v[2 * j + 1] += l[key]
        v[12] += 1
        if n["graded"] and l["graded"]:
            v[6] += n["dollars"]
            v[7] += l["dollars"]
            v[8] += n["wall_seconds"]
            v[9] += l["wall_seconds"]
            v[10] += n["resolved"]
            v[11] += l["resolved"]
            v[13] += 1
    return v


def measures(c, extra=0.0):
    """The figures of column sums: L over N less one (None where the sum below the line is 0 or an arm resolved
    nothing) and issues resolved as L's count less N's (None with no task-repetition of the per-resolved figures).
    `extra`: dollars added to arm L."""
    over = lambda up, low: up / low - 1 if low else None  # noqa: E731
    per = lambda up, res_up, low, res_low: (up / res_up) / (low / res_low) - 1 if res_up and res_low and low else None  # noqa: E731
    return {"dollars_per_resolved": per(c[7] + extra, c[11], c[6], c[10]), "seconds_per_resolved": per(c[9], c[11], c[8], c[10]),
            "dollars_a_session": over(c[1] + extra, c[0]), "seconds_a_session": over(c[3], c[2]), "requests_a_session": over(c[5], c[4]),
            "resolved": c[11] - c[10] if c[13] else None}


def _at(values, q):
    k = q * (len(values) - 1)
    f = int(k)
    return values[f] + (values[min(f + 1, len(values) - 1)] - values[f]) * (k - f)


def _ends(values):
    values = sorted(values)
    return {"low": _at(values, 0.025) if values else None, "high": _at(values, 0.975) if values else None, "draws_with_a_value": len(values)}


def sign_flip(values):
    """The exact one-sided test over repositories: over every assignment of signs to the values, the share whose mean
    is as low as the observed one or lower (`p_lower`), and as high or higher (`p_higher`). No p without a value."""
    n = len(values)
    if not n:
        return {"values": 0, "p_lower": None, "p_higher": None}
    seen, eps = sum(values), 1e-12
    low = high = 0
    for signs in itertools.product((1, -1), repeat=n):
        total = sum(s * abs(v) for s, v in zip(signs, values))
        low += total <= seen + eps
        high += total >= seen - eps
    return {"values": n, "p_lower": low / 2 ** n, "p_higher": high / 2 ** n}


def _add(a, b):
    return list(map(operator.add, a, b))


def _sum(rows, k=K):
    rows = list(rows)
    return [sum(col) for col in zip(*rows)] if rows else [0.0] * k


def _log(v):
    return math.log(1 + v) if v is not None and 1 + v > 0 else None


def counted(S, tasks):
    """What counts. Returns task -> its task-repetitions that count (`pairs`), the task-repetitions left out (no valid
    session in each arm), the sessions each reason set aside by arm, the task-repetitions the grader left out of the
    per-resolved figures, and how many later arm L sessions of a repetition ran in a namespace after an arm L session
    that ran and does not count."""
    cell = {(s["task"], s["repetition"], s["arm"]): s for s in S}
    pairs, left, twice, aside = {}, [], [], {r: dict.fromkeys(ARMS, 0) for r in REASONS}
    spoiled = {}  # (repository, repetition) -> the first position whose arm L session ran and does not count
    for t in tasks:
        for rep in REPS:
            n, l = cell.get((t["id"], rep, "N")), cell.get((t["id"], rep, "L"))
            if n is None or l is None:
                continue  # the rows hold no session of it: a step the reading is not of
            ok = n["state"] == l["state"] == "valid"
            if not ok:
                left.append({"task": t["id"], "repetition": rep, "N": n["state"], "L": l["state"]})
            else:
                for s in (n, l):
                    for r in s["set_aside"]:
                        aside[r][s["arm"]] += 1
                ok = not (n["set_aside"] or l["set_aside"])
            if ok:
                pairs.setdefault(t["id"], []).append({"N": n, "L": l})
                if t["graded"] and not (n["graded"] and l["graded"]):
                    twice.append(f"{t['id']} repetition {rep}")
            elif l["state"] in RAN:
                key = (t["repository"], rep)
                spoiled[key] = min(spoiled.get(key, t["position"]), t["position"])
    repo = {t["id"]: t["repository"] for t in tasks}
    later = sum(1 for s in S if s["arm"] == "L" and s["state"] in RAN and s["task"] in repo and s["position"] > spoiled.get((repo[s["task"]], s["repetition"]), 10 ** 9))
    return {"pairs": pairs, "left_out": left, "set_aside": aside, "grader_left_out": twice, "later_arm_L_sessions": later}


def _draws(own):
    """The draws of a reading. `own`: for each repository, in the list's order, the reading's tasks there in the list's
    order. Yields DRAWS lists: the tasks one draw takes."""
    rng = random.Random(DRAW_SEED)
    for _ in range(DRAWS):
        yield [rows[rng.randrange(len(rows))] for rows in own for _ in rows]


def reading(tasks, vec, extra=0.0, test=True, timeline=False):
    """One reading: the figures of a set of tasks, their intervals from the reading's own draws, and the test over
    repositories. With `timeline`: the difference of the last third and the first, on the same draws."""
    held = [t for t in tasks if vec[t["id"]][12]]  # with a repetition that counts
    repos = list(dict.fromkeys(t["repository"] for t in held))
    own = [[t for t in held if t["repository"] == r] for r in repos]
    c = _sum(vec[t["id"]] for t in held)
    at = measures(c, extra)
    seen = {m: [] for m in at}
    slope = []
    ends = lambda drawn, name: measures(_sum(vec[t["id"]] for t in drawn if t["third"] == name))["dollars_a_session"]  # noqa: E731
    for drawn in _draws(own):
        for m, v in measures(_sum(vec[t["id"]] for t in drawn), extra).items():
            if v is not None:
                seen[m].append(v)
        if timeline:
            first, last = ends(drawn, "first"), ends(drawn, "last")
            if first is not None and last is not None:
                slope.append(last - first)
    out = {"tasks": len(tasks), "tasks_with_a_repetition_that_counts": len(held), "repositories": repos,
           "task_repetitions": int(c[12]), "of_the_per_resolved_figures": int(c[13]), "resolved_sessions": {"N": int(c[10]), "L": int(c[11])},
           "arm": {a: {"dollars_a_session": (c[k] + (extra if a == "L" else 0.0)) / c[12] if c[12] else None, "seconds_a_session": c[2 + k] / c[12] if c[12] else None,
                       "requests_a_session": c[4 + k] / c[12] if c[12] else None, "dollars_per_resolved": (c[6 + k] + (extra if a == "L" else 0.0)) / c[10 + k] if c[10 + k] else None,
                       "seconds_per_resolved": c[8 + k] / c[10 + k] if c[10 + k] else None} for k, a in enumerate(ARMS)},
           **{m: {"point": at[m], **(_ends(seen[m]) if at[m] is not None else _ends([]))} for m in at}}
    if test:
        for m in MEASURES:
            values = []
            for rows in own:
                v = measures(_sum(vec[t["id"]] for t in rows))[m]
                v = v if m == "resolved" else _log(v)
                if v is not None:
                    values.append(v)
            out[m].update(sign_flip(values))
    if timeline:
        first, last = ends(held, "first"), ends(held, "last")
        values = []
        for rows in own:
            a, b = _log(ends(rows, "first")), _log(ends(rows, "last"))
            if a is not None and b is not None:
                values.append(b - a)
        out["timeline"] = {"last_less_first": last - first if first is not None and last is not None else None, **_ends(slope), **sign_flip(values)}
    return out


def spread_of(tasks, S):
    """The instrument's spread of a set of tasks: arm N of repetition 2 over arm N of repetition 1, less one, in
    dollars, seconds and requests a session, on the tasks whose arm N session is valid and not set aside in both
    repetitions (a session is set aside by its own record or by that of a valid arm L session of its task and
    repetition), with the interval of a reading of those tasks."""
    cell = {(s["task"], s["repetition"], s["arm"]): s for s in S}

    def clean(task, rep):
        n, l = cell.get((task, rep, "N")), cell.get((task, rep, "L"))
        return n if n and n["state"] == "valid" and not n["set_aside"] and not (l and l["state"] == "valid" and l["set_aside"]) else None

    sums = {}
    for t in tasks:
        both = [clean(t["id"], rep) for rep in REPS]
        if all(both):
            sums[t["id"]] = [both[k][key] for key in ("dollars", "wall_seconds", "answered_requests") for k in (0, 1)]
    held = [t for t in tasks if t["id"] in sums]
    own = [[t for t in held if t["repository"] == r] for r in dict.fromkeys(t["repository"] for t in held)]
    figures = lambda c: {m: c[2 * j + 1] / c[2 * j] - 1 if c[2 * j] else None for j, m in enumerate(PER_SESSION)}  # noqa: E731
    at = figures(_sum((sums[t["id"]] for t in held), 6))
    seen = {m: [] for m in at}
    for drawn in _draws(own):
        for m, v in figures(_sum((sums[t["id"]] for t in drawn), 6)).items():
            if v is not None:
                seen[m].append(v)
    return {"tasks": len(held), **{m: {"point": at[m], **(_ends(seen[m]) if at[m] is not None else _ends([]))} for m in at}}


def with_spread(r, tasks, S):
    """A reading with its instrument's spread, and for each per-session figure whether it lies inside the spread's interval."""
    r["instrument_spread"] = spread_of(tasks, S)
    for m in PER_SESSION:
        r[m]["inside_the_instrument_spread"] = inside(r[m], r["instrument_spread"][m])
    return r


def verdict(f):
    """The primary figure's word. All three: 10% lower or more, the interval below zero, p below 0.025; "shown higher"
    with the signs turned. Read on the values as computed: -9.96% is not 10% lower, an end of exactly 0 is not below
    zero, p of exactly 0.025 is not below it."""
    if None in (f.get("point"), f.get("low"), f.get("high")):
        return "not shown"
    if f["point"] <= BAR and f["high"] < 0 and f.get("p_lower") is not None and f["p_lower"] < P_LINE:
        return "shown lower"
    if f["point"] >= -BAR and f["low"] > 0 and f.get("p_higher") is not None and f["p_higher"] < P_LINE:
        return "shown higher"
    return "not shown"


def timeline_verdict(line):
    """"Loom's reading improves along the timeline": dollars a session five points or more lower in the last third than
    in the first, the interval of that difference below zero, and the test over repositories p below 0.025."""
    if None in (line.get("last_less_first"), line.get("high"), line.get("p_lower")):
        return "not shown"
    return "shown" if line["last_less_first"] <= TIMELINE_BAR and line["high"] < 0 and line["p_lower"] < P_LINE else "not shown"


def inside(figure, spread):
    """Whether a per-session figure lies inside the interval of the instrument's spread."""
    if figure.get("point") is None or spread.get("low") is None:
        return None
    return spread["low"] <= figure["point"] <= spread["high"]


def read(S, tasks, unplaced=0.0):
    """The result as a dictionary: what does not count and why, every reading, the verdict words."""
    stopped = any(s["state"] in STOPS for s in S)
    cut = {s["position"] for s in S if s["state"] in STOPS}
    steps = sorted({t["position"] for t in tasks} - cut)
    mine = [t for t in tasks if t["position"] in steps]
    of = {t["id"] for t in mine}
    C = counted([s for s in S if s["task"] in of], mine)
    vec = {t["id"]: vector(C["pairs"].get(t["id"], [])) for t in mine}
    out = {"stopped": stopped, "steps_read": len(steps), "steps": len({t["position"] for t in tasks}), "tasks": len(mine), "draws": DRAWS, "seed": DRAW_SEED,
           "sessions_not_valid": {a: {k: sum(s["arm"] == a and s["state"] == k for s in S) for k in STATES if k != "valid"} for a in ARMS},
           "dollars_spent": {"N": sum(s["dollars"] for s in S if s["arm"] == "N"), "L": sum(s["dollars"] for s in S if s["arm"] == "L") + unplaced},
           "unplaced_dollars": unplaced, "left_out": C["left_out"], "set_aside": C["set_aside"], "grader_left_out": C["grader_left_out"],
           "later_arm_L_sessions_after_one_that_does_not_count": C["later_arm_L_sessions"]}
    mine_S = [s for s in S if s["task"] in of]
    one = lambda own, **how: with_spread(reading(own, vec, **how), own, mine_S)  # noqa: E731
    every = one(mine, extra=unplaced, timeline=not stopped)
    out["all"] = every
    out["multi_file"] = one([t for t in mine if t["multi_file"]])
    out["long"] = one([t for t in mine if t["long"]])
    out["by_repository"] = {r: one([t for t in mine if t["repository"] == r], test=False) for r in dict.fromkeys(t["repository"] for t in mine)}
    L = [p["L"] for t in mine for p in C["pairs"].get(t["id"], [])]
    third = {t["id"]: t["third"] for t in mine}

    def took_part(name):
        own = [s for s in L if name == "all" or third[s["task"]] == name]
        held = [s["rows"] for s in own if s["rows"] is not None]
        return {"arm_L_sessions": len(own), "with_the_rows_in_their_record": len(held),
                "mean_rows_at_the_start": {k: sum(r[k] for r in held) / len(held) if held else None for k in KINDS},
                "handed_a_row_in_a_hook_text": {"any": sum(bool(s["handed"]) for s in own), **{k: sum(k in s["handed"] for s in own) for k in HANDED}}}

    out["loom_took_part"] = {name: took_part(name) for name in ("all", *(() if stopped else THIRDS))}
    if not stopped:
        out["thirds"] = {name: one([t for t in mine if t["third"] == name], test=False) for name in THIRDS}
        every["timeline"]["verdict"] = timeline_verdict(every["timeline"])
        out["primary"] = {"measure": "dollars_per_resolved", "verdict": verdict(every["dollars_per_resolved"])}
    return out


def _pct(v):
    return "none" if v is None else f"{100 * v:+.1f}%"


def _fig(name, f, count=False):
    show = (lambda v: "none" if v is None else f"{v:+.0f}") if count else _pct
    p = f"; test over repositories ({f['values']} values): p lower {f['p_lower']:.4f}, p higher {f['p_higher']:.4f}" if f.get("p_lower") is not None else \
        "; test over repositories: no value" if "values" in f else ""
    word = "; inside the instrument's spread" if f.get("inside_the_instrument_spread") else ""
    return f"  {name}: {show(f['point'])} (interval {show(f['low'])} to {show(f['high'])}, {f['draws_with_a_value']} draws with a value){p}{word}"


def _block(title, r):
    out = [f"{title}: {r['tasks']} tasks, {r['tasks_with_a_repetition_that_counts']} with a repetition that counts, {r['task_repetitions']} task-repetitions that count, "
           f"{r['of_the_per_resolved_figures']} of them in the per-resolved figures; sessions that resolved their issue: N {r['resolved_sessions']['N']}, L {r['resolved_sessions']['L']}"]
    for a in ARMS:
        x = r["arm"][a]
        show = lambda v, unit: "none" if v is None else f"{v:.4f} {unit}" if unit == "dollars" else f"{v:.1f} {unit}"  # noqa: E731
        out.append(f"  arm {a}: {show(x['dollars_a_session'], 'dollars')}, {show(x['seconds_a_session'], 'seconds')} and {show(x['requests_a_session'], 'requests')} a session; "
                   f"{show(x['dollars_per_resolved'], 'dollars')} and {show(x['seconds_per_resolved'], 'seconds')} per resolved issue")
    out += [_fig(m.replace("_", " "), r[m]) for m in RATIOS]
    out.append(_fig("issues resolved, L less N", r["resolved"], count=True))
    s = r["instrument_spread"]
    out.append(f"  the instrument's own spread, arm N of repetition 2 over repetition 1 less one, on {s['tasks']} tasks: "
               + "; ".join(f"{m.replace('_', ' ')} {_pct(s[m]['point'])} (interval {_pct(s[m]['low'])} to {_pct(s[m]['high'])})" for m in PER_SESSION))
    return out


def text(j):
    out = []
    spent = j["dollars_spent"]
    if j["stopped"]:
        out.append(f"STOPPED: a session was refused its start or cut for the spend. Spend: arm N {spent['N']:.4f} dollars, arm L {spent['L']:.4f}. The figures are read on the "
                   f"{j['tasks']} tasks of the {j['steps_read']} of {j['steps']} steps that both repetitions completed; the timeline reading is not given, and no verdict word.")
    out.append("Loom (arm L) against the same agent without it (arm N) on issue fixes in the order they were fixed; two repetitions.")
    for a in ARMS:
        bad = [(k, n) for k, n in j["sessions_not_valid"][a].items() if n]
        out.append(f"Sessions of arm {a} that were not valid: " + (", ".join(f"{n} ({STATES[k]})" for k, n in bad) or "none"))
    out.append(f"Spend: arm N {spent['N']:.4f} dollars, arm L {spent['L']:.4f}; the server's model dollars that no session took: {j['unplaced_dollars']:.4f} "
               "(in arm L's spend; added to arm L's dollars a session and dollars per resolved issue in the reading of all tasks alone)")
    out.append(f"Task-repetitions left out of every figure (no valid session in each arm): {len(j['left_out'])}"
               + "".join(f"\n  {x['task']} repetition {x['repetition']}: arm N {x['N']}, arm L {x['L']}" for x in j["left_out"]))
    out.append("Sessions set aside, by reason and arm (a session set aside takes the other arm's session of its task and repetition with it):")
    out += [f"  {REASONS[r]}: N {n['N']}, L {n['L']}" for r, n in j["set_aside"].items()]
    out.append("Later arm L sessions of a repetition that ran in a namespace after an arm L session that was set aside or left out: "
               f"{j['later_arm_L_sessions_after_one_that_does_not_count']}")
    if j["grader_left_out"]:
        out.append("The grader failed twice (out of the per-resolved figures in both arms, in the per-session figures): " + ", ".join(j["grader_left_out"]))
    out.append(f"Every figure is arm L over arm N, less one. Intervals: the 2.5% and 97.5% points of {j['draws']} draws of tasks inside their repositories, seed {j['seed']}.")
    every = j["all"]
    out += _block("All tasks", every)
    hour = j["sessions_not_valid"]
    if not j["stopped"]:
        out.append(f"PRIMARY, dollars per resolved issue on the graded tasks: {j['primary']['verdict'].upper()}. Sessions the one-hour limit stopped (left out): "
                   f"arm N {hour['N']['hour']}, arm L {hour['L']['hour']}.")
    else:
        out.append(f"Sessions the one-hour limit stopped (left out): arm N {hour['N']['hour']}, arm L {hour['L']['hour']}.")
    n = every["dollars_per_resolved"]["draws_with_a_value"]
    out.append(f"Draws in which an arm resolved nothing (no per-resolved value): {j['draws'] - n if every['dollars_per_resolved']['point'] is not None else 'not read'}.")
    if not j["stopped"]:
        out.append("Along the timeline (a repository's order cut into a first third, the tasks between, and a last third; each third a reading of its own):")
        for name in THIRDS:
            r = j["thirds"][name]
            out.append(f" {name} third: {r['tasks']} tasks, {r['task_repetitions']} task-repetitions that count; sessions that resolved their issue: "
                       f"N {r['resolved_sessions']['N']}, L {r['resolved_sessions']['L']}")
            out.append(_fig("dollars a session", r["dollars_a_session"]))
            out.append(_fig("issues resolved, L less N", r["resolved"], count=True))
        t = every["timeline"]
        pts = lambda v: "none" if v is None else f"{100 * v:+.1f} points"  # noqa: E731
        p = f"p lower {t['p_lower']:.4f}, p higher {t['p_higher']:.4f}" if t["p_lower"] is not None else "no value"
        out.append(f"  dollars a session, the last third less the first, on the draws of the reading of all tasks: {pts(t['last_less_first'])} "
                   f"(interval {pts(t['low'])} to {pts(t['high'])}); test over repositories ({t['values']} values): {p}")
        out.append(f"Loom's reading improves along the timeline: {t['verdict'].upper()}.")
    out.append("That Loom's memory took part (arm L sessions that count): the rows the namespace held at the session's start, the mean over the sessions, by kind; "
               "and the sessions a hook's text handed a row an earlier session of the repetition stored, by the same kinds")
    for name, x in j["loom_took_part"].items():
        mean = lambda k: "none" if x["mean_rows_at_the_start"][k] is None else format(x["mean_rows_at_the_start"][k], ".2f")  # noqa: E731
        out.append(f"  {'all' if name == 'all' else name + ' third'} ({x['with_the_rows_in_their_record']} of {x['arm_L_sessions']} sessions hold the counts): "
                   + "; ".join(f"{SAID[k]} {mean(k)}" for k in KINDS if k not in OWN_RECORDS) + ". Counted apart: "
                   + "; ".join(f"{SAID[k]} {mean(k)}" for k in OWN_RECORDS) + f". Handed a row: {x['handed_a_row_in_a_hook_text']['any']} of {x['arm_L_sessions']} sessions ("
                   + "; ".join(f"{SAID[k]} {x['handed_a_row_in_a_hook_text'][k]}" for k in HANDED) + ")")
    out.append("Printed with no verdict word, whatever they read:")
    out += [" " + x for x in _block("The multi_file tasks", j["multi_file"])]
    out += [" " + x for x in _block("The long tasks", j["long"])]
    for r, g in j["by_repository"].items():
        out += [" " + x for x in _block(r, g)]
    return "\n".join(out)


def selftest():
    global DRAWS
    keep, DRAWS = DRAWS, 300
    # the sign-flip test: exact, one-sided, the mean as statistic, every assignment of signs
    assert sign_flip([-0.1] * 8) == {"values": 8, "p_lower": 1 / 256, "p_higher": 1.0}
    assert sign_flip([0.2] * 8)["p_higher"] == 1 / 256 and sign_flip([-0.1] * 5)["p_lower"] == 1 / 32 > P_LINE  # fewer than six values: no p below 0.025
    assert sign_flip([-0.3] * 6)["p_lower"] == 1 / 64 < P_LINE and sign_flip([])["p_lower"] is None
    assert sign_flip([-3, -2, -1, 1])["p_lower"] == 3 / 16  # sums as low as -5: the observed one, its twin with the two ones swapped in sign, all four negative
    assert sign_flip([0.0, 0.0])["p_lower"] == 1.0 and sign_flip([-1.0, 0.0])["p_lower"] == 0.5  # a zero value changes no sum
    # the percentile, the verdict's edges, the timeline rule's edges, the spread
    assert _at([0.0, 1.0, 2.0, 3.0, 4.0], 0.5) == 2.0 and _at([0.0, 10.0], 0.025) == 0.25 and _ends([])["low"] is None
    f = {"point": -0.10, "low": -0.2, "high": -0.01, "p_lower": 6 / 256, "p_higher": 1.0}
    assert verdict(f) == "shown lower" and verdict({**f, "point": -0.0996}) == "not shown" and verdict({**f, "high": 0.0}) == "not shown"
    assert verdict({**f, "p_lower": 0.025}) == "not shown" and verdict({**f, "p_lower": 7 / 256}) == "not shown" and verdict({**f, "p_lower": None}) == "not shown"
    g = {"point": 0.10, "low": 0.01, "high": 0.3, "p_lower": 1.0, "p_higher": 1 / 256}
    assert verdict(g) == "shown higher" and verdict({**g, "low": 0.0}) == "not shown" and verdict({**g, "point": 0.0999}) == "not shown" and verdict({**g, "point": None}) == "not shown"
    assert verdict({**f, "point": -0.5, "low": 0.1, "high": 0.2}) == "not shown"  # lower by the figure, an interval above zero: nothing
    t = {"last_less_first": -0.05, "low": -0.2, "high": -0.001, "p_lower": 1 / 256}
    assert timeline_verdict(t) == "shown" and timeline_verdict({**t, "last_less_first": -0.0499}) == "not shown" and timeline_verdict({**t, "high": 0.0}) == "not shown"
    assert timeline_verdict({**t, "p_lower": 0.025}) == "not shown" and timeline_verdict({**t, "last_less_first": None}) == "not shown"
    assert inside({"point": -0.02}, {"low": -0.03, "high": 0.01}) is True and inside({"point": 0.02}, {"low": -0.03, "high": 0.01}) is False
    assert inside({"point": 0.01}, {"low": -0.03, "high": 0.01}) is True and inside({"point": None}, {"low": 0.0, "high": 1.0}) is None and inside({"point": 0.1}, {"low": None}) is None
    # the thirds: floor(n/3) first, floor(n/3) last, the rest between
    cut = lambda n: [t["third"] for t in with_thirds([{"repository": "r", "position": i} for i in range(1, n + 1)])]  # noqa: E731
    assert cut(9) == ["first"] * 3 + ["middle"] * 3 + ["last"] * 3 and cut(13).count("middle") == 5 and cut(16).count("first") == 5 == cut(16).count("last") and cut(2) == ["middle"] * 2

    def row(task, arm, rep, usd, sec=100.0, req=10, graded=True, resolved=True, state="valid", aside=(), pos=1, rows=None, handed=()):
        return {"task": task, "arm": arm, "repetition": rep, "position": pos, "state": state, "set_aside": list(aside), "dollars": usd, "wall_seconds": sec,
                "answered_requests": req, "graded": graded, "resolved": int(graded and resolved), "rows": rows, "handed": list(handed)}

    # a task's sums: a task-repetition with a session that is not graded is out of the per-resolved figures alone
    one = {"N": row("a", "N", 1, 1.0), "L": row("a", "L", 1, 0.5)}
    two = {"N": row("b", "N", 1, 2.0, graded=False), "L": row("b", "L", 1, 1.0, resolved=False)}
    v = _add(vector([one]), vector([two]))
    assert v[:6] == [3.0, 1.5, 200.0, 200.0, 20.0, 20.0] and v[6:12] == [1.0, 0.5, 100.0, 100.0, 1.0, 1.0] and v[12:] == [2.0, 1.0]
    m = measures(v)
    assert m["dollars_a_session"] == -0.5 and m["dollars_per_resolved"] == -0.5 and m["seconds_a_session"] == 0.0 and m["resolved"] == 0.0
    assert measures(v, extra=1.5)["dollars_a_session"] == 0.0 and measures(v, extra=1.5)["dollars_per_resolved"] == 1.0
    assert measures([0.0] * K)["dollars_a_session"] is None and measures([0.0] * K)["resolved"] is None
    # the instrument's spread: arm N alone, on the tasks whose arm N session is valid and not set aside in both repetitions
    alone = with_thirds([{"id": x, "repository": "o/r", "position": i + 1} for i, x in enumerate("abcd")])
    S = [row("a", "N", 1, 1.0), row("a", "N", 2, 1.5, sec=50.0), row("a", "L", 1, 9.0, state="hour"), row("a", "L", 2, 9.0),   # arm L's validity does not matter
         row("b", "N", 1, 1.0), row("b", "N", 2, 9.0, state="cached"),                                                          # arm N not valid in repetition 2
         row("c", "N", 1, 1.0), row("c", "N", 2, 9.0), row("c", "L", 2, 1.0, aside=("web_tool",)),                              # set aside with its arm L session
         row("d", "N", 1, 1.0, aside=("history",)), row("d", "N", 2, 9.0)]                                                      # set aside by its own record
    sp = spread_of(alone, S)
    assert sp["tasks"] == 1 and (sp["dollars_a_session"]["point"], sp["seconds_a_session"]["point"], sp["requests_a_session"]["point"]) == (0.5, -0.5, 0.0)
    assert (sp["dollars_a_session"]["low"], sp["dollars_a_session"]["high"]) == (0.5, 0.5) and spread_of(alone[1:], S)["dollars_a_session"] == {"point": None, **_ends([])}
    # a task resolved in both repetitions counts twice: arm N resolves 2 sessions of 2.0 dollars in all, arm L one of them
    twice = vector([{"N": row("a", "N", 1, 1.0), "L": row("a", "L", 1, 1.0)}, {"N": row("a", "N", 2, 1.0), "L": row("a", "L", 2, 1.0, resolved=False)}])
    assert twice[10:12] == [2.0, 1.0] and measures(twice)["dollars_per_resolved"] == 1.0 and measures(twice)["resolved"] == -1.0
    # the whole reading on generated rows: eight repositories of six tasks, two repetitions; arm L at `ratio` of arm N
    repos = [f"o/r{k}" for k in range(8)]
    tasks = with_thirds([{"id": f"r{k}-{n}", "repository": repos[k], "position": n + 1, "graded": True, "multi_file": n % 2 == 0, "long": n == 5} for k in range(8) for n in range(6)])

    def made(ratio, resolved_l=lambda k, n: True, n2=lambda k, n: 1.0, held=lambda n: None):
        out = []
        for k in range(8):
            for n in range(6):
                for rep in REPS:
                    base = 1.0 + 0.1 * n + 0.05 * k
                    out.append(row(f"r{k}-{n}", "N", rep, base * (n2(k, n) if rep == 2 else 1.0), sec=100 * base, pos=n + 1))
                    out.append(row(f"r{k}-{n}", "L", rep, base * ratio(k, n), sec=100 * base * ratio(k, n), resolved=resolved_l(k, n), pos=n + 1, rows=held(n), handed=("fix_record", "repository") if n > 1 else ("repository",) if n else ()))
        return out

    j = read(made(lambda k, n: 0.8, held=lambda n: {"fix_record": n, "repository": 3, "working_memory_note": int(n > 0), "other": 0, "tool_calls": 10 * n, "turns": 2 * n}), tasks)
    every = j["all"]
    assert round(every["dollars_per_resolved"]["point"], 9) == -0.2 and round(every["dollars_per_resolved"]["high"], 9) == -0.2 and every["dollars_per_resolved"]["p_lower"] == 1 / 256
    assert j["primary"]["verdict"] == "shown lower" and every["task_repetitions"] == 96 and every["resolved"]["point"] == 0.0 and every["resolved"]["p_lower"] == 1.0
    assert j["multi_file"]["tasks"] == 24 and j["long"]["tasks"] == 8 and j["thirds"]["first"]["tasks"] == 16 and j["by_repository"]["o/r3"]["task_repetitions"] == 12
    assert j["long"]["dollars_a_session"]["p_lower"] == 1 / 256 and "p_lower" not in j["by_repository"]["o/r3"]["dollars_a_session"] and "p_lower" not in j["thirds"]["last"]["dollars_a_session"]
    assert every["timeline"]["verdict"] == "not shown" and round(every["timeline"]["last_less_first"], 9) == 0.0 and every["dollars_per_resolved"]["draws_with_a_value"] == DRAWS
    assert every["instrument_spread"]["dollars_a_session"]["point"] == 0.0 and every["dollars_a_session"]["inside_the_instrument_spread"] is False and every["instrument_spread"]["tasks"] == 48
    assert j["thirds"]["last"]["instrument_spread"]["tasks"] == 16 and round(j["thirds"]["last"]["dollars_a_session"]["point"], 9) == -0.2 and j["long"]["instrument_spread"]["tasks"] == 8
    took = j["loom_took_part"]
    assert took["all"]["mean_rows_at_the_start"] == {"fix_record": 2.5, "repository": 3.0, "working_memory_note": 5 / 6, "other": 0.0, "tool_calls": 25.0, "turns": 5.0}
    assert took["first"]["mean_rows_at_the_start"]["fix_record"] == 0.5 and took["last"]["mean_rows_at_the_start"]["fix_record"] == 4.5 and took["first"]["handed_a_row_in_a_hook_text"] == {"any": 16, "fix_record": 0, "repository": 16, "working_memory_note": 0, "own_records": 0}
    assert took["all"]["handed_a_row_in_a_hook_text"]["any"] == 80 and took["all"]["handed_a_row_in_a_hook_text"]["fix_record"] == 64 and "Handed a row: 80 of 96 sessions (fix records 64; " in text(j) and took["all"]["arm_L_sessions"] == 96 == took["all"]["with_the_rows_in_their_record"]
    said = text(j)
    assert read(made(lambda k, n: 0.8), tasks)["all"] == every and "SHOWN LOWER" in said and "improves along the timeline: NOT SHOWN" in said  # the seed fixes the draws
    assert said.splitlines()[1] == "Sessions of arm N that were not valid: none" and "STOPPED" not in said and "p lower 0.0039, p higher 1.0000" in said
    j = read(made(lambda k, n: 1.25), tasks)
    assert j["primary"]["verdict"] == "shown higher" and j["all"]["dollars_per_resolved"]["p_higher"] == 1 / 256
    # 9% lower everywhere: the interval and the test hold, the figure does not reach the bar
    assert read(made(lambda k, n: 0.91), tasks)["primary"]["verdict"] == "not shown"
    # lower in five repositories, higher in three: the figure reaches the bar, the test over repositories does not
    j = read(made(lambda k, n: 0.6 if k < 5 else 1.1), tasks)
    assert j["all"]["dollars_per_resolved"]["point"] <= BAR and j["all"]["dollars_per_resolved"]["p_lower"] >= P_LINE and j["primary"]["verdict"] == "not shown"
    # the timeline: arm L at 1.0 in the first third, 0.9 between, 0.8 in the last, in every repository
    t = read(made(lambda k, n: (1.0, 0.9, 0.8)[n // 2]), tasks)["all"]["timeline"]
    assert round(t["last_less_first"], 9) == -0.2 and t["p_lower"] == 1 / 256 and t["verdict"] == "shown" and t["values"] == 8
    assert read(made(lambda k, n: (1.0, 0.9, 0.96)[n // 2]), tasks)["all"]["timeline"]["verdict"] == "not shown"  # four points: under five
    # arm L resolves nothing in repository 0: that repository gives no per-resolved value; the count's difference is tested on all eight
    j = read(made(lambda k, n: 0.8, resolved_l=lambda k, n: k > 0), tasks)
    every = j["all"]
    assert every["resolved"]["point"] == -12.0 and every["resolved"]["values"] == 8 and every["dollars_per_resolved"]["values"] == 7 and every["dollars_a_session"]["values"] == 8
    assert j["by_repository"]["o/r0"]["dollars_per_resolved"]["point"] is None and j["by_repository"]["o/r0"]["resolved"]["point"] == -12.0
    # the instrument's spread: arm N of repetition 2 at 1.3 of repetition 1; a figure is inside it when it lies inside the spread's interval
    j = read(made(lambda k, n: 1.2, n2=lambda k, n: 1.3), tasks)
    s = j["all"]["instrument_spread"]["dollars_a_session"]
    assert round(s["point"], 9) == 0.3 and j["all"]["dollars_a_session"]["inside_the_instrument_spread"] is False and round(j["all"]["dollars_a_session"]["point"], 6) == round(2.4 / 2.3 - 1, 6)
    assert j["all"]["seconds_a_session"]["inside_the_instrument_spread"] is False and "dollars a session: +4.3% " in text(j) and "+4.3% (interval +4.3% to +4.3%, 300 draws with a value); test" in text(j)
    assert j["all"]["requests_a_session"]["inside_the_instrument_spread"] is True  # the requests are the same in both arms and both repetitions: 0 inside [0, 0]
    late = lambda k, n: 1.3 if n == 0 else 1.0  # noqa: E731 — arm N of repetition 2 is dearer on each repository's first task; arm L is set so that its figure is the spread
    base = [(1.0 + 0.1 * n + 0.05 * k, late(k, n)) for k in range(8) for n in range(6)]
    spread = sum(b * r for b, r in base) / sum(b for b, _ in base) - 1
    j = read(made(lambda k, n: (1 + late(k, n)) / 2 * (1 + spread), n2=late), tasks)
    s = j["all"]["instrument_spread"]["dollars_a_session"]
    assert round(j["all"]["dollars_a_session"]["point"], 9) == round(spread, 9) == round(s["point"], 9) and s["low"] <= j["all"]["dollars_a_session"]["point"] <= s["high"]
    assert j["all"]["dollars_a_session"]["inside_the_instrument_spread"] is True and "draws with a value); test over repositories (8 values): p lower 1.0000, p higher 0.0039; inside the instrument's spread" in text(j)
    assert "inside_the_instrument_spread" not in j["all"]["dollars_per_resolved"] and "inside_the_instrument_spread" not in j["all"]["resolved"]  # never called so
    # the dollars no session took: in arm L's spend and in the two dollar figures over all tasks, nowhere else
    rows = made(lambda k, n: 1.0)
    j, j0 = read(rows, tasks, unplaced=9.6), read(rows, tasks)
    n_usd = sum(s["dollars"] for s in rows if s["arm"] == "N")
    assert round(j["all"]["dollars_a_session"]["point"], 9) == round(9.6 / n_usd, 9) == round(j["all"]["dollars_per_resolved"]["point"], 9) and j["multi_file"] == j0["multi_file"]
    assert j["thirds"] == j0["thirds"] and j["by_repository"] == j0["by_repository"] and j["thirds"]["first"]["dollars_a_session"]["point"] == 0.0 and round(j["dollars_spent"]["L"] - j0["dollars_spent"]["L"], 9) == 9.6 and "no session took: 9.6000" in text(j)
    # what counts: validity first, then the reasons by arm; the later arm L sessions after one that ran and does not count
    four = with_thirds([{"id": f"t{n}", "repository": "o/r", "position": n, "graded": True, "multi_file": False, "long": False} for n in (1, 2, 3, 4, 5)])
    S = [row("t1", "N", 1, 1.0, pos=1), row("t1", "L", 1, 1.0, pos=1),
         row("t2", "N", 1, 1.0, pos=2, state="hour"), row("t2", "L", 1, 1.0, pos=2, aside=("web_tool",)),       # left out: validity first, no reason tallied
         row("t3", "N", 1, 1.0, pos=3, aside=("web_tool", "history")), row("t3", "L", 1, 1.0, pos=3),           # set aside by arm N's reasons
         row("t4", "N", 1, 1.0, pos=4), row("t4", "L", 1, 0.0, pos=4, state="not_started"),                     # left out; its arm L session stored nothing
         row("t5", "N", 1, 1.0, pos=5, graded=False), row("t5", "L", 1, 1.0, pos=5)]                            # counts; the grader left it out of the per-resolved figures
    C = counted(S, four)
    assert sorted(C["pairs"]) == ["t1", "t5"] and [(x["task"], x["N"], x["L"]) for x in C["left_out"]] == [("t2", "hour", "valid"), ("t4", "valid", "not_started")]
    assert C["set_aside"]["web_tool"] == {"N": 1, "L": 0} and C["set_aside"]["history"] == {"N": 1, "L": 0} and C["grader_left_out"] == ["t5 repetition 1"]
    assert C["later_arm_L_sessions"] == 2  # positions 3 and 5 ran after position 2's arm L session, which ran and does not count; position 4's never started
    j = read(S, four)
    assert j["sessions_not_valid"]["N"]["hour"] == 1 and j["sessions_not_valid"]["L"]["not_started"] == 1 and not j["stopped"] and j["all"]["task_repetitions"] == 2
    assert "Sessions of arm N that were not valid: 1 (the one-hour limit stopped it)" in text(j) and "arm N 1, arm L 0." in text(j) and "t5 repetition 1" in text(j)
    # a stopped run: read on the steps neither repetition holds a stopped row in; no verdict word, no timeline reading; headed with each arm's spend
    S = made(lambda k, n: 0.8)
    for s in S:
        if s["repetition"] == 2 and s["position"] >= 5 and s["task"].startswith("r7"):
            s.update(state="spend" if s["position"] == 5 else "refused", dollars=0.5 if s["position"] == 5 else 0.0)
    j = read(S, tasks)
    said = text(j)
    assert j["stopped"] and j["steps_read"] == 4 and j["tasks"] == 32 and "primary" not in j and "timeline" not in j["all"] and "thirds" not in j
    assert said.startswith("STOPPED: a session was refused its start or cut for the spend. Spend: arm N ") and "SHOWN" not in said and "shown" not in said and "third" not in said
    assert (j["sessions_not_valid"]["L"]["spend"], j["sessions_not_valid"]["N"]["refused"], j["all"]["task_repetitions"]) == (1, 1, 64)
    # tasks are drawn inside their repository, and a draw in which an arm resolves nothing gives no per-resolved value: one
    # repository of two tasks where arm N resolves task a alone gives none in the draws that take b twice (a quarter of them)
    DRAWS = 2000
    two = with_thirds([{"id": x, "repository": "o/r", "position": i + 1, "graded": True, "multi_file": False, "long": False} for i, x in enumerate("ab")])
    rows = [row("a", "N", 1, 1.0), row("a", "L", 1, 1.0), row("b", "N", 1, 1.0, resolved=False, pos=2), row("b", "L", 1, 1.0, pos=2)]
    j = read(rows, two)
    assert 1400 < j["all"]["dollars_per_resolved"]["draws_with_a_value"] < 1600 and j["all"]["dollars_a_session"]["draws_with_a_value"] == 2000
    assert j["all"]["dollars_per_resolved"]["values"] == 1 and j["all"]["dollars_per_resolved"]["p_lower"] == 0.5  # one repository, one value: two assignments
    lone = read(rows, with_thirds(two + [{"id": "c", "repository": "o/s", "position": 1, "graded": True, "multi_file": False, "long": False}]))
    assert lone["all"]["task_repetitions"] == 2 and lone["by_repository"]["o/s"]["dollars_a_session"]["point"] is None  # a task with no row adds nothing and breaks nothing
    # the generator: random.Random(20261216) anew for a reading, the repositories in the list's order, randrange inside each
    rng = random.Random(DRAW_SEED)
    first = [rng.randrange(2) for _ in range(2)]
    c = _sum(vector([{"N": rows[2 * i], "L": rows[2 * i + 1]}]) for i in first)
    DRAWS = 1
    assert read(rows, two)["all"]["dollars_a_session"]["low"] == measures(c)["dollars_a_session"]
    # the rows file: what is written is what is read
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        line = lambda *cells: "\t".join(cells) + "\n"  # noqa: E731
        with open(os.path.join(tmp, "rows.tsv"), "w") as f:
            f.write(line(*COLUMNS) + line("a", "o/r", "1", "N", "1", "valid", "", "0.500000", "12.3", "7", "yes", "yes", "", "", "", "", "", "", "")
                    + line("a", "o/r", "1", "L", "1", "hour", "web_tool,other", "0.250000", "3600.0", "50", "no", "", "3", "3", "1", "0", "40", "6", "fix_record,own_records"))
        with open(os.path.join(tmp, "tasks.json"), "w") as f:
            json.dump([{"id": "a", "repository": "o/r", "position": 1, "graded": True, "multi_file": True, "long": False}], f)
        S, listed = load(os.path.join(tmp, "rows.tsv"), os.path.join(tmp, "tasks.json"))
        assert [(s["arm"], s["state"], s["set_aside"], s["dollars"], s["graded"], s["resolved"], s["handed"]) for s in S] == [
            ("N", "valid", [], 0.5, True, 1, []), ("L", "hour", ["web_tool", "other"], 0.25, False, 0, ["fix_record", "own_records"])]
        assert S[0]["rows"] is None and S[1]["rows"] == {"fix_record": 3, "repository": 3, "working_memory_note": 1, "other": 0, "tool_calls": 40, "turns": 6} and listed[0]["third"] == "middle"
    DRAWS = keep
    assert (DRAWS, DRAW_SEED, BAR, TIMELINE_BAR, P_LINE) == (10000, 20261216, -0.10, -0.05, 0.025)
    print("read.py selftest: ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif len(sys.argv) < 3:
        sys.exit(__doc__)
    else:
        extra = float(sys.argv[sys.argv.index("--unplaced-dollars") + 1]) if "--unplaced-dollars" in sys.argv else 0.0
        print(text(read(*load(sys.argv[1], sys.argv[2]), unplaced=extra)))
