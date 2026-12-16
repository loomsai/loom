"""PHP fast-tier parsing: types, functions and methods as symbols under file-scoped names,
call, `new`, base and trait sites bound by `lane_units`, `use` and `require` specifiers
resolved to repository files, and chunks cut on the function spans."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("tree_sitter_php")

from server.code.app.index.ingest_chunks import _chunks_for
from server.code.app.index.ingest_edges import _lane_site_edges
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.app.index.ingest_resolve import _resolve_lane_includes
from server.code.domain.extract import lang_php
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.lang_php import (
    parse_php,
    reference_sites,
    resolve_imports,
    wanted_paths,
)
from server.code.domain.extract.name_scope import qualified_name_class
from server.code.domain.extract.treesitter import ParsedFile, file_symbol_id
from tests.unit.lane_walks import NameRepo, edge_rows, lane_edges, name_table

ORDER = b"""<?php

declare(strict_types=1);

namespace App\\Models;

use App\\Concerns\\HasTotals;
use JsonSerializable;

/** A customer's order. */
#[Table('orders')]
final class Order extends Model implements JsonSerializable, \\Countable
{
    use HasTotals, Audited;

    private array $lines = [];

    public function __construct(private int $id) {}

    // The lines summed.
    public function total(): float { return $this->subtotal() + self::tax(); }
    private function subtotal(): float { return 0.0; }
    private static function tax(): float { return 0.1; }
    abstract protected function audit(): void;
    public static function make(int $id): static { return new static($id); }
}

interface Shippable { public function weight(): float; }
trait Audited { public function audited(): bool { return true; } }
enum Status: string { case Draft = 'draft'; case Paid = 'paid'; }
function helper(int $n): int { return $n; }
"""


def _parse(path: str, source: bytes) -> ParsedFile:
    pf, err = parse_for_ingest(path, source)
    assert err == "" and pf is not None
    return pf


def _sites(pf: ParsedFile) -> list[tuple[str, str]]:
    return [(name, kind) for _line, name, kind, _owner in reference_sites(pf)]


class _Repo(NameRepo):
    """The reads the ingest makes of the index for a PHP file, over a fixed namespace."""

    def __init__(
        self,
        paths: frozenset[str] | set[str] = frozenset(),
        table: dict[str, list[tuple[str, str, str]]] | None = None,
    ) -> None:
        super().__init__(table or {})
        self.paths = set(paths)

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> list[str]:
        return [p for p in paths if p in self.paths]


def _resolved(path: str, source: bytes, paths: set[str]) -> list[str]:
    pf = parse_php(path, source)
    asyncio.run(_resolve_lane_includes(_Repo(paths), "o", "n", pf))  # type: ignore[arg-type]
    return pf.includes


def test_detects_php() -> None:
    assert detect_by_extension("app/Models/Order.php") == detect_by_extension("a/B.PHP") == "php"
    pf = _parse("app/Models/Order.php", ORDER)
    assert pf.lang == "php" and pf.tree is not None
    # a dotted scope: the name gate reads the symbols as a script language's
    assert {qualified_name_class(s.qualified_name) for s in pf.symbols} == {"script"}
    root = parse_php("index.php", b"<?php function boot() {}\n").symbols
    assert [(s.qualified_name, qualified_name_class(s.qualified_name)) for s in root] == [
        ("root.index::boot", "script")
    ]


def test_types_and_functions_with_kinds_and_no_namespace_in_qn() -> None:
    types = {
        (s.qualified_name, s.kind, s.signature)
        for s in _parse("app/Models/Order.php", ORDER).symbols
        if s.kind != "function" or "::" not in s.qualified_name.split("::", 1)[1]
    }
    assert types == {
        ("app.Models.Order::Order", "class", "class Order"),  # modifiers and bases excluded
        ("app.Models.Order::Shippable", "interface", "interface Shippable"),
        ("app.Models.Order::Audited", "trait", "trait Audited"),
        ("app.Models.Order::Status", "enum", "enum Status"),
        ("app.Models.Order::helper", "function", "(int $n)"),
    }
    # a braced namespace block reads the same as a file-wide one
    braced = parse_php("src/Tax.php", b"<?php namespace App { class Tax { function f() {} } }\n")
    assert [s.qualified_name for s in braced.symbols] == ["src.Tax::Tax", "src.Tax::Tax::f"]


def test_methods_constructor_and_bodyless_members() -> None:
    pf = _parse("app/Models/Order.php", ORDER)
    members = [
        (s.name, s.signature, s.has_body)
        for s in pf.symbols
        if s.qualified_name.startswith("app.Models.Order::Order::")
    ]
    assert members == [
        ("__construct", "(private int $id)", True),
        ("total", "()", True),
        ("subtotal", "()", True),
        ("tax", "()", True),
        ("audit", "()", False),  # abstract
        ("make", "(int $id)", True),
    ]
    weight = next(s for s in pf.symbols if s.name == "weight")
    assert (weight.qualified_name, weight.has_body) == (
        "app.Models.Order::Shippable::weight",
        False,
    )
    # an overload-free language: one id per method, distinct by qualified name
    assert len({s.id for s in pf.symbols}) == len(pf.symbols)


def test_a_signature_is_cut_and_a_function_in_a_default_value_has_its_own() -> None:
    src = b"<?php\nfunction a($f = function () { function b(int $y) {} }, $z = '%s') {}\n" % (
        b"z" * 2000
    )
    a, b = parse_php("lib/a.php", src).symbols
    assert (b.qualified_name, b.signature) == ("lib.a::b", "(int $y)")
    assert a.signature == "($f = function () { function b(int $y) {} }, $z = '".ljust(300, "z")


def test_doc_comment_return_type_and_attribute_lines() -> None:
    pf = _parse("app/Models/Order.php", ORDER)
    by_name = {s.name: s for s in pf.symbols}
    order = by_name["Order"]
    # the attribute line is the declaration's: its span starts on it, under the docblock
    assert (order.doc_comment, order.start_line, order.end_line) == (
        "/** A customer's order. */",
        11,
        26,
    )
    total = by_name["total"]
    assert (total.doc_comment, total.return_type) == ("// The lines summed.", "float")
    assert (by_name["make"].return_type, by_name["__construct"].return_type) == ("static", "")


def test_a_return_type_is_cut_as_a_signature_is() -> None:
    union = "A" + "|A" * 100_000
    src = f"<?php\nfunction a(): {union} {{}}\nfunction b(): A  |  B {{}}\n".encode()
    a, b = parse_php("lib/a.php", src).symbols
    assert (a.return_type, b.return_type) == (union[:300], "A | B")


def test_html_around_php_blocks_keeps_symbols_and_lines() -> None:
    src = b"""<!doctype html>
