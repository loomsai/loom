"""Ruby: classes, modules, methods, mixins, `require`, calls and the SQL a file runs.

Chunks and edges come from `lane_units`, not the stamped chunker and edge walker, so the
lane moves no stamp: a namespace gains its Ruby rows by a backfill over its Ruby files.
"""

from __future__ import annotations

import dataclasses
import functools
import posixpath
import textwrap
from collections import deque
from typing import Any

from server.code.domain.extract import bounded_parse
from server.code.domain.extract.lane_tree import squash
from server.code.domain.extract.lane_units import OwnedSite, SiteRule, ancestor_dirs, dotted_scope
from server.code.domain.extract.lang_code_islands import CodeSqlUnits, IslandGrammar, code_sql_units
from server.code.domain.extract.lang_shell_islands import PLACEHOLDER
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.treesitter import ParsedFile, Symbol, node_text

LANG_RUBY = "ruby"

KIND_CLASS = "class"
KIND_MODULE = "module"
KIND_FUNCTION = "function"
SITE_CALL = "call"
SITE_BARE = "bare"
SITE_NEW = "new"
SITE_HERITAGE = "heritage"
# The receiver's type is unknown, so a method the caller's class defines under the same
# name is as likely a target as another class's
SITE_RULES: dict[str, SiteRule] = {
    SITE_CALL: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True),
    # a bare word may be a local variable, and a common name called on self may be the
    # language's own method: either binds only inside its own file
    SITE_BARE: SiteRule(
        "calls", frozenset({KIND_FUNCTION}), allow_repo_wide=False, caller_counts=True
    ),
    SITE_NEW: SiteRule("calls", frozenset({KIND_CLASS})),
    SITE_HERITAGE: SiteRule("inherits", frozenset({KIND_CLASS, KIND_MODULE})),
}

# how `lane_units.span_chunks` cuts a Ruby file: one chunk per method
CHUNK_OPTIONS: dict[str, Any] = {
    "comment_leaders": ("#",),
    "comment_blocks": (("=begin", "=end"),),
    "header_prefixes": ("require", "load "),
    "unit_kinds": frozenset({KIND_FUNCTION}),
}

RUBY_CLIENT_METHODS: dict[str, str] = {
    # ActiveRecord: finders and the connection
    "find_by_sql": "",
    "count_by_sql": "",
    "execute": "",
    "exec_query": "",
    "exec_update": "",
    "exec_insert": "",
    "exec_delete": "",
    "select_all": "",
    "select_one": "",
    "select_rows": "",
    "select_value": "",
    "select_values": "",
    # ActiveRecord: relations that take a SQL fragment
    "where": "",
    "having": "",
    "joins": "",
    "order": "",
    "from": "",
    # pg, mysql2 and sqlite3; `fetch` and `run` are left out, as a Hash and a shell use them
    "exec": "",
    "exec_params": "",
    "query": "",
}

