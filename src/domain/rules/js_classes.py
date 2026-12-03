"""Read the members of an ES class from JavaScript source.

Used by `avni-rules-kb sync` to catalog the avni-models (openchs-models) and
rules-config classes a rule can call. The source is parsed by Babel
(`js_reader/parse_modules.mjs`, run with Node), so every form JavaScript
allows — class fields, decorators, keyword-named methods, `export class` —
is read as JavaScript reads it, and this module only interprets the tree.

The reader fails safe: anything in a class body it does not understand, and
any way the class can gain members at runtime, marks the class `open`, so a
name missing from `members` is never taken as proof the member is missing.
"""

from __future__ import annotations

import functools
import json
import logging
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

GETTER = "getter"
SETTER = "setter"
METHOD = "method"
STATIC = "static"
STATIC_FIELD = "static_field"
FIELD = "field"
# A member whose source does not show whether it is a function (`x = helper`,
# a getter returning a function, conflicting assignments); never judged.
UNKNOWN = "unknown"

_READER_DIR = Path(__file__).resolve().with_name("js_reader")
_PARSE_SCRIPT = _READER_DIR / "parse_modules.mjs"
_PARSER_PACKAGE = _READER_DIR / "node_modules" / "@babel" / "parser" / "package.json"
_PARSE_TIMEOUT_SECONDS = 120

_FUNCTION_TYPES = frozenset({"FunctionExpression", "ArrowFunctionExpression"})
# Every node that starts a function scope.
_ALL_FUNCTION_TYPES = frozenset({
    "FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression", "ObjectMethod", "ClassMethod",
    "ClassPrivateMethod",
})
# Expressions whose value is never a function.
_DATA_TYPES = frozenset({
    "StringLiteral", "NumericLiteral", "BooleanLiteral", "NullLiteral", "BigIntLiteral", "RegExpLiteral",
    "TemplateLiteral", "ObjectExpression", "ArrayExpression", "NewExpression", "UnaryExpression",
    "BinaryExpression", "UpdateExpression",
})
# Nodes that give `this` a new meaning inside them.
_OWN_THIS_TYPES = frozenset({
    "FunctionExpression", "FunctionDeclaration", "ObjectMethod", "ClassMethod", "ClassPrivateMethod",
    "ClassDeclaration", "ClassExpression",
})
# What JavaScript, and so Babel's line numbers, counts as a line break.
_LINE_TERMINATORS = ("\n", "\r", "\u2028", "\u2029")
# Node keys that hold positions or comments, not child nodes.
_NON_CHILD_KEYS = frozenset({"loc", "leadingComments", "trailingComments", "innerComments", "extra"})
_PRIVATE_MEMBER_TYPES = frozenset({"ClassPrivateMethod", "ClassPrivateProperty"})
_RUNTIME_MEMBER_FUNCTIONS = frozenset({"assign", "defineProperty", "defineProperties"})


class JsReaderUnavailable(RuntimeError):
    """Node or the pinned Babel parser is not installed."""


@dataclass(frozen=True)
class ClassMember:
    name: str
    kind: str              # GETTER, SETTER, METHOD, STATIC, STATIC_FIELD, FIELD or UNKNOWN
    params: str            # parameter list, whitespace collapsed; "" when none
    line: int              # 0-based line of the declaration


@dataclass
class JsClass:
    name: str
    parent: str | None
    members: dict[str, ClassMember] = field(default_factory=dict)
    # Members (getters or methods) that return the instance itself, so a
    # chain on them stays on this class, e.g. RuleCondition's `when`.
    returns_self: set[str] = field(default_factory=set)
    # Methods that return an instance of another class, by its class name.
    returns_class: dict[str, str] = field(default_factory=dict)
    # Body text of each getter, method and static method, from its
    # declaration line to its closing brace.
    bodies: dict[str, str] = field(default_factory=dict)
    # True when the class can have members `members` does not list: it adds
    # them at runtime (`Object.assign(this, …)`, `this[key] = …`,
    # `X.prototype…`), its parent is computed (a mixin), or its body holds
    # something the reader does not understand.
    open: bool = False

    def is_property(self, name: str) -> bool:
        member = self.members.get(name)
        return member is not None and member.kind in (GETTER, SETTER, FIELD)