<h1>Orders</h1>
<?php
function row_html(array $row): string { return implode(', ', $row); }
?>
<table>
<?php foreach ($rows as $row): ?>
<tr><td><?= row_html($row) ?></td></tr>
<?php endforeach; ?>
</table>
<?php class Footer { public function html() { return '</html>'; } } ?>
"""
    pf = _parse("resources/views/orders.php", src)
    assert [(s.name, s.start_line) for s in pf.symbols] == [
        ("row_html", 4),
        ("Footer", 11),
        ("html", 11),
    ]
    assert [(line, name, owner) for line, name, _kind, owner in reference_sites(pf)] == [
        (8, "row_html", -1)
    ]


def test_same_file_call_on_this_binds_at_1() -> None:
    calls = edge_rows(lane_edges(lang_php, _parse("app/Models/Order.php", ORDER)))
    assert (
        "calls",
        "app.Models.Order::Order::total",
        "app.Models.Order::Order::subtotal",
        1.0,
    ) in calls


def test_static_calls_on_self_and_on_a_class() -> None:
    pf = _parse("app/Models/Order.php", ORDER)
    assert ("calls", "app.Models.Order::Order::total", "app.Models.Order::Order::tax", 1.0) in (
        edge_rows(lane_edges(lang_php, pf))
    )
    caller = parse_php(
        "app/Jobs/Ship.php",
        b"<?php class Ship { function run() { Order::make(1); \\App\\Models\\Order::make(2); } }\n",
    )
    assert _sites(caller) == [("make", "call"), ("make", "call")]
    assert {
        (e.from_qualified_name, e.to_qualified_name, e.confidence)
        for e in lane_edges(lang_php, caller, pf)
    } == {("app.Jobs.Ship::Ship::run", "app.Models.Order::Order::make", 0.6)}


def test_cross_file_call_binds_repo_unique_at_0_6() -> None:
    order = _parse("app/Models/Order.php", ORDER)
    controller = _parse(
        "app/Http/Controllers/OrderController.php",
        b"<?php\nclass OrderController\n{\n    function show($o) { return $o->total(); }\n}\n",
    )
    repo = _Repo(table=name_table(order))
    edges = asyncio.run(_lane_site_edges(repo, "o", "n", controller))  # type: ignore[arg-type]
    assert [(e.to_qualified_name, e.confidence, e.line) for e in edges] == [
        ("app.Models.Order::Order::total", 0.6, 4)
    ]
    assert repo.asked == ["total"]


def test_a_bare_call_binds_a_free_function_and_a_receiver_call_a_method() -> None:
    # PHP has no implicit `$this`: `helper()` in a class that defines `helper` is the free one
    own = parse_php(
        "app/A.php",
        b"<?php\nclass A\n{\n    function helper() {}\n"
        b"    function run($x) { return helper($x); }\n}\n",
    )
    assert edge_rows(lane_edges(lang_php, own)) == set()
    helpers = parse_php(
        "app/helpers.php",
        b"<?php\nfunction helper($x) { return $x; }\nfunction user() { return null; }\n",
    )
    assert edge_rows(lane_edges(lang_php, own, helpers)) == {
        ("calls", "app.A::A::run", "app.helpers::helper", 0.6)
    }
    both = parse_php(
        "app/B.php",
        b"<?php\nfunction helper($x) { return $x; }\nclass B\n{\n    function helper() {}\n"
        b"    function run($x) { return helper($x); }\n}\n",
    )
    assert edge_rows(lane_edges(lang_php, both)) == {
        ("calls", "app.B::B::run", "app.B::helper", 1.0)
    }
    # a method of the name never makes a bare call ambiguous
    query = parse_php("wp/Query.php", b"<?php class WP_Query { function user() {} }\n")
    template = parse_php("wp/single.php", b"<?php\nif (user()) { echo 1; }\n")
    assert edge_rows(lane_edges(lang_php, template, helpers, query)) == {
        ("calls", "wp/single.php", "app.helpers::user", 0.6)
    }
    # `$x->user()` and `A::user()` never land on the free `user`
    controller = parse_php(
        "app/C.php",
        b"<?php\nclass C\n{\n    function show($request) { return $request->user(); }\n"
        b"    function current() { return Account::user(); }\n}\n",
    )
    assert edge_rows(lane_edges(lang_php, controller, helpers)) == set()
    assert edge_rows(lane_edges(lang_php, controller, helpers, query)) == {
        ("calls", "app.C::C::show", "wp.Query::WP_Query::user", 0.6),
        ("calls", "app.C::C::current", "wp.Query::WP_Query::user", 0.6),
    }


def test_a_function_or_type_declared_in_a_function_body_is_named_at_the_file_top() -> None:
    # PHP declares both globally; a class declared in an anonymous class's method too
    pf = parse_php(
        "lib/a.php",
        b"<?php\nfunction outer() {\n    function inner() { return 1; }\n    return inner();\n}\n"
        b"class K { function m() { function deep() {} return deep(); } }\n"
        b"function boot() { class Installer { function run() {} } }\n"
        b"class P { public $x = new class { function m() { interface Hook {} } }; }\n",
    )
    assert [s.qualified_name for s in pf.symbols] == [
        "lib.a::outer",
        "lib.a::inner",
        "lib.a::K",
        "lib.a::K::m",
        "lib.a::deep",
        "lib.a::boot",
        "lib.a::Installer",
        "lib.a::Installer::run",
        "lib.a::P",
        "lib.a::Hook",
    ]
    assert edge_rows(lane_edges(lang_php, pf)) == {
        ("calls", "lib.a::outer", "lib.a::inner", 1.0),
        ("calls", "lib.a::K::m", "lib.a::deep", 1.0),
    }


def test_new_binds_to_the_class_not_its_constructor() -> None:
    order = _parse("app/Models/Order.php", ORDER)
    caller = parse_php(
        "app/Make.php",
        b"<?php\nclass Make\n{\n    function a() { return new Order(1); }\n"
        b"    function b() { return new \\App\\Models\\Order(2); }\n"
        b"    function c() { return new self(); }\n"
        b"    function d() { return new class { }; }\n"
        b"    function e($cls) { return new $cls(); }\n}\n",
    )
    assert {
        (e.from_qualified_name, e.to_qualified_name, e.confidence)
        for e in lane_edges(lang_php, caller, order)
    } == {
        ("app.Make::Make::a", "app.Models.Order::Order", 0.6),
        ("app.Make::Make::b", "app.Models.Order::Order", 0.6),
    }
    # `new static` names the class around it: no site
    assert ("static", "new") not in _sites(order)


def test_extends_implements_and_trait_use_are_inherits() -> None:
    model = parse_php("app/Models/Model.php", b"<?php abstract class Model { }\n")
    countable = parse_php("lib/Countable.php", b"<?php interface Countable { }\n")
    pf = _parse("app/Models/Order.php", ORDER)
    assert pf.inherits == []
    inherits = {
        (e.from_qualified_name, e.to_qualified_name, e.confidence)
        for e in lane_edges(lang_php, pf, model, countable)
        if e.edge_kind == "inherits"
    }
    assert inherits == {
        ("app.Models.Order::Order", "app.Models.Model::Model", 0.6),
        ("app.Models.Order::Order", "lib.Countable::Countable", 0.6),  # `\Countable`'s name
        ("app.Models.Order::Order", "app.Models.Order::Audited", 1.0),  # a trait
    }
    # an interface's own bases; a trait use's conflict block names no base
    more = parse_php(
        "app/More.php",
        b"<?php interface Sized extends Countable { }\n"
        b"class Both { use Audited, Other { Audited::audited insteadof Other; } }\n",
    )
    assert _sites(more) == [
        ("Countable", "heritage"),
        ("Audited", "heritage"),
        ("Other", "heritage"),
    ]


def test_a_use_alias_binds_the_name_it_imports() -> None:
    # Laravel's base controller extends the framework's under the name of the app's own
    api_base = parse_php(
        "app/Http/Controllers/Api/BaseController.php", b"<?php class BaseController {}\n"
    )
    controller = parse_php(
        "app/Http/Controllers/Controller.php",
        b"<?php\nnamespace App\\Http\\Controllers;\n"
        b"use Illuminate\\Routing\\Controller as BaseController;\n"
        b"abstract class Controller extends BaseController {}\n",
    )
    assert _sites(controller) == [("Controller", "heritage")]
    assert edge_rows(lane_edges(lang_php, controller, api_base)) == set()
    order = _parse("app/Models/Order.php", ORDER)
    make = parse_php(
        "app/Make.php",
        b"<?php\nuse App\\Models\\Order as OrderModel;\n"
        b"function a() { return new OrderModel(1); }\n",
    )
    assert edge_rows(lane_edges(lang_php, make, order)) == {
        ("calls", "app.Make::a", "app.Models.Order::Order", 0.6)
    }
    # a class's and a function's alias of one name are two names; a constant's renames no
    # site; `\Item` is the global class; another namespace declares its own aliases
    pf = parse_php(
        "app/Use.php",
        b"<?php\nnamespace App;\nuse App\\Models\\Order as Item;\n"
        b"use function App\\Support\\money as Item;\nuse function App\\Text\\{slug as s};\n"
        b"use App\\{function helper as h, const RATE as Line};\n"
        b"new Item(Item(s(h())));\nnew \\Item();\nnew Line();\n"
        b"namespace Other;\nnew Item(h());\n",
    )
    assert _sites(pf) == [
        ("Order", "new"),
        ("money", "bare"),
        ("slug", "bare"),
        ("helper", "bare"),
        ("Item", "new"),
        ("Line", "new"),
        ("Item", "new"),
        ("h", "bare"),
    ]


def test_a_variable_call_is_no_site() -> None:
    src = b"<?php function run($fn, $o, $m) { $fn(); $o->$m(); Order::{$m}(); helper(); }\n"
    assert _sites(parse_php("a.php", src)) == [("helper", "bare")]


def test_noise_names_only_on_own_receivers() -> None:
    src = b"""<?php