_MAX_DOC = 2000  # not a setting: the cut every doc_comment of this lane takes
_DEF_NODES = frozenset({"class", "module", "method", "singleton_method"})
_PARAMETER_NODES = frozenset({"method_parameters", "block_parameters", "lambda_parameters"})
# a block or lambda body sees the locals around it and keeps its own
_BLOCK_NODES = frozenset({"block", "do_block", "lambda"})
_PATTERN_NODES = frozenset({"in_clause", "match_pattern", "test_pattern"})
_MIXINS = frozenset({"include", "extend", "prepend"})
_REQUIRES = frozenset({"require", "require_relative"})
# the calls whose block a `def` lands in: on the receiver, or on its singleton
_EVALS = frozenset({"class_eval", "class_exec", "module_eval", "module_exec"})
_INSTANCE_EVALS = frozenset({"instance_eval", "instance_exec"})
_CLASS_BUILDERS = frozenset(
    {("Struct", "new"), ("Class", "new"), ("Module", "new"), ("Data", "define")}
)
_ASSIGNMENTS = frozenset({"assignment", "operator_assignment"})
_RETURNS_SELF = frozenset({"freeze", "tap", "itself"})
_STRING_NODES = frozenset({"string", "heredoc_beginning"})
_ESCAPES = {"\\n": "\n", "\\t": "\t", "\\\\": "\\", '\\"': '"', "\\'": "'"}
# the parents under which a lone identifier reads a value: a local variable or a method
_VALUE_PARENTS = frozenset(
    {
        "program",
        "body_statement",
        "block_body",
        "parenthesized_statements",
        "begin",
        "then",
        "else",
        "elsif",
        "ensure",
        "argument_list",
        "call",
        "binary",
        "unary",
        "conditional",
        "if",
        "unless",
        "while",
        "until",
        "if_modifier",
        "unless_modifier",
        "while_modifier",
        "until_modifier",
        "rescue_modifier",
        "array",
        "pair",
        "interpolation",
        "assignment",
        "operator_assignment",
        "element_reference",
        "range",
        "case",
        "case_match",
        "pattern",
        "match_pattern",
        "test_pattern",
        "do",
        "in",
        "right_assignment_list",
        "splat_argument",
        "optional_parameter",
        "keyword_parameter",
        "hash_splat_argument",
        "block_argument",
        "method",
        "singleton_method",
        "if_guard",
        "unless_guard",
        "expression_reference_pattern",
        "exceptions",
        "superclass",
        "scope_resolution",
        "singleton_class",
        "begin_block",
        "end_block",
    }
)
# Methods of the language and of the libraries every Ruby program uses, and the
# declarations of Rails and RSpec: none of them is a definition of the repository
_NOISE: frozenset[str] = frozenset(
    (
        "puts print p pp printf sprintf format raise fail loop lambda proc catch throw "
        "block_given? binding caller exit abort at_exit sleep rand srand gets require "
        "require_relative load autoload attr_reader attr_writer attr_accessor private public "
        "protected module_function private_class_method public_class_method private_constant "
        "alias_method define_method include extend prepend send public_send __send__ method "
        "methods class object_id hash eql? equal? freeze frozen? dup clone tap then "
        "yield_self nil? is_a? kind_of? instance_of? respond_to? instance_variable_get "
        "instance_variable_set instance_variables instance_eval class_eval instance_exec "
        "inspect to_s to_i to_f to_a to_h to_r to_c to_sym to_str to_proc to_json to_yaml "
        "each each_with_index each_with_object each_slice each_cons each_pair each_key "
        "each_value map flat_map collect select filter filter_map reject find detect find_all "
        "find_index reduce inject sum count min max min_by max_by minmax sort sort_by "
        "group_by partition zip take take_while drop drop_while first last push pop shift "
        "unshift append insert concat compact flatten uniq reverse rotate sample shuffle "
        "include? member? index rindex join split strip lstrip rstrip chomp chop chars bytes "
        "lines upcase downcase capitalize swapcase gsub sub gsub! sub! tr delete delete_if "
        "delete_prefix delete_suffix squeeze match match? scan start_with? end_with? ljust "
        "rjust center length size empty? any? all? none? one? key? has_key? value? fetch dig "
        "merge merge! keys values slice zero? positive? negative? abs round floor "
        "ceil succ pred times upto downto step between? clamp where find_by find_by! "
        "find_each find_in_batches all create create! update update! update_all "
        "update_attribute update_columns destroy destroy! destroy_all save save! delete_all "
        "pluck ids order includes preload eager_load joins left_joins limit offset group "
        "having distinct exists? reload touch increment decrement build transaction lock "
        "present? blank? presence try validates validate belongs_to has_many has_one scope "
        "delegate attribute enum default_scope render redirect_to params head respond_to "
        "logger env describe context it specify let let! subject expect allow before after "
        "shared_examples include_examples it_behaves_like assert refute eq be"
    ).split()
)
_NOISE_PREFIXES = ("before_", "after_", "around_", "validates_", "skip_", "assert_", "refute_")


@functools.lru_cache(maxsize=1)
def _parser() -> Any:
    import tree_sitter
    import tree_sitter_ruby

    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_ruby.language()))


def _const_parts(node: Any, source: bytes) -> tuple[list[str], bool]:
    """(segments, rooted) of the constant `A::B` / `::A` that `node` names; ([], False) for
    any other expression."""
    parts: list[str] = []
    rooted = False
    cur = node
    while cur is not None:
        if cur.type == "constant":
            parts.append(node_text(cur, source))
            break
        name = cur.child_by_field_name("name")
        if cur.type != "scope_resolution" or name is None or name.type != "constant":
            return [], False
        parts.append(node_text(name, source))
        cur = cur.child_by_field_name("scope")
        rooted = cur is None
    parts.reverse()
    return parts, rooted


def _doc_before(siblings: list[Any], i: int, source: bytes) -> str:
    """The `#` comment lines directly above `siblings[i]`, read from the sibling list (a
    node's own `prev_sibling` walks its parent's children from the first)."""
    lines: list[str] = []
    expect = siblings[i].start_point[0] - 1
    j = i - 1
    while j >= 0 and siblings[j].type == "comment" and siblings[j].end_point[0] == expect:
        if j > 0 and siblings[j - 1].end_point[0] == siblings[j].start_point[0]:
            break  # a comment after code on its line
        text = node_text(siblings[j], source).strip()
        body = text.lstrip("#").strip()
        if not text.startswith("#") or body.startswith(("rubocop:", "frozen_string_literal:")):
            break
        lines.append(body)
        expect = siblings[j].start_point[0] - 1
        j -= 1
    return "\n".join(reversed(lines))[:_MAX_DOC].strip()


def _params(node: Any, source: bytes) -> str:
    p = node.child_by_field_name("parameters")
    return squash(node_text(p, source)) if p is not None else "()"


def _string_literal(call: Any, source: bytes) -> str:
    """The text of a call's first argument when it is a plain string, '' otherwise (a
    string with an interpolation, a call or a constant)."""
    args = call.child_by_field_name("arguments")
    first = args.named_children[0] if args is not None and args.named_children else None
    if first is None or first.type != "string":
        return ""
    if any(c.type != "string_content" for c in first.named_children):
        return ""
    return "".join(node_text(c, source) for c in first.named_children)  # `%q(x)` too


