"""A cell's bucket prefix is refused at registration when it shares objects with another
cell's (server/router/directory.py `_overlaps`; docs/architecture/cells.md, "Checked
continuously, not only at attach"), every root a cell writes under counted: its prefix (the
originals), its compiler-tier parts' root and its context offloads' root
(server/core/object_store.py `roots()`)."""

from __future__ import annotations

import ast
import inspect
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from server.core import object_store
from server.router import directory
from server.settings import settings


@pytest.mark.parametrize(
    ("prefix", "other", "shared"),
    [
        ("cells/a", "cells/a", True),
        ("cells/a", "cells/a/sub", True),
        ("cells/a", "cells", True),
        ("cells/a", "", True),
        # Cell A's parts sit under `cells/a-scip/`: a cell with that prefix would have its
        # originals expired by A's lifecycle rule for the parts.
        ("cells/a", "cells/a-scip", True),
        ("cells/a", "cells/a-scip/x", True),
        # Cell A's offloads sit under `cells/a-offloads/`: A's offload sweep deletes a
        # day-old object there that no head of A names, another cell's original among them.
        ("cells/a", "cells/a-offloads", True),
        # A cell under `cells/a-offloads/sub` has its parts' root inside A's offloads root,
        # where the lifecycle rule for its parts expires A's offloads of an org `sub-scip`.
        ("cells/a", "cells/a-offloads/sub", True),
        ("cells/a-scip", "cells/a-offloads", False),
        ("cells/a", "cells/ab", False),
        ("cells/a", "cells/a-scipper", False),
        ("cells/a", "cells/a-offloadsx", False),
        ("cells/a", "cells/b", False),
    ],
)
def test_two_prefixes_share_objects_when_a_root_of_one_holds_a_root_of_the_other(
    prefix: str, other: str, shared: bool
) -> None:
    assert directory._overlaps(prefix, other) is shared
    assert directory._overlaps(other, prefix) is shared


# Where `document_s3_prefix` is read, by (module, function): the object store's root
# builders, the settings' own validation, and the cell identity checks that send or compare
# the prefix whole, never building a key from it.
_PREFIX_READERS = {
    ("server/settings/catalog.py", "_check_object_store"),
    ("server/core/object_store.py", "root_prefix"),
    ("server/core/object_store.py", "scip_root"),
    ("server/core/object_store.py", "offload_root"),
    ("server/cli/cell_control.py", "paired"),
    ("server/cli/cell_prepare.py", "_prepare_locked"),
    ("server/cli/cell_restore_stores.py", "check_descriptor"),
    ("server/core/cell.py", "fingerprint_for"),
    ("server/core/cell_probe.py", "_bucket_served"),
}


def _scopes_reading_the_prefix(node: ast.AST, scope: str) -> Iterator[str]:
    """The innermost function (or `<module>`) of each place under `node` that names
    `document_s3_prefix`."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            yield from _scopes_reading_the_prefix(child, child.name)
            continue
        if (isinstance(child, ast.Attribute) and child.attr == "document_s3_prefix") or (
            isinstance(child, ast.Constant) and child.value == "document_s3_prefix"
        ):
            yield scope
        yield from _scopes_reading_the_prefix(child, scope)


def _prefix_reads(root: Path) -> set[tuple[str, str]]:
    """Each (module, function) under `server/` that names `document_s3_prefix`."""
    found: set[tuple[str, str]] = set()
    for path in sorted((root / "server").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        text = path.read_text()
        if "document_s3_prefix" not in text:
            continue
        found |= {(rel, scope) for scope in _scopes_reading_the_prefix(ast.parse(text), "<module>")}
    return found


def test_the_router_counts_the_roots_the_object_store_writes_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The router keeps its own copy of the roots' suffixes, so it imports neither the
    object store nor the ClickHouse client it pulls in: it fails here when the roots the two
    name differ, and when code under `server/` other than the root builders, the settings'
    own validation and the identity checks reads `document_s3_prefix`, as a root built from
    the setting would."""
    assert _prefix_reads(Path(__file__).resolve().parents[2]) == _PREFIX_READERS
    monkeypatch.setattr(settings, "document_s3_prefix", "cells/a")
    assert object_store.roots() == [f"cells/a{suffix}/" for suffix in directory._ROOT_SUFFIXES]


def test_every_key_prefix_the_object_store_builds_lies_in_one_of_its_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What each `*_root` and `*_prefix` function of the object store returns (its roots,
    and the prefixes of an org, a namespace or an original under them) and each key its
    builders of a whole key make (an original, an offload, a compiler-tier job's placement
    and its part) lies inside one of the roots the router counts, not above them, where a
    cell the check admits could share its objects. A new module-level function of the store
    annotated to return a `Location` fails here until the test builds its key."""
    monkeypatch.setattr(settings, "document_s3_prefix", "cells/a")
    # The store's functions, a decorated one (a cache) by the function it wraps.
    functions = {
        name: fn
        for name, fn in vars(object_store).items()
        if inspect.isfunction(inspect.unwrap(fn))
        and inspect.unwrap(fn).__module__ == object_store.__name__
    }
    builders = {
        name
        for name, fn in functions.items()
        if "Location" in str(inspect.signature(fn).return_annotation)
    }
    built = {}
    for name, fn in functions.items():
        if not name.endswith(("_root", "_prefix")):
            continue
        params = inspect.signature(fn).parameters.values()
        args = ["x"] * sum(p.kind is p.POSITIONAL_OR_KEYWORD for p in params)
        built[name] = fn(*args)
    assert {"root_prefix", "scip_root", "offload_root", "offload_prefix"} <= set(built)
    placement = object_store.new_scip_placement("x", "x", 1)
    built["new_location"] = object_store.new_location("x", "x", "0" * 64).key
    built["offload_location"] = object_store.offload_location("x", "x", "x", "0" * 32).key
    built["new_scip_placement"] = placement.key
    built["scip_part_location"] = object_store.scip_part_location(placement, 1, uuid.uuid4()).key
    assert builders <= set(built)
    roots = tuple(f"cells/a{suffix}/" for suffix in directory._ROOT_SUFFIXES)
    assert [name for name, key in built.items() if not key.startswith(roots)] == []


def test_a_later_cell_whose_roots_hold_objects_is_told_which_roots() -> None:
    """The refusal names each root prepare counted, from the prefix the cell registers."""
    reg = directory.Registration(
        cell="b",
        host="b.example.com",
        deployment_id="d",
        credential_sha256="0" * 64,
        bucket="bucket",
        bucket_prefix="cells/b",
        probe_url="",
        is_first=False,
        tenancy_rows=0,
        state_rows=0,
        prefix_objects=1,
        processes_without_cell=0,
    )
    refusal = directory._held_refusal(reg)
    missing = [s for s in directory._ROOT_SUFFIXES if f"`cells/b{s}/`" not in refusal]
    assert missing == [], refusal