def ensure_js_reader() -> None:
    """Raise JsReaderUnavailable, naming the fix, when the parser cannot run."""
    if shutil.which("node") is None:
        raise JsReaderUnavailable("`node` is not on PATH; install Node.js 18 or later")
    if not _PARSER_PACKAGE.exists():
        raise JsReaderUnavailable(f"the Babel parser is not installed; run `npm ci --prefix {_READER_DIR}`")


def parse_class(js: str, class_name: str | None = None) -> JsClass | None:
    """The class named `class_name` in `js` (the first class when None), or
    None when there is no such class or the source does not parse."""
    module = _Module.parse(js)
    if module is None:
        return None
    for node in module.class_declarations():
        name = (node.get("id") or {}).get("name")
        if name and (class_name is None or name == class_name):
            return _ClassReader(module, node).read()
    return None


def default_export_class_name(js: str) -> str | None:
    """Name of the class a module exports as default, or None."""
    exports = module_exports(js)
    value = exports.values.get("default") if exports is not None else None
    return value if isinstance(value, str) else None


@dataclass(frozen=True)
class ReExport:
    """A name a module takes from another module: `export … from './m'`,
    or an `import` it then exports. `imported` is "default" for a default
    import or `export X from`, and "*" for a namespace (`import * as X`,
    `export * as X from`)."""

    exported: str
    imported: str
    module: str


@dataclass(frozen=True)
class Instance:
    """A value the module builds with `new <constructor>(…)`, where the
    constructor is a class or function the module declares."""

    constructor: str


ExportValue = str | ReExport | Instance | None


@dataclass(frozen=True)
class ModuleExports:
    """What each export of a module is, by export name ("default" for the
    default export): a class name, an `Instance`, a `ReExport` naming the
    module and name it comes from, or None for any other value. `kinds`
    tells, for an export the module declares itself, whether it is a
    function (METHOD), never a function (FIELD) or cannot be told (UNKNOWN).
    `star_sources` are the modules of `export * from`, whose named exports
    are this module's too. `commonjs` is True when the module also assigns
    `module.exports` or `exports.x`, which an ES export list does not show."""

    values: dict[str, ExportValue]
    kinds: dict[str, str]
    star_sources: tuple[str, ...]
    commonjs: bool


def module_exports(js: str) -> ModuleExports | None:
    """The exports of a module, or None when it does not parse."""
    module = _Module.parse(js)
    if module is None:
        return None
    declared = _top_level_declarations(module.program)
    imported = _imported_names(module.program)

    def local(name: str) -> tuple[ExportValue, str]:
        if name in imported:
            return imported[name], UNKNOWN
        return _declared_value(module, declared.get(name), declared)

    values: dict[str, ExportValue] = {}
    kinds: dict[str, str] = {}
    star_sources: list[str] = []
    for statement in module.program["body"]:
        source = (statement.get("source") or {}).get("value")
        if statement["type"] == "ExportAllDeclaration":
            exported = statement.get("exported")
            if exported is None:
                star_sources.append(source)
            else:
                values[_export_name(exported)] = ReExport(_export_name(exported), "*", source)
        elif statement["type"] == "ExportDefaultDeclaration":
            declaration = statement["declaration"]
            if declaration["type"] == "Identifier":
                values["default"], kinds["default"] = local(declaration["name"])
            else:
                values["default"], kinds["default"] = _declared_value(module, declaration, declared)
        elif statement["type"] == "ExportNamedDeclaration":
            declaration = statement.get("declaration")
            if declaration is not None:
                for name in _declared_names(declaration):
                    values[name], kinds[name] = local(name)
            for specifier in statement["specifiers"]:
                exported = _export_name(specifier["exported"])
                if source is None:
                    values[exported], kinds[exported] = local(specifier["local"]["name"])
                elif specifier["type"] == "ExportDefaultSpecifier":
                    values[exported] = ReExport(exported, "default", source)
                elif specifier["type"] == "ExportNamespaceSpecifier":
                    values[exported] = ReExport(exported, "*", source)
                else:
                    values[exported] = ReExport(exported, specifier["local"]["name"], source)
    commonjs = any(
        node["type"] == "AssignmentExpression" and node["left"]["type"] == "MemberExpression"
        and (
            (node["left"]["object"].get("name") == "module" and node["left"]["property"].get("name") == "exports")
            or node["left"]["object"].get("name") == "exports"
        )
        for node in _walk(module.program)
    )
    return ModuleExports(values=values, kinds=kinds, star_sources=tuple(star_sources), commonjs=commonjs)