# what `self` is where a node reads: a class, a singleton class, an instance, or an object
# the file does not name, whose methods the index cannot name either
_CLASS, _META, _INSTANCE, _UNNAMED = "class", "singleton class", "instance", "unnamed"
_HIDDEN = "hidden"  # a singleton class no name reaches: `class X` in it is no constant of X's scope
_NAMELESS = (_UNNAMED, _HIDDEN)
# (owner names, a `def` is a singleton method, what `self` is)
_Context = tuple[tuple[str, ...], bool, str]


class _Reader:
    """The symbols and requires of one file, read from its tree without recursion."""

    def __init__(self, pf: ParsedFile) -> None:
        self.pf, self.source, self.scope = pf, pf.source, dotted_scope(pf.path)
        self.requires: list[str] = []
        self.defined: set[tuple[str, ...]] = set()  # the classes and modules read so far
        # the lone constants each hidden scope took, by the node that opens the scope
        self.vanished: dict[int, set[str]] = {}
        self.frames: tuple[int, ...] = ()  # the hidden scopes around the node read, innermost last
        self.hidden: set[int] = set()  # nodes that open an unnamed singleton class
        self.owned: dict[int, int] = {}  # a node that defines a symbol: its index in pf.symbols

    def read(self, root: Any) -> None:
        # (node, context, doc comment, the siblings before a class body, hidden scopes)
        stack: list[tuple[Any, _Context, str, tuple[Any, ...], tuple[int, ...]]] = [
            (root, ((), False, _CLASS), "", (), ())
        ]
        while stack:
            node, ctx, doc, lead, self.frames = stack.pop()
            nxt = self._visit(node, ctx, doc)
            frames = self._frames_in(node, ctx, nxt)
            kids = node.named_children
            siblings = [*lead, *kids] if lead else kids
            for i in range(len(kids) - 1, -1, -1):
                kid = kids[i]
                kid_doc = ""
                if kid.type in _DEF_NODES or kid.type == "call":
                    kid_doc = _doc_before(siblings, i + len(lead), self.source)
                if not kid_doc and node.type in ("call", "argument_list"):
                    kid_doc = doc  # `private def x` takes the comment above the call
                # the tree hangs a comment before a body's first statement on the class
                kid_lead = tuple(kids[:i]) if kid.type == "body_statement" else ()
                stack.append((kid, nxt, kid_doc, kid_lead, frames))

    def _frames_in(self, node: Any, ctx: _Context, nxt: _Context) -> tuple[int, ...]:
        """The hidden scopes the node's children read in. A hidden class body and a singleton
        class body in one open one of their own, a named class or module body leaves them,
        and a block or `def` body keeps them, as it opens no constant scope."""
        if nxt[2] == _HIDDEN and ctx[2] != _HIDDEN:
            self.hidden.add(node.id)
        if node.type not in ("class", "module", "singleton_class"):
            return self.frames
        if nxt[2] == _HIDDEN or (node.type == "singleton_class" and self.frames):
            return (*self.frames, node.id)
        return ()

    def _visit(self, node: Any, ctx: _Context, doc: str) -> _Context:
        """The context the node's children read under."""
        names, single, self_is = ctx
        t = node.type
        if t in ("class", "module"):
            return self._namespace(node, ctx, doc)
        if t == "singleton_class":
            # `class << Const` reads as `def Const.x`; an object's singleton class names nothing
            value = node.child_by_field_name("value")
            if value is not None and value.type == "self":
                if self_is in (_INSTANCE, *_NAMELESS):
                    return names, True, _HIDDEN
                return names, True, _META
            owner = self._owner(value, names)
            return (owner, True, _META) if owner else (names, True, _HIDDEN)
        if t == "method":
            if self_is in _NAMELESS:
                return ctx
            self._method(node, names, single, doc)
            return names, single, _CLASS if single else _INSTANCE
        if t == "singleton_method":
            return names, single, self._singleton_method(node, names, self_is, doc)
        if t == "call":
            self._require(node)
            return self._block_context(node, ctx)
        return ctx

    def _block_context(self, call: Any, ctx: _Context) -> _Context:
        """Where a `def` in the call's block lands: `define_method`'s block runs on an
        instance, `X.class_eval`'s and `X = Struct.new`'s define in X and
        `X.instance_eval`'s on X itself. Nowhere for a class or object the file does not name."""
        names, single, self_is = ctx
        method = call.child_by_field_name("method")
        if call.child_by_field_name("block") is None or method is None:
            return ctx
        name = node_text(method, self.source)
        receiver = call.child_by_field_name("receiver")
        if name == "define_method":
            return ctx if self_is in _NAMELESS else (names, single, _INSTANCE)
        builder = _const_parts(receiver, self.source)[0] if receiver is not None else []
        if len(builder) == 1 and (builder[0], name) in _CLASS_BUILDERS:
            return self._built_class(call, ctx)
        if name not in _EVALS and name not in _INSTANCE_EVALS:
            return ctx
        on_singleton = name in _INSTANCE_EVALS
        if receiver is None or receiver.type == "self":
            if self_is == _HIDDEN:
                return ctx
            if self_is in (_INSTANCE, _UNNAMED):
                return names, single, _UNNAMED
            return names, self_is == _META or on_singleton, self_is
        owner = self._owner(receiver, names)
        if owner:
            return owner, on_singleton, _CLASS
        hidden = self_is == _HIDDEN or self._hidden_constant(receiver)
        return names, single, _HIDDEN if hidden else _UNNAMED

    def _built_class(self, call: Any, ctx: _Context) -> _Context:
        """`Point = Struct.new(:x) do … end` defines in Point, through a call chained on the
        block (`end.freeze`) and `||=`; a class no constant names holds nothing to name."""
        names = ctx[0]
        unnamed = _HIDDEN if ctx[2] == _HIDDEN else _UNNAMED
        node = call
        while node.parent.type == "call":
            receiver = node.parent.child_by_field_name("receiver")
            method = node.parent.child_by_field_name("method")
            if receiver is None or receiver.id != node.id or method is None:
                break
            if node_text(method, self.source) not in _RETURNS_SELF:
                return names, False, unnamed  # `end.new(0)`: the constant holds something else
            node = node.parent
        parent = node.parent
        left = parent.child_by_field_name("left") if parent.type in _ASSIGNMENTS else None
        parts, rooted = _const_parts(left, self.source) if left is not None else ([], False)
        if not parts:
            return names, False, unnamed
        if self.frames and not rooted and self._vanishes(parts):
            return names, False, _HIDDEN
        built = self._declared(parts, rooted, names)
        self.defined.add(built)
        return built, False, _CLASS

    def _hidden_constant(self, node: Any) -> bool:
        parts, rooted = _const_parts(node, self.source)
        return bool(parts) and not rooted and self._hides(parts)

    def _hides(self, parts: list[str]) -> bool:
        """Whether the first name of a path read in a hidden scope is a constant one of the
        hidden scopes around it declared above. Those stand inside every named namespace."""
        return any(parts[0] in self.vanished.get(frame, ()) for frame in self.frames)

    def _vanishes(self, parts: list[str]) -> bool:
        """Whether a class or module declared in a hidden scope is a constant of it: a lone
        name is, a path is when its first name is. A lone name is remembered."""
        if len(parts) > 1:
            return self._hides(parts)
        self.vanished.setdefault(self.frames[-1], set()).add(parts[0])
        return True

    def _owner(self, node: Any, names: tuple[str, ...]) -> tuple[str, ...]:
        """The class a constant names where the reader stands, () for any other expression.
        Ruby looks up its first name from the innermost namespace out: the first this file
        defined above wins. Else a lone name takes the innermost one and a path (`A::B`) is
        read as written, for it names a library. `::X` is the top level."""
        parts, rooted = _const_parts(node, self.source)
        if rooted or not parts:
            return tuple(parts)
        if self._hides(parts):
            return ()
        return self._lookup(parts, names, len(parts) == 1)

    def _lookup(self, parts: list[str], names: tuple[str, ...], local: bool) -> tuple[str, ...]:
        for depth in range(len(names), -1, -1):
            scope = names[:depth]
            if (*scope, parts[0]) in self.defined or (*scope, *parts) in self.defined:
                return (*scope, *parts)
        return (*names, *parts) if local else tuple(parts)

    def _declared(self, parts: list[str], rooted: bool, names: tuple[str, ...]) -> tuple[str, ...]:
        """Where `class A::B` or `A::B = …` defines: a lone name goes under the namespace,
        a path starts at the `A` Ruby finds from the namespace out, else the library's."""
        if rooted:
            return tuple(parts)
        return self._lookup(parts, names, False) if len(parts) > 1 else (*names, *parts)

    def _add(self, qn: str, name: str, kind: str, sig: str, node: Any, doc: str) -> None:
        self.owned[node.id] = len(self.pf.symbols)
        self.pf.symbols.append(
            Symbol(
                qualified_name=qn,
                name=name,
                kind=kind,
                signature=sig,
                path=self.pf.path,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                doc_comment=doc,
            )
        )

    def _namespace(self, node: Any, ctx: _Context, doc: str) -> _Context:
        name_node = node.child_by_field_name("name")
        parts, rooted = (
            _const_parts(name_node, self.source) if name_node is not None else ([], False)
        )
        if not parts:
            return ctx
        if self.frames and not rooted and self._vanishes(parts):
            return ctx[0], False, _HIDDEN
        inner = self._declared(parts, rooted, ctx[0])
        self.defined.add(inner)
        sup = node.child_by_field_name("superclass")
        sig = f"{node.type} {node_text(name_node, self.source)}"
        if sup is not None and sup.named_children:
            sig += f" < {squash(node_text(sup.named_children[0], self.source))}"
        kind = KIND_CLASS if node.type == "class" else KIND_MODULE
        self._add(f"{self.scope}::{'::'.join(inner)}", parts[-1], kind, sig, node, doc)
        return inner, False, _CLASS

    def _method_qn(self, owner: tuple[str, ...], single: bool, name: str) -> str:
        if not owner:
            return f"{self.scope}::self.{name}" if single else f"{self.scope}::{name}"
        return f"{self.scope}::{'::'.join(owner)}{'.' if single else '#'}{name}"

    def _method(self, node: Any, names: tuple[str, ...], single: bool, doc: str) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = node_text(name_node, self.source)
        qn = self._method_qn(names, single, name)
        self._add(qn, name, KIND_FUNCTION, _params(node, self.source), node, doc)

    def _singleton_method(self, node: Any, names: tuple[str, ...], self_is: str, doc: str) -> str:
        """`def self.x` or `def Const.x`; one on an instance or a variable names nothing.
        Returns what `self` is in its body: the object it is defined on."""
        name_node = node.child_by_field_name("name")
        target = node.child_by_field_name("object")
        owner: tuple[str, ...] | None
        if target is None or target.type == "self":
            owner = None if self_is in (_INSTANCE, *_NAMELESS) or target is None else names
            body_self = self_is
        else:
            owner = self._owner(target, names) or None
            body_self = _CLASS if owner is not None else _INSTANCE
            if owner is None and (self_is == _HIDDEN or self._hidden_constant(target)):
                body_self = _HIDDEN  # on a hidden class or object: nothing names it
        if name_node is not None and owner is not None:
            name = node_text(name_node, self.source)
            qn = self._method_qn(owner, True, name)
            self._add(qn, name, KIND_FUNCTION, _params(node, self.source), node, doc)
        return body_self

    def _require(self, call: Any) -> None:
        method = call.child_by_field_name("method")
        if call.child_by_field_name("receiver") is not None or method is None:
            return
        name = node_text(method, self.source)
        if name not in _REQUIRES:
            return
        spec = _string_literal(call, self.source)
        if not spec:
            return
        if name == "require_relative" and not spec.startswith("."):
            spec = f"./{spec}"
        self.requires.append(spec)


