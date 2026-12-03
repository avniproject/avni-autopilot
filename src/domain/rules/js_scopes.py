"""Lexical scopes of a rule's JavaScript, so a name resolves to the one
declaration it means: a function's own parameter, a `let` in its block, a
`var` hoisted to its function, or nothing (a global).

Used by the rule checker to give a variable a class only from what that one
declaration holds, never from the variable's name or from another handler
that reuses the name.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Marks a value that comes from the rule function's own first parameter
# (`({params, imports}) => …`); paths below it are keys, e.g. ("params", "entity").
RULE_ARGUMENT = object()

# The value of `x += …` or `x++`: a number or a string, never a record.
_NOT_A_RECORD = object()

_FUNCTIONS = frozenset({"FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression"})
_LOOPS = frozenset({"ForStatement", "ForInStatement", "ForOfStatement"})


@dataclass(eq=False)
class Binding:
    """One declaration of a name in one scope."""

    name: str
    kind: str  # "var", "let", "const", "param", "function", "class", "catch"
    # Where the value comes from: (expression or RULE_ARGUMENT, key path). The
    # path is () for `x = expr`, ("a", "b") for `{a: {b: x}} = expr`, and None
    # when the value cannot be told (parameter, array element, rest, default).
    sources: list[tuple[Any, tuple[str, ...] | None]] = field(default_factory=list)
    # Values given by a later plain assignment (`x = expr` → (expr, ())), or
    # (None, None) when the assignment does not show one (destructuring,
    # `for (x of …)`). Compound assignments (`+=`) and `++` give numbers or
    # strings and are not listed.
    assignments: list[tuple[Any, tuple[str, ...] | None]] = field(default_factory=list)
    # The declaring node of a function or class.
    node: Any = None
    reassigned: bool = False
    # A plain parameter (`e`, not destructured or defaulted): its function
    # and position, so a callback's parameter can be typed from the list the
    # callback is given.
    param_of: tuple[Any, int] | None = None
    # A `for (const e of list)` variable: the list it takes its values from.
    element_of: Any = None

    @property
    def single_source(self) -> tuple[Any, tuple[str, ...] | None] | None:
        """The one place the value comes from, or None when the name is
        reassigned, declared more than once or has no initialiser."""
        if self.reassigned or len(self.sources) != 1:
            return None
        return self.sources[0]


@dataclass(eq=False)
class Scope:
    parent: Scope | None
    is_function: bool
    bindings: dict[str, Binding] = field(default_factory=dict)

    def function_scope(self) -> Scope:
        scope = self
        while not scope.is_function and scope.parent is not None:
            scope = scope.parent
        return scope

    def lookup(self, name: str) -> Binding | None:
        scope: Scope | None = self
        while scope is not None:
            if name in scope.bindings:
                return scope.bindings[name]
            scope = scope.parent
        return None


class Scopes:
    """Scopes of a parsed script. `rule_function` is the rule's own function,
    whose first parameter is the rule argument (`{params, imports}`)."""

    def __init__(self, tree: Any, rule_function: Any) -> None:
        self._rule_function = rule_function
        self._scope_of: dict[int, Scope] = {}
        self._assignments: list[tuple[Any, Any, Scope]] = []
        self.root = Scope(parent=None, is_function=True)
        self._visit(tree, self.root)
        for target, value, scope in self._assignments:
            for name in _bound_names(target):
                binding = scope.lookup(name)
                if binding is None:
                    continue
                binding.reassigned = True
                if value is _NOT_A_RECORD:
                    continue
                plain = getattr(target, "type", None) == "Identifier" and value is not None
                binding.assignments.append((value, ()) if plain else (None, None))

    def binding_of(self, identifier: Any) -> Binding | None:
        """The declaration an Identifier in the script refers to, or None for
        a global or a node this script does not contain."""
        scope = self._scope_of.get(id(identifier))
        name = getattr(identifier, "name", None)
        if scope is None or not isinstance(name, str):
            return None
        return scope.lookup(name)

    # ── Building ─────────────────────────────────────────────────────────────

    def _visit(self, node: Any, scope: Scope) -> None:
        if isinstance(node, list):
            for child in node:
                self._visit(child, scope)
            return
        node_type = getattr(node, "type", None)
        if node_type is None:
            return
        self._scope_of[id(node)] = scope

        if node_type in _FUNCTIONS:
            self._visit_function(node, scope)
        elif node_type in ("ClassDeclaration", "ClassExpression"):
            name = getattr(getattr(node, "id", None), "name", None)
            if node_type == "ClassDeclaration" and name:
                self._declare(scope, name, "class", node=node)
                self._scope_of[id(node.id)] = scope
            elif name:
                # A named class expression's name is bound only inside the class.
                scope = Scope(parent=scope, is_function=False)
                self._declare(scope, name, "class", node=node)
                self._scope_of[id(node.id)] = scope
            self._visit_children(node, scope, skip=("id",))
        elif node_type == "VariableDeclaration":
            target = scope.function_scope() if node.kind == "var" else scope
            for declarator in node.declarations or []:
                self._scope_of[id(declarator)] = scope
                init = getattr(declarator, "init", None)
                self._declare_pattern(declarator.id, target, node.kind, init, (), scope)
                self._visit(init, scope)
        elif node_type == "BlockStatement":
            self._visit(node.body, Scope(parent=scope, is_function=False))
        elif node_type in _LOOPS or node_type == "SwitchStatement":
            if node_type in ("ForInStatement", "ForOfStatement") and node.left.type != "VariableDeclaration":
                self._assignments.append((node.left, None, scope))
            inner = Scope(parent=scope, is_function=False)
            self._visit_children(node, inner)
            if node_type == "ForOfStatement" and node.left.type == "VariableDeclaration":
                declarators = node.left.declarations or []
                target = getattr(declarators[0], "id", None) if len(declarators) == 1 else None
                if getattr(target, "type", None) == "Identifier":
                    binding = inner.lookup(target.name)
                    # Only the loop's own declaration: inside `catch (e)` a
                    # `for (var e of …)` finds the catch parameter first.
                    if binding is not None and binding.kind == node.left.kind and len(binding.sources) == 1:
                        binding.element_of = node.right
        elif node_type == "CatchClause":
            inner = Scope(parent=scope, is_function=False)
            param = getattr(node, "param", None)
            if param is not None:
                self._declare_pattern(param, inner, "catch", None, None, inner)
            self._visit(getattr(node, "body", None), inner)
        else:
            if node_type == "AssignmentExpression":
                value = node.right if node.operator == "=" else _NOT_A_RECORD
                self._assignments.append((node.left, value, scope))
            elif node_type == "UpdateExpression":
                self._assignments.append((node.argument, _NOT_A_RECORD, scope))
            self._visit_children(node, scope)

    def _visit_function(self, node: Any, scope: Scope) -> None:
        name = getattr(getattr(node, "id", None), "name", None)
        if node.type == "FunctionDeclaration" and name:
            # Block-scoped since ES2015: declared where it appears.
            self._declare(scope, name, "function", node=node)
            self._scope_of[id(node.id)] = scope
        inner = Scope(parent=scope, is_function=True)
        if node.type == "FunctionExpression" and name:
            self._declare(inner, name, "function", node=node)
            self._scope_of[id(node.id)] = inner
        for index, param in enumerate(getattr(node, "params", None) or []):
            if node is self._rule_function and index == 0:
                self._declare_pattern(param, inner, "param", RULE_ARGUMENT, (), inner)
            else:
                self._declare_pattern(param, inner, "param", None, None, inner)
                if getattr(param, "type", None) == "Identifier":
                    binding = inner.bindings.get(param.name)
                    if binding is not None and binding.kind == "param" and len(binding.sources) == 1:
                        binding.param_of = (node, index)
        body = getattr(node, "body", None)
        if getattr(body, "type", None) == "BlockStatement":
            self._scope_of[id(body)] = inner
            self._visit(body.body, inner)
        else:
            self._visit(body, inner)

    def _visit_children(self, node: Any, scope: Scope, skip: tuple[str, ...] = ()) -> None:
        for key, child in vars(node).items():
            if key == "type" or key in skip:
                continue
            if isinstance(child, list) or hasattr(child, "type"):
                self._visit(child, scope)

    def _declare(self, scope: Scope, name: str, kind: str, node: Any = None,
                 source: tuple[Any, tuple[str, ...] | None] | None = None) -> None:
        binding = scope.bindings.get(name)
        if binding is None:
            binding = scope.bindings[name] = Binding(name=name, kind=kind, node=node)
        elif binding.kind != kind:
            # `var x` and `function x` in one scope: the value is not one thing.
            binding.reassigned = True
        if source is not None:
            binding.sources.append(source)

    def _declare_pattern(
        self, pattern: Any, target: Scope, kind: str, value: Any,
        path: tuple[str, ...] | None, expression_scope: Scope,
    ) -> None:
        """Declare every name `pattern` binds in `target`, each with the key
        path it takes from `value`; default values are visited in
        `expression_scope`."""
        pattern_type = getattr(pattern, "type", None)
        if pattern_type is not None:
            self._scope_of[id(pattern)] = expression_scope
        if pattern_type == "Identifier":
            # A value of None (a parameter, `let x;`) has no known source.
            self._declare(target, pattern.name, kind, source=(value, path if value is not None else None))
        elif pattern_type == "ObjectPattern":
            for prop in pattern.properties or []:
                if getattr(prop, "type", None) == "RestElement":
                    self._declare_pattern(prop.argument, target, kind, value, None, expression_scope)
                    continue
                key = _key_name(prop)
                if getattr(prop, "computed", False):
                    self._visit(prop.key, expression_scope)
                child_path = path + (key,) if path is not None and key is not None else None
                self._declare_pattern(prop.value, target, kind, value, child_path, expression_scope)
        elif pattern_type == "ArrayPattern":
            for element in pattern.elements or []:
                if element is not None:
                    self._declare_pattern(element, target, kind, value, None, expression_scope)
        elif pattern_type == "AssignmentPattern":
            self._visit(pattern.right, expression_scope)
            self._declare_pattern(pattern.left, target, kind, value, None, expression_scope)
        elif pattern_type == "RestElement":
            self._declare_pattern(pattern.argument, target, kind, value, None, expression_scope)


def _key_name(prop: Any) -> str | None:
    if getattr(prop, "computed", False):
        return None
    key = getattr(prop, "key", None)
    if getattr(key, "type", None) == "Identifier":
        return key.name
    if getattr(key, "type", None) == "Literal" and isinstance(getattr(key, "value", None), str):
        return key.value
    return None


def _bound_names(target: Any) -> set[str]:
    """Names an assignment target writes: `x`, `{a, b}`, `[a, ...b]`."""
    target_type = getattr(target, "type", None)
    if target_type == "Identifier":
        return {target.name}
    if target_type == "ObjectPattern":
        names: set[str] = set()
        for prop in target.properties or []:
            names |= _bound_names(getattr(prop, "argument", None) if prop.type == "RestElement" else prop.value)
        return names
    if target_type == "ArrayPattern":
        return set().union(*(_bound_names(element) for element in target.elements or [] if element is not None))
    if target_type in ("AssignmentPattern",):
        return _bound_names(target.left)
    if target_type == "RestElement":
        return _bound_names(target.argument)
    return set()
