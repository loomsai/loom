"""Write Loom's memory, code and status skills as bundles a person installs without the plugin.

A client that reaches Loom only through its MCP server or HTTP API (a chat
client, an agent with no Loom plugin) gets none of the plugin's skills. The
directories `skills/loom-memory/`, `skills/loom-code/` and `skills/loom-status/`
are those skills in the Agent Skills format: the plugin's text made portable
(`scripts/codegen/portable_skills.py`), a description short enough for a chat
client's upload, and the Loom version the copy was written from with what to
do when the server's is newer. `skills/loom/`, the guide the server serves, is
not generated. A release attaches the three as zips.

    python scripts/codegen/standalone_skills.py                 # write the bundles
    python scripts/codegen/standalone_skills.py --check         # exit 1 when one is stale (CI)
    python scripts/codegen/standalone_skills.py --zip DIR       # write the release zips into DIR
    python scripts/codegen/standalone_skills.py --check --zip DIR   # DIR holds exactly those zips

A zip holds a skill's directory at its root, as a chat client's upload expects;
`loom-skills.zip` holds all three, to unpack into a skills folder.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.codegen.common import write_atomic  # noqa: E402
from scripts.codegen.portable_skills import SKILLS, portable  # noqa: E402
from scripts.release import prepare  # noqa: E402

TARGET = ROOT / "skills"
COMMAND = "python scripts/codegen/standalone_skills.py"
ALL_ZIP = "loom-skills.zip"
# A chat client's upload refuses a description over 200 characters, and every
# request of a client that has the skill carries it.
MAX_DESCRIPTION = 200
DESCRIPTIONS = {
    "loom-memory": (
        "Loom memory, not code. Use before writing to Loom or explaining a decision, when the "
        "user states, decides or corrects a fact to keep, and when a task ends. NOT for "
        "duplicate or bisect checks."
    ),
    "loom-code": (
        "Use before you grep or open files of a Loom-indexed codebase: where something is "
        "defined, how it works, who calls it, what a change touches, a Mermaid diagram of "
        "it. NOT for unindexed repositories."
    ),
    "loom-status": (
        "Use when Loom seems quiet or wrong: a Loom tool answers unauthenticated or finds "
        "nothing the user says was saved, or the user asks if Loom, its token or this skill "
        "is current. Names one cause."
    ),
}
# The line `scripts/release/prepare.py` bumps, then what an older copy does.
VERSION_LINE = "Loom version of this copy: {version}"
STALE_NOTE = """\
When a call this file names is refused as unknown or answers `ignored_args`,
or the user asks whether this skill is current, read the server's `version`
(`loom_op {op: "mentor.guide"}`; over HTTP, `GET /v1/health`): if it is
newer, say this copy is older and follow the server's guide (that reply's
`text`) and `loom_op {op: "help"}` where they differ from this file.
"""


def _skill_md(skill: str, body: str, version: str) -> str:
    title, _, rest = body.partition("\n")
    front = (
        f"---\nname: {skill}\ndescription: {json.dumps(DESCRIPTIONS[skill])}\n"
        f'license: Apache-2.0\nmetadata:\n  version: "{version}"\n---\n'
    )
    note = f"{VERSION_LINE.format(version=version)}\n\n{STALE_NOTE}"
    return f"{front}\n{title}\n\n{note}{rest}"


def bundles(version: str | None = None) -> dict[str, str]:
    """`<skill>/<file>` -> text, for every bundled skill at `version` (the server's)."""
    version = version or prepare.read(prepare.SERVER)
    out: dict[str, str] = {}
    for skill in SKILLS:
        for name, text in portable(skill).items():
            body = _skill_md(skill, text, version) if name == "SKILL.md" else text
            out[f"{skill}/{name}"] = body
    return out


def _zip(files: dict[str, bytes]) -> bytes:
    """A zip of `files` whose bytes depend on nothing but them."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, files[name])
    return buf.getvalue()


def zips() -> dict[str, bytes]:
    """Zip name -> bytes: one zip per skill and one of all, each skill directory
    with the license and notice a redistributed copy carries."""
    terms = {name: (ROOT / name).read_bytes() for name in ("LICENSE", "NOTICE")}
    members = {path: text.encode() for path, text in bundles().items()}
    for skill in SKILLS:
        members.update({f"{skill}/{name}": data for name, data in terms.items()})
    out = {
        f"{skill}.zip": _zip({p: d for p, d in members.items() if p.startswith(f"{skill}/")})
        for skill in SKILLS
    }
    return {**out, ALL_ZIP: _zip(members)}


def _contents(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {name: z.read(name) for name in z.namelist()}


def _shown(path: Path) -> Path:
    return path.relative_to(ROOT) if path.is_relative_to(ROOT) else path


def _committed() -> set[str]:
    """The files under the bundled skills' directories; `skills/loom/` is not one."""
    return {
        str(p.relative_to(TARGET))
        for skill in SKILLS
        for p in (TARGET / skill).rglob("*")
        if p.is_file()
    }


def check(zip_dir: Path | None = None) -> list[str]:
    problems: list[str] = []
    want = bundles()
    have = _committed()
    for path, text in want.items():
        if path not in have:
            problems.append(f"missing: {_shown(TARGET / path)}")
        elif (TARGET / path).read_text(encoding="utf-8") != text:
            problems.append(f"differs: {_shown(TARGET / path)}")
    problems += [f"orphan (no source): {_shown(TARGET / p)}" for p in have - set(want)]
    if zip_dir is not None:
        built = zips()
        found = {p.name: p for p in zip_dir.iterdir()} if zip_dir.is_dir() else {}
        problems += [f"missing: {zip_dir / name}" for name in built.keys() - found.keys()]
        problems += [f"unexpected: {zip_dir / name}" for name in found.keys() - built.keys()]
        for name in built.keys() & found.keys():
            if _contents(found[name].read_bytes()) != _contents(built[name]):
                problems.append(f"differs: {zip_dir / name}")
    return sorted(problems)


def sync() -> int:
    want = bundles()
    n = sum(write_atomic(TARGET / path, text.encode()) for path, text in want.items())
    for path in _committed() - set(want):
        (TARGET / path).unlink()
        n += 1
    return n


def _run(args: argparse.Namespace) -> int:
    if args.check:
        problems = check(args.zip)
        for p in problems:
            print(p, file=sys.stderr)
        if problems:
            print(f"standalone skill bundles are stale: run {COMMAND}", file=sys.stderr)
            return 1
        print("standalone skill bundles are current")
        return 0
    if args.zip is not None:
        args.zip.mkdir(parents=True, exist_ok=True)
        for name, data in zips().items():
            (args.zip / name).write_bytes(data)
        print(f"wrote {len(SKILLS) + 1} zips into {args.zip}")
        return 0
    print(f"wrote {sync()} file(s) under {_shown(TARGET)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 when a bundle or zip is stale")
    ap.add_argument("--zip", type=Path, metavar="DIR", help="write (or check) the release zips")
    try:
        return _run(ap.parse_args(argv))
    except ValueError as e:  # a plugin skill's text no edit in portable_skills.py covers
        print(f"{e}\nbring EDITS in scripts/codegen/portable_skills.py up to date", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