def parse_ruby(path: str, source: bytes) -> ParsedFile:
    """Every class, module and method of one Ruby file, and its `require` specifiers (raw,
    for the resolver; `require_relative "x"` reads `./x`). The tree stays on the result for
    the sites and the SQL islands."""
    tree = bounded_parse.parse(_parser(), source)
    pf = ParsedFile(path=path, lang=LANG_RUBY, tree=tree, source=source)
    reader = _Reader(pf)
    reader.read(tree.root_node)
    pf.includes = list(dict.fromkeys(reader.requires))
    return pf


class _Sites:
    """The reference sites of one file, read from its tree without recursion. A bare word
    is kept only when no scope around it holds a local variable of that name: its method
    or class body, and the blocks and lambdas it sits in."""

    def __init__(self, pf: ParsedFile, hidden: set[int], owned: dict[int, int]) -> None:
        self.source = pf.source
        self.hidden, self.owned = hidden, owned  # see `_Reader`: the sites inside bind nowhere
        # line, name, kind, scope node id, the local name that hides the site, its symbol
        self.found: list[tuple[int, str, str, int, str, int]] = []
        self.symbol = -1  # the index of the symbol the node read stands in, -1 for none
        self.locals: dict[int, set[str]] = {}
        self.parent: dict[int, int] = {}  # a block's or rescue clause's enclosing scope
        self.clauses: dict[int, int] = {}  # rescue scope: its line; only its variable is its own
        self.after: dict[int, dict[str, int]] = {}  # the line a rescue variable binds from
        self.skip: set[int] = set()  # nodes that are a definition, not a read
        self.outer: dict[int, int] = {}  # a class header's node: the scope the class stands in

    def run(self, root: Any) -> list[OwnedSite]:
        # (node, its parent's type, scope, owner, inside an unnamed singleton class, symbol)
        stack: list[tuple[Any, str, int, str, bool, int]] = [(root, "", root.id, "", False, -1)]
        while stack:
            node, parent_type, scope, owner, inside, around = stack.pop()
            muted = node.id in self.hidden or (inside and node.id not in self.owned)
            self.symbol = self.owned.get(node.id, around)
            count = len(self.found)
            scope, owner = self._visit(node, parent_type, scope, owner)
            if muted:
                del self.found[count:]
            for child in reversed(node.named_children):
                # the object of `class << obj` and a class's header are read where it stands
                if child.id in self.outer:
                    kid = (self.outer[child.id], owner, inside, around)
                else:
                    kid = (scope, owner, muted, self.symbol)
                stack.append((child, node.type, kid[0], kid[1], kid[2], kid[3]))
        return [
            (line, name, kind, symbol)
            for line, name, kind, scope, hide, symbol in self.found
            if not hide or not self._local(scope, hide, line)
        ]

    def _local(self, scope: int | None, name: str, line: int) -> bool:
        """Whether `name` read on `line` is a local of the scope or one around it. A rescue
        variable stays a local of the scope after its clause, as Ruby has it."""
        while scope is not None:
            if (
                name in self.locals.get(scope, ())
                or self.after.get(scope, {}).get(name, line) < line
            ):
                return True
            scope = self.parent.get(scope)
        return False

    def _home_scope(self, scope: int) -> int:
        """The nearest scope that is not a rescue clause: where a write binds its name."""
        while scope in self.clauses:
            scope = self.parent[scope]
        return scope

    def _home(self, scope: int) -> set[str]:
        return self.locals.setdefault(self._home_scope(scope), set())

    def _add(self, line: int, name: str, kind: str, scope: int, hide: str = "") -> None:
        hide = hide or (name if kind == SITE_BARE else "")
        self.found.append((line, name, kind, scope, hide, self.symbol))

    def _visit(self, node: Any, parent_type: str, scope: int, owner: str) -> tuple[int, str]:
        t = node.type
        if t == "call":
            self._call(node, scope, owner)
        elif t == "identifier":
            self._bare(node, parent_type, scope, owner)
        elif t in ("assignment", "operator_assignment"):
            self._assignment(node, scope)
        elif t in _PARAMETER_NODES:
            self._parameters(node, scope)
        elif t in _BLOCK_NODES:
            self.parent[node.id] = scope
            return node.id, owner
        elif t == "rescue":
            self.parent[node.id] = scope
            self.clauses[node.id] = node.start_point[0] + 1
            return node.id, owner
        elif t == "exception_variable":
            self._exception_variable(node, scope)
        elif t in _PATTERN_NODES:
            self._collect(node.child_by_field_name("pattern"), scope)
        elif t == "for":
            self._collect(node.child_by_field_name("pattern"), scope)
        elif t in ("class", "module"):
            self._namespace(node, scope)
            for field in ("name", "superclass"):
                header = node.child_by_field_name(field)
                if header is not None:
                    self.outer[header.id] = scope  # read where the class stands, not in its body
            name = node.child_by_field_name("name")
            parts = _const_parts(name, self.source)[0] if name is not None else []
            return node.id, parts[-1] if t == "class" and parts else ""
        elif t in ("method", "singleton_method"):
            # an endless method's body is read; its name and the object it is defined on are not
            for part in (node.child_by_field_name("name"), node.child_by_field_name("object")):
                if part is not None:
                    self.skip.add(part.id)
            if t == "singleton_method":
                owner = self._singleton_owner(node.child_by_field_name("object"), owner)
            return node.id, owner
        elif t == "singleton_class":
            # its body is a scope of its own, like a class; the object is read outside it
            value = node.child_by_field_name("value")
            if value is not None:
                self.outer[value.id] = scope
            return node.id, self._singleton_owner(value, owner)
        return scope, owner

    def _singleton_owner(self, target: Any, owner: str) -> str:
        """The class `new` constructs inside `def X.m` or `class << X`: X, nothing for any
        object that is no constant, and the enclosing class for `self`."""
        if target is None or target.type == "self":
            return owner
        parts = _const_parts(target, self.source)[0]
        return parts[-1] if parts else ""

    def _exception_variable(self, node: Any, clause: int) -> None:
        """`rescue => e` binds `e` in its clause, and in the scope around it from the clause on."""
        names = self.locals.setdefault(clause, set())
        self._collect(node, clause, names)
        later = self.after.setdefault(self._home_scope(clause), {})
        for name in names:
            later.setdefault(name, self.clauses[clause])

    def _collect(self, node: Any, scope: int, names: set[str] | None = None) -> None:
        """Every identifier under `node` is a local variable of the scope, and so is the key
        of a pattern's `key:` with no pattern of its own; a pinned `^(expr)` is read."""
        if node is None:
            return
        names = self._home(scope) if names is None else names
        stack = [node]
        while stack:
            n = stack.pop()
            if n.type == "expression_reference_pattern":
                continue
            key = n.child_by_field_name("key") if n.type == "keyword_pattern" else None
            if n.type == "identifier":
                names.add(node_text(n, self.source))
            elif key is not None and n.child_by_field_name("value") is None:
                names.add(node_text(key, self.source).rstrip(":"))
            stack.extend(n.named_children)

    def _parameters(self, node: Any, scope: int) -> None:
        """The names a parameter list binds are local variables; a default value is read."""
        names = self._home(scope)
        stack = [node]
        while stack:
            for kid in stack.pop().named_children:
                if kid.type == "destructured_parameter":
                    stack.append(kid)
                    continue
                name = kid if kid.type == "identifier" else kid.child_by_field_name("name")
                if name is not None and name.type == "identifier":
                    names.add(node_text(name, self.source))
                    self.skip.add(name.id)

    def _assignment(self, node: Any, scope: int) -> None:
        left = node.child_by_field_name("left")
        if left is None:
            return
        self.skip.add(left.id)  # `a.b = 1` writes `b=`, `a = 1` defines a
        if left.type in ("identifier", "rest_assignment"):
            self._collect(left, scope)
        elif left.type == "left_assignment_list":
            self._targets(left, scope)

    def _targets(self, node: Any, scope: int) -> None:
        """The names a multiple assignment binds; an attribute or element target
        (`a.b, c = …`, `a[0], c = …`) writes it and reads its receiver."""
        names = self._home(scope)
        stack = [node]
        while stack:
            for kid in stack.pop().named_children:
                if kid.type == "identifier":
                    names.add(node_text(kid, self.source))
                elif kid.type in ("rest_assignment", "destructured_left_assignment"):
                    stack.append(kid)
                else:
                    self.skip.add(kid.id)

    def _namespace(self, node: Any, scope: int) -> None:
        """`class X < Y` is a heritage site on its own line."""
        sup = node.child_by_field_name("superclass")
        if sup is None or not sup.named_children:
            return
        parts = _const_parts(sup.named_children[0], self.source)[0]
        if parts:
            self._add(node.start_point[0] + 1, parts[-1], SITE_HERITAGE, scope)

    def _bare(self, node: Any, parent_type: str, scope: int, owner: str) -> None:
        if parent_type not in _VALUE_PARENTS or node.id in self.skip:
            return
        name = node_text(node, self.source)
        line = node.start_point[0] + 1
        if name == "new":
            if owner:
                self._add(line, owner, SITE_NEW, scope, "new")  # unless `new` is a local
        else:
            self._add(line, name, SITE_BARE, scope)

    def _call(self, node: Any, scope: int, owner: str) -> None:
        method = node.child_by_field_name("method")
        if method is None or method.type != "identifier":
            return
        self.skip.add(method.id)
        if node.id in self.skip:
            return  # the target of an assignment
        name = node_text(method, self.source)
        line = method.start_point[0] + 1
        receiver = node.child_by_field_name("receiver")
        if receiver is None and name in _MIXINS:
            self._mixin(node, scope)
        elif name == "new":
            self._construction(receiver, line, scope, owner)
        elif receiver is not None and receiver.type in ("constant", "scope_resolution"):
            if _const_parts(receiver, self.source)[0] and not _noisy(name):
                self._add(line, name, SITE_CALL, scope)
        elif not _noisy(name):
            self._add(line, name, SITE_CALL, scope)
        elif receiver is None or receiver.type == "self":
            self._add(line, name, SITE_BARE, scope)  # the class's own `save` or the language's

    def _construction(self, receiver: Any, line: int, scope: int, owner: str) -> None:
        """`Const.new` constructs that constant; `new` and `self.new` the enclosing class."""
        if receiver is None or receiver.type == "self":
            target = owner
        else:
            parts = _const_parts(receiver, self.source)[0]
            target = parts[-1] if parts else ""
        if target:
            self._add(line, target, SITE_NEW, scope)

    def _mixin(self, call: Any, scope: int) -> None:
        args = call.child_by_field_name("arguments")
        for arg in args.named_children if args is not None else []:
            parts = _const_parts(arg, self.source)[0]
            if parts:
                self._add(call.start_point[0] + 1, parts[-1], SITE_HERITAGE, scope)


