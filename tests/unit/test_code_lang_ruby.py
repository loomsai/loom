"""Ruby fast-tier parsing: symbols, `inherits` and call sites bound by `lane_units`,
`require` includes and the SQL a file runs."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

pytest.importorskip("tree_sitter_ruby")

from server.code.app.index.ingest_chunks import _chunks_for
from server.code.app.index.ingest_edges import (
    _lane_site_edges,
    _py_island_edges,
    _symbol_dialects_for,
)
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.app.index.ingest_resolve import _resolve_lane_includes
from server.code.domain.extract.lane_units import bind_sites, span_chunks
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.lang_ruby import (
    CHUNK_OPTIONS,
    SITE_RULES,
    parse_ruby,
    reference_sites,
    resolve_imports,
    ruby_file_dialect,
    ruby_sql_units,
    wanted_paths,
)
from server.code.domain.extract.lang_text import text_lang_for_path
from server.code.domain.extract.lang_ts_islands import narrow_by_dialect
from server.code.domain.extract.name_scope import qualified_name_class
from server.code.domain.extract.treesitter import ParsedFile
from tests.unit.code_fixtures import assert_linear

BILLING = b"""# frozen_string_literal: true

require "json"
require_relative "../lib/util"
require File.join(__dir__, "dynamic")
require "x#{1}"

module Billing
  # An invoice.
  class Invoice < Base::Record
    include Auditable
    extend Forwardable
    prepend Loud, Quiet

    TAX = 0.2

    def initialize(user, amount = 1, *rest, key:, **opts, &blk)
      @user = user
    end

    def total
      subtotal + tax
    end

    def self.build(attrs)
      new(attrs)
    end

    class << self
      def make; end
    end

    def log(msg) = puts(msg)
  end
end

class Admin::User < ::User
  def name=(value); end
  def ==(other); end
end

def helper(a, b); end
"""

CART = b"""module Shop
  class Cart
    def checkout(user)
      items.each { |i| price(i) }
      total = subtotal + tax
      Payment.charge(user, total)
      Receipt.new(total)
      user.notify(total)
      puts total
      self.finish
      log!
    end

    def subtotal; end
    def tax; end
    def price(item); end
    def finish; end
    def log!; end
  end
end
"""

PAYMENT = b"""module Shop
  class Receipt; end

  class Payment
    def self.charge(user, amount); end
    def notify(a); end
  end

  class Mailer
    def notify(a); end
  end
end
"""

SQL = b"""require "pg"

class Report
  def totals
    rows = connection.select_all(<<~SQL)
      SELECT owner, SUM(cents) AS total
      FROM entries
      WHERE owner = #{quote(owner)}
    SQL
    rows.to_a
  end

  def stale(days)
    Entry.find_by_sql("SELECT * FROM entries WHERE created_at < now() - #{days}")
  end

  def purge
    connection.execute("DELETE FROM entries WHERE cents = 0")
  end

  def fragment
    Entry.where("owner = ?", owner)
    puts "Select a user first"
  end

  QUERY = "SELECT id FROM entries ORDER BY id"
end
"""


def _sites(pf: ParsedFile) -> list[tuple[int, str, str]]:
    """The sites without the symbol each is read in."""
    return [(line, name, kind) for line, name, kind, _symbol in reference_sites(pf)]


def _table(*files: object) -> dict[str, list[tuple[str, str, str]]]:
    table: dict[str, list[tuple[str, str, str]]] = {}
    for pf in files:
        for s in pf.symbols:  # type: ignore[attr-defined]
            table.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    return table


def test_definitions_nest_and_are_qualified_by_the_file_scope() -> None:
    pf = parse_ruby("lib/billing.rb", BILLING)
    assert [(s.qualified_name, s.name, s.kind) for s in pf.symbols] == [
        ("lib.billing::Billing", "Billing", "module"),
        ("lib.billing::Billing::Invoice", "Invoice", "class"),
        ("lib.billing::Billing::Invoice#initialize", "initialize", "function"),
        ("lib.billing::Billing::Invoice#total", "total", "function"),
        ("lib.billing::Billing::Invoice.build", "build", "function"),
        ("lib.billing::Billing::Invoice.make", "make", "function"),
        ("lib.billing::Billing::Invoice#log", "log", "function"),
        ("lib.billing::Admin::User", "User", "class"),
        ("lib.billing::Admin::User#name=", "name=", "function"),
        ("lib.billing::Admin::User#==", "==", "function"),
        ("lib.billing::helper", "helper", "function"),
    ]
    by_name = {s.name: s for s in pf.symbols}
    assert by_name["Billing"].signature == "module Billing"
    assert by_name["Invoice"].signature == "class Invoice < Base::Record"
    assert by_name["Invoice"].doc_comment == "An invoice."
    assert by_name["User"].signature == "class Admin::User < ::User"
    assert by_name["initialize"].signature == "(user, amount = 1, *rest, key:, **opts, &blk)"
    assert by_name["make"].signature == "()"
    assert (by_name["total"].start_line, by_name["total"].end_line) == (21, 23)
    assert (by_name["Billing"].start_line, by_name["Billing"].end_line) == (8, 35)
    # a one-line endless def spans its own line
    assert (by_name["log"].start_line, by_name["log"].end_line) == (33, 33)


def test_names_read_as_script_definitions_even_for_a_root_file() -> None:
    for path in ("lib/billing.rb", "billing.rb", "Rakefile"):
        pf = parse_ruby(path, b"module A\n  class B\n    def c; end\n  end\nend\n")
        assert {qualified_name_class(s.qualified_name) for s in pf.symbols} == {"script"}, path
    root = parse_ruby("billing.rb", b"def c; end\n")
    assert root.symbols[0].qualified_name == "root.billing::c"


def test_the_singleton_class_of_a_constant_holds_its_singleton_methods() -> None:
    src = b"class << Config\n  def load; end\nend\nclass << config\n  def hidden; end\nend\n"
    # as `def Config.load` reads; an object's singleton class names no definition
    assert [s.qualified_name for s in parse_ruby("a.rb", src).symbols] == ["root.a::Config.load"]


def test_a_method_defined_on_an_instance_is_no_method_of_its_class() -> None:
    # `self` in an instance method or a `define_method` block is an instance; an eval
    # block defines on its receiver, and on nothing the file names for a variable
    src = b"""class Session
  def open
    def self.close; end
    class << self
      def peek; end
    end
    def reset; end
  end

  define_method(:touch) do
    def self.stamp; end
  end

  def self.build
    def self.again; end
  end

  instance_eval do
    def made; end
  end
end
Store.class_eval do
  def fetch; end
end
Store.instance_eval { def connect; end }
helper.class_eval do
  def hidden; end
end
"""
    assert [s.qualified_name for s in parse_ruby("session.rb", src).symbols] == [
        "root.session::Session",
        "root.session::Session#open",
        "root.session::Session#reset",
        "root.session::Session.build",
        "root.session::Session.again",
        "root.session::Session.made",
        "root.session::Store#fetch",
        "root.session::Store.connect",
    ]


def test_a_block_or_singleton_class_on_an_unnamed_object_keeps_its_classes_and_requires() -> None:
    # only the methods of the unnamed object are dropped; what the block defines
    # lexically, and what it requires, is still the file's
    src = b"""module Admin
  class << config
    require "helpers"
    def hidden; end
  end
  helper.class_eval do
    class Panel; end
    def gone; end
  end
  Struct.new(:x) do
    module Tools
      def self.run; end
    end
  end
