"""Unit tests for reading class members (`js_classes`) and for `avni-rules-kb sync`.

`sync` writes the helper catalog the rule generator copies signatures from and
the class member list the rule checker reads. A getter must be written without
`()`, a static on its class, and a member missing from the source must not be
offered; a second sync must change nothing.

Usage:
    PYTHONPATH=src pytest tests/domain/rules/test_kb_sync_members.py
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
from pathlib import Path

import pytest

from domain.rules import kb_cli
from domain.rules.class_members import ClassMembers, read_class_members
from domain.rules.js_classes import (
    FIELD,
    GETTER,
    METHOD,
    SETTER,
    STATIC,
    STATIC_FIELD,
    UNKNOWN,
    default_export_class_name,
    parse_class,
)
from domain.rules.kb_cli import cmd_sync


@pytest.fixture(autouse=True)
def _no_shipped_member_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the sync from falling back to the repository's member list, and
    take the avni-health-modules and avni-client checkouts `_sources` writes
    from their default paths."""
    monkeypatch.setattr(kb_cli, "DEFAULT_CLASS_MEMBERS_PATH", tmp_path / "shipped" / "class_members.json")
    monkeypatch.setattr(kb_cli, "_HEALTH_MODULES_DEFAULT", tmp_path / "avni-health-modules")
    monkeypatch.setattr(kb_cli, "_AVNI_CLIENT_DEFAULT", tmp_path / "avni-client")


_BASE_JS = """\
class BaseEntity {
    get uuid() {
        return this.that.uuid;
    }

    clone() {
        return this;
    }
}

export default BaseEntity;
"""

_INDIVIDUAL_JS = """\
import BaseEntity from "./BaseEntity";
import moment from "moment";

class Individual extends BaseEntity {
    static validationKeys = {
        DOB: "DOB",
    };

    static dataType = {
        Coded: "Coded",
        get Media() {
            return [this.Coded];
        },
    };

    get dateOfBirth() {
        return this.that.dateOfBirth;
    }

    set dateOfBirth(x) {
        this.that.dateOfBirth = x;
    }

    static fromResource(resource, entityService) {
        return new Individual();
    }

    getAgeInYears(asOnDate = moment(), precise = false) {
        const label = "{ not a brace }"; // nor this {
        return 1;
    }

    findObservation(conceptNameOrUuid,
                    parentConceptNameOrUuid) {
        /* a { comment */
        return null;
    }
}

export default Individual;
"""

_RULES_JS = """\
export RuleCondition from './src/rules/RuleCondition';
export complicationsBuilder from './src/rules/builder/complicationsBuilder';
export * from './src/rules/utils';
"""

_RULE_CONDITION_JS = """\
class RuleCondition {
    constructor(context) {
        this.context = context;
    }

    _addToChain(fn) {
        this.chain.add(fn);
        return this;
    }

    get when() {
        return this._addToChain((next, context) => next(context));
    }

    get ageInYears() {
        return this.age;
    }

    get age() {
        return this._addToChain((next, context) => {
            return next(context);
        });
    }

    valueInEncounter(conceptName) {
        return this._addToChain((next, context) => next(context));
    }

    matches() {
        return this.context.matches;
    }
}

export default RuleCondition;
"""

_COMPLICATIONS_BUILDER_JS = """\
import RuleCondition from "../RuleCondition";

class ComplicationsBuilder {
    constructor(context) {
        this.context = context;
    }

    addComplication(complicationConcept) {
        const ruleCondition = new RuleCondition(this.context);
        return ruleCondition;
    }
}

export default ComplicationsBuilder;
"""


_HEALTH_INDEX_JS = """\
import {merge} from "lodash";
import * as rules from 'rules-config/rules';
import common from './health_modules/common.js';
import * as motherCalculations from './health_modules/mother/calculations';

module.exports = merge({
    common,
    motherCalculations,
}, rules);
"""

_HEALTH_COMMON_JS = """\
import moment from 'moment';

function C() {
    this.addDays = function (date, numberOfDays) {
        return moment(date).add(numberOfDays, 'days').toDate();
    };

    this.isNil = (obj) => obj === null || obj === undefined;

    this.defaultUnit = 'days';
}

export const common = new C();
export default common;
"""

_HEALTH_CALCULATIONS_JS = """\
const lastMenstrualPeriodConceptName = 'Last menstrual period';
const lmp = (programEnrolment) => programEnrolment.getObservationValue(lastMenstrualPeriodConceptName);
function gestationalAge(programEnrolment, asOnDate) {
    return 1;
}

export {
    lastMenstrualPeriodConceptName,
    lmp,
    gestationalAge,
};
"""

_RULE_RUNNER_JS = """\
import _ from "lodash";
import moment from "moment";
import * as rulesConfig from "rules-config";

function getImports() {
    return {rulesConfig, moment};
}

class RuleEvaluationService {
    constructor() {
        global.ruleServiceLibraryInterfaceForSharingModules = {};
    }

    getNextScheduledVisits(entity, entityName) {
        const form = this.formFor(entity);
        try {
            let ruleServiceLibraryInterfaceForSharingModules = {};
            const ruleFunc = eval(form.visitScheduleRule);
            return ruleFunc({params: {entity}, imports: getImports()});
        } catch (e) {
            return [];
        }
    }

    formFor(entity) {
        const notVisibleToRules = 1;
        return entity.form;
    }
}

export default RuleEvaluationService;
"""


def _sources(tmp_path: Path) -> tuple[Path, Path]:
    models = tmp_path / "avni-models" / "src"
    models.mkdir(parents=True)
    (tmp_path / "avni-models" / "package.json").write_text('{"version": "9.9.9"}', encoding="utf-8")
    (models / "BaseEntity.js").write_text(_BASE_JS, encoding="utf-8")
    (models / "Individual.js").write_text(_INDIVIDUAL_JS, encoding="utf-8")
    for class_name in ("ProgramEnrolment", "ProgramEncounter", "Encounter", "AbstractEncounter", "Observation", "Concept"):
        (models / f"{class_name}.js").write_text(
            f'import BaseEntity from "./BaseEntity";\n\nclass {class_name} extends BaseEntity {{\n'
            f"    get name() {{\n        return this.that.name;\n    }}\n}}\n\nexport default {class_name};\n",
            encoding="utf-8",
        )

    rules_config = tmp_path / "rules-config"
    (rules_config / "src" / "rules" / "builder").mkdir(parents=True)
    (rules_config / "rules.js").write_text(_RULES_JS, encoding="utf-8")
    (rules_config / "src" / "rules" / "RuleCondition.js").write_text(_RULE_CONDITION_JS, encoding="utf-8")
    (rules_config / "src" / "rules" / "builder" / "complicationsBuilder.js").write_text(
        _COMPLICATIONS_BUILDER_JS, encoding="utf-8",
    )
    (rules_config / "src" / "rules" / "utils.js").write_text(
        "export const isDefined = (value) => value !== undefined;\n", encoding="utf-8",
    )

    health = tmp_path / "avni-health-modules"
    (health / "src" / "health_modules" / "mother").mkdir(parents=True)
    (health / "package.json").write_text('{"version": "0.0.28"}', encoding="utf-8")
    (health / "src" / "index.js").write_text(_HEALTH_INDEX_JS, encoding="utf-8")
    (health / "src" / "health_modules" / "common.js").write_text(_HEALTH_COMMON_JS, encoding="utf-8")
    (health / "src" / "health_modules" / "mother" / "calculations.js").write_text(
        _HEALTH_CALCULATIONS_JS, encoding="utf-8",
    )

    runner = tmp_path / "avni-client" / kb_cli._RULE_RUNNER
    runner.parent.mkdir(parents=True)
    runner.write_text(_RULE_RUNNER_JS, encoding="utf-8")
    return models, rules_config