def _noisy(name: str) -> bool:
    return name in _NOISE or name.startswith(_NOISE_PREFIXES)


def reference_sites(pf: ParsedFile) -> list[OwnedSite]:
    """(line, name, kind, symbol) of every `heritage`, `new`, `call` and `bare` site, in
    source order, with the index in `pf.symbols` of the definition it is read in: a method
    and a class header on one line are two owners. A local names nothing; a runtime method
    (`puts`, `save`) is a site only on `self` or nothing. Nothing inside an unnamed singleton
    class is a site: the index holds no symbol for it to bind to, so it would bind to the
    symbol around."""
    if pf.tree is None:
        return []
    root = pf.tree.root_node
    reader = _Reader(ParsedFile(path=pf.path, lang=pf.lang, tree=pf.tree, source=pf.source))
    reader.read(root)
    return _Sites(pf, reader.hidden, reader.owned).run(root)


def _candidates(from_path: str, spec: str) -> list[str]:
    """The repository paths a `require` specifier may name: beside the file for a relative
    one, otherwise under the file's directory, each ancestor and the root, and their
    `lib/`, nearest first."""
    spec = spec.removesuffix(".rb")
    if not spec or spec.startswith("/"):
        return []
    if spec.startswith("."):
        rel = posixpath.normpath(posixpath.join(posixpath.dirname(from_path), spec))
        return [] if rel.startswith("..") else [f"{rel}.rb"]
    if ".." in spec.split("/"):
        return []
    out: dict[str, None] = {}
    for base in (*ancestor_dirs(from_path), ""):
        for root in (base, f"{base}/lib" if base else "lib"):
            out[f"{root}/{spec}.rb" if root else f"{spec}.rb"] = None
    return list(out)