end
"""
    pf = parse_ruby("admin.rb", src)
    assert [s.qualified_name for s in pf.symbols] == [
        "root.admin::Admin",
        "root.admin::Admin::Panel",
        "root.admin::Admin::Tools",
        "root.admin::Admin::Tools.run",
    ]
    assert pf.includes == ["helpers"]


def test_a_class_in_the_singleton_class_of_an_unnamed_object_is_no_class_of_the_namespace() -> None:
    # `class << obj` makes a lone `class X` or `X = Struct.new` a constant of the object's
    # singleton class; `A::X` and `::X` still define in A and at the top. A block keeps its classes.
    src = b"""module Admin
  class << config
    require "helpers"
    class Panel
      require "panel"
      def draw; end
    end
    Point = Struct.new(:x) do
      def norm; end
    end
    module Tools; end
    class ::Top; end
    class Admin::Rooted; end
  end
  def build
    class << self
      class Inner; end
    end
  end
  helper.class_eval do
    class Kept; end
  end
end
"""
    pf = parse_ruby("admin.rb", src)
    assert [s.qualified_name for s in pf.symbols] == [
        "root.admin::Admin",
        "root.admin::Top",
        "root.admin::Admin::Rooted",
        "root.admin::Admin#build",
        "root.admin::Admin::Kept",
    ]
    assert pf.includes == ["helpers", "panel"]


def test_a_qualified_class_under_a_hidden_class_is_hidden_too() -> None:
    # `Panel` lives on the object's singleton class, so `Panel::Child` and `Panel.class_eval`
    # define there too; `::Top` still defines at the top.
    src = b"""module Admin
  class << config
    class Panel; end
    class Panel::Child
      def hidden; end
    end
    Panel.class_eval do
      def also_hidden; end
    end
    class ::Top; end
  end
end
"""
    pf = parse_ruby("admin.rb", src)
    assert [s.qualified_name for s in pf.symbols] == ["root.admin::Admin", "root.admin::Top"]


def test_a_singleton_method_on_a_hidden_class_is_hidden_too() -> None:
    # `def Panel.render` defines on the singleton class's own `Panel`, so neither it nor
    # the calls in its body belong to the outer `Panel`.
    src = b"""module Owner
  class Panel; end
  def self.setup; end
  class << object
    class Panel; end
    def Panel.render = setup
  end
end
"""
    pf = parse_ruby("owner.rb", src)
    assert [s.qualified_name for s in pf.symbols] == [
        "root.owner::Owner",
        "root.owner::Owner::Panel",
        "root.owner::Owner.setup",
    ]
    assert bind_sites(pf, reference_sites(pf), _table(pf), SITE_RULES) == []


def test_each_unnamed_singleton_class_hides_only_its_own_constants() -> None:
    # Ruby looks a constant up from the innermost scope out: `Panel::Child` takes the
    # singleton class's `Panel` over the module's, and a `Library` one singleton class
    # declared is no constant of the next.
    src = b"""module Owner
  class Panel; end
  class << first
    class Panel; end
    class Panel::Child
      def hidden; end
    end
    class Library; end
  end
  class << second
    class Library::Child
      def kept; end
    end
  end
end
"""
    assert [s.qualified_name for s in parse_ruby("owner.rb", src).symbols] == [
        "root.owner::Owner",
        "root.owner::Owner::Panel",
        "root.owner::Library::Child",
        "root.owner::Library::Child#kept",
    ]


def test_a_block_or_method_body_in_an_unnamed_singleton_class_keeps_its_hidden_constants() -> None:
    # A block or a `def` body opens no constant scope: a class it declares is the
    # singleton class's, and a singleton class it opens looks `Panel` up there first.
    src = b"""module Owner
  class Panel; end
  class Target; end
  class << first
    class Panel; end
    Target.class_eval do
      class << second
        class Panel::Child
          def hidden; end
        end
      end
      class Local; end
    end
    def Target.build
      class << third
        class Panel::Grand; end
      end
    end
  end
end
"""
    assert [s.qualified_name for s in parse_ruby("owner.rb", src).symbols] == [
        "root.owner::Owner",
        "root.owner::Owner::Panel",
        "root.owner::Owner::Target",
        "root.owner::Owner::Target.build",
    ]


def test_the_sites_of_a_class_in_an_unnamed_singleton_class_bind_to_no_outer_symbol() -> None:
    # Its heritage, `new` and call sites belong to a class the index does not hold, so none
    # may bind to Admin or `build`; a class named `::Top` inside it keeps its own.
    src = b"""module Admin
  class Base; end
  def self.setup; end
  def self.build
    class << config
      class Panel < Base
        include Base
        def draw = setup
      end
      Point = Struct.new(:x) do
        def norm = Base.new
      end
      setup
      class ::Top < Base; end
    end
  end
end
"""
    pf = parse_ruby("admin.rb", src)
    edges = bind_sites(pf, reference_sites(pf), _table(pf), SITE_RULES)
    assert [(e.from_qualified_name.split("::", 1)[1], e.edge_kind, e.line) for e in edges] == [
        ("Top", "inherits", 14)
    ]


def test_a_bare_word_read_by_an_unnamed_singleton_class_is_still_a_site() -> None:
    # `class << config` reads `config` where the class stands, outside the singleton class.
    src = b"""module Admin
  def self.config; end
  def self.build
    class << config
      def hidden; end
    end
  end
end
"""
    assert _sites(parse_ruby("admin.rb", src)) == [(4, "config", "bare")]


def test_a_class_built_by_a_call_holds_the_methods_of_its_block() -> None:
    src = b"""module Geo
  Point = Struct.new(:x, :y) do
    def norm; end
  end
  Shape = Class.new(Base) { def area; end }
  Pos = Data.define(:lat) do
    def self.origin; end
  end
  Mixin = Module.new do
    def mixed; end
  end
  def self.build
    anon = Class.new do
      def hidden; end
    end
  end
end
"""
    # a class no constant names holds nothing the index can name
    assert [s.qualified_name for s in parse_ruby("geo.rb", src).symbols] == [
        "root.geo::Geo",
        "root.geo::Geo::Point#norm",
        "root.geo::Geo::Shape#area",
        "root.geo::Geo::Pos.origin",
        "root.geo::Geo::Mixin#mixed",
        "root.geo::Geo.build",
    ]


def test_a_built_class_is_named_through_a_rooted_builder_a_chained_call_and_or_assign() -> None:
    src = b"""module Geo
  Rooted = ::Struct.new(:a) do
    def r; end
  end
  Frozen = Struct.new(:b) do
    def f; end
  end.freeze
  Lazy ||= Class.new do
    def l; end
  end
  Origin = Struct.new(:x) do
    def o; end
  end.new(0)
