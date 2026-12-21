"""The corpus and the access models of the documents-at-scale `permissioned` leg.

A corpus is a set of Parquet files of embedded texts, listed in
`bench/corpora/documents_scale.json` by its content alone: a name, the label of the
embedding model the vectors were made with, their dimensions, the rows the files hold,
the file column of each field the harness reads (`id`, `text`, `embedding`) and the
SHA-256 of each file. The operator fetches the files into one directory and passes it as
`--corpus-dir`; a corpus that is not listed, or a file that is missing or whose digest is
not the listed one, refuses the run. A new corpus is a change that adds an entry.

The files are staged into `bench_corpus.<name>` on the run's ClickHouse, which decodes
the Parquet itself, then numbered into `bench_corpus.<name>_rows` in `cityHash64(id)`
order. One row in every `QUERY_EVERY` (`cityHash64(id) % 1000 = 0`) is held out as a
query and gets no number, so no query is in the corpus it searches. A run without a
corpus generates random vectors of the fake embedder's width the same way.

An access model gives mirror row `r` an access list, generated inside ClickHouse from the
row number alone, so a load is deterministic and a reader's share is exact to one row
per group it is in:

- `grouped`: every row lists the group `all@bench.invalid`; rows `r % 10 = 0`, `r % 100 =
  1` and `r % 1000 = 2` (10%, 1% and 0.1% of the rows, disjoint) list one large group each,
  and the other rows one of `teams` small groups of equal size, dealt in turn;
- `random`: every row lists its owner and up to three other people of `people`, drawn by
  hash, so most rows' lists are their own; rows `r % 10 = 3`, `r % 101 = 5` and `r %
  997 = 7` also list `g10`, `g1` and `g01` (residues of coprime moduli, so the three are
  independent).

A row's access set is its sorted, distinct list, and its `set_id` is `cityHash64` of it.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Final, Literal

CORPORA_FILE: Final = Path(__file__).parent / "corpora" / "documents_scale.json"
DATABASE: Final = "bench_corpus"
QUERY_EVERY: Final = 1000  # cityHash64(id) % 1000 = 0 is held out as a query
FIELDS: Final = ("id", "text", "embedding")
DOMAIN: Final = "bench.invalid"  # a reserved name: no address of the load reaches anyone
_SETTINGS = "non_replicated_deduplication_window = 1000"


@dataclass(frozen=True)
class CorpusSpec:
    """One corpus. `rows` counts the rows of its files, before the hold-out; `columns`
    maps each field the harness reads to the file column that holds it. A corpus with no
    `files` is generated: random vectors, which no run takes as evidence."""

    name: str
    model: str
    dims: int
    rows: int
    files: dict[str, str] = field(default_factory=dict)
    columns: dict[str, str] = field(default_factory=lambda: {f: f for f in FIELDS})

    @property
    def table(self) -> str:
        """The staged rows, ordered by `n = cityHash64(id)`."""
        return f"{DATABASE}.{re.sub(r'[^0-9a-z]', '_', self.name)}"

    @property
    def numbered(self) -> str:
        """The rows outside the hold-out, numbered from 0 in `n` order (`r`)."""
        return f"{self.table}_rows"

    @property
    def random(self) -> bool:
        return not self.files


@dataclass(frozen=True)
class Query:
    id: str
    text: str
    vector: list[float]


@cache
def corpora() -> dict[str, CorpusSpec]:
    """The listed corpora by name; a malformed list stops the run."""
    try:
        specs = [CorpusSpec(**entry) for entry in json.loads(CORPORA_FILE.read_text())["corpora"]]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"{CORPORA_FILE} is not a corpus list: {e}") from e
    for spec in specs:
        if set(spec.columns) != set(FIELDS) or not spec.files:
            raise SystemExit(f"{CORPORA_FILE}: corpus {spec.name} lists no files, or not {FIELDS}")
    return {spec.name: spec for spec in specs}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1 << 24):
            digest.update(block)
    return digest.hexdigest()


def check(name: str, directory: Path) -> CorpusSpec:
    """The listed corpus `name`, once every file it lists is in `directory` with its
    listed digest; any other answer stops the run."""
    spec = corpora().get(name)
    if spec is None:
        raise SystemExit(f"corpus {name} is not listed in {CORPORA_FILE}: {sorted(corpora())}")
    for file, listed in sorted(spec.files.items()):
        path = directory / file
        if not path.is_file():
            raise SystemExit(f"corpus {name}: {file} is not in {directory}")
        held = _sha256(path)
        if held != listed:
            raise SystemExit(f"corpus {name}: {file} has digest {held}, the list says {listed}")
    return spec


def random_corpus(model: str, dims: int, rows: int, queries: int) -> CorpusSpec:
    """A generated corpus of `dims`-wide random vectors with at least `rows` rows outside
    the hold-out and `queries` held out."""
    total = max(math.ceil(rows * 1.002) + 2000, queries * QUERY_EVERY * 6 // 5)
    return CorpusSpec(f"random-{dims}-{total}", model, dims, total)


def _create(ch: Any, spec: CorpusSpec) -> None:
    ch.command(f"CREATE DATABASE IF NOT EXISTS {DATABASE}")
    ch.command(
        f"CREATE TABLE IF NOT EXISTS {spec.table} (id String, text String, "
        "embedding Array(Float32), n UInt64 MATERIALIZED cityHash64(id)) "
        f"ENGINE = MergeTree ORDER BY n SETTINGS {_SETTINGS}"
    )
    ch.command(
        f"CREATE TABLE IF NOT EXISTS {spec.numbered} (r UInt64, id String, text String, "
        f"embedding Array(Float32)) ENGINE = MergeTree ORDER BY r SETTINGS {_SETTINGS}"
    )


def stage(ch: Any, spec: CorpusSpec, directory: Path | None = None) -> int:
    """Stage `spec` into `spec.table` and number its rows outside the hold-out into
    `spec.numbered`, unless they hold it already; the rows staged. A listed file goes to
    ClickHouse as it is, in one `INSERT … SELECT FROM input()`, so ClickHouse decodes the
    Parquet and the harness needs no Parquet library; a generated corpus is drawn by
    `cityHash64`, so it is the same at every run."""
    _create(ch, spec)
    if _count(ch, spec.table) != spec.rows:
        ch.command(f"TRUNCATE TABLE {spec.table}")
        ch.command(f"TRUNCATE TABLE {spec.numbered}")
        fill = {"max_insert_threads": 1}
        if spec.random:
            ch.command(
                f"INSERT INTO {spec.table} (id, text, embedding) SELECT "
                "concat('random-', toString(number)), concat('row ', toString(number)), "
                f"arrayMap(j -> (cityHash64(number, j) % 2000001) / 1e6 - 1, range({spec.dims})) "
                f"FROM numbers({spec.rows})",
                settings=fill,
            )
        for file in sorted(spec.files):
            cols = {f: f"`{spec.columns[f]}`" for f in FIELDS}
            structure = (
                f"{cols['id']} String, {cols['text']} String, {cols['embedding']} Array(Float32)"
            )
            ch.command(
                f"INSERT INTO {spec.table} (id, text, embedding) "
                f"SELECT {cols['id']}, {cols['text']}, {cols['embedding']} "
                f"FROM input('{structure}') FORMAT Parquet",
                data=((directory or Path()) / file).read_bytes(),
                settings=fill,
            )
            print(f"  corpus {spec.name}: staged {file}", flush=True)
        staged = _count(ch, spec.table)
        if staged != spec.rows:
            raise SystemExit(
                f"corpus {spec.name}: its files hold {staged:,} rows, the list says {spec.rows:,}"
            )
    wrong = _count(ch, spec.table, f"length(embedding) != {spec.dims}")
    if wrong:
        raise SystemExit(f"corpus {spec.name}: {wrong:,} vectors are not {spec.dims} wide")
    outside = _count(ch, spec.table, f"n % {QUERY_EVERY} != 0")
    if _count(ch, spec.numbered) != outside:
        ch.command(f"TRUNCATE TABLE {spec.numbered}")
        # The window numbers the keys alone; the join then streams the wide rows once.
        ch.command(
            f"INSERT INTO {spec.numbered} SELECT k.r, s.id, s.text, s.embedding "
            f"FROM {spec.table} AS s INNER JOIN (SELECT n, row_number() OVER (ORDER BY n) - 1 "
            f"AS r FROM {spec.table} WHERE n % {QUERY_EVERY} != 0) AS k ON s.n = k.n",
            settings={"max_insert_threads": 1},
        )
    return spec.rows


def _count(ch: Any, table: str, where: str = "1") -> int:
    return int(ch.query(f"SELECT count() FROM {table} WHERE {where}").result_rows[0][0])


def require_rows(ch: Any, spec: CorpusSpec, needed: int, what: str) -> None:
    """Refuse a corpus with fewer rows outside the hold-out than `needed`."""
    held = _count(ch, spec.numbered)
    if held < needed:
        raise SystemExit(
            f"corpus {spec.name} holds {held:,} rows outside the hold-out; {what} needs {needed:,}"
        )


def queries(ch: Any, spec: CorpusSpec, n: int) -> list[Query]:
    """The first `n` held-out rows by `cityHash64(id)`."""
    rows = ch.query(
        f"SELECT id, text, embedding FROM {spec.table} WHERE n % {QUERY_EVERY} = 0 "
        "ORDER BY n LIMIT {n:UInt32}",
        parameters={"n": n},
    ).result_rows
    if len(rows) < n:
        raise SystemExit(f"corpus {spec.name} holds out {len(rows)} queries; the run asks for {n}")
    return [Query(str(i), str(t), [float(x) for x in v]) for i, t, v in rows]


# --- access models ------------------------------------------------------------------------

AccessKind = Literal["grouped", "random"]
ACCESS_KINDS: Final[tuple[AccessKind, ...]] = ("grouped", "random")
EVERYONE: Final = f"all@{DOMAIN}"
# The grouped model's large sets: (modulus, residue) -> its group.
LARGE: Final = {
    (10, 0): f"share-10@{DOMAIN}",
    (100, 1): f"share-1@{DOMAIN}",
    (1000, 2): f"share-01@{DOMAIN}",
}
# The random model's groups: (modulus, residue) -> its group.
RANDOM_GROUPS: Final = {
    (10, 3): f"g10@{DOMAIN}",
    (101, 5): f"g1@{DOMAIN}",
    (997, 7): f"g01@{DOMAIN}",
}
SWEEP: Final = (1, 4, 16, 64, 256, 1000)  # small sets a granule-cut reader is in
_SMALL = 1 - 0.1 - 0.01 - 0.001  # the grouped rows outside the three large sets


@dataclass(frozen=True)
class SetLayout:
    """A model's access list of mirror row `r`, as SQL over `r`."""

    kind: AccessKind
    groups: str
    emails: str

    @property
    def keys(self) -> str:
        """The row's access set: its addresses, sorted and distinct."""
        return f"arraySort(arrayDistinct(arrayConcat({self.groups}, {self.emails})))"

    @property
    def set_id(self) -> str:
        return f"cityHash64({self.keys})"