def wanted_paths(from_path: str, specs: list[str]) -> list[str]:
    """Every repository path the requires may name, for one membership read."""
    out: dict[str, None] = {}
    for spec in specs:
        out.update(dict.fromkeys(_candidates(from_path, spec)))
    return list(out)


def resolve_imports(from_path: str, specs: list[str], present: set[str]) -> list[str]:
    """One indexed file per require: the nearest candidate `present` holds; a gem or the
    standard library resolves to nothing."""
    out: dict[str, None] = {}
    for spec in specs:
        hit = next((c for c in _candidates(from_path, spec) if c in present), None)
        if hit and hit != from_path:
            out[hit] = None
    return list(out)


def ruby_callee(call: Any, source: bytes) -> tuple[str, str]:
    """(method, receiver) of a call: `connection.execute(…)` → ("execute", "connection"),
    `ActiveRecord::Base.connection.select_all(…)` → ("select_all", "connection")."""
    method = call.child_by_field_name("method")
    receiver = call.child_by_field_name("receiver")
    name = node_text(method, source) if method is not None else ""
    # the last name of the receiver: `a.connection` and `A::Base.connection` are `connection`
    while receiver is not None and receiver.type in ("call", "scope_resolution"):
        receiver = receiver.child_by_field_name("method" if receiver.type == "call" else "name")
    return name, node_text(receiver, source) if receiver is not None else ""