end
"""
    # `Origin` holds an instance of the class, which no constant names
    assert [s.qualified_name for s in parse_ruby("geo.rb", src).symbols] == [
        "root.geo::Geo",
        "root.geo::Geo::Rooted#r",
        "root.geo::Geo::Frozen#f",
        "root.geo::Geo::Lazy#l",
    ]


def test_an_eval_without_a_receiver_defines_on_what_self_is() -> None:
    # `self` is the class in a method of `class << self`, and its singleton class beside them
    src = b"""class A
  class << self
    def c
      class_eval do
        def w; end
      end
    end
    class_eval do
      def s; end
    end
  end
  def self.d
    class_eval do
      def v; end
    end
  end
end
"""
    assert [s.qualified_name for s in parse_ruby("a.rb", src).symbols] == [
        "root.a::A",
        "root.a::A.c",
        "root.a::A#w",
        "root.a::A.s",
        "root.a::A.d",
        "root.a::A#v",
    ]


def test_a_relative_constant_names_the_class_the_enclosing_namespaces_hold() -> None:
    # Ruby looks a constant up from the innermost namespace out; the file's own
    # definitions above the reference settle it, else the innermost namespace
    src = b"""class Item
end
module Plain
  Item.class_eval { def top; end }
end
module Outer
  class Item
  end
  Item.class_eval do
    def made; end
  end
  def Item.build; end
  class << Item
    def make; end
  end
  class Inner
    Item.instance_eval { def seen; end }
  end
  Widget.class_eval { def known; end }
  ::Item.class_eval { def rooted; end }
end
"""
    assert [s.qualified_name for s in parse_ruby("a.rb", src).symbols] == [
        "root.a::Item",
        "root.a::Plain",
        "root.a::Item#top",
        "root.a::Outer",
        "root.a::Outer::Item",
        "root.a::Outer::Item#made",
        "root.a::Outer::Item.build",
        "root.a::Outer::Item.make",
        "root.a::Outer::Inner",
        "root.a::Outer::Item.seen",
        "root.a::Outer::Widget#known",
        "root.a::Item#rooted",
    ]


def test_a_qualified_constant_the_file_never_defines_is_read_as_written() -> None:
    # `ActiveRecord::Base` in a gem's namespace names a library class; a path whose
    # first segment the file defines in an enclosing namespace resolves from there
    src = b"""module MyGem
  ActiveRecord::Base.class_eval { def extended; end }
  class << ActiveRecord::Base
    def make; end
  end
end
module Admin
  class Auth
  end
  Auth::User.class_eval { def known; end }
  class Inner
    Auth::User.instance_eval { def seen; end }
  end
end
"""
    assert [s.qualified_name for s in parse_ruby("a.rb", src).symbols] == [
        "root.a::MyGem",
        "root.a::ActiveRecord::Base#extended",
        "root.a::ActiveRecord::Base.make",
        "root.a::Admin",
        "root.a::Admin::Auth",
        "root.a::Admin::Auth::User#known",
        "root.a::Admin::Inner",
        "root.a::Admin::Auth::User.seen",
    ]


def test_a_qualified_class_declaration_resolves_its_first_name_like_a_reference() -> None:
    # `class Auth::User` in a namespace reopens the Auth this file holds around it, or a
    # library's; it does not make a class of its own under the namespace
    src = b"""class Auth
end
module Admin
  class Auth::User
    def seen; end
  end
  class ActiveRecord::Base
    def extended; end
  end
  Auth::User.class_eval { def made; end }
end
"""
    assert [s.qualified_name for s in parse_ruby("a.rb", src).symbols] == [
        "root.a::Auth",
        "root.a::Admin",
        "root.a::Auth::User",
        "root.a::Auth::User#seen",
        "root.a::ActiveRecord::Base",
        "root.a::ActiveRecord::Base#extended",
        "root.a::Auth::User#made",
    ]


def test_a_class_built_under_a_qualified_name_resolves_its_first_name_too() -> None:
    src = b"""class Auth
end
module Admin
  Auth::Role = Struct.new(:id) do
    def label; end
  end
end
"""
    assert [s.qualified_name for s in parse_ruby("a.rb", src).symbols] == [
        "root.a::Auth",
        "root.a::Admin",
        "root.a::Auth::Role#label",
    ]


def test_requires_are_include_specifiers_and_dynamic_ones_are_not() -> None:
    pf = parse_ruby("lib/billing.rb", BILLING)
    # `require_relative "x"` keeps a leading `./` so it resolves beside the file
    assert pf.includes == ["json", "../lib/util"]
    assert parse_ruby("a.rb", b'require_relative "b"\nrequire "b"\n').includes == ["./b", "b"]
    assert parse_ruby("a.rb", b"require %q(json)\nrequire %Q{a/b}\n").includes == ["json", "a/b"]


def test_a_file_that_does_not_parse_cleanly_keeps_the_symbols_it_can_read() -> None:
    pf = parse_ruby("a.rb", b"def ok; end\nclass A\n  def broken(\nend\n")
    assert "ok" in {s.name for s in pf.symbols}
    assert parse_ruby("empty.rb", b"").symbols == []


def test_calls_are_sites_by_receiver_kind_and_skip_the_runtime() -> None:
    sites = _sites(parse_ruby("shop/cart.rb", CART))
    assert [(n, k) for _line, n, k in sites] == [
        ("items", "bare"),
        ("price", "call"),
        ("subtotal", "bare"),
        ("tax", "bare"),
        ("charge", "call"),
        ("Receipt", "new"),
        ("notify", "call"),
        ("puts", "bare"),
        ("finish", "call"),
        ("log!", "call"),
    ]
    assert sites[1][0] == 4  # `price(i)` inside the block
    # `each` and the locals `user` and `total` name nothing; `log!` can only be a call


def test_a_common_name_called_on_self_binds_only_inside_its_own_file() -> None:
    src = b"""class Importer
  def run(rows)
    validate(rows)
    self.save(rows)
    rows.save
  end

  def validate(rows); end
  def save(rows); end
end
"""
    pf = parse_ruby("importer.rb", src)
    record = parse_ruby("record.rb", b"def save(r); end\n")
    edges = bind_sites(pf, reference_sites(pf), _table(pf, record), SITE_RULES)
    assert [(e.to_qualified_name, e.line, e.confidence) for e in edges] == [
        ("root.importer::Importer#validate", 3, 1.0),
        ("root.importer::Importer#save", 4, 1.0),
    ]
    # the language's own `save` may be the one a class without its own calls
    lone = parse_ruby("lone.rb", b"class Lone\n  def run\n    save(1)\n  end\nend\n")
    assert bind_sites(lone, reference_sites(lone), _table(lone, record), SITE_RULES) == []


def test_a_parameter_or_an_assignment_shadows_a_method_of_the_same_name() -> None:
    src = b"def run(helper)\n  helper\n  value = helper\n  value\nend\ndef helper; end\n"
    assert _sites(parse_ruby("a.rb", src)) == []
    # a parameter's default reads a name; a pattern binds the names it holds
    src = b"""def run(n = size, k: size)
  size
  case n
  in {name:, tags: [first, *rest]}
    name + first + rest.size
  end