def commonjs_object_exports(js: str) -> dict[str, ExportValue] | None:
    """The keys of the object literal(s) a module assigns to `module.exports`
    (`module.exports = {a, b}` or `module.exports = merge({a, b}, other)`),
    each with what the module binds it to; None when the module does not
    parse. Keys of a value that is not an object literal are not shown."""
    module = _Module.parse(js)
    if module is None:
        return None
    declared = _top_level_declarations(module.program)
    imported = _imported_names(module.program)
    found: dict[str, ExportValue] = {}
    for node in _walk(module.program):
        left = node.get("left") if node["type"] == "AssignmentExpression" else None
        if (
            left is None or left["type"] != "MemberExpression" or left["computed"]
            or left["object"].get("name") != "module" or left["property"].get("name") != "exports"
        ):
            continue
        right = node["right"]
        literals = [right] if right["type"] == "ObjectExpression" else [
            argument for argument in right.get("arguments", []) if argument["type"] == "ObjectExpression"
        ] if right["type"] == "CallExpression" else []
        for literal in literals:
            for prop in literal["properties"]:
                key = _key_name(prop) if prop["type"] == "ObjectProperty" else None
                value = prop.get("value")
                if key is None:
                    continue
                if value is not None and value["type"] == "Identifier":
                    name = value["name"]
                    found[key] = imported[name] if name in imported else _declared_value(
                        module, declared.get(name), declared,
                    )[0]
                else:
                    found[key] = None
    return found


def constructor_members(js: str, constructor: str) -> JsClass | None:
    """The members an instance built by `new <constructor>()` has: a class
    read as `parse_class` reads it, or a constructor function read from its
    `this.<name> = …` assignments. None when the module declares neither."""
    module = _Module.parse(js)
    if module is None:
        return None
    node = _top_level_declarations(module.program).get(constructor)
    if node is None:
        return None
    if node["type"] == "ClassDeclaration":
        return _ClassReader(module, node).read()
    if node["type"] != "FunctionDeclaration":
        return None
    js_class = JsClass(name=constructor, parent=None)
    assigned: dict[str, list[tuple[str, str, int]]] = {}
    for found in _walk(node["body"], stop=_OWN_THIS_TYPES):
        left = found.get("left") if found["type"] == "AssignmentExpression" else None
        if (
            left is None or found["operator"] != "=" or left["type"] != "MemberExpression" or left["computed"]
            or left["object"]["type"] != "ThisExpression" or left["property"]["type"] != "Identifier"
        ):
            continue
        kind, params = _value_kind(module, found["right"])
        assigned.setdefault(left["property"]["name"], []).append((kind, params, found["loc"]["start"]["line"] - 1))
    for name, values in assigned.items():
        kind, params, line = values[0]
        if len({value_kind for value_kind, _params, _line in values}) > 1:
            kind, params = UNKNOWN, ""
        js_class.members[name] = ClassMember(name, kind, params, line)
    js_class.open = _adds_members_at_runtime(node["body"]) or module.reaches_prototype_of(constructor)
    return js_class


def eval_scope_names(js: str) -> set[str] | None:
    """Names code run by a direct `eval(…)` in this module can see besides
    globals: the module's imports and top-level declarations, and the
    parameters and declarations of every function enclosing an `eval` call.
    None when the module does not parse."""
    module = _Module.parse(js)
    if module is None:
        return None
    names = set(_top_level_declarations(module.program))
    names.update(_imported_local_names(module.program))
    enclosing: list[dict] = []

    def visit(node: Any, functions: tuple[dict, ...]) -> None:
        if isinstance(node, list):
            for child in node:
                visit(child, functions)
            return
        if not isinstance(node, dict) or "type" not in node:
            return
        if (
            node["type"] == "CallExpression" and node["callee"]["type"] == "Identifier"
            and node["callee"]["name"] == "eval"
        ):
            enclosing.extend(functions)
        inner = functions + (node,) if node["type"] in _ALL_FUNCTION_TYPES else functions
        for key, child in node.items():
            if key not in _NON_CHILD_KEYS and isinstance(child, (dict, list)):
                visit(child, inner)

    visit(module.program, ())
    for function in {id(node): node for node in enclosing}.values():
        for param in function["params"]:
            names.update(_pattern_names(param))
        for node in _walk(function["body"], stop=_ALL_FUNCTION_TYPES):
            if node is function["body"]:
                continue
            if node["type"] == "VariableDeclarator":
                names.update(_pattern_names(node["id"]))
            elif node["type"] in ("FunctionDeclaration", "ClassDeclaration") and node.get("id"):
                names.add(node["id"]["name"])
            elif node["type"] == "CatchClause" and node.get("param"):
                names.update(_pattern_names(node["param"]))
    return names


