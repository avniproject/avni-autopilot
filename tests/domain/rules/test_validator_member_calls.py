"""Unit tests for the member-call hard check in ``validator.check``.

A rule that calls a property as a function (``encounter.encounterDateTime()``,
``.when()``) or calls a method its receiver does not have
(``containsAnswerConditionName``) throws a TypeError when it runs, so
``check`` must reject it and name the member. The member list comes from
``resources/rules/class_members.json`` (``avni-rules-kb sync``).

Usage:
    PYTHONPATH=src pytest tests/domain/rules/test_validator_member_calls.py
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import esprima
import pytest
import yaml

from domain.rules import validator
from domain.rules.orchestrator import GenerationOutcome, PendingFormRule, apply_results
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


def _spec(form_type: str, rule_kind: RuleKind = RuleKind.VISIT_SCHEDULE) -> RuleSpec:
    return RuleSpec(
        rule_kind=rule_kind,
        intent="schedule the next visit 7 days after this visit",
        form_name="General Visit",
        form_type=form_type,
        available_concepts=["Referral"],
        available_encounter_types=["Follow up"],
        concept_answers={"Referral": ["Yes", "No"]},
    )


def _result(js: str, rule_kind: RuleKind = RuleKind.VISIT_SCHEDULE) -> RuleResult:
    return RuleResult(rule_kind=rule_kind, js=js, confidence="high")


def _visit_schedule(entity: str, date_read: str) -> str:
    return f"""\
"use strict";
({{params, imports}}) => {{
  const {entity} = params.entity;
  const scheduleBuilder = new imports.rulesConfig.VisitScheduleBuilder({{{entity}}});
  const visitDate = {date_read};
  scheduleBuilder.add({{
    name: "Follow up",
    encounterType: "Follow up",
    earliestDate: imports.moment(visitDate).add(7, "days").toDate(),
    maxDate: imports.moment(visitDate).add(14, "days").toDate(),
  }});
  return scheduleBuilder.getAll();
}};
"""


def _field_rule(condition: str) -> str:
    return f"""\
"use strict";
({{params, imports}}) => {{
  const encounter = params.entity;
  const formElement = params.formElement;
  const statusBuilder = new imports.rulesConfig.FormElementStatusBuilder({{encounter, formElement}});
  {condition};
  return statusBuilder.build();
}};
"""


def _member_warnings(warnings: list[str]) -> list[str]:
    return [w for w in warnings if w.startswith(("property called as a function", "no such method"))]


def _possible_warnings(warnings: list[str]) -> list[str]:
    return [w for w in warnings if w.startswith("possible property call")]


# ── Properties called as functions ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("form_type", "entity", "date_read", "property_name", "owner"),
    [
        ("Encounter", "encounter", "encounter.encounterDateTime()", "encounterDateTime", "Encounter"),
        ("ProgramEncounter", "programEncounter", "programEncounter.encounterDateTime()", "encounterDateTime", "ProgramEncounter"),
        ("ProgramEncounter", "programEncounter", "programEncounter.programEnrolment.enrolmentDateTime()", "enrolmentDateTime", "ProgramEnrolment"),
        ("ProgramEnrolment", "programEnrolment", "programEnrolment.individual.dateOfBirth()", "dateOfBirth", "Individual"),
    ],
)
def test_a_record_property_called_as_a_function_is_rejected_naming_it(
    form_type: str, entity: str, date_read: str, property_name: str, owner: str,
) -> None:
    ok, warnings = check(_result(_visit_schedule(entity, date_read)), _spec(form_type))

    assert not ok
    assert _member_warnings(warnings) == [
        (f"property called as a function: {property_name!r} is a property of {owner}, not a function, "
        f"so calling it throws when the rule runs; read it as `.{property_name}` without ()")
    ]


@pytest.mark.parametrize(
    ("form_type", "entity", "date_read"),
    [
        ("Encounter", "encounter", "encounter.encounterDateTime"),
        ("ProgramEncounter", "programEncounter", "programEncounter.programEnrolment.enrolmentDateTime"),
        ("IndividualProfile", "individual", "individual.registrationDate"),
    ],
)
def test_a_record_property_read_as_a_property_passes(form_type: str, entity: str, date_read: str) -> None:
    ok, warnings = check(_result(_visit_schedule(entity, date_read)), _spec(form_type))

    assert ok, warnings


def test_a_real_method_keeps_its_call() -> None:
    js = _visit_schedule("individual", "individual.getAgeInYears() > 5 ? individual.registrationDate : imports.moment().toDate()")

    ok, warnings = check(_result(js), _spec("IndividualProfile"))

    assert ok, warnings


def test_a_property_called_on_a_value_the_checker_cannot_type_is_warned_but_not_blocked() -> None:
    # `visit` is a parameter of the rule's own helper: nothing says what it is given.
    js = _visit_schedule(
        "programEncounter",
        "readDate(programEncounter)",
    ).replace("const visitDate", "function readDate(visit) { return visit.encounterDateTime(); }\n  const visitDate")

    ok, warnings = check(_result(js), _spec("ProgramEncounter"))

    assert ok, warnings
    assert _member_warnings(warnings) == []
    assert _possible_warnings(warnings) == [
        ("possible property call: 'encounterDateTime' is a property on every record that has it, not a "
        "function, so if this value is a record the call throws when the rule runs; read it as "
        "`.encounterDateTime` without ()")
    ]


def test_an_item_of_a_records_list_taken_through_lodash_is_typed() -> None:
    js = _visit_schedule(
        "programEncounter",
        "_.maxBy(programEncounter.programEnrolment.encounters, (visit) => visit.encounterDateTime()).encounterDateTime",
    ).replace("const visitDate", "const _ = imports.lodash;\n  const visitDate")

    ok, warnings = check(_result(js), _spec("ProgramEncounter"))

    assert not ok
    assert _member_warnings(warnings) == [validator._property_call_warning("encounterDateTime", "ProgramEncounter")], warnings


def test_a_rule_condition_getter_called_as_a_function_is_rejected() -> None:
    js = _field_rule('statusBuilder.show().when().valueInEncounter("Referral").containsAnswerConceptName("Yes")')

    ok, warnings = check(_result(js, RuleKind.FORM_ELEMENT), _spec("Encounter", RuleKind.FORM_ELEMENT))

    assert not ok
    assert any("'when' is a property of RuleCondition" in w for w in _member_warnings(warnings))


# ── Methods that do not exist ─────────────────────────────────────────────────


def test_a_misspelt_rule_condition_method_is_rejected_with_the_intended_name() -> None:
    js = _field_rule(
        'const unused = new imports.rulesConfig.RuleCondition({encounter, formElement})'
        '.when.valueInEncounter("Referral").containsAnswerConditionName("Yes");\n'
        '  statusBuilder.show().when.valueInEncounter("Referral").containsAnswerConceptName("Yes")'
    )

    ok, warnings = check(_result(js, RuleKind.FORM_ELEMENT), _spec("Encounter", RuleKind.FORM_ELEMENT))

    assert not ok
    assert _member_warnings(warnings) == [
        ("no such method: RuleCondition has no method 'containsAnswerConditionName', "
        "so the rule throws when it runs; did you mean 'containsAnswerConceptName'?")
    ]


def test_a_method_missing_from_a_chain_off_a_builder_is_rejected() -> None:
    js = _field_rule('statusBuilder.show().when.valueInEncounter("Referral").containsAnswer("Yes")')

    ok, warnings = check(_result(js, RuleKind.FORM_ELEMENT), _spec("Encounter", RuleKind.FORM_ELEMENT))

    assert not ok
    assert any(w.startswith("no such method: RuleCondition has no method 'containsAnswer'") for w in warnings)


def test_a_method_missing_from_a_builder_is_rejected() -> None:
    js = _visit_schedule("encounter", "encounter.encounterDateTime").replace("scheduleBuilder.getAll()", "scheduleBuilder.getAllVisits()")

    ok, warnings = check(_result(js), _spec("Encounter"))

    assert not ok
    assert any(w.startswith("no such method: VisitScheduleBuilder has no method 'getAllVisits'") for w in warnings)


def test_a_method_missing_from_the_record_is_rejected() -> None:
    js = _visit_schedule("encounter", "encounter.getEncounterDate()")

    ok, warnings = check(_result(js), _spec("Encounter"))

    assert not ok
    assert any(w.startswith("no such method: Encounter has no method 'getEncounterDate'") for w in warnings)


def test_a_static_member_called_on_a_record_is_rejected() -> None:
    js = _visit_schedule("individual", "individual.fromResource({}).registrationDate")

    ok, warnings = check(_result(js), _spec("IndividualProfile"))

    assert not ok
    assert any(w.startswith("no such method: Individual has no method 'fromResource'") for w in warnings)


def test_inherited_methods_and_object_methods_pass() -> None:
    js = _visit_schedule("encounter", "encounter.getRealEventDate() || encounter.uuid.toString()")

    ok, warnings = check(_result(js), _spec("Encounter"))

    assert ok, warnings


# ── Every path through validate_and_decide ────────────────────────────────────


def test_a_spreadsheet_rule_that_calls_a_property_is_skipped() -> None:
    spec = _spec("Encounter")
    pending = PendingFormRule(form_spec=SimpleNamespace(name="General Visit"), kind_value=spec.rule_kind.value, rule_spec=spec)
    forms_json = [{"content": {"name": "General Visit"}}]
    outcome = GenerationOutcome(
        form_results=[_result(_visit_schedule("encounter", "encounter.encounterDateTime()"))], field_results=[],
    )

    written_form, _written_field, warnings = apply_results([pending], [], outcome, forms_json)

    assert written_form == 0
    assert "visitScheduleRule" not in forms_json[0]["content"]
    assert any("'encounterDateTime' is a property of Encounter" in w for w in warnings)


# ── The curated corpus ────────────────────────────────────────────────────────


def _corpus() -> list[Path]:
    return sorted(_EXAMPLES.glob("*/*.md"))


@pytest.mark.parametrize("example", _corpus(), ids=lambda path: f"{path.parent.name}/{path.stem}")
def test_no_curated_example_calls_a_missing_member(example: Path) -> None:
    _, front_matter, body = example.read_text(encoding="utf-8").split("---", 2)
    meta = yaml.safe_load(front_matter)
    js = re.search(r"```js\n(.*?)```", body, re.DOTALL).group(1)
    spec = RuleSpec(
        rule_kind=RuleKind(meta["rule_kind"]),
        intent=str(meta.get("intent", "")),
        form_name="Example",
        form_type=_FORM_TYPE_FOR_ENTITY_PARAM.get(meta.get("entity_param"), "Unknown"),
    )
    tree = esprima.parseScript(js)
    token = validator._RECEIVERS.set(validator._receiver_kinds(tree, spec))
    try:
        assert validator._check_member_calls(tree, validator._find_iife(tree), spec) == ([], [])
    finally:
        validator._RECEIVERS.reset(token)


# ── No false rejections from untyped or reused names ─────────────────────────


def test_a_name_reused_in_two_handlers_is_not_given_the_other_handlers_class() -> None:
    js = """\