def _catalog_root(tmp_path: Path, prior_rows: list[dict]) -> Path:
    root = tmp_path / "rules"
    (root / "helpers" / "entities").mkdir(parents=True)
    (root / "helpers" / "entities" / "individual.json").write_text(json.dumps(prior_rows), encoding="utf-8")
    return root


# ── js_classes ────────────────────────────────────────────────────────────────


def test_members_are_read_at_the_class_body_depth_only() -> None:
    individual = parse_class(_INDIVIDUAL_JS, "Individual")

    assert individual is not None
    kinds = {name: member.kind for name, member in individual.members.items()}
    assert kinds == {
        "validationKeys": STATIC_FIELD,
        "dataType": STATIC_FIELD,
        "dateOfBirth": GETTER,
        "fromResource": STATIC,
        "getAgeInYears": METHOD,
        "findObservation": METHOD,
    }
    assert "Media" not in kinds
    assert individual.parent == "BaseEntity"


def test_parameters_keep_default_value_calls_and_a_wrapped_list_is_read_whole() -> None:
    individual = parse_class(_INDIVIDUAL_JS, "Individual")

    assert individual.members["getAgeInYears"].params == "asOnDate = moment(), precise = false"
    assert individual.members["findObservation"].params == "conceptNameOrUuid, parentConceptNameOrUuid"


def test_a_setter_alone_is_a_property() -> None:
    js_class = parse_class("class A {\n    set flag(x) {\n        this.f = x;\n    }\n}\n", "A")

    assert js_class.members["flag"].kind == SETTER
    assert js_class.is_property("flag")


def test_chaining_members_and_returned_classes_come_from_the_source() -> None:
    rule_condition = parse_class(_RULE_CONDITION_JS, "RuleCondition")
    builder = parse_class(_COMPLICATIONS_BUILDER_JS, "ComplicationsBuilder")

    assert rule_condition.returns_self == {"_addToChain", "when", "age", "ageInYears", "valueInEncounter"}
    assert builder.returns_class == {"addComplication": "RuleCondition"}


# ── sync ──────────────────────────────────────────────────────────────────────


def test_sync_writes_getters_without_brackets_and_leaves_statics_out(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [
        {"name": "Individual.dateOfBirth", "signature": "individual.dateOfBirth()", "use_when": "Age maths.", "example_snippet": ""},
        {"name": "Individual.fromResource", "signature": "individual.fromResource(resource)", "use_when": "", "example_snippet": ""},
        {"name": "Individual.getAgeInYears", "signature": "individual.getAgeInYears()", "use_when": "", "example_snippet": ""},
        {"name": "Individual.replaceObservation", "signature": "individual.replaceObservation(obs)", "use_when": "", "example_snippet": ""},
    ])

    assert cmd_sync(models, root, rules_config, prune=True) == 0

    rows = {row["name"]: row for row in json.loads((root / "helpers" / "entities" / "individual.json").read_text())}
    assert rows["Individual.dateOfBirth"]["signature"] == "individual.dateOfBirth"
    assert rows["Individual.dateOfBirth"]["kind"] == GETTER
    assert rows["Individual.dateOfBirth"]["use_when"] == "Age maths."
    assert "Individual.fromResource" not in rows
    assert not any(row["signature"].startswith("Individual.") for row in rows.values())
    assert rows["Individual.getAgeInYears"]["signature"] == "individual.getAgeInYears(asOnDate = moment(), precise = false)"
    assert rows["Individual.findObservation"]["signature"] == "individual.findObservation(conceptNameOrUuid, parentConceptNameOrUuid)"
    assert "Individual.replaceObservation" not in rows
    assert not any(name.startswith(("Individual.validationKeys", "Individual.dataType", "Individual.Media")) for name in rows)


def test_a_second_sync_changes_nothing(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [
        {"name": "Individual.dateOfBirth", "signature": "individual.dateOfBirth()", "use_when": "", "example_snippet": ""},
    ])
    assert cmd_sync(models, root, rules_config) == 0
    first = {path.name: path.read_bytes() for path in root.rglob("*.json")}

    assert cmd_sync(models, root, rules_config) == 0

    assert {path.name: path.read_bytes() for path in root.rglob("*.json")} == first


def test_sync_writes_the_member_list_the_checker_reads(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    members = read_class_members(root / "class_members.json")
    assert members.kind("Individual", "dateOfBirth") == GETTER
    assert members.kind("Individual", "uuid") == GETTER
    assert members.kind("Individual", "clone") == METHOD
    assert members.kind("Individual", "replaceObservation") is None
    assert members.rules_config_class("complicationsBuilder") == "ComplicationsBuilder"
    assert members.result_class("ComplicationsBuilder", "addComplication") == "RuleCondition"
    assert members.result_class("RuleCondition", "when") == "RuleCondition"
    assert members.result_class("RuleCondition", "matches") is None
    assert "dateOfBirth" in members.record_property_names
    assert "ageInYears" not in members.record_property_names
    data = json.loads((root / "class_members.json").read_text())
    assert data["sources"]["openchs-models"] == "9.9.9"


def test_without_a_rules_config_checkout_sync_refreshes_the_record_classes_and_keeps_rules_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    models, _rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [
        {"name": "Individual.dateOfBirth", "signature": "individual.dateOfBirth()", "use_when": "", "example_snippet": ""},
    ])
    builder = {"source": "rules-config", "extends": None, "members": {"show": "method"}, "returns_self": [], "returns": {}}
    stale_record = {"source": "openchs-models", "extends": None, "members": {}, "returns_self": [], "returns": {}}
    (root / "class_members.json").write_text(json.dumps({
        "sources": {"openchs-models": "0.0.1", "rules-config": "abc1234"},
        "rules_config_exports": {"FormElementStatusBuilder": "FormElementStatusBuilder"},
        "classes": {"FormElementStatusBuilder": builder, "Individual": stale_record},
    }), encoding="utf-8")

    monkeypatch.setattr(kb_cli, "_RULES_CONFIG_DEFAULT", tmp_path / "missing")

    assert cmd_sync(models, root, None) == 0

    rows = json.loads((root / "helpers" / "entities" / "individual.json").read_text())
    assert {row["name"]: row["signature"] for row in rows}["Individual.dateOfBirth"] == "individual.dateOfBirth"
    data = json.loads((root / "class_members.json").read_text())
    assert data["classes"]["Individual"]["members"]["dateOfBirth"] == GETTER
    assert data["classes"]["FormElementStatusBuilder"] == builder
    assert data["rules_config_exports"] == {"FormElementStatusBuilder": "FormElementStatusBuilder"}
    assert data["sources"] == {
        "openchs-models": "9.9.9", "rules-config": "abc1234", "avni-health-modules": "0.0.28", "avni-client": "unknown",
    }


def test_a_class_that_cannot_be_read_leaves_its_catalog_untouched(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "Individual.js").write_text("export default function Individual() {}\n", encoding="utf-8")
    prior = [{"name": "Individual.dateOfBirth", "signature": "individual.dateOfBirth", "use_when": "Curated.", "example_snippet": ""}]
    root = _catalog_root(tmp_path, prior)
    (root / "class_members.json").write_text('{"kept": true}', encoding="utf-8")

    assert cmd_sync(models, root, rules_config) == 2

    assert json.loads((root / "helpers" / "entities" / "individual.json").read_text()) == prior
    assert json.loads((root / "class_members.json").read_text()) == {"kept": True}