def _export_name(node: dict) -> str:
    return node.get("name", node.get("value"))


def _top_level_declarations(program: dict) -> dict[str, dict]:
    """Name → declaring node (a function or class declaration, or a variable
    declarator) for each name the module declares at its top level."""
    declared: dict[str, dict] = {}
    for statement in program["body"]:
        declaration = statement.get("declaration") if statement["type"].startswith("Export") else statement
        if not isinstance(declaration, dict):
            continue
        if declaration.get("type") in ("FunctionDeclaration", "ClassDeclaration") and declaration.get("id"):
            declared[declaration["id"]["name"]] = declaration
        elif declaration.get("type") == "VariableDeclaration":
            for declarator in declaration["declarations"]:
                if declarator["id"]["type"] == "Identifier":
                    declared[declarator["id"]["name"]] = declarator
                else:
                    for name in _pattern_names(declarator["id"]):
                        declared[name] = {"type": "PatternBinding"}
    return declared


def _declared_value(
    module: _Module, node: dict | None, declared: dict[str, dict], followed: frozenset[int] = frozenset(),
) -> tuple[ExportValue, str]:
    """(value, kind) of a top-level declaration or a default-exported
    expression: a class name, an `Instance` of a local constructor, or None.
    `followed` holds the aliases already passed, so `a = b; b = a` ends."""
    if node is None or id(node) in followed:
        return None, UNKNOWN
    node_type = node["type"]
    if node_type in ("ClassDeclaration", "ClassExpression"):
        return ((node.get("id") or {}).get("name"), UNKNOWN)
    if node_type == "FunctionDeclaration":
        return None, METHOD
    value = node.get("init") if node_type == "VariableDeclarator" else (
        node if node_type not in ("PatternBinding",) else None
    )
    if value is None:
        return None, UNKNOWN
    if value["type"] == "NewExpression" and value["callee"]["type"] == "Identifier":
        constructor = declared.get(value["callee"]["name"])
        if constructor is not None and constructor["type"] in ("FunctionDeclaration", "ClassDeclaration"):
            return Instance(value["callee"]["name"]), FIELD
    if value["type"] == "Identifier" and value["name"] in declared:
        return _declared_value(module, declared[value["name"]], declared, followed | {id(node)})
    return None, _value_kind(module, value)[0]


def _imported_names(program: dict) -> dict[str, ReExport]:
    """Local name → where a relative `import` brings it from."""
    names: dict[str, ReExport] = {}
    for statement in program["body"]:
        if statement["type"] != "ImportDeclaration" or not statement["source"]["value"].startswith("."):
            continue
        for specifier in statement["specifiers"]:
            local = specifier["local"]["name"]
            if specifier["type"] == "ImportDefaultSpecifier":
                names[local] = ReExport(local, "default", statement["source"]["value"])
            elif specifier["type"] == "ImportNamespaceSpecifier":
                names[local] = ReExport(local, "*", statement["source"]["value"])
            else:
                names[local] = ReExport(local, _export_name(specifier["imported"]), statement["source"]["value"])
    return names


def _imported_local_names(program: dict) -> set[str]:
    """Every local name any `import` declares, packages included."""
    return {
        specifier["local"]["name"]
        for statement in program["body"] if statement["type"] == "ImportDeclaration"
        for specifier in statement["specifiers"]
    }


def _declared_names(declaration: dict) -> list[str]:
    if declaration["type"] in ("FunctionDeclaration", "ClassDeclaration"):
        return [declaration["id"]["name"]]
    if declaration["type"] == "VariableDeclaration":
        return [name for declarator in declaration["declarations"] for name in _pattern_names(declarator["id"])]
    return []