"use strict";
({params, imports}) => {
  const encounter = params.entity;
  const formElement = params.formElement;
  const visibility = () => {
    const status = new imports.rulesConfig.FormElementStatusBuilder({encounter, formElement});
    status.show().when.valueInEncounter("Referral").containsAnswerConceptName("Yes");
    return status.build();
  };
  const schedule = () => {
    const status = new imports.rulesConfig.VisitScheduleBuilder({encounter});
    return status.getAll();
  };
  return schedule().length ? visibility() : visibility();
};
"""
    ok, warnings = check(_result(js, RuleKind.FORM_ELEMENT), _spec("Encounter", RuleKind.FORM_ELEMENT))

    assert _member_warnings(warnings) == [], warnings
    assert ok, warnings


def test_the_rules_own_objects_and_imports_with_record_property_names_pass() -> None:
    js = _visit_schedule(
        "encounter",
        "helpers.name(encounter.encounterDateTime) || _.concept(encounter.encounterDateTime) "
        "|| params.services.lookup.observations()",
    ).replace(
        "const visitDate",
        "const helpers = { name: (date) => date };\n  const _ = imports.lodash;\n  const visitDate",
    )

    _ok, warnings = check(_result(js), _spec("Encounter"))

    assert _member_warnings(warnings) == [], warnings


def test_a_parameter_named_like_a_typed_variable_is_not_given_its_class() -> None:
    js = _field_rule(
        'const condition = new imports.rulesConfig.RuleCondition({encounter, formElement});\n'
        '  [1, 2].map((condition) => condition.toFixed(0));\n'
        '  statusBuilder.show().when.valueInEncounter("Referral").containsAnswerConceptName("Yes")'
    )

    _ok, warnings = check(_result(js, RuleKind.FORM_ELEMENT), _spec("Encounter", RuleKind.FORM_ELEMENT))

    assert _member_warnings(warnings) == [], warnings


@pytest.mark.parametrize(
    "declaration",
    [
        ("const individual = params.db.objects('Individual').filtered('voided = false');\n"
        "  individual.forEach((each) => each);"),
        ("const programEnrolment = encounter.individual.enrolments;\n"
        "  programEnrolment.filter((each) => each);"),
        "const individual = { getId: () => 1 };\n  individual.getId();",
    ],
)
def test_a_declared_variable_is_not_typed_from_its_name_alone(declaration: str) -> None:
    js = f"""\