end
def size; end
def name; end
"""
    sites = _sites(parse_ruby("b.rb", src))
    assert [(line, n, k) for line, n, k in sites] == [
        (1, "size", "bare"),
        (1, "size", "bare"),
        (2, "size", "bare"),
    ]


def test_a_block_or_lambda_parameter_shadows_only_inside_its_block() -> None:
    src = b"""def run(items)
  items.each { |helper| helper }
  helper
  items.map do |name, (first, *rest)|
    name + first + rest.size
    items.each { name }
  end
  name
  seek = ->(token) { token }
  token
  items.each { |n; scratch| scratch + n }
  scratch
end
"""
    assert _sites(parse_ruby("a.rb", src)) == [
        (3, "helper", "bare"),
        (8, "name", "bare"),
        (10, "token", "bare"),
        (12, "scratch", "bare"),
    ]


def test_a_name_a_block_assigns_is_local_to_the_block_and_an_outer_one_shadows_it() -> None:
    src = b"""def run(items)
  seen = 1
  items.each do
    total = seen
    total + made
  end
  total
  made = 2
end
"""
    assert _sites(parse_ruby("a.rb", src)) == [(7, "total", "bare")]


def test_a_singleton_class_body_is_a_scope_of_its_own() -> None:
    # `class << x` reads x where the class stands, and its body sees no outer local
    src = b"""def run
  helper = 1
  class << Config
    helper
    made = 2
  end
  made
  class << helper
  end
end
"""
    assert _sites(parse_ruby("a.rb", src)) == [
        (4, "helper", "bare"),
        (7, "made", "bare"),
    ]


def test_a_rescue_variable_is_a_local_from_its_clause_on() -> None:
    src = b"""def run
  recover
  work
rescue Boom => recover
  recover
  made = recover
  cleanup
ensure
  made
  recover
end

def other
  recover
  made
end
"""
    # a call before the clause is a method call, as in `other`
    assert _sites(parse_ruby("a.rb", src)) == [
        (2, "recover", "bare"),
        (3, "work", "bare"),
        (7, "cleanup", "bare"),
        (14, "recover", "bare"),
        (15, "made", "bare"),
    ]


def test_a_multiple_assignment_binds_its_names_and_reads_an_attribute_targets_receiver() -> None:
    src = b"""def run
  helper.value, rest = 1, 2
  items[0], *others = list
  (a, b), c = pair
  helper
  rest + others.size + a + b + c
end
"""
    # `helper.value, … =` writes `value=`, so neither word is a local
    assert _sites(parse_ruby("a.rb", src)) == [
        (2, "helper", "bare"),
        (3, "items", "bare"),
        (3, "list", "bare"),
        (4, "pair", "bare"),
        (5, "helper", "bare"),
    ]


def test_a_doc_comment_is_the_comment_lines_right_above_a_definition() -> None:
    src = b"""class A
  def self.d; end # trailing
  # Builds it.
  def self.e; end

  # Helps.
  private def helper; end
end
"""
    docs = {s.name: s.doc_comment for s in parse_ruby("a.rb", src).symbols}
    assert docs == {"A": "", "d": "", "e": "Builds it.", "helper": "Helps."}


def test_new_without_a_receiver_constructs_the_enclosing_class() -> None:
    src = b"class Cart\n  def self.build\n    new\n    new(1)\n    self.new(2)\n  end\nend\n"
    sites = _sites(parse_ruby("cart.rb", src))
    assert [(n, k) for _l, n, k in sites] == [("Cart", "new")] * 3


def test_new_in_a_singleton_definition_constructs_the_constant_it_is_defined_on() -> None:
    src = b"""class Outer
  def self.build
    new
  end

  def Item.make
    new
    self.new(1)
  end

  def item.make
    new
  end

  class << Part
    def made
      self.new
    end
  end

  class << self
    def again
      new
    end
  end

  def top
    new
  end
end

def Lone.make
  new
end

class << Solo
  def made
    self.new
  end
end

def self.main_only
  new
end
"""
    sites = [(line, n) for line, n, k in _sites(parse_ruby("o.rb", src)) if k == "new"]
    assert sites == [
        (3, "Outer"),
        (7, "Item"),
        (8, "Item"),
        (17, "Part"),
        (23, "Outer"),
        (28, "Outer"),
        (33, "Lone"),
        (38, "Solo"),
    ]


def test_a_local_named_new_is_read_not_constructed() -> None:
    src = b"""class Cart
  def self.build(new)
    new
  end

  def self.make
    new = 1
    new
    new(2)
  end
end
"""
    sites = _sites(parse_ruby("cart.rb", src))
    assert [(line, n, k) for line, n, k in sites] == [(9, "Cart", "new")]


def test_call_sites_bind_same_file_first_then_repository_unique() -> None:
    cart = parse_ruby("shop/cart.rb", CART)
    payment = parse_ruby("shop/payment.rb", PAYMENT)
    edges = bind_sites(cart, reference_sites(cart), _table(cart, payment), SITE_RULES)
    assert {
        (e.from_qualified_name.rsplit("::", 1)[1], e.to_qualified_name, e.edge_kind, e.confidence)
        for e in edges
    } == {
        ("Cart#checkout", "shop.cart::Shop::Cart#price", "calls", 1.0),
        ("Cart#checkout", "shop.cart::Shop::Cart#subtotal", "calls", 1.0),
        ("Cart#checkout", "shop.cart::Shop::Cart#tax", "calls", 1.0),
        ("Cart#checkout", "shop.cart::Shop::Cart#finish", "calls", 1.0),
        ("Cart#checkout", "shop.cart::Shop::Cart#log!", "calls", 1.0),
        ("Cart#checkout", "shop.payment::Shop::Payment.charge", "calls", 0.6),
        ("Cart#checkout", "shop.payment::Shop::Receipt", "calls", 0.6),
    }
    # `notify` is defined in two classes, so the call names neither


def test_a_bare_word_binds_only_inside_its_own_file() -> None:
    a = parse_ruby("a.rb", b"def run\n  helper\nend\n")
    b = parse_ruby("b.rb", b"def helper; end\n")
    assert bind_sites(a, reference_sites(a), _table(a, b), SITE_RULES) == []
    c = parse_ruby("c.rb", b"def run\n  helper()\nend\n")
    assert len(bind_sites(c, reference_sites(c), _table(c, b), SITE_RULES)) == 1


def test_a_superclass_and_the_mixins_are_inherits_edges() -> None:
    src = b"""module Walk; end
module Swim; end
class Animal; end
class Duck < Animal
  include Walk
  prepend Swim, Missing
  extend Comparable
end
module Pond
  include Swim
