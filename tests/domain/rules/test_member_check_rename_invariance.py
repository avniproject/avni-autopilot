"""The member-call check must judge a value by where it comes from, never by
the name of the variable holding it.

Every local name in each rule is renamed to names the checker could be tempted
to read as a record (`individual`, `encounter`, `RuleCondition`, ...) and the
member warnings must come out the same. This covers the whole class of
"blocked because of a name" defects at once, on the curated examples and on
rules written to trip the checker.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import esprima
import pytest
import yaml

from domain.rules.js_scopes import Binding, Scopes
from domain.rules.rule_spec import RuleKind, RuleResult, RuleSpec
from domain.rules.validator import check

_EXAMPLES = Path(__file__).resolve().parents[3] / "resources" / "rules" / "examples"
_FORM_TYPE_FOR_ENTITY_PARAM = {
    "individual": "IndividualProfile",
    "encounter": "Encounter",
    "programEncounter": "ProgramEncounter",
    "programEnrolment": "ProgramEnrolment",
    "programExit": "ProgramExit",
}
_MEMBER_LABELS = ("property called as a function", "no such method", "possible property call")
# Names of records, record parts and rules-config classes.
RECORD_LIKE_NAMES = (
    "individual", "encounter", "programEncounter", "programEnrolment", "enrolment", "subject",
    "concept", "observation", "entity", "RuleCondition", "VisitScheduleBuilder", "FormElementStatusBuilder",
)


def rename_bindings(js: str, rotation: int = 0) -> tuple[str, dict[str, str]]:
    """`js` with every name it declares renamed to a record-like name it does
    not already use, and the map from each new name back to the old one.
    `rotation` shifts which binding gets which name."""
    tree = esprima.parseScript(js, range=True)
    scopes = Scopes(tree, None)
    fresh = [name for name in RECORD_LIKE_NAMES if not re.search(rf"\b{name}\b", js)]
    fresh = fresh[rotation % len(fresh):] + fresh[:rotation % len(fresh)] if fresh else []
    new_name_of: dict[int, str] = {}
    edits: dict[tuple[int, int], str] = {}

    def rename(identifier: Any, binding: Binding | None, shorthand_key: str | None) -> None:
        if binding is None:
            return
        if id(binding) not in new_name_of:
            index = len(new_name_of)
            new_name_of[id(binding)] = fresh[index] if index < len(fresh) else f"{fresh[index % len(fresh)]}{index}"
        new_name = new_name_of[id(binding)]
        edits[tuple(identifier.range)] = f"{shorthand_key}: {new_name}" if shorthand_key else new_name

    def walk(node: Any, shorthand_key: str | None = None) -> None:
        if isinstance(node, list):
            for child in node:
                walk(child)
            return
        node_type = getattr(node, "type", None)
        if node_type is None:
            return
        if node_type == "Identifier":
            rename(node, scopes.binding_of(node), shorthand_key)
            return
        for key, child in vars(node).items():
            if key in ("type", "range"):
                continue
            if key == "property" and node_type == "MemberExpression" and not node.computed:
                continue
            if key == "key" and node_type in ("Property", "MethodDefinition") and not node.computed:
                continue
            if key == "label":
                continue
            if key == "value" and node_type == "Property" and getattr(node, "shorthand", False):
                target = child.left if getattr(child, "type", None) == "AssignmentPattern" else child
                rename(target, scopes.binding_of(target), node.key.name)
                if target is not child:
                    walk(child.right)
                continue
            walk(child)

    walk(tree.body)
    renamed = js
    for (start, end), text in sorted(edits.items(), reverse=True):
        renamed = renamed[:start] + text + renamed[end:]
    old_name_of = {}
    for (start, end), text in edits.items():
        old_name_of[text.split(": ")[-1]] = js[start:end]
    return renamed, old_name_of


def member_warnings(js: str, spec: RuleSpec) -> list[str]:
    _, warnings = check(RuleResult(rule_kind=spec.rule_kind, js=js, confidence="high"), spec)
    return sorted(w for w in warnings if w.startswith(_MEMBER_LABELS))


def assert_rename_invariant(js: str, spec: RuleSpec) -> None:
    before = member_warnings(js, spec)
    for rotation in range(len(RECORD_LIKE_NAMES)):
        renamed, old_name_of = rename_bindings(js, rotation)
        esprima.parseScript(renamed)
        after = member_warnings(renamed, spec)
        for new_name, old_name in old_name_of.items():
            after = [re.sub(rf"\b{re.escape(new_name)}\b", old_name, w) for w in after]
        assert sorted(after) == before, f"renamed rule:\n{renamed}"


def _rule(body: str) -> str:
    return f'"use strict";\n({{params, imports}}) => {{\n  {body}\n  return [];\n}};\n'


def _examples() -> list[Path]:
    return sorted(_EXAMPLES.glob("*/*.md"))


@pytest.mark.parametrize("example", _examples(), ids=lambda path: f"{path.parent.name}/{path.stem}")
def test_renaming_the_names_in_a_curated_example_changes_no_member_warning(example: Path) -> None:
    _, front_matter, body = example.read_text(encoding="utf-8").split("---", 2)
    meta = yaml.safe_load(front_matter)
    js = re.search(r"```js\n(.*?)```", body, re.DOTALL).group(1)
    spec = RuleSpec(
        rule_kind=RuleKind(meta["rule_kind"]),
        intent=str(meta.get("intent", "")),
        form_name="Example",
        form_type=_FORM_TYPE_FOR_ENTITY_PARAM.get(meta.get("entity_param"), "Unknown"),
    )

    assert_rename_invariant(js, spec)


@pytest.mark.parametrize(
    "body",
    [
        # Blocked: the value is certainly a record or builder.
        "const visit = params.entity;\n  visit.encounterDateTime();",
        "const { entity } = params;\n  entity.encounterDateTime();",
        "const e = params.entity;\n  const v = e;\n  v.individual.dateOfBirth();",
        "const { individual: person } = params.entity;\n  person.dateOfBirth();",
        "const e = params.entity;\n  [1].map(() => e.encounterDateTime());",
        "const { RuleCondition: Cond } = imports.rulesConfig;\n  new Cond({encounter: params.entity}).when();",
        "const rc = imports.rulesConfig;\n  new rc.RuleCondition({encounter: params.entity}).when();",
        "const e = params.entity;\n  e.containsAnswerConditionName('x');",
        "function visitDate(e) { return e.encounterDateTime; }\n  params.entity.encounterDateTime();",
        # Not blocked: the value is not certainly a record.
        "[1, 2].map(x => x.toFixed(1));",
        "[1, 2].map(function (p) { return p.toFixed(1); });",
        "const f = (x) => x.toFixed(1); f(2);",
        "const e = params.entity;\n  { const e = 5; e.toFixed(1); }",
        "const e = params.entity;\n  for (const e of [1, 2]) { e.toFixed(1); }",
        "const e = params.entity;\n  try { e.cancelDateTime; } catch (e) { e.toFixed(1); }",
        "let e = params.entity;\n  e = [1];\n  e.forEach((x) => x);",
        "var e = params.entity;\n  var e = [1];\n  e.forEach((x) => x);",
        "const rows = params.db.objects('Individual').filtered('voided = false');\n  rows.forEach((x) => x);",
        "const obj = { getId: () => 1 };\n  obj.getId();",
        "const { motherCalculations: calc } = imports;\n  calc.dateOfBirth(params.entity);",
        "const inner = (p) => p.entity.encounterDateTime(); inner({entity: {encounterDateTime: () => 1}});",
        "class Local { when() { return 1; } }\n  new Local().when();",
        "const named = function self(n) { return n ? self(n - 1) : 0; };\n  named(2).toFixed(1);",
        # Soft only: an untyped receiver with a record property name.
        "const x = params.db.objects('Individual')[0];\n  x.dateOfBirth();",
    ],
)
def test_renaming_the_names_in_a_rule_changes_no_member_warning(body: str) -> None:
    spec = RuleSpec(
        rule_kind=RuleKind.VISIT_SCHEDULE, intent="schedule", form_name="Visit", form_type="Encounter",
        available_concepts=[], available_encounter_types=[], concept_answers={},
    )

    assert_rename_invariant(_rule(body), spec)


def test_the_renaming_reaches_every_declared_name() -> None:
    js = _rule("const { entity: e } = params;\n  function f(a) { return a; }\n  const g = function h(b) { return h; };\n"
               "  class K {}\n  try { f(e); } catch (err) { g(err); }\n  const { y = 1 } = {};\n  new K(y);")

    renamed, old_name_of = rename_bindings(js)

    assert sorted(old_name_of.values()) == ["K", "a", "b", "e", "err", "f", "g", "h", "imports", "params", "y"]
    assert all(f"{key}: " in renamed for key in ("params", "imports", "entity", "y"))
    esprima.parseScript(renamed)