"use strict";
({{params, imports}}) => {{
  const encounter = params.entity;
  {declaration}
  return [];
}};
"""

    _ok, warnings = check(_result(js), _spec("Encounter"))

    assert _member_warnings(warnings) == [], warnings


def test_a_method_on_the_wrong_record_gets_one_warning_naming_the_right_record() -> None:
    js = """\
"use strict";
({params, imports}) => {
  const individual = params.entity;
  const referral = individual.findLatestObservationInEntireEnrolment('Referral');
  return [];
};
"""

    ok, warnings = check(_result(js), _spec("IndividualProfile"))

    assert not ok
    assert _member_warnings(warnings) == [], warnings
    assert any("exists only on the programme enrolment" in w for w in warnings), warnings


def test_a_class_whose_parent_was_not_recorded_is_not_checked() -> None:
    from domain.rules.class_members import ClassMembers

    members = ClassMembers(
        classes={
            "Child": {"source": "rules-config", "extends": "Missing", "members": {"own": "method"},
                      "returns_self": [], "returns": {}},
            "Root": {"source": "rules-config", "extends": None, "members": {}, "returns_self": [], "returns": {}},
            "Leaf": {"source": "rules-config", "extends": "Root", "members": {}, "returns_self": [], "returns": {}},
        },
        rules_config_exports={},
    )

    assert not members.is_known("Child")
    assert members.is_known("Leaf")
    assert not members.is_known("Nowhere")


@pytest.mark.parametrize(
    "body",
    [
        "const { motherCalculations } = imports;\n  const dob = motherCalculations.dateOfBirth(individual);",
        "const { lodash: _, motherCalculations: calc } = imports;\n  const dob = calc.dateOfBirth(individual);",
        "function age(m) { return m.dateOfBirth(individual); }\n  const dob = age(imports.motherCalculations);",
        "const { db } = params;\n  const dob = db.dateOfBirth(individual);",
        "const { motherCalculations } = imports;\n  const label = motherCalculations.dateOfBirth(individual);",
        "const { db: store } = params;\n  const label = store.name(individual);",
    ],
)
def test_a_namespace_unpacked_from_imports_or_params_is_not_taken_for_a_record(body: str) -> None:
    js = f"""\
"use strict";
({{params, imports}}) => {{
  const individual = params.entity;
  {body}
  return [];
}};
"""

    _ok, warnings = check(_result(js), _spec("IndividualProfile"))

    assert _member_warnings(warnings) == [], warnings


def test_a_property_called_on_the_entity_unpacked_from_params_is_still_rejected() -> None:
    js = """\
"use strict";
({params, imports}) => {
  const { entity } = params;
  const when = entity.encounterDateTime();
  return [];
};
"""

    ok, warnings = check(_result(js), _spec("Encounter"))

    assert not ok
    assert any("encounterDateTime" in w for w in _member_warnings(warnings)), warnings


def test_a_missing_member_list_skips_only_the_member_check(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from domain.rules.class_members import read_class_members

    assert read_class_members(tmp_path / "absent.json") is None
    assert "could not be read" in caplog.text


def test_the_checker_s_member_list_ships_with_the_code() -> None:
    from domain.rules.class_members import load_class_members

    members = load_class_members()

    assert members is not None, "resources/rules/class_members.json is missing or unreadable"
    assert members.is_known("Individual") and members.is_known("ProgramEncounter")


def test_a_missing_member_list_leaves_the_rest_of_the_check_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(validator, "load_class_members", lambda: None)

    _ok, warnings = check(_result(_visit_schedule("encounter", "encounter.encounterDateTime()")), _spec("Encounter"))

    assert _member_warnings(warnings) == [], warnings


# ── Certain types only: scopes, not names ─────────────────────────────────────


def _rule(body: str) -> str:
    return f"""\
"use strict";
({{params, imports}}) => {{
  {body}
  return [];
}};
"""


@pytest.mark.parametrize(
    "body",
    [
        # Callback and function parameters named like records.
        "[1, 2].map(individual => individual.toFixed(1));",
        "[1, 2].map(function (programEnrolment) { return programEnrolment.toFixed(1); });",
        "const f = (encounter) => encounter.toFixed(1); f(2);",
        # A record name shadowed in an inner block, loop or catch.
        "const encounter = params.entity;\n  { const encounter = 5; encounter.toFixed(1); }",
        "const encounter = params.entity;\n  for (const encounter of [1, 2]) { encounter.toFixed(1); }",
        "const encounter = params.entity;\n  try { encounter.cancelDateTime; } catch (encounter) { encounter.toFixed(1); }",
        # The same name typed differently in two handlers.
        ("const a = () => { const status = new imports.rulesConfig.VisitScheduleBuilder({encounter: params.entity}); "
        "return status.getAll(); };\n"
        "  const b = () => { const status = new imports.rulesConfig.FormElementStatusBuilder({encounter: params.entity}); "
        "return status.show(); };"),
        # A typed name later reassigned.
        "let encounter = params.entity;\n  encounter = [1];\n  encounter.forEach((x) => x);",
        "var encounter = params.entity;\n  var encounter = [1];\n  encounter.forEach((x) => x);",
        # Declared values named like records.
        "const individual = params.db.objects('Individual').filtered('voided = false');\n  individual.forEach((x) => x);",
        "const individual = { getId: () => 1 };\n  individual.getId();",
        # Namespaces unpacked from imports or params.
        "const { motherCalculations } = imports;\n  motherCalculations.dateOfBirth(params.entity);",
        "const { common } = imports;\n  common.getYoungestChild(params.entity);",
        "const { db: store } = params;\n  store.name(params.entity);",
        # A nested function that takes its own `params`.
        "const inner = (params) => params.entity.encounterDateTime(); inner({entity: {encounterDateTime: () => 1}});",
        # A local class or function named like a rules-config class.
        "class RuleCondition { when() { return 1; } }\n  new RuleCondition().when();",
    ],
)
def test_a_name_whose_value_is_not_certainly_a_record_never_blocks(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert _member_warnings(warnings) == [], warnings


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("params.entity.encounterDateTime();", "'encounterDateTime' is a property of Encounter"),
        ("const { entity } = params;\n  entity.encounterDateTime();", "'encounterDateTime' is a property of Encounter"),
        ("const encounter = params.entity;\n  const visit = encounter;\n  visit.encounterDateTime();",
         "'encounterDateTime' is a property of Encounter"),
        ("const encounter = params.entity;\n  encounter.individual.dateOfBirth();", "'dateOfBirth' is a property of Individual"),
        ("const { individual } = params.entity;\n  individual.dateOfBirth();", "'dateOfBirth' is a property of Individual"),
        ("const encounter = params.entity;\n  [1].map(() => encounter.encounterDateTime());",
         "'encounterDateTime' is a property of Encounter"),
        ("const { RuleCondition } = imports.rulesConfig;\n  new RuleCondition({encounter: params.entity}).when();",
         "'when' is a property of RuleCondition"),
        ("const rc = imports.rulesConfig;\n  new rc.RuleCondition({encounter: params.entity}).when();",
         "'when' is a property of RuleCondition"),
        ("const encounter = params.entity;\n  encounter.containsAnswerConditionName('x');",
         "Encounter has no method 'containsAnswerConditionName'"),
    ],
)
def test_a_call_on_a_certain_record_or_builder_still_blocks(body: str, expected: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert not ok
    assert any(expected in w for w in _member_warnings(warnings)), warnings


def test_the_rule_argument_destructured_in_the_signature_is_followed() -> None:
    js = """\