end
"""
    pf = parse_ruby("zoo.rb", src)
    sites = reference_sites(pf)
    assert [(n, k) for _l, n, k, _s in sites] == [
        ("Animal", "heritage"),
        ("Walk", "heritage"),
        ("Swim", "heritage"),
        ("Missing", "heritage"),
        ("Comparable", "heritage"),
        ("Swim", "heritage"),
    ]
    edges = bind_sites(pf, sites, _table(pf), SITE_RULES)
    assert [
        (e.from_qualified_name.split("::")[1], e.to_qualified_name.split("::")[1], e.edge_kind)
        for e in edges
    ] == [
        ("Duck", "Animal", "inherits"),
        ("Duck", "Walk", "inherits"),
        ("Duck", "Swim", "inherits"),
        ("Pond", "Swim", "inherits"),
    ]


def test_a_name_the_caller_also_defines_is_ambiguous_to_a_call_on_another_object() -> None:
    src = b"""class Outer
  def call(env)
    @app.call(env)
  end
end
class Inner
  def call(env); end
end
def fact(n)
  fact(n - 1)
end
"""
    pf = parse_ruby("rack.rb", src)
    # `@app` may be an Inner or anything else; `fact` calling itself is no edge
    assert bind_sites(pf, reference_sites(pf), _table(pf), SITE_RULES) == []


def test_a_site_on_the_line_of_a_one_line_class_binds_from_the_class() -> None:
    src = b"class Base; end\nclass One < Base; def x; end; end\n"
    pf = parse_ruby("one.rb", src)
    (edge,) = bind_sites(pf, reference_sites(pf), _table(pf), SITE_RULES)
    assert (edge.from_qualified_name, edge.to_qualified_name) == ("root.one::One", "root.one::Base")


def test_each_site_binds_from_the_definition_its_tree_reads_it_in() -> None:
    # a class header and a method body on one line bind from different symbols, and a
    # call after a one-line class binds from nothing
    src = b"def target; end\nclass Base; end\nclass One < Base; def run; target(); end; end\n"
    src += b"class Two; end; target()\n"
    pf = parse_ruby("one.rb", src)
    edges = bind_sites(pf, reference_sites(pf), _table(pf), SITE_RULES)
    assert [(e.from_qualified_name, e.edge_kind, e.to_qualified_name, e.line) for e in edges] == [
        ("root.one::One", "inherits", "root.one::Base", 3),
        ("root.one::One#run", "calls", "root.one::target", 3),
    ]


def test_a_superclass_word_reads_the_locals_around_the_class_not_its_body() -> None:
    src = b"""base = make
class Foo < base
  helper = 1
end
class Bar < helper
  helper = 1
end
"""
    assert _sites(parse_ruby("a.rb", src)) == [
        (1, "make", "bare"),
        (5, "helper", "bare"),
    ]


def test_bare_calls_in_loops_patterns_and_lists_are_sites() -> None:
    src = b"""def run(v)
  while busy?
    advance
  end
  for item in pending do
    step
  end
  case v
  when first_kind then 1
  end
  computed => found
  a, b = left, right
  case pick
  in 1 then found + a + b + item
  end
end
"""
    names = [n for _l, n, _k in _sites(parse_ruby("loop.rb", src))]
    # the body of an endless method reads its value; the method's own name is no site
    endless = b"class A\n  def full = name\n  def self.make = build\n  def name = @n\nend\n"
    assert _sites(parse_ruby("e.rb", endless)) == [
        (2, "name", "bare"),
        (3, "build", "bare"),
    ]
    assert names == [
        "busy?",
        "advance",
        "pending",
        "step",
        "first_kind",
        "computed",
        "left",
        "right",
        "pick",
    ]


def test_a_bare_word_after_a_jump_in_a_guard_or_in_a_rescue_list_is_a_site() -> None:
    src = b"""class Job < base_job
  def run(v)
    jobs.each do
      break halted if v
      next queued
      yield ready
    end
    return pending
    case v
    in Integer if allowed then 1
    in String unless blocked then 2
    in ^(limit) then 3
    end
    lookup::Entry
    class << target; end
  rescue retryable => e
    e
  end
end
END { flush }
"""
    assert _sites(parse_ruby("job.rb", src)) == [
        (1, "base_job", "bare"),
        (3, "jobs", "bare"),
        (4, "halted", "bare"),
        (5, "queued", "bare"),
        (6, "ready", "bare"),
        (8, "pending", "bare"),
        (10, "allowed", "bare"),
        (11, "blocked", "bare"),
        (12, "limit", "bare"),
        (14, "lookup", "bare"),
        (15, "target", "bare"),
        (16, "retryable", "bare"),
        (20, "flush", "bare"),
    ]


def test_a_class_reopened_in_its_own_file_is_one_target() -> None:
    src = b"""module Walk; end
module Walk
  def walk; end
end
class Duck
  include Walk
end
class Duck
  def self.hatch
    Duck.new
  end
end
"""
    pf = parse_ruby("zoo.rb", src)
    edges = bind_sites(pf, reference_sites(pf), _table(pf), SITE_RULES)
    assert [
        (e.from_qualified_name, e.to_qualified_name, e.edge_kind, e.confidence) for e in edges
    ] == [
        ("root.zoo::Duck", "root.zoo::Walk", "inherits", 1.0),
        ("root.zoo::Duck.hatch", "root.zoo::Duck", "calls", 1.0),
    ]


def test_a_call_inside_a_sql_string_binds_from_its_method_not_the_statement() -> None:
    # the statements join the parse, inside the spans of their methods
    pf, err = parse_for_ingest("app/report.rb", SQL)
    assert err == "" and pf is not None
    entry = parse_ruby("lib/entry.rb", b"class Entry\n  def self.find_by_sql(q); end\nend\n")
    quoting = parse_ruby("lib/quoting.rb", b"def quote(value); end\n")
    edges = bind_sites(pf, reference_sites(pf), _table(entry, quoting), SITE_RULES)
    assert {(e.from_qualified_name, e.to_qualified_name) for e in edges} == {
        ("app.report::Report#totals", "lib.quoting::quote"),
        ("app.report::Report#stale", "lib.entry::Entry.find_by_sql"),
    }


def test_a_call_inside_sql_that_creates_an_object_binds_from_its_method() -> None:
    src = b"""require "pg"
class Migration
  def up
    execute <<~SQL
      CREATE TABLE users (name text DEFAULT '#{default_name}')
    SQL
    execute <<~SQL
      CREATE FUNCTION bump(i int) RETURNS int AS $$ SELECT i + #{step} $$ LANGUAGE sql
    SQL
  end
  def purge = execute("CREATE INDEX idx ON users (#{column})")
  def default_name; end
  def step; end
  def column; end