class Repo
{
    function count() { return 0; }
    function get() { return null; }
    function run($q) {
        count([]);
        $q->get();
        $q->first();
        Order::find(1);
        $this->get();
        self::find(2);
        parent::all();
        static::save();
        $q->count();
    }
}
"""
    sites = reference_sites(parse_php("src/Repo.php", src))
    assert [(line, name, kind) for line, name, kind, _owner in sites] == [
        (11, "get", "call"),  # `$this->get()`
        (12, "find", "call"),
        (13, "all", "call"),
        (14, "save", "call"),
        (15, "count", "call"),  # a builtin's name is noise only as a bare call
    ]


def test_anonymous_class_members_are_no_symbols() -> None:
    src = b"""<?php
class Hooks
{
    function register() {
        return new class extends Base implements Hook {
            use Audited;
            public function handle() { notify(); }
        };
    }
}
"""
    pf = parse_php("src/Hooks.php", src)
    assert [s.qualified_name for s in pf.symbols] == [
        "src.Hooks::Hooks",
        "src.Hooks::Hooks::register",
    ]
    # its calls are the enclosing method's, and its bases are no inherits site
    assert [(name, kind, owner) for _l, name, kind, owner in reference_sites(pf)] == [
        ("notify", "bare", 1)
    ]


def test_a_type_or_function_named_in_256_bytes_is_not_read() -> None:
    fits, over = "A" * 255, "B" * 256
    src = (
        f"<?php\nclass {fits} {{ function m() {{ a(); }} }}\n"
        f"class {over} {{ function m() {{ b(); require 'x.php'; }} }}\n"
        f"function {over}() {{ c(); }}\nfunction {fits}() {{ d(); }}\n"
    )
    pf = parse_php("a.php", src.encode())
    # nothing inside a name past the cap is read: no member, no call, no include
    assert [s.qualified_name for s in pf.symbols] == [
        f"root.a::{fits}",
        f"root.a::{fits}::m",
        f"root.a::{fits}",
    ]
    assert _sites(pf) == [("a", "bare"), ("d", "bare")]
    assert pf.includes == []


def test_group_use_expands_each_name() -> None:
    pf = parse_php(
        "app/Http/C.php",
        b"<?php\nuse App\\Models\\{Order, Line as L};\nuse \\App\\Support\\Money, Foo\\Bar;\n",
    )
    # fully qualified: a `require` path never starts with `\`
    assert pf.includes == [
        "\\App\\Models\\Order",
        "\\App\\Models\\Line",
        "\\App\\Support\\Money",
        "\\Foo\\Bar",
    ]


def test_use_function_and_const_drop_the_last_segment_and_a_repeat_is_kept_once() -> None:
    pf = parse_php(
        "app/C.php",
        b"<?php\nuse function App\\Support\\money;\nuse const App\\Support\\RATE;\n"
        b"use function App\\Text\\{slug, title};\nuse App\\{function f, Models\\Order};\n"
        b"use function strlen;\n",
    )
    assert pf.includes == ["\\App\\Support", "\\App\\Text", "\\App", "\\App\\Models\\Order"]


def test_a_use_name_is_kept_while_it_stays_under_256_characters() -> None:
    fits, over = "A" * 250, "B" * 251
    src = f"<?php\nuse {fits}\\{{Cccc}};\nuse {over}\\{{Cccc}};\nuse {'D' * 255}, {'E' * 256};\n"
    assert parse_php("a.php", src.encode()).includes == [f"\\{fits}\\Cccc", "\\" + "D" * 255]


def test_a_name_walks_its_whole_ladder_from_deep_in_the_tree() -> None:
    # Composer's `"Vendor\\Package\\": "src/"` from 6 directories down: the name's first two
    # segments dropped, under an ancestor
    user = ["\\Vendor\\Package\\Models\\User"]
    assert resolve_imports("src/A/B/C/D/E/X.php", user, {"src/Models/User.php"}) == [
        "src/Models/User.php"
    ]
    # a monorepo package's `src/`, 7 directories down
    assert resolve_imports(
        "packages/x/src/A/B/C/D/X.php", user, {"packages/x/src/Models/User.php"}
    ) == ["packages/x/src/Models/User.php"]
    # the short name, 5 directories down
    model = ["\\Illuminate\\Database\\Eloquent\\Model"]
    assert resolve_imports("app/A/B/C/D/X.php", model, {"app/Model.php"}) == ["app/Model.php"]
    # a name has no segment limit of its own
    deep = "/".join(["A"] * 40) + ".php"
    assert resolve_imports("x.php", ["\\" + "\\".join(["A"] * 40)], {deep}) == [deep]


def test_a_file_tries_a_fixed_number_of_paths_in_all(monkeypatch: pytest.MonkeyPatch) -> None:
    # from `a/C.php` a two-segment name tries 6 paths: `App/Order.php`, `app/Order.php` and
    # `Order.php`, each under `a/` and the root
    monkeypatch.setattr(lang_php, "_MAX_FILE_CANDIDATES", 6)
    names = ["\\App\\Order", "\\App\\Line"]
    assert len(wanted_paths("a/C.php", names)) == 6
    # a name stops at its file, and the next one tries the paths left
    assert resolve_imports("a/C.php", names, {"App/Order.php", "app/Line.php"}) == [
        "App/Order.php",
        "app/Line.php",
    ]
    assert resolve_imports("a/C.php", names, {"App/Order.php", "Line.php"}) == ["App/Order.php"]


def test_a_file_holds_each_specifier_once_and_as_many_as_it_tries_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefix = "A\\" * 127  # 254 characters with the group's `\`: each name fits
    group = f"<?php\nuse {prefix}{{{'B, ' * 1000}B}};\nrequire 'x.php';\nrequire 'x.php';\n"
    assert parse_php("a.php", group.encode()).includes == ["\\" + prefix + "B", "x.php"]
    monkeypatch.setattr(lang_php, "_MAX_FILE_CANDIDATES", 2)
    src = b"<?php\nuse A\\{B, B, C, D};\nrequire 'x.php';\n"
    assert parse_php("a.php", src).includes == ["\\A\\B", "\\A\\C"]


def test_require_once_beside_the_file_resolves() -> None:
    src = (
        b"<?php\nrequire_once __DIR__ . '/../lib/helpers.php';\n"
        b"include_once(dirname(__FILE__) . '/config.php');\nrequire 'vendor/autoload.php';\n"
        b'require "views/$name.php";\n'
        b"require '\\lib\\x.php';\n"
    )
    pf = parse_php("public/index.php", src)
    assert pf.includes == ["./../lib/helpers.php", "./config.php", "vendor/autoload.php"]
    paths = {"lib/helpers.php", "public/config.php", "public/index.php"}
    assert _resolved("public/index.php", src, paths) == ["lib/helpers.php", "public/config.php"]
    # a path that leaves the repository names nothing
    assert resolve_imports("index.php", ["./../outside.php"], {"outside.php"}) == []
    # `dirname( __FILE__ )` spaced out is the file's directory; an include on the left of
    # `.` is not, and names its own path only
    spaced = b"<?php\nrequire dirname( __FILE__ ) . '/a.php';\nrequire (require 'b.php') . '/c';\n"
    assert parse_php("public/index.php", spaced).includes == ["./a.php", "b.php"]


def test_a_bare_path_resolves_under_the_ancestors_and_a_dot_path_beside_the_file() -> None:
    # a dot-only name (`config.inc`) is a path too; `../` joins the file's directory
    src = b"<?php\nrequire 'lib/helpers.php';\ninclude 'config.inc';\nrequire '../bootstrap.php';\n"
    paths = {
        "lib/helpers.php",
        "public/admin/config.inc",
        "public/bootstrap.php",
        "public/admin/index.php",
    }
    assert _resolved("public/admin/index.php", src, paths) == [
        "lib/helpers.php",
        "public/admin/config.inc",
        "public/bootstrap.php",
    ]
    # a path with no directory and no extension is a file of that name, not a class
    src = b"<?php\nrequire 'helpers';\n"
    assert _resolved("public/admin/index.php", src, {"public/admin/helpers.php"}) == []
    assert _resolved("public/admin/index.php", src, {"public/helpers"}) == ["public/helpers"]


def test_psr4_use_resolves_to_its_file() -> None:
    src = b"<?php\nnamespace App\\Http\\Controllers;\nuse App\\Models\\Order;\n"
    paths = {
        "app/Models/Order.php",  # `App\` → `app/`: the first segment lower-cased
        "app/Http/Controllers/Order.php",  # nearer, but it names less of `App\Models\Order`
    }
    assert _resolved("app/Http/Controllers/OrderController.php", src, paths) == [
        "app/Models/Order.php"
    ]
    # `App\` → `src/`: the first segment dropped, under the nearest directory that holds it,
    # so a monorepo package's own copy comes first
    src = b"<?php\nuse App\\Entity\\Order;\n"
    paths = {"shop/src/Entity/Order.php", "admin/src/Entity/Order.php"}
    assert _resolved("shop/src/Controller/OrderController.php", src, paths) == [
        "shop/src/Entity/Order.php"
    ]


def test_a_vendor_use_resolves_to_nothing() -> None:
    src = b"<?php\nuse Illuminate\\Support\\Facades\\Route;\nuse JsonSerializable;\n"
    paths = {"app/Models/Order.php", "app/Http/Kernel.php"}
    assert _resolved("app/Http/Controllers/C.php", src, paths) == []
    # a class file's case is its class's: `route.php` is not `Route`
    assert _resolved("routes/api.php", src, {"routes/route.php"}) == []


def test_a_vendor_use_names_a_file_named_after_its_last_segment() -> None:
    # the limit of guessing without the autoload map: the short name is a candidate too
    vendor = ["\\Illuminate\\Database\\Eloquent\\Model"]
    assert resolve_imports("app/Models/Order.php", vendor, {"app/Models/Model.php"}) == [
        "app/Models/Model.php"
    ]


def test_includes_are_paths_for_the_stamped_walker_and_it_adds_no_call() -> None:
    src = b"<?php\nuse App\\Models\\Order;\nfunction f() { g(); }\nfunction g() {}\n"
    pf = parse_php("app/F.php", src)
    asyncio.run(_resolve_lane_includes(_Repo({"app/Models/Order.php"}), "o", "n", pf))  # type: ignore[arg-type]
    edges, misses = extract_edges_and_misses(pf, {})
    assert [(e.edge_kind, e.to_qualified_name) for e in edges] == [
        ("includes", "app/Models/Order.php")
    ]
    assert misses == [] and pf.inherits == []


def test_top_level_script_calls_bind_from_the_file_unit() -> None:
    src = b"""<?php