"use strict";
({params: {entity}, imports}) => {
  entity.encounterDateTime();
  return [];
};
"""

    ok, warnings = check(_result(js), _spec("Encounter"))

    assert not ok
    assert any("'encounterDateTime' is a property of Encounter" in w for w in _member_warnings(warnings)), warnings


def test_the_member_list_is_read_again_once_it_appears_or_changes(tmp_path: Path) -> None:
    import json as json_module
    import os

    from domain.rules.class_members import load_class_members

    path = tmp_path / "class_members.json"
    assert load_class_members(path) is None

    entry = {"source": "rules-config", "extends": None, "members": {"go": "method"}, "returns_self": [], "returns": {}}
    path.write_text(json_module.dumps({"classes": {"A": entry}, "rules_config_exports": {}}), encoding="utf-8")
    assert load_class_members(path).kind("A", "go") == "method"

    entry["members"] = {"go": "getter"}
    path.write_text(json_module.dumps({"classes": {"A": entry}, "rules_config_exports": {}}), encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert load_class_members(path).kind("A", "go") == "getter"


@pytest.mark.parametrize(
    "shadow",
    [
        "{ const encounter = 5; encounter.toFixed(1); }",
        "for (const encounter of [1, 2]) { encounter.toFixed(1); }",
        "switch (1) { case 1: const encounter = 5; encounter.toFixed(1); }",
        "try { params.entity.cancelDateTime; } catch (encounter) { encounter.toFixed(1); }",
        "[1].forEach((encounter) => encounter.toFixed(1));",
    ],
)
def test_a_shadowing_declaration_neither_blocks_nor_hides_the_outer_record(shadow: str) -> None:
    body = f"const encounter = params.entity;\n  {shadow}\n  encounter.encounterDateTime();"

    ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert not ok
    assert _member_warnings(warnings) == [
        ("property called as a function: 'encounterDateTime' is a property of Encounter, not a function, so "
        "calling it throws when the rule runs; read it as `.encounterDateTime` without ()")
    ], warnings


@pytest.mark.parametrize(
    "body",
    [
        "const { motherCalculations } = imports;\n  motherCalculations.dateOfBirth(params.entity);",
        "const { common } = imports;\n  common.getYoungestChild(params.entity);",
        "const { db: store } = params;\n  store.name(params.entity);",
        "const helpers = { name: (x) => x };\n  helpers.name(params.entity);",
        "function label(x) { return x; }\n  label.name();",
        "imports.motherCalculations.dateOfBirth(params.entity);",
        "const age = (calc) => calc.dateOfBirth(params.entity);\n  age(imports.motherCalculations);",
    ],
)
def test_a_value_the_rule_owns_gets_no_warning_at_all(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert _member_warnings(warnings) == [] and _possible_warnings(warnings) == [], warnings


# ── Review 5 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        "var x = x.y;\n  x.name();",
        "var a = b.c;\n  var b = a.d;\n  a.name();",
        "var a = b;\n  var b = a;\n  a.name();",
    ],
)
def test_a_declaration_that_reads_itself_gives_a_soft_warning_not_a_crash(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert _member_warnings(warnings) == [], warnings
    assert len(_possible_warnings(warnings)) == 1, warnings


def test_a_function_declared_in_a_block_does_not_untype_the_outer_name() -> None:
    body = "const x = params.entity;\n  { function x() {} }\n  x.encounterDateTime();"

    ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert not ok
    assert any("'encounterDateTime' is a property of Encounter" in w for w in _member_warnings(warnings)), warnings


@pytest.mark.parametrize(
    "body",
    [
        "const { e } = { e: params.entity };\n  e.encounterDateTime();",
        "const [e] = [params.entity];\n  e.encounterDateTime();",
    ],
)
def test_a_record_inside_a_literal_the_rule_builds_gets_a_soft_warning(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert len(_possible_warnings(warnings)) == 1, warnings


def test_a_key_of_a_literal_holding_a_function_gets_no_warning() -> None:
    body = "const { name } = { name: (x) => x };\n  const h = { name };\n  h.name(1);"

    _ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert _member_warnings(warnings) == [] and _possible_warnings(warnings) == [], warnings


def test_a_computed_call_is_not_typed_from_its_key_variables_name() -> None:
    body = (
        "const and = 'x';\n  const rc = new imports.rulesConfig.RuleCondition({encounter: params.entity});\n"
        "  rc[and]().foo();"
    )

    _ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert _member_warnings(warnings) == [], warnings


def test_editing_an_imports_catalog_refreshes_the_property_names(tmp_path: Path) -> None:
    import json as json_module
    import os

    from domain.rules.class_members import load_class_members

    record = {"source": "openchs-models", "extends": None, "members": {"label": "getter"}, "returns_self": [], "returns": {}}
    path = tmp_path / "class_members.json"
    path.write_text(json_module.dumps({"classes": {"R": record}, "rules_config_exports": {}}), encoding="utf-8")
    imports_dir = tmp_path / "helpers" / "imports"
    imports_dir.mkdir(parents=True)
    catalog = imports_dir / "common.json"
    catalog.write_text("[]", encoding="utf-8")
    assert "label" in load_class_members(path).record_property_names

    catalog.write_text(json_module.dumps([{"name": "common.label", "signature": "imports.common.label(x)"}]), encoding="utf-8")
    stat = catalog.stat()
    os.utime(catalog, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    assert "label" not in load_class_members(path).record_property_names


# ── Object keys read by name (a second `_property_key_name` used to hide these) ──


def test_an_encounter_type_named_in_an_object_key_is_checked_against_the_bundle() -> None:
    body = (
        "const scheduleBuilder = new imports.rulesConfig.VisitScheduleBuilder({encounter: params.entity});\n"
        '  scheduleBuilder.add({name: "Follow up", encounterType: "Not In Bundle", earliestDate: new Date(), '
        "maxDate: new Date()});\n  return scheduleBuilder.getAll();"
    )

    ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert not ok
    assert "off-bundle encounter types: ['Not In Bundle']" in warnings


def test_an_edit_form_rule_returning_the_preferred_shape_gets_no_shape_warning() -> None:
    js = '"use strict";\n({params, imports}) => {\n  return { eligible: { value: true, message: "" } };\n};\n'

    _ok, warnings = check(_result(js, RuleKind.EDIT_FORM), _spec("Encounter", RuleKind.EDIT_FORM))

    assert not [w for w in warnings if w.startswith("editFormRule")], warnings


def test_a_decision_rule_returning_a_keyed_decision_array_gets_no_shape_warning() -> None:
    js = (
        '"use strict";\n({params, imports}) => {\n'
        '  return { encounterDecisions: [{ name: "Referral", value: ["Yes"] }] };\n};\n'
    )

    _ok, warnings = check(_result(js, RuleKind.DECISION), _spec("Encounter", RuleKind.DECISION))

    assert not [w for w in warnings if w.startswith("decisionRule")], warnings


@pytest.mark.parametrize(
    "body",
    [
        "imports.moment(new Date()).name();",
        "const _ = imports.lodash;\n  _.chain([1]).first().name();",
        "_.chain([1]).first().name();",
        "const unknown = new imports.rulesConfig.NotAnExport({});\n  unknown.name();",
        "const helper = (x) => x;\n  helper(1).name();",
    ],
)
def test_a_chain_on_a_library_global_or_own_value_gets_no_warning(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert _member_warnings(warnings) == [] and _possible_warnings(warnings) == [], warnings


def test_an_item_of_a_records_method_result_is_typed() -> None:
    body = "const enrolment = params.entity.programEnrolment;\n  enrolment.getEncounters(true)[0].encounterDateTime();"

    ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert not ok
    assert _member_warnings(warnings) == [validator._property_call_warning("encounterDateTime", "ProgramEncounter")], warnings
    assert _possible_warnings(warnings) == [], warnings


def test_an_unknown_or_open_member_is_never_judged() -> None:
    from domain.rules.class_members import ClassMembers

    entry = {"source": "rules-config", "extends": None, "returns_self": [], "returns": {}}
    members = ClassMembers(
        classes={
            "Closed": {**entry, "members": {"cb": "unknown", "data": "field"}, "open": False},
            "Open": {**entry, "members": {}, "open": True},
            "Child": {**entry, "extends": "Open", "members": {}, "open": False},
        },
        rules_config_exports={"Closed": "Closed", "Open": "Open", "Child": "Child"},
    )
    validator_members = validator.load_class_members
    try:
        validator.load_class_members = lambda: members
        body = (
            "new imports.rulesConfig.Closed({}).cb();\n  new imports.rulesConfig.Open({}).anything();\n"
            "  new imports.rulesConfig.Child({}).anything();\n  new imports.rulesConfig.Closed({}).data();\n"
            "  new imports.rulesConfig.Closed({}).missing();"
        )
        _ok, warnings = check(_result(_rule(body)), _spec("Encounter"))
    finally:
        validator.load_class_members = validator_members

    assert sorted(_member_warnings(warnings)) == [
        "no such method: Closed has no method 'missing', so the rule throws when it runs",
        ("property called as a function: 'data' is a property of Closed, not a function, so calling it throws "
        "when the rule runs; read it as `.data` without ()"),
    ], warnings


@pytest.mark.parametrize(
    "body",
    [
        "let visit = null;\n  visit = params.entity.programEnrolment.lastFulfilledEncounter('X');\n  visit.encounterDateTime();",
        "let visit;\n  [visit] = params.entity.programEnrolment.getEncounters(true);\n  visit.encounterDateTime();",
        "let visit;\n  for (visit of params.entity.programEnrolment.getEncounters(true)) { visit.encounterDateTime(); }",
        ("const visit = params.entity.programEnrolment.lastFulfilledEncounter('X');\n"
        "  (visit || params.entity).encounterDateTime();"),
        ("const visit = params.entity.programEnrolment.lastFulfilledEncounter('X');\n"
        "  (visit ? visit : null).encounterDateTime();"),
    ],
)
def test_a_value_that_may_be_a_record_through_a_later_assignment_or_a_branch_gets_a_soft_warning(body: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert ok, warnings
    assert len(_possible_warnings(warnings)) == 1, warnings


@pytest.mark.parametrize(
    "body",
    [
        "let helpers = {};\n  helpers = { name: (x) => x };\n  helpers.name(1);",
        "let label = 'a';\n  label += 'b';\n  label.name();",
        "let count = 0;\n  count++;\n  count.name();",
        "const helpers = { name: (x) => x };\n  (helpers || imports.common).name(1);",
    ],
)
def test_a_value_the_rule_owns_through_every_assignment_gets_no_warning(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert _member_warnings(warnings) == [] and _possible_warnings(warnings) == [], warnings


def test_a_missing_member_list_is_logged_once_until_it_changes(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from domain.rules.class_members import load_class_members

    missing = tmp_path / "class_members.json"
    for _attempt in range(3):
        assert load_class_members(missing) is None
    missing.write_text("{not json", encoding="utf-8")
    for _attempt in range(3):
        assert load_class_members(missing) is None

    assert caplog.text.count("could not be read") == 2


@pytest.mark.parametrize(
    "body",
    [
        "const pe = params.entity;\n  if (typeof pe.foo === 'function') { pe.foo(); }",
        "const pe = params.entity;\n  if ('function' == typeof pe.foo) pe.foo();",
        "const pe = params.entity;\n  const v = typeof pe.foo === 'function' ? pe.foo() : null;",
        "const pe = params.entity;\n  typeof pe.foo === 'function' && pe.foo();",
        "const pe = params.entity;\n  if (pe && typeof pe.encounterDateTime === 'function') pe.encounterDateTime();",
        "const pe = params.entity;\n  if (pe.foo) { pe.foo(); }",
        "const pe = params.entity;\n  pe.foo && pe.foo();",
        "if (params.entity.foo) params.entity.foo();",
    ],
)
def test_a_guarded_call_is_not_rejected(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert _member_warnings(warnings) == [], warnings


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # A truthy property is still not a function.
        ("const pe = params.entity;\n  if (pe.encounterDateTime) pe.encounterDateTime();",
         "'encounterDateTime' is a property of ProgramEncounter"),
        # The guard is on another member, another receiver, or not around the call.
        ("const pe = params.entity;\n  if (typeof pe.bar === 'function') pe.foo();", "has no method 'foo'"),
        ("const pe = params.entity;\n  const o = params.entity;\n  if (o.foo) pe.foo();", "has no method 'foo'"),
        ("const pe = params.entity;\n  if (typeof pe.foo === 'function') {}\n  pe.foo();", "has no method 'foo'"),
        ("const pe = params.entity;\n  if (pe.foo) {} else { pe.foo(); }", "has no method 'foo'"),
        ("const pe = params.entity;\n  pe.foo || pe.foo();", "has no method 'foo'"),
        ("const pe = params.entity;\n  if (typeof pe.programEnrolment.foo === 'function') pe.individual.foo();",
         "Individual has no method 'foo'"),
    ],
)
def test_a_call_outside_its_guard_or_guarded_only_by_truthiness_is_still_rejected(body: str, expected: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert not ok
    assert any(expected in w for w in _member_warnings(warnings)), warnings


@pytest.mark.parametrize(
    "body",
    [
        "const {entity: {programEnrolment}} = params;\n  programEnrolment.isActive();",
        "const {entity: {programEnrolment: enrolment}} = params;\n  enrolment.isActive();",
        "const {entity} = params;\n  const {programEnrolment} = entity;\n  programEnrolment.isActive();",
    ],
)
def test_a_record_unpacked_from_the_rule_argument_at_any_depth_is_typed(body: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert not ok
    assert any("'isActive' is a property of ProgramEnrolment" in w for w in _member_warnings(warnings)), warnings


def test_an_edit_form_rule_returning_a_legacy_shape_is_told_the_preferred_one() -> None:
    for returned in ('{ eligible: true }', '{ "editable": false }', '{ "eligible": false }'):
        js = f'"use strict";\n({{params, imports}}) => {{\n  return {returned};\n}};\n'

        _ok, warnings = check(_result(js, RuleKind.EDIT_FORM), _spec("Encounter", RuleKind.EDIT_FORM))

        assert any("legacy return shape" in w for w in warnings), (returned, warnings)


def test_a_decision_rule_with_a_quoted_decision_key_gets_no_shape_warning() -> None:
    js = '"use strict";\n({params, imports}) => {\n  return { "enrolmentDecisions": [] };\n};\n'

    _ok, warnings = check(_result(js, RuleKind.DECISION), _spec("Encounter", RuleKind.DECISION))

    assert not [w for w in warnings if w.startswith("decisionRule")], warnings


def test_an_encounter_type_under_a_quoted_key_is_checked_against_the_bundle() -> None:
    body = (
        "const scheduleBuilder = new imports.rulesConfig.VisitScheduleBuilder({encounter: params.entity});\n"
        '  scheduleBuilder.add({"name": "Follow up", "encounterType": "Ghost Visit", earliestDate: new Date(), '
        "maxDate: new Date()});\n  return scheduleBuilder.getAll();"
    )

    ok, warnings = check(_result(_rule(body)), _spec("Encounter"))

    assert not ok
    assert "off-bundle encounter types: ['Ghost Visit']" in warnings


# ── Early-exit guards ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        "const pe = params.entity;\n  if (!pe.foo) return [];\n  pe.foo();",
        "const pe = params.entity;\n  if (!pe.foo) { return []; }\n  pe.foo();",
        "const pe = params.entity;\n  if (typeof pe.foo !== 'function') return [];\n  pe.foo();",
        ("const pe = params.entity;\n  if ('function' != typeof pe.encounterDateTime) throw new Error('old app');\n"
         "  pe.encounterDateTime();"),
        "const pe = params.entity;\n  if (!(typeof pe.foo === 'function')) return [];\n  pe.foo();",
        "const pe = params.entity;\n  if (!pe || !pe.foo) return [];\n  pe.foo();",
        "const pe = params.entity;\n  for (const x of [1]) { if (!pe.foo) continue; pe.foo(); }",
        "const pe = params.entity;\n  if (!pe.foo) {} else { pe.foo(); }",
        "const pe = params.entity;\n  !pe.foo || pe.foo();",
        "const pe = params.entity;\n  const v = typeof pe.foo !== 'function' ? null : pe.foo();",
        "const pe = params.entity;\n  !!pe.foo && pe.foo();",
        "const pe = params.entity;\n  if (!(typeof pe.foo !== 'function')) { pe.foo(); }",
    ],
)
def test_a_call_after_an_early_exit_or_in_the_negated_branch_of_its_guard_is_not_rejected(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert _member_warnings(warnings) == [], warnings


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Truthiness does not make a property a function.
        ("const pe = params.entity;\n  if (!pe.encounterDateTime) return [];\n  pe.encounterDateTime();",
         "'encounterDateTime' is a property of ProgramEncounter"),
        # The early exit does not always leave, has an else, or tests the other way round.
        ("const pe = params.entity;\n  if (!pe.foo) { log(1); }\n  pe.foo();", "has no method 'foo'"),
        ("const pe = params.entity;\n  if (!pe.foo) return [];\n  else {}\n  pe.foo();", "has no method 'foo'"),
        ("const pe = params.entity;\n  if (pe.foo) return [];\n  pe.foo();", "has no method 'foo'"),
        ("const pe = params.entity;\n  if (!pe.foo && x) return [];\n  pe.foo();", "has no method 'foo'"),
        # A call before the early exit is not under it.
        ("const pe = params.entity;\n  pe.foo();\n  if (!pe.foo) return [];", "has no method 'foo'"),
        # The guard's own body runs when the test is true, so the exit's facts do not hold there.
        ("const pe = params.entity;\n  if (!pe.foo) { pe.foo(); return []; }", "has no method 'foo'"),
        # An exit inside a nested block covers only that block.
        ("const pe = params.entity;\n  { if (!pe.foo) return []; }\n  pe.foo();", "has no method 'foo'"),
    ],
)
def test_a_call_an_early_exit_does_not_cover_is_still_rejected(body: str, expected: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert not ok
    assert any(expected in w for w in _member_warnings(warnings)), warnings


# ── imports values (avni-health-modules) ──────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("imports.common.getEncounters(params.entity);", "imports.common has no method 'getEncounters'"),
        ("const {common} = imports;\n  common.getEncounters(params.entity);",
         "imports.common has no method 'getEncounters'"),
        ("const calc = imports.motherCalculations;\n  calc.lastMenstrualPeriodConceptName();",
         "'lastMenstrualPeriodConceptName' is a property of imports.motherCalculations"),
        ("imports.motherCalculations.gestationalAgeNow(params.entity);",
         "imports.motherCalculations has no method 'gestationalAgeNow'"),
    ],
)
def test_a_missing_or_property_member_of_an_imports_value_is_rejected(body: str, expected: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("ProgramEnrolment"))

    assert not ok
    assert any(expected in w for w in _member_warnings(warnings)), warnings


@pytest.mark.parametrize(
    "body",
    [
        "imports.common.addDays(new Date(), 3);",
        "const {common, motherCalculations} = imports;\n  common.isNil(motherCalculations.lmp(params.entity));",
        "const name = imports.motherCalculations.lastMenstrualPeriodConceptName;",
        "if (typeof imports.common.later === 'function') imports.common.later();",
    ],
)
def test_a_real_member_of_an_imports_value_passes(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("ProgramEnrolment"))

    assert _member_warnings(warnings) == [], warnings


# ── Names a rule never declares ───────────────────────────────────────────────


def _undeclared(warnings: list[str]) -> list[str]:
    return [w for w in warnings if w.startswith(("undeclared name", "name from the rule runner"))]


def test_a_name_the_rule_never_declares_is_rejected() -> None:
    body = "const pe = params.entity;\n  const age = programEncounter.programEnrolment.individual.getAgeInYears();"

    ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert not ok
    assert any(w.startswith("undeclared name: 'programEncounter'") for w in warnings), warnings


def test_a_name_only_the_rule_runner_declares_is_warned_about_and_written() -> None:
    ok, warnings = check(_result(_rule("const first = _.first([1, 2]);")), _spec("ProgramEncounter"))

    assert ok
    assert any(w.startswith("name from the rule runner: '_'") and "imports.lodash" in w for w in warnings), warnings


@pytest.mark.parametrize(
    "body",
    [
        "const n = Math.max(parseInt('1', 10), Number.NaN, Infinity);",
        "console.log(JSON.stringify({a: undefined}), new Date(), new Map());",
        "const lib = ruleServiceLibraryInterfaceForSharingModules;",
        "if (typeof notDeclared === 'undefined') { return []; }",
        "const o = {programEncounter: 1};\n  const v = o.programEncounter;",
        "outer: for (const x of [1]) { break outer; }",
        "function f(a) { return arguments.length + a; }\n  f(1);",
        "const g = function named() { return named; };\n  class K { m() { return this; } }\n  new K().m(g);",
        "try { JSON.parse('x'); } catch (err) { console.log(err); }",
        "const {params: p, imports: i} = {params, imports};",
        "const H = class Helper { m() { return Helper; } };\n  new H().m();",
    ],
)
def test_globals_declared_names_keys_labels_and_typeof_are_not_reported(body: str) -> None:
    _ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert _undeclared(warnings) == [], warnings


def test_a_class_expression_s_name_is_undeclared_outside_the_class() -> None:
    ok, warnings = check(_result(_rule("const H = class Helper {};\n  new Helper();")), _spec("ProgramEncounter"))

    assert not ok
    assert any(w.startswith("undeclared name: 'Helper'") for w in warnings), warnings


def test_a_local_of_the_rule_runner_is_rejected_not_only_warned_about() -> None:
    ok, warnings = check(_result(_rule("const age = individual.getAgeInYears();")), _spec("ProgramEncounter"))

    assert not ok
    assert any(w.startswith("undeclared name: 'individual'") for w in warnings), warnings


_SLOPPY_BODIES = [
    "total = 0;\n  total += 1;",
    "for (item of [1]) { console.log(item); }",
    "if (params) { function helper() { return 1; } }\n  helper();",
    "[a, b] = [1, 2];\n  console.log(a + b);",
]


# Without "use strict" an undeclared name still throws where the rule runs as
# strict code: the webapp's data entry app evals rules inside strict modules.
@pytest.mark.parametrize(
    ("body", "name"),
    [
        ("total = 0;\n  total += 1;", "total"),
        ("for (item of [1]) { console.log(item); }", "item"),
        ("if (params) { function helper() { return 1; } }\n  helper();", "helper"),
        ("[a, b] = [1, 2];\n  console.log(a + b);", "a"),
        ("count += 1;", "count"),
        ("total = total + 1;", "total"),
        ("const f = () => { let x; x = 1; };\n  f();\n  const y = x + 1;", "x"),
        ("function outer() { function inner() { return 1; } return inner(); }\n  inner();", "inner"),
        ("class K { m() { z = 1; } }\n  new K().m();\n  console.log(z);", "z"),
        ("function h(a) { 'use strict'; w = a; }\n  h(1);", "w"),
        ("return wieght > 5;", "wieght"),
        ("const age = individual.getAgeInYears();", "individual"),
    ],
)
def test_an_undeclared_name_in_a_rule_without_use_strict_is_rejected(body: str, name: str) -> None:
    js = _rule(body).replace('"use strict";\n', "")

    ok, warnings = check(_result(js), _spec("ProgramEncounter"))

    assert not ok
    assert any(w.startswith(f"undeclared name: {name!r}") for w in warnings), warnings


def test_a_runner_library_in_a_rule_without_use_strict_is_still_only_warned_about() -> None:
    js = _rule("const n = _.size([1]);").replace('"use strict";\n', "")

    ok, warnings = check(_result(js), _spec("ProgramEncounter"))

    assert ok, warnings
    assert not any(w.startswith("undeclared name") for w in warnings), warnings
    assert any(w.startswith("name from the rule runner: '_'") for w in warnings), warnings


def test_a_declared_rule_without_use_strict_passes() -> None:
    js = _rule("let total = 0;\n  total += 1;").replace('"use strict";\n', "")

    ok, warnings = check(_result(js), _spec("ProgramEncounter"))

    assert ok, warnings
    assert _undeclared(warnings) == [], warnings


@pytest.mark.parametrize("body", _SLOPPY_BODIES)
def test_a_strict_rule_that_declares_by_assignment_or_a_block_function_is_rejected(body: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("ProgramEncounter"))

    assert not ok
    assert any(w.startswith("undeclared name") for w in warnings), warnings


def test_a_shorthand_property_of_an_undeclared_name_is_rejected() -> None:
    ok, warnings = check(_result(_rule("const pair = {programEncounter};")), _spec("ProgramEncounter"))

    assert not ok
    assert any(w.startswith("undeclared name: 'programEncounter'") for w in warnings), warnings


def test_a_library_name_the_rule_runner_does_not_import_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from domain.rules import class_members

    shipped = json.loads(class_members.DEFAULT_CLASS_MEMBERS_PATH.read_text(encoding="utf-8"))
    shipped["rule_runner_names"] = [name for name in shipped["rule_runner_names"] if name != "_"]
    path = tmp_path / "class_members.json"
    path.write_text(json.dumps(shipped), encoding="utf-8")
    monkeypatch.setattr(validator, "load_class_members", lambda: class_members.read_class_members(path))

    ok, warnings = check(_result(_rule("const first = _.first([1, 2]);")), _spec("ProgramEncounter"))

    assert not ok
    assert any(w.startswith("undeclared name: '_'") for w in warnings), warnings


def test_a_member_list_without_the_client_part_skips_the_undeclared_name_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from domain.rules import class_members

    shipped = json.loads(class_members.DEFAULT_CLASS_MEMBERS_PATH.read_text(encoding="utf-8"))
    shipped["rule_runner_names"] = []
    path = tmp_path / "class_members.json"
    path.write_text(json.dumps(shipped), encoding="utf-8")
    monkeypatch.setattr(validator, "load_class_members", lambda: class_members.read_class_members(path))

    ok, warnings = check(_result(_rule("const v = programEncounter;")), _spec("ProgramEncounter"))

    assert ok and _undeclared(warnings) == [], warnings


# ── Items of a record's lists ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("form_type", "body", "member", "owner"),
    [
        ("ProgramEnrolment", "params.entity.encounters.map(e => e.encounterDateTime());", "encounterDateTime", "ProgramEncounter"),
        ("ProgramEnrolment", "const pe = params.entity;\n  const last = pe.getEncounters(true).find(e => e.voided === false);\n  last.encounterDateTime();", "encounterDateTime", "ProgramEncounter"),
        ("ProgramEnrolment", "const pe = params.entity;\n  for (const e of pe.getEncountersOfType(\"Follow up\")) { e.cancelDateTime(); }", "cancelDateTime", "ProgramEncounter"),
        ("ProgramEnrolment", "params.entity.encounters.filter(e => !e.voided).sort((a, b) => a.encounterDateTime() - b.encounterDateTime);", "encounterDateTime", "ProgramEncounter"),
        ("ProgramEnrolment", "imports.lodash.filter(params.entity.encounters, e => e.earliestVisitDateTime());", "earliestVisitDateTime", "ProgramEncounter"),
        ("ProgramEnrolment", "params.entity.encounters.reduce((latest, e) => e.maxVisitDateTime(), null);", "maxVisitDateTime", "ProgramEncounter"),
        ("ProgramEnrolment", "params.entity.individual.enrolments.map(x => x.enrolmentDateTime());", "enrolmentDateTime", "ProgramEnrolment"),
        ("ProgramEnrolment", "params.entity.individual.enrolments[0].enrolmentDateTime();", "enrolmentDateTime", "ProgramEnrolment"),
        ("Encounter", "params.entity.individual.getEncounters(true).map(e => e.encounterDateTime());", "encounterDateTime", "Encounter"),
        ("ProgramEncounter", "const visits = params.entity.programEnrolment.scheduledEncounters();\n  visits.forEach(v => v.earliestVisitDateTime());", "earliestVisitDateTime", "ProgramEncounter"),
    ],
)
def test_a_property_called_on_an_item_of_a_records_list_is_rejected(
    form_type: str, body: str, member: str, owner: str,
) -> None:
    ok, warnings = check(_result(_rule(body)), _spec(form_type))

    assert not ok
    assert validator._property_call_warning(member, owner) in _member_warnings(warnings), warnings


@pytest.mark.parametrize(
    "body",
    [
        "params.entity.encounters.map(e => e.encounterDateTime);",
        "params.entity.encounters.map(e => e.getRealEventDate());",
        "params.entity.observations.map(o => o.concept.name);",
        "params.entity.encounters.map((e, i) => i.toFixed());",
        "[1, 2].map(e => e.toFixed());",
        "let e = null;\n  for (e of params.entity.encounters) { console.log(e); }",
        "params.entity.encounters.map(e => { e = {x: () => 1}; return e.x(); });",
        "params.entity.encounters.map(readDate);\n  function readDate(e) { return e.encounterDateTime; }",
    ],
)
def test_an_item_of_a_records_list_used_correctly_passes(body: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("ProgramEnrolment"))

    assert ok, warnings
    assert _member_warnings(warnings) == [], warnings


def test_a_missing_method_on_an_item_of_a_records_list_is_rejected() -> None:
    ok, warnings = check(_result(_rule("params.entity.encounters.map(e => e.noSuchThing());")), _spec("ProgramEnrolment"))

    assert not ok
    assert any(w.startswith("no such method: ProgramEncounter has no method 'noSuchThing'") for w in warnings), warnings


def test_every_record_list_is_a_member_of_its_class_and_holds_a_known_class() -> None:
    members = validator.load_class_members()
    assert members is not None
    lists = validator._record_list_items()
    assert lists
    for (owner, member), items in lists.items():
        assert member in members.classes[owner]["members"], (owner, member)
        assert members.kind(owner, member) in (validator.GETTER, "method"), (owner, member)
        assert members.is_known(items), items


@pytest.mark.parametrize(
    "body",
    [
        # `var` declared again: the loop's list no longer decides what `e` holds.
        "for (var e of params.entity.encounters) { console.log(e); }\n  for (var e of params.entity.observations) { e.getValue(); }",
        "for (var e of params.entity.encounters) { console.log(e); }\n  var e = params.entity.individual;\n  e.getAgeInYears();",
        "params.entity.encounters.map(e => { var e = params.entity.individual; return e.getAgeInYears(); });",
        "try { console.log(1); } catch (e) {\n    for (var e of params.entity.encounters) { console.log(e); }\n    e.getMessage();\n  }",
    ],
)
def test_a_name_declared_again_is_not_typed_from_the_first_list(body: str) -> None:
    ok, warnings = check(_result(_rule(body)), _spec("ProgramEnrolment"))

    assert ok, warnings
    assert _member_warnings(warnings) == [], warnings


def test_a_chain_on_a_list_the_rule_builds_from_records_still_gets_a_soft_warning() -> None:
    body = "const visits = [].concat(params.entity.encounters);\n  visits[0].encounterDateTime();"

    ok, warnings = check(_result(_rule(body)), _spec("ProgramEnrolment"))

    assert ok, warnings
    assert _member_warnings(warnings) == [], warnings
    assert len(_possible_warnings(warnings)) == 1, warnings


@pytest.mark.parametrize(
    "body",
    [
        # From a live JSS registration rule: a method read without () is a function.
        "statusBuilder.skipAnswers.apply(statusBuilder, []);",
        "statusBuilder.skipAnswers.call(statusBuilder, \"Yes\");",
        "const skip = statusBuilder.skipAnswers.bind(statusBuilder);\n  skip(\"Yes\");",
        "encounter.getObservationValue.call(encounter, \"Referral\");",
    ],
)
def test_a_method_read_without_calling_it_is_a_function(body: str) -> None:
    _ok, warnings = check(_result(_field_rule(body), RuleKind.FORM_ELEMENT), _spec("Encounter", RuleKind.FORM_ELEMENT))

    assert _member_warnings(warnings) == [], warnings