def _pattern_names(pattern: dict | None) -> list[str]:
    """Names a binding pattern declares (`a`, `{a, b: c}`, `[d, ...e]`, `f = 1`)."""
    if pattern is None:
        return []
    pattern_type = pattern["type"]
    if pattern_type == "Identifier":
        return [pattern["name"]]
    if pattern_type == "ObjectPattern":
        return [
            name for prop in pattern["properties"]
            for name in _pattern_names(prop["argument"] if prop["type"] == "RestElement" else prop["value"])
        ]
    if pattern_type == "ArrayPattern":
        return [name for element in pattern["elements"] for name in _pattern_names(element)]
    if pattern_type == "AssignmentPattern":
        return _pattern_names(pattern["left"])
    if pattern_type == "RestElement":
        return _pattern_names(pattern["argument"])
    return []


def import_path(js: str, imported_name: str) -> str | None:
    """Relative module path a name is imported from (`import X from "./X"`), or None."""
    module = _Module.parse(js)
    if module is None:
        return None
    for statement in module.program["body"]:
        if statement["type"] != "ImportDeclaration" or not statement["source"]["value"].startswith("."):
            continue
        if any(specifier["local"]["name"] == imported_name for specifier in statement["specifiers"]):
            return statement["source"]["value"]
    return None