@dataclass(frozen=True)
class Reader:
    """A probe principal: the addresses that admit it (its groups, then its own address,
    which admits nothing the load writes but what is planted for it) and the share of
    rows the model gives it. A `sweep` reader measures the granule cut and is held to no
    bar."""

    name: str
    keys: tuple[str, ...]
    share: float
    sweep: bool = False

    @property
    def email(self) -> str:
        return self.keys[-1]

    @property
    def groups(self) -> tuple[str, ...]:
        return self.keys[:-1]


def own_address(kind: str, name: str) -> str:
    return f"{name.lower().replace('.', '')}-{kind}@{DOMAIN}"


def mirror_namespace(kind: AccessKind) -> str:
    """The namespace the served mirror of `kind` is read in."""
    return f"m-{kind}"


def _team(t: int) -> str:
    return f"team-{t}@{DOMAIN}"


def grouped(teams: int = 1000) -> tuple[SetLayout, list[Reader]]:
    """The grouped model and its readers: R100 reads every row, R10, R1 and R0.1 one
    large set each, R10m 112 small sets and R1m 11; sweep readers S1 to S1000 read 1 to
    1,000 small sets."""
    # A small row's team is its rank among the small rows, dealt in turn: every team
    # holds as many rows as any other, to one.
    rank = "(r - intDiv(r + 9, 10) - intDiv(r + 98, 100) - intDiv(r + 997, 1000))"
    team = f"concat('team-', toString({rank} % {teams}), '@{DOMAIN}')"
    large = ", ".join(f"r % {m} = {k}, '{g}'" for (m, k), g in LARGE.items())
    lay = SetLayout("grouped", f"['{EVERYONE}', multiIf({large}, {team})]", "[]")

    def reader(name: str, groups: Sequence[str], share: float, sweep: bool = False) -> Reader:
        return Reader(name, (*groups, own_address("grouped", name)), share, sweep)

    readers = [
        reader("R100", [EVERYONE], 1.0),
        *(reader(f"R{100 / m:g}", [g], 1 / m) for (m, _k), g in LARGE.items()),
        reader("R10m", [_team(t) for t in range(112)], 112 * _SMALL / teams),
        reader("R1m", [_team(t) for t in range(11)], 11 * _SMALL / teams),
        *(
            reader(f"S{k}", [_team(t) for t in range(k)], k * _SMALL / teams, sweep=True)
            for k in SWEEP
        ),
    ]
    return lay, readers