end
"""
    pf, err = parse_for_ingest("db/migrate/001_users.rb", src)
    assert err == "" and pf is not None
    assert {"table", "function", "index"} <= {s.kind for s in pf.symbols if s.start_line > 4}
    edges = bind_sites(pf, reference_sites(pf), _table(pf), SITE_RULES)
    assert [
        (e.from_qualified_name.split("::", 1)[1], e.to_qualified_name, e.line) for e in edges
    ] == [
        ("Migration#up", "db.migrate.001_users::Migration#default_name", 5),
        ("Migration#up", "db.migrate.001_users::Migration#step", 8),
        ("Migration#purge", "db.migrate.001_users::Migration#column", 11),
    ]


@pytest.mark.parametrize("method", ["", "  def helper; end\n"])
def test_a_call_binds_to_a_ruby_method_never_to_a_sql_function_the_file_creates(
    method: str,
) -> None:
    src = f"""class Setup
  def run
    execute("CREATE FUNCTION helper AS x -> x")
    helper()
  end
{method}end
""".encode()
    pf, err = parse_for_ingest("setup.rb", src)
    assert err == "" and pf is not None
    assert "function" in {s.kind for s in pf.symbols if s.name == "helper" and s.start_line == 3}
    edges = bind_sites(pf, reference_sites(pf), _table(pf), SITE_RULES)
    expected = [("root.setup::Setup#run", "root.setup::Setup#helper", 1.0)] if method else []
    assert [(e.from_qualified_name, e.to_qualified_name, e.confidence) for e in edges] == expected


def test_a_class_named_like_its_base_in_another_file_inherits_from_it() -> None:
    base = parse_ruby("app/models/user.rb", b"class User; end\n")
    sub = parse_ruby(
        "app/models/admin/user.rb", b"module Admin\n  class User < ::User\n  end\nend\n"
    )
    (edge,) = bind_sites(sub, reference_sites(sub), _table(base, sub), SITE_RULES)
    assert (edge.edge_kind, edge.from_qualified_name, edge.to_qualified_name) == (
        "inherits",
        "app.models.admin.user::Admin::User",
        "app.models.user::User",
    )


def test_a_base_class_in_another_file_binds_at_the_repository_rung() -> None:
    base = parse_ruby("lib/base.rb", b"module Ledger\n  class Account; end\nend\n")
    sub = parse_ruby("lib/report.rb", b"module Ledger\n  class Report < Account; end\nend\n")
    (edge,) = bind_sites(sub, reference_sites(sub), _table(base, sub), SITE_RULES)
    assert (edge.edge_kind, edge.to_qualified_name, edge.confidence) == (
        "inherits",
        "lib.base::Ledger::Account",
        0.6,
    )


def test_requires_resolve_beside_the_file_then_up_through_lib() -> None:
    assert wanted_paths("lib/ledger/account.rb", ["ledger/entry", "../util", "./x"]) == [
        "lib/ledger/ledger/entry.rb",
        "lib/ledger/lib/ledger/entry.rb",
        "lib/ledger/entry.rb",
        "lib/lib/ledger/entry.rb",
        "ledger/entry.rb",
        "lib/util.rb",
        "lib/ledger/x.rb",
    ]
    present = {"lib/ledger/entry.rb", "lib/util.rb", "lib/ledger/account.rb"}
    assert resolve_imports(
        "lib/ledger/account.rb", ["ledger/entry", "../util", "json", "./account"], present
    ) == ["lib/ledger/entry.rb", "lib/util.rb"]
    # two levels up is a path; an escape above the repository root and an absolute path are not
    assert wanted_paths("a/b/c.rb", ["../../x", "./../y"]) == ["x.rb", "a/y.rb"]
    assert wanted_paths("a.rb", ["../../etc/passwd", "/etc/passwd", "a/../b"]) == []


def test_ruby_files_are_a_lane_not_plain_text() -> None:
    for path in (
        "lib/a.rb",
        "tasks/b.rake",
        "c.gemspec",
        "Gemfile",
        "sdk/ruby/Rakefile",
        "LIB/A.RB",
    ):
        assert detect_by_extension(path) == "ruby", path
        assert text_lang_for_path(path, b"def a; end\n") == "", path
        pf, err = parse_for_ingest(path, b"def a; end\n")
        assert err == "" and pf is not None and pf.lang == "ruby" and len(pf.symbols) == 1, path
    assert detect_by_extension("lib/gemfile.rb.txt") == ""
    assert detect_by_extension("app/Gemfile.lock") == ""


def test_chunks_follow_the_method_spans() -> None:
    pf = parse_ruby("shop/cart.rb", CART)
    chunks = span_chunks(pf, 6000, **CHUNK_OPTIONS)
    functions = [c for c in chunks if c.kind == "function"]
    assert [c.scope.rsplit("#", 1)[1] for c in functions] == [
        "checkout",
        "subtotal",
        "tax",
        "price",
        "finish",
        "log!",
    ]
    # the `module` and `class` lines are not a method's: they stay as leftovers
    assert {c.kind for c in chunks} <= {"function", "file_header", "other"}


MODEL = b"""class Post < ApplicationRecord
  belongs_to :user

  validates :title, presence: true

  def publish
    update(published: true)
  end

  SORT = :title
end
"""


def test_every_line_with_text_is_in_a_chunk_however_short() -> None:
    # every line with text is searchable: the lines between two methods are one chunk, and
    # a gap of blank lines is none
    chunks = span_chunks(parse_ruby("app/models/post.rb", MODEL), 6000, **CHUNK_OPTIONS)
    assert sorted((c.start_line, c.end_line, c.kind) for c in chunks) == [
        (1, 4, "other"),
        (6, 8, "function"),
        (10, 11, "other"),
    ]
    gemfile = b'source "https://rubygems.org"\n\nruby "3.2.2"\n\ngem "pg"\n'
    chunks = span_chunks(parse_ruby("Gemfile", gemfile), 6000, **CHUNK_OPTIONS)
    assert [(c.start_line, c.end_line, c.content) for c in chunks] == [(1, 5, gemfile.decode())]


def test_a_sql_function_outside_a_method_is_no_chunk_of_its_own() -> None:
    src = b"""require "pg"
class Schema
  execute <<~SQL
    CREATE FUNCTION add_one(i int) RETURNS int AS $$ SELECT i + 1 $$ LANGUAGE sql
  SQL

  def a
    1
  end
end
"""
    pf, err = parse_for_ingest("db/schema.rb", src)
    assert err == "" and pf is not None and "add_one" in {s.name for s in pf.symbols}
    chunks = span_chunks(pf, 6000, **CHUNK_OPTIONS)
    assert [(c.kind, c.start_line, c.end_line) for c in chunks] == [
        ("file_header", 1, 1),
        ("other", 2, 5),
        ("function", 7, 9),
        ("other", 10, 10),
    ]


def test_a_method_that_starts_on_the_last_line_of_another_is_its_own_chunk() -> None:
    src = b"""class Pair
  def first
    # the comment of first
  end; def second
    2
  end
  def a; end; def b; end
