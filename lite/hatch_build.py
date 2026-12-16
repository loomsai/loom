"""Loom Lite's dependencies, set when the wheel is built: the packages its pyproject
names (`requires`: the server release with Lite's extras, and the chDB engine), and
every package the server runs with at the version the repository's uv.lock holds for
those extras, so that an install runs what the release was tested with rather than
whatever each range resolves to on the day. An extra whose packages publish wheels on
some of Lite's platforms only (`platform_extras`: the extra and a marker naming those
platforms) adds its pins under that marker, so an install elsewhere goes without it.

Lite is an application installed on its own (uvx, pipx), so exact pins cost no one a
conflict; an application that embeds Loom talks to it over HTTP (`loom.lite.start`).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from hatchling.metadata.plugin.interface import MetadataHookInterface


def locked(root: Path, extras: list[str]) -> list[str]:
    """The lock's packages for the server with `extras`, as requirement strings with
    their environment markers."""
    from uv import find_uv_bin

    argv = [find_uv_bin(), "export", "--frozen", "--no-hashes", "--no-header"]
    argv += ["--no-annotate", "--no-emit-project", "--project", str(root)]
    for extra in extras:
        argv += ["--extra", extra]
    out = subprocess.run(argv, capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if line and not line.startswith(("#", "-"))]


def under(requirement: str, marker: str) -> str:
    """`requirement` installed only where `marker` holds, and its own marker does."""
    pin, _, own = requirement.partition(" ; ")
    return f"{pin} ; ({own}) and ({marker})" if own else f"{pin} ; {marker}"


def pinned(root: Path, extras: list[str], platform_extras: dict[str, str]) -> list[str]:
    """The lock's pins for `extras`, then those each platform extra adds, under its marker."""
    base = locked(root, extras)
    out = list(base)
    for extra, marker in platform_extras.items():
        out += [under(r, marker) for r in locked(root, [*extras, extra]) if r not in base]
    return out


class LockedDependencies(MetadataHookInterface):
    PLUGIN_NAME = "custom"

    def update(self, metadata: dict[str, Any]) -> None:
        requires: list[str] = self.config["requires"]
        server = next(r for r in requires if r.startswith("clickhouse-loom-server["))
        extras = server.split("[", 1)[1].split("]", 1)[0].split(",")
        platform_extras: dict[str, str] = self.config.get("platform_extras", {})
        root = Path(self.root).parent
        metadata["dependencies"] = [*requires, *pinned(root, extras, platform_extras)]