def random_lists(people: int = 50_000) -> tuple[SetLayout, list[Reader]]:
    """The random model and its readers R10, R1 and R0.1, members of `g10`, `g1` and
    `g01`. A reader of every row is not run here: it reads what the grouped model's R100
    reads."""
    person = f"concat('p', toString(cityHash64(r, {{salt}}) % {people}), '@{DOMAIN}')"
    owner = person.format(salt="'owner'")
    shared = person.format(salt="'shared', j")
    emails = f"arrayConcat([{owner}], arrayMap(j -> {shared}, range(cityHash64(r, 'n') % 4)))"
    groups = ", ".join(f"if(r % {m} = {k}, ['{g}'], [])" for (m, k), g in RANDOM_GROUPS.items())
    lay = SetLayout("random", f"arrayConcat({groups})", emails)
    readers = [
        Reader(name, (g, own_address("random", name)), 1 / m)
        for name, ((m, _k), g) in zip(("R10", "R1", "R0.1"), RANDOM_GROUPS.items(), strict=True)
    ]
    return lay, readers


def layout(kind: AccessKind) -> tuple[SetLayout, list[Reader]]:
    return grouped() if kind == "grouped" else random_lists()


def assert_shares(
    ch: Any, table: str, readers: Sequence[Reader], where: str = "1"
) -> dict[str, float]:
    """Each reader's share of `table`'s rows that `where` keeps, counted by the rows its
    addresses admit. A count more than 2% off the model's stops the run, or more than
    one row per group the reader is in where that is more: a residue or a team holds
    its share to one row."""
    admitted = ", ".join(
        f"countIf(hasAny(acl_keys, {{k{i}:Array(String)}}))" for i in range(len(readers))
    )
    params = {f"k{i}": list(r.keys) for i, r in enumerate(readers)}
    total, *counts = ch.query(
        f"SELECT count(), {admitted} FROM {table} WHERE {where}", parameters=params
    ).result_rows[0]
    measured = {r.name: n / max(1, total) for r, n in zip(readers, counts, strict=True)}
    for r, n in zip(readers, counts, strict=True):
        if abs(n - r.share * total) > max(0.02 * r.share * total, len(r.groups)):
            raise SystemExit(
                f"{r.name} reads {measured[r.name]:.2%} of rows; the model asks for {r.share:.2%}"
            )
    return measured


def _access_json_parts() -> tuple[str, str, str]:
    """`access_list.to_json` of a list naming emails and groups, split around them: it
    is built from `to_json` itself, so the SQL below cannot drift from it."""
    from server.knowledge.domain.access_list import AccessList, to_json

    text = to_json(AccessList(emails=("@emails@",), groups=("@groups@",)))
    head, rest = text.split('["@emails@"]')
    middle, tail = rest.split('["@groups@"]')
    return head, middle, tail


def access_json_sql(emails: str, groups: str) -> str:
    """SQL for the stored access list of a document whose list names the addresses of
    the arrays `emails` and `groups`, as `to_json` writes it: each array sorted and
    distinct, rendered compact."""
    head, middle, tail = (p.replace("\\", "\\\\").replace("'", "\\'") for p in _access_json_parts())
    return (
        f"concat('{head}', toJSONString(arraySort(arrayDistinct({emails}))), '{middle}', "
        f"toJSONString(arraySort(arrayDistinct({groups}))), '{tail}')"
    )