def test_an_export_whose_module_cannot_be_read_fails_the_sync_and_keeps_the_previous_classes(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    previous = json.loads((root / "class_members.json").read_text())
    (rules_config / "src" / "rules" / "builder" / "complicationsBuilder.js").write_text(
        "class ComplicationsBuilder {\n    add() {\n        return `unterminated;\n    }\n}\n\nexport default ComplicationsBuilder;\n",
        encoding="utf-8",
    )

    assert cmd_sync(models, root, rules_config) == 2

    data = json.loads((root / "class_members.json").read_text())
    assert data["rules_config_exports"] == previous["rules_config_exports"]
    assert data["classes"]["ComplicationsBuilder"] == previous["classes"]["ComplicationsBuilder"]


_TRICKY_JS = """\
class Tricky {
    constructor() {
        this.handler = () => 1;
        this.bound = this.read.bind(this);
        this.count = 0;
        const helper = function () {
            this.notOnTricky = 1;
        };
        this.later = (x) => {
            this.viaArrow = x;
        };
    }

    validName(n) {
        return /^["a-z{]+$/.test(n);
    }

    label() {
        return `${ {a: "}"}.a }` + '}';
    }

    maybeSelf(x) {
        if (!x) {
            return null;
        }
        return this;
    }

    chained() {
        return this.self().other;
    }

    self() {
        return this;
    }

    callbackReturn() {
        [1].forEach(function (v) {
            return v;
        });
        return this;
    }

    read() {
        return 1;
    }
}

export default Tricky;
"""


def test_regex_and_template_literals_do_not_hide_later_members() -> None:
    tricky = parse_class(_TRICKY_JS, "Tricky")

    assert {"validName", "label", "maybeSelf", "chained", "self", "callbackReturn", "read"} <= set(tricky.members)


def test_only_members_whose_every_own_return_is_the_instance_chain() -> None:
    tricky = parse_class(_TRICKY_JS, "Tricky")

    assert tricky.returns_self == {"self", "callbackReturn"}


def test_functions_assigned_on_this_are_methods_and_nested_function_this_is_ignored() -> None:
    tricky = parse_class(_TRICKY_JS, "Tricky")
    kinds = {name: member.kind for name, member in tricky.members.items()}

    assert kinds["handler"] == METHOD
    assert kinds["bound"] == METHOD
    assert kinds["later"] == METHOD
    assert kinds["count"] == FIELD
    assert kinds["viaArrow"] == UNKNOWN
    assert "notOnTricky" not in kinds


def test_a_source_that_cannot_be_tokenized_reads_as_no_class() -> None:
    assert parse_class("class Broken {\n    a() {\n        return `open;\n    }\n}\n", "Broken") is None


_BODIES_JS = """\
class Holder {
    first() {
        const result = this.thing;
        return result;
    }

    /**
     * Doc of second.
     */
    second() {
        const result = new Other();
        return result;
    }

    static valueForDisplay({
        observation,
        conceptName,
    }, locale) {
        return observation;
    }

    third = (value) => value;

    // Doc of fourth.
    fourth = value => value;
}
"""


def test_a_local_is_typed_from_the_methods_own_body_only() -> None:
    holder = parse_class(_BODIES_JS, "Holder")

    assert holder.returns_class == {"second": "Other"}


def test_a_body_ends_at_its_closing_brace_and_statics_have_one() -> None:
    holder = parse_class(_BODIES_JS, "Holder")

    assert holder.bodies["first"].splitlines()[-1].strip() == "}"
    assert "Doc of second" not in holder.bodies["first"]
    assert holder.bodies["valueForDisplay"].splitlines()[-1].strip() == "}"
    assert holder.bodies["third"] == "    third = (value) => value;"
    assert "Doc of fourth" not in holder.bodies["third"]


def test_a_wrapped_parameter_list_with_destructuring_is_read_whole() -> None:
    holder = parse_class(_BODIES_JS, "Holder")

    assert holder.members["valueForDisplay"].params == "{ observation, conceptName, }, locale"
    assert holder.members["third"].params == "value"
    assert holder.members["fourth"].params == "value"


def test_a_row_the_source_does_not_show_stops_the_sync_for_its_file_unless_pruned(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    prior = [
        {"name": "Individual.dateOfBirth", "signature": "individual.dateOfBirth()", "use_when": "", "example_snippet": ""},
        {"name": "Individual.fromMixin", "signature": "individual.fromMixin()", "use_when": "Curated.", "example_snippet": ""},
    ]
    root = _catalog_root(tmp_path, prior)

    assert cmd_sync(models, root, rules_config) == 2
    assert json.loads((root / "helpers" / "entities" / "individual.json").read_text()) == prior

    assert cmd_sync(models, root, rules_config, prune=True) == 0
    rows = {row["name"] for row in json.loads((root / "helpers" / "entities" / "individual.json").read_text())}
    assert "Individual.fromMixin" not in rows


def test_a_class_read_with_no_members_leaves_its_catalog_untouched(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "Individual.js").write_text("class Individual {\n", encoding="utf-8")
    prior = [{"name": "Individual.dateOfBirth", "signature": "individual.dateOfBirth", "use_when": "Curated.", "example_snippet": ""}]
    root = _catalog_root(tmp_path, prior)

    assert cmd_sync(models, root, rules_config, prune=True) == 2

    assert json.loads((root / "helpers" / "entities" / "individual.json").read_text()) == prior


def test_a_record_class_whose_parent_cannot_be_found_leaves_the_member_list(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "BaseEntity.js").unlink()
    root = _catalog_root(tmp_path, [])
    (root / "class_members.json").write_text('{"kept": true}', encoding="utf-8")

    assert cmd_sync(models, root, rules_config) == 2

    assert json.loads((root / "class_members.json").read_text()) == {"kept": True}


_CONTINUED_JS = """\
class Continued {
    static x = foo(
        bar(1)
    );

    helper = (a) =>
        compute(a);

    load = async id => fetch(id);

    real() {
        return 1;
    }
}
"""


def test_a_wrapped_field_value_does_not_become_a_member() -> None:
    continued = parse_class(_CONTINUED_JS, "Continued")

    assert set(continued.members) == {"x", "helper", "load", "real"}


def test_an_async_single_parameter_arrow_reads_its_parameter() -> None:
    continued = parse_class(_CONTINUED_JS, "Continued")

    assert continued.members["load"].params == "id"
    assert continued.members["helper"].params == "a"


_THIS_JS = """\
class Holder {
    constructor() {
        this.findThing = function (conceptName, encounter) {
            return conceptName;
        };
        this.pick = async (a, b) => a;
    }

    static init() {
        this.cache = {};
    }
}
"""


def test_a_function_assigned_on_this_keeps_its_parameters_and_static_this_is_not_a_member() -> None:
    holder = parse_class(_THIS_JS, "Holder")

    assert holder.members["findThing"].kind == METHOD
    assert holder.members["findThing"].params == "conceptName, encounter"
    assert holder.members["pick"].params == "a, b"
    assert "cache" not in holder.members


def test_an_export_from_a_dotted_file_or_a_folder_index_is_recorded(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (rules_config / "rules.js").write_text(
        _RULES_JS
        + "export dotted from './src/rules/builder/dotted.builder';\n"
        + "export folder from './src/rules/folder';\n",
        encoding="utf-8",
    )
    builder = rules_config / "src" / "rules" / "builder"
    (builder / "dotted.builder.js").write_text(
        "class DottedBuilder {\n    go() {\n        return this;\n    }\n}\n\nexport default DottedBuilder;\n",
        encoding="utf-8",
    )
    (rules_config / "src" / "rules" / "folder").mkdir()
    (rules_config / "src" / "rules" / "folder" / "index.js").write_text(
        "class FolderBuilder {\n    go() {\n        return this;\n    }\n}\n\nexport default FolderBuilder;\n",
        encoding="utf-8",
    )
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    exports = json.loads((root / "class_members.json").read_text())["rules_config_exports"]
    assert exports["dotted"] == "DottedBuilder"
    assert exports["folder"] == "FolderBuilder"


def test_a_rules_config_class_extending_a_record_class_name_is_not_recorded_and_fails_the_sync(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (rules_config / "rules.js").write_text(_RULES_JS + "export shadow from './src/rules/Shadow';\n", encoding="utf-8")
    (rules_config / "src" / "rules" / "Shadow.js").write_text(
        'import Individual from "./Individual";\n\nclass Shadow extends Individual {\n'
        "    go() {\n        return 1;\n    }\n}\n\nexport default Shadow;\n",
        encoding="utf-8",
    )
    (rules_config / "src" / "rules" / "Individual.js").write_text(
        "class Individual {\n    local() {\n        return 1;\n    }\n}\n\nexport default Individual;\n",
        encoding="utf-8",
    )
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 2

    data = json.loads((root / "class_members.json").read_text())
    assert "shadow" not in data["rules_config_exports"]
    assert "Shadow" not in data["classes"]
    assert data["classes"]["Individual"]["source"] == "openchs-models"


def test_a_broken_parent_chain_fails_before_any_catalog_is_written(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "BaseEntity.js").unlink()
    prior = [{"name": "Individual.dateOfBirth", "signature": "individual.dateOfBirth()", "use_when": "", "example_snippet": ""}]
    root = _catalog_root(tmp_path, prior)

    assert cmd_sync(models, root, rules_config) == 2

    assert json.loads((root / "helpers" / "entities" / "individual.json").read_text()) == prior
    assert sorted(path.name for path in (root / "helpers" / "entities").iterdir()) == ["individual.json"]



def test_a_stored_method_signature_is_rewritten_from_source(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [
        {"name": "Individual.findObservation", "signature": "individual.findObservation()",
         "use_when": "Curated note.", "example_snippet": "x"},
    ])

    assert cmd_sync(models, root, rules_config) == 0

    rows = {row["name"]: row for row in json.loads((root / "helpers" / "entities" / "individual.json").read_text())}
    assert rows["Individual.findObservation"]["signature"] == (
        "individual.findObservation(conceptNameOrUuid, parentConceptNameOrUuid)"
    )
    assert rows["Individual.findObservation"]["use_when"] == "Curated note."
    assert rows["Individual.findObservation"]["example_snippet"] == "x"


def test_a_row_for_a_member_still_declared_is_kept_even_when_pruning(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "Individual.js").write_text(
        _INDIVIDUAL_JS.replace(
            "    static fromResource",
            "    set flag(x) {\n        this.f = x;\n    }\n\n    helper = makeHelper();\n\n    static fromResource",
        ),
        encoding="utf-8",
    )
    flag = {"name": "Individual.flag", "signature": "individual.flag", "use_when": "Curated.", "example_snippet": ""}
    helper = {"name": "Individual.helper", "signature": "individual.helper()", "use_when": "Notes.", "example_snippet": ""}
    prior = [flag, helper, {"name": "Individual.gone", "signature": "individual.gone()", "use_when": "", "example_snippet": ""}]
    root = _catalog_root(tmp_path, prior)

    assert cmd_sync(models, root, rules_config) == 2
    assert json.loads((root / "helpers" / "entities" / "individual.json").read_text()) == prior

    assert cmd_sync(models, root, rules_config, prune=True) == 0
    rows = {row["name"]: row for row in json.loads((root / "helpers" / "entities" / "individual.json").read_text())}
    assert rows["Individual.flag"] == flag
    assert rows["Individual.helper"] == helper
    assert "Individual.gone" not in rows


def test_rows_for_members_still_declared_do_not_ask_for_pruning(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "Individual.js").write_text(
        _INDIVIDUAL_JS.replace("    static fromResource", "    set flag(x) {\n        this.f = x;\n    }\n\n    static fromResource"),
        encoding="utf-8",
    )
    flag = {"name": "Individual.flag", "signature": "individual.flag", "use_when": "Curated.", "example_snippet": ""}
    root = _catalog_root(tmp_path, [flag])

    assert cmd_sync(models, root, rules_config) == 0
    rows = {row["name"]: row for row in json.loads((root / "helpers" / "entities" / "individual.json").read_text())}
    assert rows["Individual.flag"] == flag


def test_a_static_row_alone_is_removed_without_pruning(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [
        {"name": "Individual.fromResource", "signature": "Individual.fromResource()", "use_when": "", "example_snippet": ""},
    ])

    assert cmd_sync(models, root, rules_config) == 0

    rows = {row["name"] for row in json.loads((root / "helpers" / "entities" / "individual.json").read_text())}
    assert "Individual.fromResource" not in rows


_CLASH_JS = """\
class Clash {
    static create(a) {
        return new Clash();
    }

    create(b) {
        return this;
    }

    get both() {
        return 1;
    }

    set both(x) {
        this.b = x;
    }

    late() {
        return 1;
    }

    get late() {
        return 2;
    }

    shadowed() {
        return 1;
    }

    shadowed = 5;

    static onlyStatic() {
        return 1;
    }
}
"""


def test_static_and_instance_members_of_one_name_follow_javascript() -> None:
    clash = parse_class(_CLASH_JS, "Clash")

    assert clash.members["create"].kind == METHOD
    assert clash.members["create"].params == "b"
    assert clash.members["both"].kind == GETTER
    assert clash.members["late"].kind == GETTER
    assert clash.members["shadowed"].kind == FIELD
    assert clash.members["onlyStatic"].kind == STATIC
    assert "create" in clash.returns_self



# ── A member's kind is recorded only when the source makes it certain ────────


@pytest.mark.parametrize(
    ("value", "kind", "params"),
    [
        ("() => 1", METHOD, ""),
        ("(a, b) => a", METHOD, "a, b"),
        ("a => a", METHOD, "a"),
        ("async a => a", METHOD, "a"),
        ("async (a) => a", METHOD, "a"),
        ("function (a, b) { return a; }", METHOD, "a, b"),
        ("function named(a) { return a; }", METHOD, "a"),
        ("this.run.bind(this)", METHOD, ""),
        ("helper.bind(null, 1)", METHOD, ""),
        ("0", FIELD, ""),
        ("'text'", FIELD, ""),
        ("`template`", FIELD, ""),
        ("null", FIELD, ""),
        ("true", FIELD, ""),
        ("/re/", FIELD, ""),
        ("{}", FIELD, ""),
        ("[]", FIELD, ""),
        ("new Map()", FIELD, ""),
        ("!flag", FIELD, ""),
        ("helper", UNKNOWN, ""),
        ("this.other", UNKNOWN, ""),
        ("makeHandler()", UNKNOWN, ""),
        ("cond ? a : b", UNKNOWN, ""),
        ("x || y", UNKNOWN, ""),
    ],
)
def test_a_class_field_and_a_this_assignment_are_judged_by_their_value(value: str, kind: str, params: str) -> None:
    js = f"class A {{\n    field = {value};\n\n    constructor() {{\n        this.assigned = {value};\n    }}\n}}\n"

    members = parse_class(js, "A").members

    assert (members["field"].kind, members["field"].params) == (kind, params)
    assert (members["assigned"].kind, members["assigned"].params) == (kind, params)


def test_a_name_assigned_values_of_different_kinds_is_unknown() -> None:
    js = "class A {\n    constructor() {\n        this.cb = null;\n    }\n\n    set() {\n        this.cb = () => 1;\n    }\n}\n"

    assert parse_class(js, "A").members["cb"].kind == UNKNOWN


def test_an_instance_member_set_in_the_constructor_replaces_a_static_of_that_name() -> None:
    js = "class A {\n    static foo() {\n        return 1;\n    }\n\n    constructor() {\n        this.foo = () => 2;\n    }\n}\n"

    assert parse_class(js, "A").members["foo"].kind == METHOD


def test_a_getter_returning_a_function_is_unknown() -> None:
    js = (
        "class A {\n    get handler() {\n        return (x) => x;\n    }\n\n"
        "    get bound() {\n        return this.run.bind(this);\n    }\n\n"
        "    get plain() {\n        return this.that.plain;\n    }\n}\n"
    )

    members = parse_class(js, "A").members

    assert members["handler"].kind == UNKNOWN
    assert members["bound"].kind == UNKNOWN
    assert members["plain"].kind == GETTER


@pytest.mark.parametrize(
    "js",
    [
        "class A {\n    constructor(values) {\n        Object.assign(this, values);\n    }\n}\n",
        "class A {\n    constructor(key) {\n        this[key] = 1;\n    }\n}\n",
        "class A {\n    constructor() {\n        Object.defineProperty(this, 'x', {});\n    }\n}\n",
        "class A {\n    go() {\n        return 1;\n    }\n}\nA.prototype.extra = function () {};\n",
        "class A extends mixin(Base) {\n    go() {\n        return 1;\n    }\n}\n",
    ],
)
def test_a_class_that_adds_members_at_runtime_is_open(js: str) -> None:
    assert parse_class(js, "A").open


def test_a_class_that_only_reads_by_key_is_not_open() -> None:
    js = "class A {\n    go(key) {\n        return this[key];\n    }\n}\n"

    assert not parse_class(js, "A").open


def test_a_rules_js_with_no_exports_keeps_the_previous_rules_config_classes(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    previous = json.loads((root / "class_members.json").read_text())
    (rules_config / "rules.js").write_text("import RuleCondition from './src/rules/RuleCondition';\n", encoding="utf-8")

    assert cmd_sync(models, root, rules_config) == 2

    data = json.loads((root / "class_members.json").read_text())
    assert data["rules_config_exports"] == previous["rules_config_exports"]
    assert data["classes"]["RuleCondition"] == previous["classes"]["RuleCondition"]


def test_the_sync_help_matches_what_sync_does() -> None:
    help_text = kb_cli.__doc__
    assert "hand-written `signature`" not in help_text
    assert "every `signature` is written from" in help_text
    for name in ("rules-config", "avni-health-modules", "avni-client"):
        assert "kept from the previous file" in kb_cli._checkout_help(name)
        assert "fails the sync" in kb_cli._checkout_help(name)


def test_the_sync_records_which_classes_add_members_at_runtime(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "Concept.js").write_text(
        'import BaseEntity from "./BaseEntity";\n\nclass Concept extends BaseEntity {\n'
        "    constructor(that) {\n        super();\n        Object.assign(this, that);\n    }\n\n"
        "    get name() {\n        return this.that.name;\n    }\n}\n\n"
        "export default Concept;\n",
        encoding="utf-8",
    )
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    classes = json.loads((root / "class_members.json").read_text())["classes"]
    assert classes["Concept"]["open"] is True
    assert classes["Individual"]["open"] is False


def test_a_rules_config_path_given_but_not_a_checkout_fails_and_keeps_the_rules_config_classes(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    previous = json.loads((root / "class_members.json").read_text())

    assert cmd_sync(models, root, tmp_path / "not-a-checkout") == 2

    data = json.loads((root / "class_members.json").read_text())
    assert data["rules_config_exports"] == previous["rules_config_exports"]
    assert data["classes"]["RuleCondition"] == previous["classes"]["RuleCondition"]


# ── The reader fails safe ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "member"),
    [
        ("from(x) {\n        return x;\n    }", "from"),
        ("catch(fn) {\n        return fn;\n    }", "catch"),
        ("default() {\n        return 1;\n    }", "default"),
        ("@action addComplication(name) {\n        return name;\n    }", "addComplication"),
        ("@observable\n    total = 0;", "total"),
        ("static\n    make() {\n        return 1;\n    }", "make"),
        ("async *items() {\n        yield 1;\n    }", "items"),
        ("'quoted name'() {\n        return 1;\n    }", "quoted name"),
        ("get\n    lazy() {\n        return 1;\n    }", "lazy"),
        ("pending;", "pending"),
        ("handler = this.read.bind(this);", "handler"),
        ("[dynamicName]() {\n        return 1;\n    }", None),
        ("constructor(data) {\n        Object.assign(this, data);\n    }", None),
        ("constructor(keys) {\n        keys.forEach((k) => { this[k] = 1; });\n    }", None),
    ],
)
def test_every_valid_class_body_gives_the_member_or_an_open_class(body: str, member: str | None) -> None:
    js_class = parse_class(f"class Odd {{\n    {body}\n}}\n\nexport default Odd;\n", "Odd")

    assert js_class is not None
    if member is None:
        assert js_class.open
    else:
        assert member in js_class.members


def test_a_symbol_keyed_member_does_not_open_the_class() -> None:
    js_class = parse_class("class Proxy {\n    [Symbol.iterator]() {\n        return [][Symbol.iterator]();\n    }\n}\n", "Proxy")

    assert js_class is not None
    assert not js_class.open


def test_a_class_exported_by_name_and_then_by_default_is_the_default_export() -> None:
    assert default_export_class_name("export class Builder {\n    add() {}\n}\nexport default Builder;\n") == "Builder"


def test_a_static_never_hides_an_instance_member_a_parent_declares() -> None:
    entry = {"source": "openchs-models", "open": False, "returns_self": [], "returns": {}}
    members = ClassMembers(
        classes={
            "Child": {**entry, "extends": "Parent", "members": {"getName": STATIC}},
            "Parent": {**entry, "extends": None, "members": {"getName": METHOD}},
        },
        rules_config_exports={},
    )

    assert members.kind("Child", "getName") == METHOD
    assert members.kind("Parent", "getName") == METHOD


# ── rules-config exports ──────────────────────────────────────────────────────


def _rules_config_with(tmp_path: Path, rules_js: str, files: dict[str, str]) -> tuple[Path, Path]:
    models, rules_config = _sources(tmp_path)
    (rules_config / "rules.js").write_text(_RULES_JS + rules_js, encoding="utf-8")
    for relative, js in files.items():
        (rules_config / relative).parent.mkdir(parents=True, exist_ok=True)
        (rules_config / relative).write_text(js, encoding="utf-8")
    return models, rules_config


def test_classes_imported_and_re_exported_by_an_index_module_are_recorded(tmp_path: Path) -> None:
    models, rules_config = _rules_config_with(tmp_path, "export * from './src/rules/declarative';\n", {
        "src/rules/declarative/index.js": "import Rule from './Rule';\nimport { helper } from './util';\nexport { Rule, helper };\n",
        "src/rules/declarative/Rule.js": "class Rule {\n    evaluate() {\n        return true;\n    }\n}\nexport default Rule;\n",
        "src/rules/declarative/util.js": "export const helper = () => 1;\n",
    })
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    data = json.loads((root / "class_members.json").read_text())
    assert data["rules_config_exports"]["Rule"] == "Rule"
    assert data["classes"]["Rule"]["members"] == {"evaluate": METHOD}
    assert "helper" not in data["rules_config_exports"]


def test_an_export_the_module_does_not_have_is_warned_about_and_not_recorded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    models, rules_config = _rules_config_with(tmp_path, "export SkipLogic from './src/rules/skiplogic';\n", {
        "src/rules/skiplogic.js": "const when = () => 1;\nexport { when };\n",
    })
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    assert "SkipLogic" not in json.loads((root / "class_members.json").read_text())["rules_config_exports"]
    assert "SkipLogic is undefined at runtime" in caplog.text


def test_an_export_through_module_exports_fails_the_sync(tmp_path: Path) -> None:
    models, rules_config = _rules_config_with(tmp_path, "export Legacy from './src/rules/legacy';\n", {
        "src/rules/legacy.js": "class Legacy {\n    run() {}\n}\nmodule.exports = Legacy;\n",
    })
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 2


# ── Sync failures and fallbacks ───────────────────────────────────────────────


def test_a_staging_sync_without_a_checkout_keeps_the_rules_config_classes_of_the_shipped_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    models, rules_config = _sources(tmp_path)
    shipped_root = _catalog_root(tmp_path / "shipped-root", [])
    assert cmd_sync(models, shipped_root, rules_config) == 0
    shipped = shipped_root / "class_members.json"
    monkeypatch.setattr(kb_cli, "DEFAULT_CLASS_MEMBERS_PATH", shipped)
    monkeypatch.setattr(kb_cli, "_RULES_CONFIG_DEFAULT", tmp_path / "missing")
    staging = tmp_path / "stage"
    (staging / "helpers" / "entities").mkdir(parents=True)

    assert cmd_sync(models, staging, None) == 0

    staged = json.loads((staging / "class_members.json").read_text())
    assert staged["rules_config_exports"] == json.loads(shipped.read_text())["rules_config_exports"]


def test_a_sync_that_would_record_no_rules_config_classes_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    models, _rules_config = _sources(tmp_path)
    monkeypatch.setattr(kb_cli, "_RULES_CONFIG_DEFAULT", tmp_path / "missing")
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, None) == 2


def test_a_sync_without_node_fails_before_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from domain.rules import js_classes

    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    monkeypatch.setattr(js_classes.shutil, "which", lambda _name: None)

    assert cmd_sync(models, root, rules_config) == 2
    assert not (root / "class_members.json").exists()


def test_a_missing_record_class_file_fails_the_sync(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    (models / "Concept.js").unlink()

    assert cmd_sync(models, root, rules_config) == 2


def test_a_method_that_needs_app_services_is_left_out_of_the_catalog(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "AbstractEncounter.js").write_text(
        'import BaseEntity from "./BaseEntity";\n\nclass AbstractEncounter extends BaseEntity {\n'
        "    get name() {\n        return this.that.name;\n    }\n\n"
        "    getLabel(template, { conceptService, i18n }) {\n        return template;\n    }\n}\n\n"
        "export default AbstractEncounter;\n",
        encoding="utf-8",
    )
    root = _catalog_root(tmp_path, [])
    stale = [{"name": "AbstractEncounter.getLabel", "kind": "method", "signature": "encounter.getLabel(t)",
              "use_when": "", "example_snippet": ""}]
    (root / "helpers" / "entities" / "abstract_encounter.json").write_text(json.dumps(stale), encoding="utf-8")

    assert cmd_sync(models, root, rules_config) == 0

    rows = json.loads((root / "helpers" / "entities" / "abstract_encounter.json").read_text())
    assert [row["name"] for row in rows] == ["AbstractEncounter.name"]
    members = json.loads((root / "class_members.json").read_text())["classes"]["AbstractEncounter"]["members"]
    assert members["getLabel"] == METHOD


@pytest.mark.parametrize(
    ("body", "member", "kind"),
    [
        ("pending;", "pending", UNKNOWN),
        ("count = 1 + 2;", "count", FIELD),
        ("label = `a${1}`;", "label", FIELD),
        ("handler = this.read.bind(this);", "handler", METHOD),
        ("helper = shared;", "helper", UNKNOWN),
        # A class field is an own property: it shadows a prototype member of
        # the same name wherever it is declared.
        ("a = () => 1;\n    get a() {\n        return 2;\n    }", "a", METHOD),
        ("get a() {\n        return 2;\n    }\n    a = 3;", "a", FIELD),
    ],
)
def test_a_member_s_kind_is_what_javascript_makes_it(body: str, member: str, kind: str) -> None:
    js_class = parse_class(f"class Kinds {{\n    {body}\n}}\n", "Kinds")

    assert js_class is not None
    assert js_class.members[member].kind == kind


def test_the_constructor_and_this_in_nested_functions_and_statics_are_not_members() -> None:
    js = (
        "class Holder {\n"
        "    constructor() {\n        this.own = 1;\n"
        "        const later = function () {\n            this.notOwn = 1;\n        };\n"
        "        const arrow = () => {\n            this.viaArrow = 2;\n        };\n    }\n\n"
        "    static make() {\n        this.onClass = 1;\n        return new Holder();\n    }\n}\n"
    )

    js_class = parse_class(js, "Holder")

    assert js_class is not None
    assert set(js_class.members) == {"own", "viaArrow", "make"}


def test_a_decorated_member_is_declared_on_its_own_line_not_the_decorator_s() -> None:
    js = "class Store {\n    @action\n    add(x) {\n        return x;\n    }\n}\n"

    js_class = parse_class(js, "Store")

    assert js_class is not None
    assert js_class.members["add"].line == 2
    assert js_class.bodies["add"].lstrip().startswith("add(x)")


def test_a_class_body_element_the_reader_does_not_know_opens_the_class(monkeypatch: pytest.MonkeyPatch) -> None:
    import copy

    from domain.rules import js_classes

    js = "class Future {\n    known() {\n        return 1;\n    }\n}\n"
    program = copy.deepcopy(js_classes._parse_program(js))
    body = program["body"][0]["body"]["body"]
    body.append({**body[0], "type": "ClassFutureElement"})
    monkeypatch.setattr(js_classes, "_parse_program", lambda _js: program)

    js_class = parse_class(js, "Future")

    assert js_class is not None
    assert js_class.open
    assert "known" in js_class.members


def test_a_static_method_is_left_out_of_the_catalog(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    (models / "Concept.js").write_text(
        'import BaseEntity from "./BaseEntity";\n\nclass Concept extends BaseEntity {\n'
        "    static create(name) {\n        return new Concept();\n    }\n\n"
        "    get name() {\n        return this.that.name;\n    }\n}\n\nexport default Concept;\n",
        encoding="utf-8",
    )
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    rows = json.loads((root / "helpers" / "entities" / "concept.json").read_text())
    assert [row["name"] for row in rows] == ["Concept.name"]


def test_a_class_that_reads_with_no_members_leaves_its_catalog_unchanged_even_when_pruning(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    before = (root / "helpers" / "entities" / "concept.json").read_text()
    (models / "Concept.js").write_text(
        'import BaseEntity from "./BaseEntity";\n\nclass Concept extends BaseEntity {}\n\nexport default Concept;\n',
        encoding="utf-8",
    )

    assert cmd_sync(models, root, rules_config, prune=True) == 2
    assert (root / "helpers" / "entities" / "concept.json").read_text() == before


def test_what_a_method_returns_is_read_through_new_a_local_a_field_or_an_object_key() -> None:
    js = (
        "class Maker {\n"
        "    constructor() {\n        this.cached = new Cached();\n    }\n\n"
        "    direct() {\n        return new Direct(1);\n    }\n\n"
        "    bare() {\n        return new Bare;\n    }\n\n"
        "    viaLocal() {\n        const made = new Local();\n        return made;\n    }\n\n"
        "    viaField() {\n        return this.cached;\n    }\n\n"
        "    viaKey() {\n        const holder = { item: new Keyed() };\n        return holder.item;\n    }\n\n"
        "    otherLocal() {\n        return made;\n    }\n}\n"
    )

    js_class = parse_class(js, "Maker")

    assert js_class is not None
    assert js_class.returns_class == {
        "direct": "Direct", "bare": "Bare", "viaLocal": "Local", "viaField": "Cached", "viaKey": "Keyed",
    }


def test_parameters_after_characters_outside_the_basic_plane_are_read_whole() -> None:
    js = 'class Emoji {\n    label = "🙂🙂";\n    greet(name, { polite = true }) {\n        return name;\n    }\n}\n'

    js_class = parse_class(js, "Emoji")

    assert js_class is not None
    assert js_class.members["greet"].params == "name, { polite = true }"


def test_a_method_that_needs_app_services_is_never_suggested_for_a_typo() -> None:
    entry = {"source": "openchs-models", "extends": None, "open": False, "returns_self": [], "returns": {}}
    members = ClassMembers(
        classes={"Encounter": {**entry, "members": {"getValueForDisplay": METHOD, "getObservationValue": METHOD},
                               "needs_services": ["getValueForDisplay"]}},
        rules_config_exports={},
    )

    assert members.callable_names("Encounter") == ["getObservationValue"]


def test_a_getter_s_return_class_is_read_from_the_getter_not_its_setter() -> None:
    js = (
        "class Holder {\n"
        "    get condition() {\n        const made = new RuleCondition();\n        return made;\n    }\n\n"
        "    set condition(value) {\n        const made = value;\n    }\n}\n"
    )

    js_class = parse_class(js, "Holder")

    assert js_class is not None
    assert js_class.returns_class == {"condition": "RuleCondition"}


def test_a_member_s_body_is_cut_where_javascript_breaks_lines() -> None:
    js = "class Paged {\n    // page\x0cbreak\x0bhere\n    first() {\n        return 1;\n    }\n\n    second(x) {\n        return x;\n    }\n}\n"

    js_class = parse_class(js, "Paged")

    assert js_class is not None
    assert js_class.bodies["second"] == "    second(x) {\n        return x;\n    }"
    assert js_class.members["second"].line == 6


def test_enrich_without_the_javascript_reader_fails_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from domain.rules import js_classes

    models, _rules_config = _sources(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unused-by-this-test")
    monkeypatch.setattr(js_classes.shutil, "which", lambda _name: None)

    assert kb_cli.cmd_enrich_use_when(models, _catalog_root(tmp_path, []), batch_size=1, dry_run=True) == 2


def test_a_member_list_with_a_malformed_class_entry_is_not_used(tmp_path: Path) -> None:
    path = tmp_path / "class_members.json"
    path.write_text(json.dumps({
        "rules_config_exports": {},
        "classes": {"Individual": {"source": "openchs-models", "extends": None, "members": {}, "returns_self": []}},
    }), encoding="utf-8")

    assert read_class_members(path) is None


# ── One export resolver for every module ─────────────────────────────────────


def test_a_class_behind_nested_export_stars_is_recorded(tmp_path: Path) -> None:
    models, rules_config = _rules_config_with(tmp_path, "export * from './src/rules/outer';\n", {
        "src/rules/outer.js": "export * from './inner';\n",
        "src/rules/inner/index.js": "export * from './deep';\nexport default class Hidden {\n    no() {}\n}\n",
        "src/rules/inner/deep.js": "export class Deep {\n    go() {\n        return 1;\n    }\n}\n",
    })
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    data = json.loads((root / "class_members.json").read_text())
    assert data["rules_config_exports"]["Deep"] == "Deep"
    assert data["classes"]["Deep"]["members"] == {"go": METHOD}
    assert "Hidden" not in data["classes"] and "default" not in data["rules_config_exports"]


def test_classes_rules_js_declares_or_imports_and_exports_itself_are_recorded(tmp_path: Path) -> None:
    models, rules_config = _rules_config_with(
        tmp_path,
        "import Imported from './src/rules/Imported';\nexport { Imported };\n"
        "export class Local {\n    run() {\n        return 1;\n    }\n}\n",
        {"src/rules/Imported.js": "class Imported {\n    go() {}\n}\nexport default Imported;\n"},
    )
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    exports = json.loads((root / "class_members.json").read_text())["rules_config_exports"]
    assert exports["Imported"] == "Imported"
    assert exports["Local"] == "Local"


def test_a_class_exported_through_an_alias_is_recorded_and_an_alias_loop_is_not_a_class(tmp_path: Path) -> None:
    models, rules_config = _rules_config_with(
        tmp_path,
        "class Base {\n    run() {\n        return 1;\n    }\n}\nconst Middle = Base;\nconst Aliased = Middle;\n"
        "const first = second;\nconst second = first;\nexport { Aliased, first };\n",
        {},
    )
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    exports = json.loads((root / "class_members.json").read_text())["rules_config_exports"]
    assert exports["Aliased"] == "Base"
    assert "first" not in exports


@pytest.mark.parametrize(
    "files",
    [
        {"src/rules/outer.js": "export * from './nowhere';\n"},
        {"src/rules/outer.js": "export * from './outer';\n"},
        {"src/rules/outer.js": "export * from \"./broken\";\n", "src/rules/broken.js": "export class {\n"},
    ],
)
def test_a_nested_export_star_that_cannot_be_followed_fails_and_keeps_the_previous_classes(
    tmp_path: Path, files: dict[str, str],
) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    before = json.loads((root / "class_members.json").read_text())["rules_config_exports"]
    (rules_config / "rules.js").write_text(_RULES_JS + "export * from './src/rules/outer';\n", encoding="utf-8")
    for relative, js in files.items():
        (rules_config / relative).write_text(js, encoding="utf-8")

    assert cmd_sync(models, root, rules_config) == 2

    assert json.loads((root / "class_members.json").read_text())["rules_config_exports"] == before


# ── Failures raised on the way ────────────────────────────────────────────────


@pytest.mark.parametrize("error", [OSError("disk gone"), RuntimeError("node crashed")])
def test_any_error_raised_during_sync_ends_the_command_with_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception,
) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(kb_cli, "_health_modules_part", fail)
    monkeypatch.setattr(kb_cli, "_SOURCE_PARTS", tuple(
        dataclasses.replace(part, read=fail) if part.name == "avni-health-modules" else part
        for part in kb_cli._SOURCE_PARTS
    ))

    assert kb_cli.main(["sync", "--source", str(models), "--root", str(root), "--rules-config", str(rules_config)]) == 2
    assert "sync stopped" in caplog.text and "re-run sync" in caplog.text


def test_any_error_raised_during_enrich_ends_the_command_with_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> int:
        raise subprocess.TimeoutExpired("node", 120)

    monkeypatch.setattr(kb_cli, "cmd_enrich_use_when", fail)

    assert kb_cli.main(["enrich-use-when", "--root", str(tmp_path)]) == 2


# ── imports values from avni-health-modules ──────────────────────────────────


def test_the_imports_values_are_recorded_as_classes_with_their_members(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    data = json.loads((root / "class_members.json").read_text())
    assert data["imports_classes"] == {"common": "imports.common", "motherCalculations": "imports.motherCalculations"}
    assert data["classes"]["imports.common"]["members"] == {"addDays": METHOD, "defaultUnit": FIELD, "isNil": METHOD}
    assert data["classes"]["imports.common"]["open"] is False
    assert data["classes"]["imports.motherCalculations"]["members"] == {
        "gestationalAge": METHOD, "lastMenstrualPeriodConceptName": FIELD, "lmp": METHOD,
    }
    assert data["sources"]["avni-health-modules"] == "0.0.28"
    members = read_class_members(root / "class_members.json")
    assert members.imports_class("common") == "imports.common"
    assert members.kind("imports.common", "addDays") == METHOD


@pytest.mark.parametrize(
    ("relative", "js"),
    [
        ("src/index.js", "import common from './health_modules/common.js';\nmodule.exports = {common};\n"),
        ("src/health_modules/common.js", "const common = {addDays: () => 1};\nexport default common;\n"),
        ("src/health_modules/mother/calculations.js", "export * from './missing';\n"),
    ],
)
def test_an_imports_value_that_cannot_be_read_fails_and_keeps_the_previous_part(
    tmp_path: Path, relative: str, js: str,
) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    before = json.loads((root / "class_members.json").read_text())
    (tmp_path / "avni-health-modules" / relative).write_text(js, encoding="utf-8")

    assert cmd_sync(models, root, rules_config) == 2

    after = json.loads((root / "class_members.json").read_text())
    assert after["imports_classes"] == before["imports_classes"]
    assert after["classes"]["imports.common"] == before["classes"]["imports.common"]
    assert after["classes"]["imports.motherCalculations"] == before["classes"]["imports.motherCalculations"]


@pytest.mark.parametrize("option", ["--health-modules", "--avni-client"])
def test_a_checkout_path_given_that_is_not_one_fails_and_keeps_the_previous_part(tmp_path: Path, option: str) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    before = json.loads((root / "class_members.json").read_text())

    assert kb_cli.main([
        "sync", "--source", str(models), "--root", str(root), "--rules-config", str(rules_config),
        option, str(tmp_path / "not-a-checkout"),
    ]) == 2

    after = json.loads((root / "class_members.json").read_text())
    for key in ("imports_classes", "rule_scope_globals", "rule_runner_names"):
        assert after[key] == before[key]


def test_a_sync_that_would_record_no_imports_classes_or_rule_scope_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    models, rules_config = _sources(tmp_path)
    monkeypatch.setattr(kb_cli, "_HEALTH_MODULES_DEFAULT", tmp_path / "missing")
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 2

    monkeypatch.setattr(kb_cli, "_HEALTH_MODULES_DEFAULT", tmp_path / "avni-health-modules")
    monkeypatch.setattr(kb_cli, "_AVNI_CLIENT_DEFAULT", tmp_path / "missing")
    root = _catalog_root(tmp_path / "second", [])

    assert cmd_sync(models, root, rules_config) == 2


def test_a_kept_part_drops_an_imports_key_whose_class_it_does_not_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    path = root / "class_members.json"
    data = json.loads(path.read_text())
    data["imports_classes"]["ghost"] = "imports.ghost"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(kb_cli, "_HEALTH_MODULES_DEFAULT", tmp_path / "missing")

    assert cmd_sync(models, root, rules_config) == 0

    assert json.loads(path.read_text())["imports_classes"] == {
        "common": "imports.common", "motherCalculations": "imports.motherCalculations",
    }
    assert read_class_members(path).imports_class("common") == "imports.common"


def test_a_rule_runner_that_cannot_be_parsed_fails_and_keeps_the_previous_names(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    before = json.loads((root / "class_members.json").read_text())
    (tmp_path / "avni-client" / kb_cli._RULE_RUNNER).write_text("class RuleEvaluationService {\n", encoding="utf-8")

    assert cmd_sync(models, root, rules_config) == 2

    assert json.loads((root / "class_members.json").read_text())["rule_runner_names"] == before["rule_runner_names"]


def test_a_member_list_whose_imports_key_names_an_unrecorded_class_is_not_used(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])
    assert cmd_sync(models, root, rules_config) == 0
    path = root / "class_members.json"
    data = json.loads(path.read_text())
    data["imports_classes"]["ghost"] = "imports.ghost"
    path.write_text(json.dumps(data), encoding="utf-8")

    assert read_class_members(path) is None


@pytest.mark.parametrize(
    "body",
    [
        "    this[name] = () => 1;\n",
        "    Object.assign(this, defaults);\n",
    ],
)
def test_a_constructor_function_that_adds_members_at_runtime_is_open(body: str) -> None:
    js = f"function C(name, defaults) {{\n    this.known = () => 1;\n{body}}}\nexport default new C();\n"

    js_class = kb_cli.constructor_members(js, "C")

    assert js_class.members["known"].kind == METHOD
    assert js_class.open


def test_a_constructor_function_reached_through_its_prototype_is_open_and_nested_this_is_ignored() -> None:
    js = (
        "function C() {\n    this.a = function () {\n        this.inner = 1;\n    };\n    this.b = 2;\n}\n"
        "C.prototype.c = () => 3;\n"
    )

    js_class = kb_cli.constructor_members(js, "C")

    assert {name: member.kind for name, member in js_class.members.items()} == {"a": METHOD, "b": FIELD}
    assert js_class.open


# ── Names a rule can see, from avni-client ───────────────────────────────────


def test_the_rule_runner_s_names_and_the_app_s_globals_are_recorded(tmp_path: Path) -> None:
    models, rules_config = _sources(tmp_path)
    root = _catalog_root(tmp_path, [])

    assert cmd_sync(models, root, rules_config) == 0

    data = json.loads((root / "class_members.json").read_text())
    assert data["rule_scope_globals"] == ["ruleServiceLibraryInterfaceForSharingModules"]
    names = set(data["rule_runner_names"])
    assert {"_", "moment", "rulesConfig", "getImports", "RuleEvaluationService"} <= names
    assert {"entity", "entityName", "form", "ruleFunc", "ruleServiceLibraryInterfaceForSharingModules", "e"} <= names
    assert "notVisibleToRules" not in names


# ── Curated examples ──────────────────────────────────────────────────────────


def test_an_example_whose_rule_throws_is_not_ingested_and_its_old_file_is_removed(tmp_path: Path) -> None:
    import openpyxl

    good = '"use strict";\n({params, imports}) => {\n  const decisions = params.decisions;\n  return decisions;\n};\n'
    broken = good.replace("const decisions = params.decisions;\n  ", "")
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Decision rule (curated)"
    sheet.append(["ORG name", "Form name", "Rule", "Prompt"])
    sheet.append(["Org", "Good Form", good, "keep the decisions"])
    sheet.append(["Org", "Broken Form", broken, "keep the decisions"])
    xlsx = tmp_path / "curated.xlsx"
    workbook.save(xlsx)
    root = tmp_path / "rules"
    stale = root / "examples" / "decisionRule" / "org_broken_form.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("an earlier, broken example", encoding="utf-8")

    assert kb_cli.cmd_ingest_examples(xlsx, "Decision rule (curated)", root, "decisionRule") == 0

    assert (root / "examples" / "decisionRule" / "org_good_form.md").exists()
    assert not stale.exists()