require_once __DIR__ . '/lib/helpers.php';
$order = build(1);
echo money($order->total()), PHP_EOL;

function build(int $id) { return check($id); }
function money(float $v): string { return sprintf('%.2f', $v); }
"""
    pf = parse_php("bootstrap.php", src)
    assert [(name, owner) for _line, name, _kind, owner in reference_sites(pf)] == [
        ("build", -1),
        ("money", -1),
        ("total", -1),
        ("check", 0),
    ]
    edges = lane_edges(lang_php, pf)
    assert {(e.from_symbol_id, e.from_qualified_name, e.to_qualified_name) for e in edges} == {
        (file_symbol_id("bootstrap.php"), "bootstrap.php", "root.bootstrap::build"),
        (file_symbol_id("bootstrap.php"), "bootstrap.php", "root.bootstrap::money"),
    }


def test_span_chunks_one_per_function_and_leaf_types() -> None:
    pf = _parse("app/Models/Order.php", ORDER)
    chunks, _prefixes, facets = _chunks_for(pf, pf.path, pf.source, 6000)
    assert facets == []
    units = [(c.scope.rsplit("::", 1)[-1], c.start_line) for c in chunks if c.kind == "function"]
    assert units == [
        ("__construct", 18),
        ("total", 20),  # its comment line rides it
        ("subtotal", 22),
        ("tax", 23),
        ("make", 25),
        # the class holds methods: it is no unit; an interface of bodyless members and an
        # enum of cases are
        ("Shippable", 28),
        ("audited", 29),
        ("Status", 30),
        ("helper", 31),
    ]
    # the header runs to the class's docblock and its attribute line, which reads as a `#`
    # comment: the class is no unit to take them
    header = next(c for c in chunks if c.kind == "file_header")
    assert (header.start_line, header.end_line) == (1, 11)
    # the trait use, the property and the abstract member are lines of the class
    others = "".join(c.content for c in chunks if c.kind == "other")
    assert "use HasTotals, Audited;" in others and "abstract protected function audit" in others
    lines = pf.source.decode().splitlines()
    covered = {i for c in chunks for i in range(c.start_line, c.end_line + 1)}
    assert {i + 1 for i, line in enumerate(lines) if line.strip()} <= covered


def test_truncated_file_does_not_raise() -> None:
    other = parse_php("app/Models/Model.php", b"<?php abstract class Model { function key() {} }\n")
    for end in range(0, len(ORDER) + 1, 97):
        pf = parse_php("app/Models/Order.php", ORDER[:end])
        lane_edges(lang_php, pf, other)
        _chunks_for(pf, pf.path, pf.source, 6000)
        resolve_imports(pf.path, pf.includes, {"app/Concerns/HasTotals.php"})


def test_a_broken_statement_loses_only_itself() -> None:
    src = b"<?php\nclass A {\n    function a() { $x = ; }\n    function b() { a(); }\n}\n"
    pf = parse_php("src/A.php", src)
    assert {s.name: s.kind for s in pf.symbols} == {"A": "class", "a": "function", "b": "function"}