def _string_value(bodies: dict[int, Any], node: Any, source: bytes) -> tuple[str, bool]:
    """A string literal's text: escapes decoded, each `#{…}` a placeholder (interpolated); a
    heredoc reads its body, dedented for `<<~`."""
    interpolated = False
    pieces: list[str] = []
    if node.type == "heredoc_beginning":
        body = bodies.get(node.start_byte)
        if body is None:
            return "", False
        parts = body.children
    else:
        parts = node.children
    for part in parts:
        if part.type in ("string_content", "heredoc_content"):
            pieces.append(node_text(part, source))
        elif part.type == "escape_sequence":
            raw = node_text(part, source)
            pieces.append(_ESCAPES.get(raw, raw))
        elif part.type == "interpolation":
            pieces.append(PLACEHOLDER)
            interpolated = True
    text = "".join(pieces)
    if node.type == "heredoc_beginning" and source.startswith(b"<<~", node.start_byte):
        text = textwrap.dedent(text)
    return text, interpolated


def _string_line(bodies: dict[int, Any], node: Any) -> int:
    """The line a string's text runs from: a heredoc's body follows the line before it,
    which for the second heredoc of a call is the end of the first."""
    body = bodies.get(node.start_byte) if node.type == "heredoc_beginning" else None
    return int((body if body is not None else node).start_point[0]) + 1