end
"""
    pf = parse_ruby("pair.rb", src)
    chunks = span_chunks(pf, 6000, **CHUNK_OPTIONS)
    assert [(c.kind, c.start_line, c.end_line, c.scope.rsplit("#", 1)[-1]) for c in chunks] == [
        ("other", 1, 1, ""),
        ("function", 2, 4, "first"),
        ("function", 4, 6, "second"),
        ("function", 7, 7, "a"),
        ("other", 8, 8, ""),
    ]
    # two methods on one line share its chunk
    (line,) = (c for c in chunks if c.start_line == 7)
    assert {s.name for s in pf.symbols if s.id in line.symbol_ids} == {"a", "b"}


def test_chunks_count_lines_as_the_parser_does() -> None:
    # a form feed and a U+2028 end no line for the parser, so they end none for a chunk
    src = 'class A\n  X = "a\u2028b"\n\x0c\n  def one\n    1\n  end\nend\n'.encode()
    pf = parse_ruby("a.rb", src)
    (one,) = (s for s in pf.symbols if s.name == "one")
    (chunk,) = (c for c in span_chunks(pf, 6000, **CHUNK_OPTIONS) if c.kind == "function")
    assert (chunk.start_line, chunk.end_line) == (one.start_line, one.end_line) == (4, 6)
    assert chunk.content == "  def one\n    1\n  end\n"


def test_a_file_whose_parse_failed_is_chunked_as_line_windows() -> None:
    pf = ParsedFile(path="app/models/post.rb", lang="ruby", source=MODEL)
    chunks, _prefixes, facets = _chunks_for(pf, pf.path, MODEL, 6000, None, "parse: ParseTimeout")
    assert [(c.kind, c.start_line, c.end_line) for c in chunks] == [("other", 1, 11)]
    assert facets == []


def test_sql_a_file_runs_is_lifted_from_the_client_calls_and_literals() -> None:
    pf = parse_ruby("app/report.rb", SQL)
    units = ruby_sql_units(pf)
    rows = [(i.via, i.line, i.dialect, i.text.replace("\n", " ").strip()) for i in units.islands]
    assert rows == [
        (
            "call",
            5,
            "postgres",
            "SELECT owner, SUM(cents) AS total FROM entries WHERE owner = __var__",
        ),
        ("call", 14, "postgres", "SELECT * FROM entries WHERE created_at < now() - __var__"),
        ("call", 18, "postgres", "DELETE FROM entries WHERE cents = 0"),
        ("literal", 26, "postgres", "SELECT id FROM entries ORDER BY id"),
    ]
    assert {s.kind for s in units.symbols} == {"statement"}
    assert len(units.symbols) == 4
    facets = {(f.kind, f.name) for f in units.facets}
    assert {
        ("table_read", "entries"),
        ("table_write", "entries"),
        ("dialect", "postgres"),
    } <= facets
    # `where("owner = ?")` is a fragment and the prose is not SQL
    assert not any("owner = __var__" == i.text for i in units.islands)
    assert not any("Select a user" in i.text for i in units.islands)


@pytest.mark.parametrize(
    "line",
    [b'require("pg")', b'require"pg"', b"require %q(pg)", b"  require 'pg' if defined?(X)"],
)
def test_a_require_in_any_call_shape_sets_the_dialect_of_the_file(line: bytes) -> None:
    assert ruby_file_dialect(parse_ruby("a.rb", line + b"\n")) == "postgres"
    assert ruby_file_dialect(parse_ruby("a.rb", b'require_relative "pg"\n')) == ""


def test_each_heredoc_of_a_call_is_a_statement_on_its_own_lines() -> None:
    src = b"""class M
  def up
    execute(<<~A, <<~B)
      CREATE TABLE a1 (x int)
    A
      CREATE TABLE b1 (y int)
    B
  end
end
"""
    units = ruby_sql_units(parse_ruby("m.rb", src))
    assert [(s.name, s.start_line, s.end_line) for s in units.symbols] == [
        ("stmt_0001", 4, 4),
        ("stmt_0002", 6, 6),
        ("a1", 4, 4),
        ("b1", 6, 6),
    ]


def test_the_statements_join_the_parse_of_an_ingested_file() -> None:
    pf, err = parse_for_ingest("app/report.rb", SQL)
    assert err == "" and pf is not None
    assert [s.kind for s in pf.symbols].count("statement") == 4
    assert {s.name for s in pf.symbols if s.kind == "function"} == {
        "totals",
        "stale",
        "purge",
        "fragment",
    }


class _Repo:
    """The reads the ingest makes of the index for a lane file, over a fixed namespace."""

    def __init__(self, paths: set[str], table: dict[str, list[tuple[str, str, str]]]) -> None:
        self.paths, self.table = paths, table
        self.asked: list[str] = []

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> list[str]:
        return [p for p in paths if p in self.paths]

    async def name_candidates(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, list[tuple[str, str, str]]]:
        self.asked.extend(names)
        return {n: self.table[n] for n in names if n in self.table}


def test_the_ingest_resolves_includes_cuts_chunks_and_binds_edges_for_a_ruby_file() -> None:
    account = parse_ruby("lib/ledger/account.rb", b"module Ledger\n  class Account\n  end\nend\n")
    source = b"require 'ledger/account'\nrequire 'json'\n" + SQL
    pf, err = parse_for_ingest("lib/ledger/report.rb", source)
    assert err == "" and pf is not None
    repo: Any = _Repo({"lib/ledger/account.rb"}, _table(account))
    asyncio.run(_resolve_lane_includes(repo, "o", "n", pf))
    assert pf.includes == ["lib/ledger/account.rb"]  # `pg` and `json` are gems

    chunks, _prefixes, facets = _chunks_for(pf, pf.path, source, 6000)
    assert [c.scope.rsplit("#", 1)[-1] for c in chunks if c.kind == "function"] == [
        "totals",
        "stale",
        "purge",
        "fragment",
    ]
    assert {("table_read", "entries"), ("table_write", "entries")} <= {
        (f.kind, f.name) for f in facets
    }

    # `Entry.find_by_sql` names a class the namespace defines in another file
    entry = parse_ruby("lib/ledger/entry.rb", b"class Entry\n  def self.find_by_sql(q); end\nend\n")
    repo = _Repo(set(), _table(entry))
    edges = asyncio.run(_lane_site_edges(repo, "o", "n", pf))
    assert [(e.edge_kind, e.to_qualified_name, e.confidence) for e in edges] == [
        ("calls", "lib.ledger.entry::Entry.find_by_sql", 0.6)
    ]
    # a bare word binds only inside its file, so the index is not asked for it
    assert "find_by_sql" in repo.asked and not {"connection", "owner"} & set(repo.asked)


def test_the_sql_of_a_root_file_is_scoped_like_its_methods() -> None:
    src = b"""class Setup
  def run
    connection.execute("CREATE TABLE entries (id Int64)")
    connection.execute("INSERT INTO entries SELECT 1")
  end
end
"""
    pf, err = parse_for_ingest("setup.rb", src)
    assert err == "" and pf is not None
    assert {s.qualified_name.split("::")[0] for s in pf.symbols} == {"root.setup"}
    assert {qualified_name_class(s.qualified_name) for s in pf.symbols} == {"script"}
    # the edge stage names each statement as the parse did
    edges = asyncio.run(_py_island_edges(_Repo(set(), {}), "o", "n", pf))
    assert [(e.edge_kind, e.to_qualified_name) for e in edges] == [
        ("writes", "root.setup::entries")
    ]
    assert {e.from_symbol_id for e in edges} <= {s.id for s in pf.symbols}


def test_a_table_a_ruby_file_creates_keeps_the_dialect_of_its_statement() -> None:
    # the Ruby chunk stage writes the dialect at the statement's ordinal, not at 0
    src = b"""require "pg"
class Setup
  def up
    connection.execute("SELECT 1")
    connection.execute("CREATE TABLE entries (id INTEGER)")
  end
