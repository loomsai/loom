#!/usr/bin/env python3
"""Render the chart with `secrets.existingSecret` set and unset, and check that the pods and
hook Jobs read the Secret the chart says they read. `--set` types a digits-only name as a
number, and an int `0` reads as absent to `not` and `default`; the name must still reach
Kubernetes as a string, in every `secretRef` and `secretKeyRef`, and the chart must not render
its own Secret beside a named one. Each case runs with `--set` and with `--set-string`.

    python -m scripts.gates.helm_secret_name

Needs `helm` on PATH and PyYAML.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from scripts.gates.helm_metadata_egress import EVERYTHING, render, sets

# The objects that read the release Secret, by kind and name, with the Secret each reads
# when `secrets.existingSecret` is unset (the hook Jobs carry a Secret of their own).
READERS = {
    "Deployment/loom": "loom",
    "StatefulSet/loom-workers": "loom",
    "Job/loom-publish": "loom-publish",
    "CronJob/loom-analytics-export": "loom",
}
OPTIONAL_OBJECTS = (*EVERYTHING, "devClickhouse.enabled=true")


def secret_refs(node: Any) -> Iterator[Any]:
    """The `name` of every `secretRef` and `secretKeyRef` under `node`, whatever its type."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("secretRef", "secretKeyRef") and isinstance(value, dict):
                yield value.get("name")
            yield from secret_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from secret_refs(item)


def check(what: str, existing: str | None, args: tuple[str, ...]) -> None:
    docs = render(*args, *sets(*OPTIONAL_OBJECTS))
    refs = list(secret_refs(docs))
    wrong = [r for r in refs if not isinstance(r, str)]
    assert not wrong, f"{what}: a Secret name renders as {type(wrong[0]).__name__}, not a string"

    objects = {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}
    for name, release in READERS.items():
        assert name in objects, f"{what}: no {name} in the render"
        expected = release if existing is None else existing
        read = set(secret_refs(objects[name]))
        assert expected in read, f"{what}: {name} reads {sorted(read)}, not {expected}"
        if existing is not None:
            assert not read & set(READERS.values()), (
                f"{what}: {name} still reads a Secret the chart owns: {sorted(read)}"
            )

    carriers = [
        d["metadata"]["name"]
        for d in docs
        if d["kind"] == "Secret"
        and "LOOM_JWT_SECRET" in {**(d.get("data") or {}), **(d.get("stringData") or {})}
    ]
    if existing is None:
        assert "loom" in carriers, f"{what}: the release Secret carries no LOOM_JWT_SECRET"
    else:
        assert not carriers, f"{what}: Secret {carriers} rendered beside the named one"
    print(f"{what}: {len(refs)} references, all strings")


def main() -> None:
    check("no name", None, ())
    check("plain name", "ci-secret", sets("secrets.existingSecret=ci-secret"))
    for name in ("12345", "0"):
        value = f"secrets.existingSecret={name}"
        check(f"--set {value}", name, sets(value))
        check(f"--set-string {value}", name, ("--set-string", value))
    print("Helm Secret name contract passed")


if __name__ == "__main__":
    main()