# ── Parsing ───────────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=512)
def _parse_program(js: str) -> dict | None:
    ensure_js_reader()
    try:
        completed = subprocess.run(
            ["node", str(_PARSE_SCRIPT)],
            input=json.dumps({"sources": {"module": js}}),
            capture_output=True, text=True, timeout=_PARSE_TIMEOUT_SECONDS, check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        stderr = getattr(exc, "stderr", "") or ""
        raise JsReaderUnavailable(f"the JavaScript parser failed to run: {exc} {stderr.strip()}") from exc
    result = json.loads(completed.stdout)["module"]
    if "error" in result:
        log.warning(f"could not parse class source: {result['error']}")
        return None
    return result["ast"]


class _Module:
    """A parsed module and its source text, with Babel's UTF-16 offsets
    mapped to Python string indices."""

    def __init__(self, js: str, program: dict) -> None:
        self.js = js
        self.program = program
        self._index: list[int] | None = None
        if any(ord(char) > 0xFFFF for char in js):
            self._index = []
            for position, char in enumerate(js):
                self._index.extend([position] * (2 if ord(char) > 0xFFFF else 1))
            self._index.append(len(js))

    @classmethod
    def parse(cls, js: str) -> _Module | None:
        program = _parse_program(js)
        return cls(js, program) if program is not None else None

    def text(self, start: int, end: int) -> str:
        start, end = self._position(start), self._position(end)
        return self.js[start:end]

    def line_text(self, start: int, end: int) -> str:
        """`text(start, end)` widened back to the start of `start`'s line."""
        start, end = self._position(start), self._position(end)
        line_start = max(self.js.rfind(terminator, 0, start) for terminator in _LINE_TERMINATORS) + 1
        return self.js[line_start:end]

    def _position(self, babel_offset: int) -> int:
        return self._index[babel_offset] if self._index is not None else babel_offset

    def class_declarations(self) -> Iterator[dict]:
        """Every class declaration in the module, in source order."""
        yield from (node for node in _walk(self.program) if node["type"] == "ClassDeclaration")

    def top_level_classes(self) -> Iterator[dict]:
        for statement in self.program["body"]:
            declaration = statement.get("declaration") if statement["type"].startswith("Export") else statement
            if declaration and declaration.get("type") == "ClassDeclaration":
                yield declaration

    def reaches_prototype_of(self, class_name: str) -> bool:
        """Whether the module reaches `<class_name>.prototype`, where members
        can be added outside the class body."""
        return any(
            node["type"] == "MemberExpression" and not node["computed"]
            and node["object"].get("type") == "Identifier" and node["object"]["name"] == class_name
            and node["property"].get("name") == "prototype"
            for node in _walk(self.program)
        )


def _walk(node: Any, stop: frozenset[str] = frozenset()) -> Iterator[dict]:
    """`node` and every node below it, not descending into nodes whose type
    is in `stop` (those are yielded themselves)."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, list):
            stack.extend(reversed(current))
            continue
        if not isinstance(current, dict) or "type" not in current:
            continue
        yield current
        if current is not node and current["type"] in stop:
            continue
        for key, child in reversed(list(current.items())):
            if key not in _NON_CHILD_KEYS and isinstance(child, (dict, list)):
                stack.append(child)


# ── Class reading ─────────────────────────────────────────────────────────────


class _ClassReader:
    def __init__(self, module: _Module, node: dict) -> None:
        self._module = module
        self._node = node
        self._class = JsClass(name=node["id"]["name"], parent=None)

    def read(self) -> JsClass:
        js_class = self._class
        self._read_parent()
        declarations: list[ClassMember] = []
        member_nodes: dict[int, dict] = {}
        for element in self._node["body"]["body"]:
            member = self._declaration(element)
            if member is not None:
                declarations.append(member)
                member_nodes[id(member)] = element
        class_fields = {
            id(member) for member in declarations
            if member_nodes[id(member)]["type"] == "ClassProperty" and member.kind not in (STATIC, STATIC_FIELD)
        }
        js_class.members.update(_effective_members(declarations, class_fields))
        js_class.open = js_class.open or self._adds_members_at_runtime() or self._module.reaches_prototype_of(
            js_class.name,
        )
        self._add_this_assignments()

        returns: dict[str, list[dict | None]] = {}
        # The declaration each name's returns were read from: the effective
        # member's own, not a setter or an overridden one of the same name.
        returning_elements: dict[str, dict] = {}
        for member in declarations:
            element = member_nodes[id(member)]
            if member.kind not in (GETTER, METHOD, STATIC):
                continue
            if member.kind != STATIC and js_class.members.get(member.name) is not member:
                continue
            js_class.bodies.setdefault(member.name, self._body_text(element))
            if member.kind == STATIC or member.name in returns:
                continue
            returning_elements[member.name] = element
            function = _function_of(element)
            body = (function or {}).get("body")
            if body is None or body["type"] != "BlockStatement":
                returns[member.name] = []
                continue
            returns[member.name] = [
                statement.get("argument") for statement in _walk(body, stop=_FUNCTION_TYPES | _OWN_THIS_TYPES)
                if statement["type"] == "ReturnStatement"
            ]
        self._resolve_returns(returns, returning_elements)
        for name, expressions in returns.items():
            member = js_class.members.get(name)
            if member is not None and member.kind == GETTER and any(
                expression is not None and self._value_kind(expression)[0] == METHOD for expression in expressions
            ):
                js_class.members[name] = ClassMember(name, UNKNOWN, "", member.line)
        return js_class

    def _read_parent(self) -> None:
        parent = self._node.get("superClass")
        if parent is None:
            return
        if parent["type"] == "Identifier":
            self._class.parent = parent["name"]
        elif parent["type"] == "MemberExpression" and not parent["computed"]:
            self._class.parent = parent["property"]["name"]
        else:
            # `extends Mixin(Base)` and other computed parents.
            self._class.open = True

    def _declaration(self, element: dict) -> ClassMember | None:
        element_type = element["type"]
        if element_type in _PRIVATE_MEMBER_TYPES or element_type == "StaticBlock":
            return None
        if element_type not in ("ClassMethod", "ClassProperty", "ClassAccessorProperty"):
            self._unread(element, f"a class body element of type {element_type}")
            return None
        name = _key_name(element)
        if name is None:
            if not _is_symbol_key(element):
                self._unread(element, "a member with a computed name")
            return None
        line = self._declaration_line(element)
        static = bool(element.get("static"))
        if element_type == "ClassMethod":
            kind = element["kind"]
            if kind == "constructor":
                return None
            if kind in ("get", "set"):
                return ClassMember(name, STATIC_FIELD if static else (GETTER if kind == "get" else SETTER), "", line)
            return ClassMember(name, STATIC if static else METHOD, self._params(element["params"]), line)
        if element_type == "ClassAccessorProperty":
            return ClassMember(name, STATIC_FIELD if static else GETTER, "", line)
        value = element.get("value")
        if value is None:
            return ClassMember(name, STATIC_FIELD if static else UNKNOWN, "", line)
        kind, params = self._value_kind(value)
        if static:
            return ClassMember(name, STATIC if kind == METHOD else STATIC_FIELD, params, line)
        return ClassMember(name, kind, params, line)

    def _unread(self, element: dict, what: str) -> None:
        log.info(f"{self._class.name}: {what} at line {element['loc']['start']['line']} is not read; "
                 f"the class is recorded as open")
        self._class.open = True

    def _value_kind(self, value: dict) -> tuple[str, str]:
        return _value_kind(self._module, value)

    def _params(self, params: list[dict]) -> str:
        return _params_text(self._module, params)

    def _declaration_line(self, element: dict) -> int:
        """0-based line the member is declared on, past any decorators."""
        return self._declaration_start(element)["line"] - 1

    @staticmethod
    def _declaration_start(element: dict) -> dict:
        """Babel position (`line`, `index`) of the member's declaration, past
        any decorators."""
        return (element["key"] if element.get("decorators") else element)["loc"]["start"]

    def _body_text(self, element: dict) -> str:
        """Source of the member from the start of its declaration's line to
        its end, sliced by Babel's offsets so line breaks are counted as
        JavaScript counts them."""
        return self._module.line_text(self._declaration_start(element)["index"], element["end"]).rstrip()

    def _adds_members_at_runtime(self) -> bool:
        return _adds_members_at_runtime(self._node["body"])

    def _add_this_assignments(self) -> None:
        """Record `this.<name> = ...` in the class's own instance members (and
        arrows inside them, which share `this`) by what the value shows; a
        name assigned values of different kinds is UNKNOWN. An instance member
        replaces a static of the same name. In a static member `this` is the
        class, so its assignments are not members."""
        js_class = self._class
        assigned: dict[str, list[tuple[str, str, int]]] = {}
        for element in self._node["body"]["body"]:
            if element.get("static") or element["type"] not in ("ClassMethod", "ClassProperty"):
                continue
            scope = element["body"] if element["type"] == "ClassMethod" else element.get("value")
            if scope is None:
                continue
            for node in _walk(scope, stop=_OWN_THIS_TYPES):
                left = node.get("left") if node["type"] == "AssignmentExpression" else None
                if (
                    left is None or node["operator"] != "=" or left["type"] != "MemberExpression"
                    or left["computed"] or left["object"]["type"] != "ThisExpression"
                    or left["property"]["type"] != "Identifier"
                ):
                    continue
                name = left["property"]["name"]
                known = js_class.members.get(name)
                if known is not None and known.kind not in (STATIC, STATIC_FIELD):
                    continue
                kind, params = self._value_kind(node["right"])
                assigned.setdefault(name, []).append((kind, params, node["loc"]["start"]["line"] - 1))
        for name, values in assigned.items():
            kind, params, line = values[0]
            if len({value_kind for value_kind, _params, _line in values}) > 1:
                kind, params = UNKNOWN, ""
            js_class.members[name] = ClassMember(name, kind, params, line)

    def _resolve_returns(self, returns: dict[str, list[dict | None]], elements: dict[str, dict]) -> None:
        """Fill `returns_self` (to a fixed point) and `returns_class`."""
        js_class = self._class
        changed = True
        while changed:
            changed = False
            for name, expressions in returns.items():
                if name in js_class.returns_self or not expressions:
                    continue
                if all(_returns_self(expression, js_class.returns_self) for expression in expressions):
                    js_class.returns_self.add(name)
                    changed = True

        for name, expressions in returns.items():
            if name in js_class.returns_self or len(expressions) != 1 or expressions[0] is None:
                continue
            created = self._class_created_by(expressions[0], elements[name])
            if created is not None:
                js_class.returns_class[name] = created

    def _class_created_by(self, expression: dict, element: dict) -> str | None:
        """Class of the object a return expression hands back, when the source
        shows it built with `new`: directly, through a local, a field or an
        object key."""
        if expression["type"] == "NewExpression":
            return _new_class(expression)
        if (
            expression["type"] == "MemberExpression" and not expression["computed"]
            and expression["property"]["type"] == "Identifier"
        ):
            key = expression["property"]["name"]
            if expression["object"]["type"] == "ThisExpression":
                return _first_created(self._node["body"], lambda node: (
                    node["type"] == "AssignmentExpression" and node["operator"] == "="
                    and node["left"]["type"] == "MemberExpression" and not node["left"]["computed"]
                    and node["left"]["object"]["type"] == "ThisExpression"
                    and node["left"]["property"].get("name") == key
                ), "right")
            if expression["object"]["type"] == "Identifier":
                return _first_created(element, lambda node: (
                    node["type"] in ("ObjectProperty", "Property") and not node["computed"]
                    and _key_name(node) == key
                ), "value")
            return None
        if expression["type"] == "Identifier":
            local = expression["name"]
            return _first_created(element, lambda node: (
                node["type"] == "VariableDeclarator" and node["id"]["type"] == "Identifier"
                and node["id"]["name"] == local
            ), "init")
        return None


def _value_kind(module: _Module, value: dict) -> tuple[str, str]:
    """(METHOD, parameters) for a function value — `function (a)`, `(a) =>`,
    `….bind(…)`; (FIELD, "") for a value that is never a function — a
    literal, object, array, `new …` or operator result; (UNKNOWN, "")
    otherwise."""
    value_type = value["type"]
    if value_type in _FUNCTION_TYPES:
        return METHOD, _params_text(module, value["params"])
    if value_type == "CallExpression":
        callee = value["callee"]
        if callee["type"] == "MemberExpression" and not callee["computed"] and callee["property"].get("name") == "bind":
            return METHOD, ""
    if value_type in _DATA_TYPES:
        return FIELD, ""
    return UNKNOWN, ""


def _params_text(module: _Module, params: list[dict]) -> str:
    if not params:
        return ""
    return " ".join(module.text(params[0]["start"], params[-1]["end"]).split())


def _adds_members_at_runtime(scope: dict) -> bool:
    """Whether code under `scope` adds members by a name the source cannot
    show: `this[key] = …` or `Object.assign/defineProperty(this, …)`."""
    for node in _walk(scope):
        if (
            node["type"] == "AssignmentExpression" and node["left"]["type"] == "MemberExpression"
            and node["left"]["computed"] and node["left"]["object"]["type"] == "ThisExpression"
        ):
            return True
        if node["type"] == "CallExpression":
            callee = node["callee"]
            arguments = node["arguments"]
            if (
                callee["type"] == "MemberExpression" and not callee["computed"]
                and callee["object"].get("name") == "Object"
                and callee["property"].get("name") in _RUNTIME_MEMBER_FUNCTIONS
                and arguments and arguments[0]["type"] == "ThisExpression"
            ):
                return True
    return False


def _function_of(element: dict) -> dict | None:
    if element["type"] == "ClassMethod":
        return element
    value = element.get("value")
    return value if value is not None and value["type"] in _FUNCTION_TYPES else None


def _key_name(element: dict) -> str | None:
    if element.get("computed"):
        return None
    key = element["key"]
    if key["type"] == "Identifier":
        return key["name"]
    if key["type"] == "StringLiteral":
        return key["value"]
    if key["type"] == "NumericLiteral":
        return str(key["value"])
    return None


def _is_symbol_key(element: dict) -> bool:
    """A `[Symbol.iterator]()`-style key, which no `.name` access reaches."""
    key = element["key"]
    return (
        bool(element.get("computed")) and key["type"] == "MemberExpression" and not key["computed"]
        and key["object"].get("name") == "Symbol"
    )


def _returns_self(expression: dict | None, self_returning: set[str]) -> bool:
    if expression is None:
        return False
    if expression["type"] == "ThisExpression":
        return True
    target = expression["callee"] if expression["type"] == "CallExpression" else expression
    return (
        target["type"] == "MemberExpression" and not target["computed"]
        and target["object"]["type"] == "ThisExpression"
        and target["property"].get("name") in self_returning
    )


def _new_class(expression: dict | None) -> str | None:
    if expression is not None and expression["type"] == "NewExpression" and expression["callee"]["type"] == "Identifier":
        return expression["callee"]["name"]
    return None


def _first_created(scope: dict, matches: Any, value_key: str) -> str | None:
    """Class built with `new` in the first node under `scope` that `matches`
    and whose `value_key` is a `new K(…)`."""
    for node in _walk(scope):
        if matches(node):
            created = _new_class(node.get(value_key))
            if created is not None:
                return created
    return None


def _effective_members(declarations: list[ClassMember], class_fields: set[int]) -> dict[str, ClassMember]:
    """What each name means on an instance, by JavaScript's rules: a later
    prototype member (getter, setter, method) replaces an earlier one, except
    that a getter and a setter of one name make one property (kept as the
    getter); a class field (`id(member)` in `class_fields`) is an own property
    and shadows the prototype; a static lives on the class and is recorded
    only for a name the instance does not have."""
    prototype: dict[str, ClassMember] = {}
    fields: dict[str, ClassMember] = {}
    statics: dict[str, ClassMember] = {}
    for member in declarations:
        if member.kind in (STATIC, STATIC_FIELD):
            statics.setdefault(member.name, member)
        elif id(member) in class_fields:
            fields[member.name] = member
        else:
            known = prototype.get(member.name)
            if known is not None and {known.kind, member.kind} == {GETTER, SETTER}:
                member = known if known.kind == GETTER else member
            prototype[member.name] = member
    return {**statics, **prototype, **fields}