end
"""
    pf, err = parse_for_ingest("setup.rb", src)
    assert err == "" and pf is not None
    facets = _chunks_for(pf, pf.path, src, 6000)[2]
    rows = {
        "setup.rb": [{"facet_kind": f.kind, "ordinal": f.ordinal, "name": f.name} for f in facets],
        "db/ch.sql": [{"facet_kind": "dialect", "ordinal": 0, "name": "clickhouse"}],
    }
    assert ("dialect", 0) not in {(r["facet_kind"], r["ordinal"]) for r in rows["setup.rb"]}
    (rb,) = [s for s in pf.symbols if s.kind == "table"]

    class Repo:
        async def symbol_paths_for_ids(self, org: str, ns: str, ids: list[str]) -> Any:
            return {rb.id: "setup.rb", "ch": "db/ch.sql"}

        async def live_facets_for_path(self, org: str, ns: str, path: str) -> Any:
            return rows[path]

    table = {"entries": [(rb.id, rb.qualified_name, "table"), ("ch", "db.ch::entries", "table")]}
    repo: Any = Repo()
    dialects = asyncio.run(_symbol_dialects_for(repo, "o", "n", table))
    assert narrow_by_dialect(table, "postgres", dialects)["entries"] == [table["entries"][0]]
    assert narrow_by_dialect(table, "clickhouse", dialects)["entries"] == [table["entries"][1]]


def test_tables_one_ruby_file_creates_for_two_databases_keep_their_own_dialects() -> None:
    src = b"""class Setup
  def up
    pg.exec("CREATE TABLE pg_items (id BIGSERIAL PRIMARY KEY, body JSONB)")
    ch.execute("CREATE TABLE ch_items (id UInt64) ENGINE = MergeTree ORDER BY id")
    pg.exec("CREATE TABLE items (id BIGSERIAL PRIMARY KEY)")
    ch.execute("CREATE TABLE items (id UInt64) ENGINE = MergeTree ORDER BY id")
  end
end
"""
    pf, err = parse_for_ingest("db/setup.rb", src)
    assert err == "" and pf is not None
    facets = _chunks_for(pf, pf.path, src, 6000)[2]
    rows = {
        "db/setup.rb": [
            {"facet_kind": f.kind, "ordinal": f.ordinal, "name": f.name} for f in facets
        ],
        "db/ch.sql": [{"facet_kind": "dialect", "ordinal": 0, "name": "clickhouse"}],
        "db/pg.sql": [{"facet_kind": "dialect", "ordinal": 0, "name": "postgres"}],
    }
    rb = {s.name: s for s in pf.symbols if s.kind == "table"}

    class Repo:
        async def symbol_paths_for_ids(self, org: str, ns: str, ids: list[str]) -> Any:
            return {
                **{s.id: "db/setup.rb" for s in rb.values()},
                "ch": "db/ch.sql",
                "pg": "db/pg.sql",
            }

        async def live_facets_for_path(self, org: str, ns: str, path: str) -> Any:
            return rows[path]

    # both names have a second definition, and the Postgres one is visited first
    table = {
        "pg_items": [
            (rb["pg_items"].id, rb["pg_items"].qualified_name, "table"),
            ("ch", "db.ch::pg_items", "table"),
        ],
        "ch_items": [
            (rb["ch_items"].id, rb["ch_items"].qualified_name, "table"),
            ("pg", "db.pg::ch_items", "table"),
        ],
        "items": [
            (rb["items"].id, rb["items"].qualified_name, "table"),
            ("ch", "db.ch::items", "table"),
        ],
    }
    repo: Any = Repo()
    dialects = asyncio.run(_symbol_dialects_for(repo, "o", "n", table))
    assert narrow_by_dialect(table, "postgres", dialects)["pg_items"] == [table["pg_items"][0]]
    assert narrow_by_dialect(table, "clickhouse", dialects)["pg_items"] == [table["pg_items"][1]]
    assert narrow_by_dialect(table, "clickhouse", dialects)["ch_items"] == [table["ch_items"][0]]
    assert narrow_by_dialect(table, "postgres", dialects)["ch_items"] == [table["ch_items"][1]]
    # one name the file creates in both databases speaks both, so ClickHouse stays ambiguous
    assert narrow_by_dialect(table, "postgres", dialects)["items"] == [table["items"][0]]
    assert narrow_by_dialect(table, "clickhouse", dialects)["items"] == table["items"]


# The linear-time judges below time this thread's CPU, as the GraphQL ones do: a worker
# the runner preempts during the larger size adds wall time the code did not spend. The
# parse's check in a child process is not counted; the same parse in this thread is.
@pytest.mark.parametrize(
    "unit",
    [
        "class A < B\n  def a(x) = b(x)\n  include C\nend\n",
        "def a\n  b.c(d)\nend\n",
        "module A\n  class B\n",
        "x = <<~SQL\n  SELECT 1 FROM t\nSQL\n",
        'require "a"\n',
        "a.b(\n",
        "foo bar,\n",
        "def a; if b; c; end; end\n",
    ],
)
def test_a_file_of_many_units_parses_in_linear_time(unit: str) -> None:
    def cost(n: int) -> float:
        src = (unit * n).encode()
        t0 = time.thread_time()
        reference_sites(parse_ruby("a.rb", src))
        return time.thread_time() - t0

    assert_linear(cost, 1_000, 4_000)


def test_a_class_of_many_methods_is_chunked_in_linear_time() -> None:
    def cost(n: int) -> float:
        pf = parse_ruby(
            "a.rb", ("class A\n" + "  def a; end\n\n  attr :x\n" * n + "end\n").encode()
        )
        t0 = time.thread_time()
        span_chunks(pf, 6000, **CHUNK_OPTIONS)
        return time.thread_time() - t0

    assert_linear(cost, 1_000, 4_000)


def test_the_calls_of_a_class_of_many_methods_bind_in_linear_time() -> None:
    def cost(n: int) -> float:
        body = "".join(f"  def m{i}(a)\n    m{i + 1}(a)\n    a.go\n  end\n" for i in range(n))
        pf = parse_ruby("a.rb", f"class A\n{body}end\n".encode())
        sites, table = reference_sites(pf), _table(pf)
        t0 = time.thread_time()
        bind_sites(pf, sites, table, SITE_RULES)
        return time.thread_time() - t0

    assert_linear(cost, 500, 2_000)


@pytest.mark.parametrize(
    "unit",
    [
        "x = <<~SQL\n  SELECT 1 FROM t\nSQL\n",
        'q = "SELECT a FROM t"\nq += " WHERE x"\n',
        'db.execute("DELETE FROM t WHERE a = #{b}")\n',
        "db.select_all(<<-SQL, <<-SQL)\n a\nSQL\n b\nSQL\n",
    ],
)
def test_the_sql_of_a_file_of_many_statements_is_lifted_in_linear_time(unit: str) -> None:
    def cost(n: int) -> float:
        pf = parse_ruby("a.rb", (unit * n).encode())
        t0 = time.thread_time()
        ruby_sql_units(pf)
        return time.thread_time() - t0

    assert_linear(cost, 500, 2_000)
