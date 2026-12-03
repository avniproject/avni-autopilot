"""The members of the classes a rule calls, as `avni-rules-kb sync` records
them from avni-models (openchs-models), rules-config and avni-health-modules,
and the names a rule may use without declaring them, from avni-client.

The rule checker reads this to tell a property from a method, to find calls
to members a class does not have, and to find names a rule never declares.
The file is a committed snapshot; there is no runtime dependency on any
source repo.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from domain.rules.js_classes import FIELD, GETTER, SETTER, STATIC, STATIC_FIELD

log = logging.getLogger(__name__)

CLASS_MEMBERS_FILE = "class_members.json"
# The one file the rule checker reads; `sync --root <dir>` writes elsewhere
# only for staging.
DEFAULT_CLASS_MEMBERS_PATH = Path(__file__).resolve().parents[3] / "resources" / "rules" / CLASS_MEMBERS_FILE
# Hand-kept catalogs of the `imports.*` namespaces, beside the member list.
_IMPORTS_CATALOG_DIR = Path("helpers") / "imports"
_CALLED_NAME = re.compile(r"\.([A-Za-z_$][\w$]*)\s*\(")

RECORD_SOURCE = "openchs-models"
PROPERTY_KINDS: frozenset[str] = frozenset({GETTER, SETTER, FIELD})
# Every JS object inherits these from Object.prototype.
_OBJECT_METHODS: frozenset[str] = frozenset({
    "constructor", "hasOwnProperty", "isPrototypeOf", "propertyIsEnumerable",
    "toLocaleString", "toString", "valueOf",
})


# The keys every class entry needs, and their JSON types.
_ENTRY_SHAPE: dict[str, type] = {"members": dict, "returns_self": list, "returns": dict}


@dataclass(frozen=True)
class ClassMembers:
    classes: dict[str, dict]
    rules_config_exports: dict[str, str]
    # Functions the `imports.*` namespaces offer (`motherCalculations.dateOfBirth(...)`).
    namespace_functions: frozenset[str] = frozenset()
    # `imports` key → the class recorded for its value (`common` → `imports.common`).
    imports_classes: dict[str, str] = field(default_factory=dict)
    # Globals the field app sets, and names its rule runner declares (seen by
    # a rule only where `eval` runs in the runner's scope). `rule_runner_names`
    # is empty when the member list has no avni-client part.
    rule_scope_globals: frozenset[str] = frozenset()
    rule_runner_names: frozenset[str] = frozenset()
    # Getter names of the avni-models record classes that are a method on no
    # class and no namespace: calling one throws whatever record it is read on.
    record_property_names: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        getters: set[str] = set()
        callables: set[str] = set()
        for entry in self.classes.values():
            for name, kind in entry["members"].items():
                if kind == GETTER and entry.get("source") == RECORD_SOURCE:
                    getters.add(name)
                elif kind not in PROPERTY_KINDS:
                    callables.add(name)
        object.__setattr__(self, "record_property_names", frozenset(getters - callables - self.namespace_functions - _OBJECT_METHODS))

    def kind(self, class_name: str, member: str) -> str | None:
        """Kind of `member` on an instance of `class_name` (parents included),
        or None when the instance has no such member. A static lives on its
        class, so it never hides an instance member a parent declares; it is
        returned only when no class in the lineage has an instance member of
        that name."""
        static_kind: str | None = None
        for owner in self._lineage(class_name):
            kind = self.classes[owner]["members"].get(member)
            if kind in (STATIC, STATIC_FIELD):
                static_kind = static_kind or kind
            elif kind is not None:
                return kind
        if member in _OBJECT_METHODS:
            return "method"
        return static_kind

    def result_class(self, class_name: str, member: str) -> str | None:
        """Class of what reading or calling `member` returns, when the source
        shows it: the class itself for a chaining member, or a known class."""
        for owner in self._lineage(class_name):
            entry = self.classes[owner]
            if member in entry["returns_self"]:
                return class_name
            returned = entry["returns"].get(member)
            if returned is not None:
                return returned if returned in self.classes else None
            if member in entry["members"]:
                return None
        return None

    def is_open(self, class_name: str) -> bool:
        """Whether an instance can have members the source does not declare
        (the class or a parent adds them at runtime), so a missing name is
        not proof the member is missing."""
        return any(self.classes[owner].get("open", False) for owner in self._lineage(class_name))

    def callable_names(self, class_name: str) -> list[str]:
        """Public methods an instance of `class_name` has that a rule can call
        (not one taking an app service, which a rule is never given), for
        suggesting the intended name after a typo."""
        names: set[str] = set()
        for owner in self._lineage(class_name):
            entry = self.classes[owner]
            needs_services = set(entry.get("needs_services", ()))
            names.update(
                name for name, kind in entry["members"].items()
                if kind == "method" and not name.startswith("_") and name not in needs_services
            )
        return sorted(names)

    def rules_config_class(self, export_name: str) -> str | None:
        return self.rules_config_exports.get(export_name)

    def imports_class(self, key: str) -> str | None:
        return self.imports_classes.get(key)

    def is_known(self, class_name: str) -> bool:
        """True when the class and every class it extends were recorded, so
        a member missing from them is really missing. A parent sync could
        not read would hide every inherited member."""
        lineage = list(self._lineage(class_name))
        if not lineage:
            return False
        parent = self.classes[lineage[-1]].get("extends")
        return parent is None

    def lineage(self, class_name: str) -> list[str]:
        """`class_name` and the classes it extends, nearest first."""
        return list(self._lineage(class_name))

    def _lineage(self, class_name: str):
        seen: set[str] = set()
        current: str | None = class_name
        while current is not None and current in self.classes and current not in seen:
            seen.add(current)
            yield current
            current = self.classes[current].get("extends")


# Last member list read, keyed by the modification times of the list and of
# the `imports` catalogs it reads: a rewritten file is read again.
_last_loaded: tuple[tuple, ClassMembers] | None = None
# The last missing or unreadable state logged, so a failure is logged once
# until the file changes rather than on every rule checked.
_last_failure: tuple | None = None


def load_class_members(path: Path = DEFAULT_CLASS_MEMBERS_PATH) -> ClassMembers | None:
    """The member list at `path`, or None (logged) when it is missing or
    unreadable, so the one check that needs it is skipped rather than every
    rule write failing."""
    global _last_loaded, _last_failure
    try:
        imports_dir = path.parent / _IMPORTS_CATALOG_DIR
        key = (
            path, path.stat().st_mtime_ns,
            tuple((catalog.name, catalog.stat().st_mtime_ns) for catalog in sorted(imports_dir.glob("*.json"))),
        )
    except OSError as exc:
        if _last_failure != (path, None):
            log.error(f"class member list {path} could not be read ({exc}); the member-call check is skipped")
            _last_failure = (path, None)
        return None
    if _last_loaded is not None and _last_loaded[0] == key:
        return _last_loaded[1]
    if _last_failure == key:
        return None
    members = read_class_members(path)
    if members is None:
        _last_failure = key
        return None
    _last_loaded, _last_failure = (key, members), None
    return members


def read_class_members(path: Path) -> ClassMembers | None:
    """The member list at `path`, read now; None (logged) when unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        for name, entry in data["classes"].items():
            malformed = [key for key, kind in _ENTRY_SHAPE.items() if not isinstance(entry.get(key), kind)]
            if malformed:
                raise ValueError(f"class {name} has no valid {', '.join(malformed)}")
        imports_classes = data.get("imports_classes", {})
        if not isinstance(imports_classes, dict) or any(
            not isinstance(key, str) or cls not in data["classes"] for key, cls in imports_classes.items()
        ):
            raise ValueError("imports_classes must map each key to a recorded class")
        scope = {key: data.get(key, []) for key in ("rule_scope_globals", "rule_runner_names")}
        for key, names in scope.items():
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                raise ValueError(f"{key} must be a list of names")
        members = ClassMembers(
            classes=data["classes"],
            rules_config_exports=data["rules_config_exports"],
            namespace_functions=_namespace_functions(path.parent / _IMPORTS_CATALOG_DIR),
            imports_classes=imports_classes,
            rule_scope_globals=frozenset(scope["rule_scope_globals"]),
            rule_runner_names=frozenset(scope["rule_runner_names"]),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.error(f"class member list {path} could not be read ({exc}); the member-call check is skipped")
        return None
    return members


def _namespace_functions(imports_dir: Path) -> frozenset[str]:
    """Names the `imports` catalogs show called (`.dateOfBirth(`)."""
    names: set[str] = set()
    for catalog in sorted(imports_dir.glob("*.json")):
        try:
            rows = json.loads(catalog.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning(f"could not read {catalog}: {exc}")
            continue
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                names.update(_CALLED_NAME.findall(str(row.get("signature", ""))))
    return frozenset(names)