def _heredoc_bodies(root: Any) -> dict[int, Any]:
    """{start byte of a `<<~X` marker: its body node}. A body follows the statement that
    holds its marker, in the markers' order, so one walk pairs them."""
    pending: deque[Any] = deque()
    bodies: dict[int, Any] = {}
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "heredoc_beginning":
            pending.append(node)
        elif node.type == "heredoc_body":
            if pending:
                bodies[pending.popleft().start_byte] = node
            continue
        stack.extend(reversed(node.named_children))
    return bodies


RUBY_ISLANDS = IslandGrammar(
    lang=LANG_RUBY,
    call_node="call",
    string_nodes=_STRING_NODES,
    methods=RUBY_CLIENT_METHODS,
    callee=ruby_callee,
    string_value=functools.partial(_string_value, {}),
    string_line=functools.partial(_string_line, {}),
    format_methods=frozenset({"format", "sprintf"}),
    concat_node="binary",
    assign_nodes=(("assignment", "left", "right"),),
    aug_assign_node=("operator_assignment", "left", "operator", "right"),
    scope=dotted_scope,
)


def ruby_file_dialect(pf: ParsedFile) -> str:
    """What the file's requires say it talks to: pg → postgres, mysql2 → mysql, sqlite3 →
    sqlite, a ClickHouse gem → clickhouse; '' otherwise."""
    for spec in pf.includes:
        if spec.startswith("."):
            continue  # `require_relative`: a file of the repo, not a gem
        low = spec.lower()
        if "clickhouse" in low or "click_house" in low:
            return "clickhouse"
        if low == "pg" or "postgres" in low:
            return "postgres"
        if "mysql" in low or "trilogy" in low:
            return "mysql"
        if "sqlite" in low:
            return "sqlite"
    return ""


def ruby_sql_units(pf: ParsedFile) -> CodeSqlUnits:
    """The statements, symbols and facets of the SQL a Ruby file runs."""
    if pf.tree is None:
        return CodeSqlUnits()
    grammar = RUBY_ISLANDS
    if b"<<" in pf.source:
        bodies = _heredoc_bodies(pf.tree.root_node)
        if bodies:
            grammar = dataclasses.replace(
                grammar,
                string_value=functools.partial(_string_value, bodies),
                string_line=functools.partial(_string_line, bodies),
            )
    return code_sql_units(pf, grammar, ruby_file_dialect(pf))


def facets(pf: ParsedFile) -> list[Facet]:
    """The file's facet rows: the SQL it runs."""
    return list(ruby_sql_units(pf).facets)


__all__ = [
    "CHUNK_OPTIONS",
    "KIND_CLASS",
    "KIND_FUNCTION",
    "KIND_MODULE",
    "LANG_RUBY",
    "RUBY_CLIENT_METHODS",
    "RUBY_ISLANDS",
    "SITE_BARE",
    "SITE_CALL",
    "SITE_HERITAGE",
    "SITE_NEW",
    "SITE_RULES",
    "facets",
    "parse_ruby",
    "reference_sites",
    "resolve_imports",
    "ruby_callee",
    "ruby_file_dialect",
    "ruby_sql_units",
    "wanted_paths",
]
