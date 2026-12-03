"""CLI for maintaining the rule knowledge base.

Day-to-day commands (porcelain):

  helpers           Refresh entity helpers end-to-end (sync + enrich-use-when
                    + rebuild). Use after pulling new avni-models source or
                    hand-editing helper files. Pass --skip-enrich to avoid
                    the Haiku cost.
  examples          Refresh one rule-kind's example corpus (ingest-examples
                    + rebuild). Use after editing one curated tab.
  examples-all      Ingest every wired RuleKind's curated tab from
                    `resources/rules/rules_ai_automation.xlsx` and rebuild
                    once. Use for first-time setup or after bulk edits
                    across tabs.

Surgical commands (plumbing, run individually when you know what you need):

  sync              Walk avni-models source and (re)generate per-entity helper
                    catalogs under resources/rules/helpers/entities/. Existing
                    `use_when` / `example_snippet` fields are preserved on a
                    merge by member name; every `signature` is written from
                    source (a getter without `()`). Static members are left
                    out (a rule cannot reach the class). A row whose member
                    the source no longer declares stops the sync for that
                    file unless --prune is passed. Also writes
                    class_members.json from avni-models, rules-config
                    (--rules-config), avni-health-modules (--health-modules)
                    and avni-client (--avni-client); without a checkout, that
                    source's part is kept from the previous file. Needs Node.
                    The rule checker reads only
                    resources/rules/class_members.json, so --root elsewhere
                    is for staging. Every failure exits 2.
  enrich-use-when   Read each method's body from the avni-models source and ask
                    Claude Haiku to write a one-sentence `use_when`. Skips any
                    method whose `use_when` is already non-empty. Needs Node.
  ingest-examples   Read the curated rules tab from the source xlsx and write
                    one Markdown file per row under
                    resources/rules/examples/<rule_kind>/. A row whose rule
                    the checker shows throws when it runs is skipped and its
                    earlier file removed.
  rebuild           Force a full re-embed of the helper + example catalogs into
                    resources/rules/.embeddings.json (Voyage).

Invoke either via the project script (`avni-rules-kb <cmd> ...`) or directly
(`python -m domain.rules.kb_cli <cmd> ...`). See
specs/VISIT_SCHEDULE_RULE_SDD.md §6.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import openpyxl
import yaml
from pydantic import BaseModel, Field

import config  # noqa: F401  — imported for the .env-loading side effect
from domain.rules.accessors import concept_accessor_call_regex
from domain.rules.class_members import (
    CLASS_MEMBERS_FILE,
    DEFAULT_CLASS_MEMBERS_PATH,
    RECORD_SOURCE,
)
from domain.rules.js_classes import (
    FIELD,
    GETTER,
    METHOD,
    STATIC,
    STATIC_FIELD,
    UNKNOWN,
    ClassMember,
    ExportValue,
    Instance,
    JsClass,
    JsReaderUnavailable,
    ModuleExports,
    ReExport,
    commonjs_object_exports,
    constructor_members,
    ensure_js_reader,
    eval_scope_names,
    import_path,
    module_exports,
    parse_class,
)
from domain.rules.knowledge_base import KnowledgeBase
from domain.rules.rule_spec import RuleKind, RuleResult, RuleSpec
from domain.rules.validator import (
    PROPERTY_CALLED_WARNING,
    UNDECLARED_NAME_WARNING,
    UNKNOWN_METHOD_WARNING,
    check,
)

log = logging.getLogger("rules.kb")


# ── Defaults ──────────────────────────────────────────────────────────────────

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AVNI_MODELS_DEFAULT = _REPO_ROOT.parent / "avni-models" / "src"
_RULES_CONFIG_DEFAULT = _REPO_ROOT.parent / "rules-config"
_HEALTH_MODULES_DEFAULT = _REPO_ROOT.parent / "avni-health-modules"
_AVNI_CLIENT_DEFAULT = _REPO_ROOT.parent / "avni-client"
_XLSX_DEFAULT = _REPO_ROOT / "resources" / "rules" / "rules_ai_automation.xlsx"
_CURATED_TAB_DEFAULT = "VS rule (curated)"
_RULES_ROOT = _REPO_ROOT / "resources" / "rules"


# ── Entry point ───────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="avni-rules-kb", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Sync per-entity helpers from avni-models source.")
    p_sync.add_argument("--source", type=Path, default=_AVNI_MODELS_DEFAULT)
    p_sync.add_argument("--root", type=Path, default=_RULES_ROOT)
    _add_checkout_options(p_sync)
    p_sync.add_argument("--prune", action="store_true", help=_PRUNE_HELP)

    p_ingest = sub.add_parser("ingest-examples",
                              help="Generate example markdown from the curated xlsx tab.")
    p_ingest.add_argument("--xlsx", type=Path, default=_XLSX_DEFAULT)
    p_ingest.add_argument("--tab", type=str, default=_CURATED_TAB_DEFAULT)
    p_ingest.add_argument("--root", type=Path, default=_RULES_ROOT)
    p_ingest.add_argument("--rule-kind", type=str, default=RuleKind.VISIT_SCHEDULE.value,
                          help="Subdirectory under examples/ and frontmatter value.")

    p_rebuild = sub.add_parser("rebuild", help="Re-embed the catalog into the cache.")
    p_rebuild.add_argument("--root", type=Path, default=_RULES_ROOT)

    p_enrich = sub.add_parser(
        "enrich-use-when",
        help="Populate empty use_when fields by asking Claude Haiku to read each method's body.",
    )
    p_enrich.add_argument("--source", type=Path, default=_AVNI_MODELS_DEFAULT)
    p_enrich.add_argument("--root", type=Path, default=_RULES_ROOT)
    p_enrich.add_argument("--batch-size", type=int, default=20,
                          help="How many methods to annotate per Haiku call.")
    p_enrich.add_argument("--dry-run", action="store_true",
                          help="Print proposed annotations without writing.")

    # ── Composite porcelain commands ─────────────────────────────────────────
    p_helpers = sub.add_parser(
        "helpers",
        help="Refresh entity helpers end-to-end (sync + enrich-use-when + rebuild).",
    )
    p_helpers.add_argument("--source", type=Path, default=_AVNI_MODELS_DEFAULT)
    p_helpers.add_argument("--root", type=Path, default=_RULES_ROOT)
    _add_checkout_options(p_helpers)
    p_helpers.add_argument("--prune", action="store_true", help=_PRUNE_HELP)
    p_helpers.add_argument("--batch-size", type=int, default=20,
                           help="Methods per Haiku call during enrich.")
    p_helpers.add_argument("--skip-enrich", action="store_true",
                           help="Skip Haiku annotation (saves API cost on a quick sync).")

    p_examples = sub.add_parser(
        "examples",
        help="Refresh example corpus end-to-end (ingest-examples + rebuild).",
    )
    p_examples.add_argument("--xlsx", type=Path, default=_XLSX_DEFAULT)
    p_examples.add_argument("--tab", type=str, default=_CURATED_TAB_DEFAULT)
    p_examples.add_argument("--root", type=Path, default=_RULES_ROOT)
    p_examples.add_argument("--rule-kind", type=str,
                            default=RuleKind.VISIT_SCHEDULE.value,
                            help="Subdirectory under examples/ and frontmatter value.")

    p_examples_all = sub.add_parser(
        "examples-all",
        help="Ingest curated tabs for every wired RuleKind and rebuild once.",
    )
    p_examples_all.add_argument("--xlsx", type=Path, default=_XLSX_DEFAULT)
    p_examples_all.add_argument("--root", type=Path, default=_RULES_ROOT)

    args = parser.parse_args(argv)

    if args.cmd == "sync":
        return _stop_cleanly("sync", lambda: cmd_sync(
            args.source, args.root, args.rules_config, prune=args.prune,
            health_modules=args.health_modules, avni_client=args.avni_client,
        ))
    if args.cmd == "ingest-examples":
        return cmd_ingest_examples(args.xlsx, args.tab, args.root, args.rule_kind)
    if args.cmd == "rebuild":
        return cmd_rebuild(args.root)
    if args.cmd == "enrich-use-when":
        return _stop_cleanly("enrich-use-when", lambda: cmd_enrich_use_when(
            args.source, args.root, args.batch_size, args.dry_run,
        ))
    if args.cmd == "helpers":
        return _stop_cleanly("helpers", lambda: cmd_helpers(
            args.source, args.root, args.rules_config, args.batch_size, args.skip_enrich, prune=args.prune,
            health_modules=args.health_modules, avni_client=args.avni_client,
        ))
    if args.cmd == "examples":
        return cmd_examples(args.xlsx, args.tab, args.root, args.rule_kind)
    if args.cmd == "examples-all":
        return cmd_examples_all(args.xlsx, args.root)
    parser.error(f"unknown command: {args.cmd!r}")
    return 2


def _add_checkout_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--rules-config", type=Path, default=None, help=_checkout_help("rules-config"))
    parser.add_argument("--health-modules", type=Path, default=None, help=_checkout_help("avni-health-modules"))
    parser.add_argument("--avni-client", type=Path, default=None, help=_checkout_help("avni-client"))


def _stop_cleanly(command: str, run: Callable[[], int]) -> int:
    """Run a command that writes catalogs; any error it raises (Node
    crashing or timing out, a file that cannot be read) ends it with exit 2
    and says what to do, like every failure it reports itself."""
    try:
        return run()
    except Exception as exc:  # noqa: BLE001 — the command line's one failure boundary
        log.error(
            f"{command} stopped: {exc!r}. Files it wrote before stopping may not match each other: fix the "
            f"cause, re-run {command}, then `avni-rules-kb rebuild` so the embedding cache matches the catalog"
        )
        return 2


# Each RuleKind's curated tab inside
# `resources/rules/rules_ai_automation.xlsx`. See FORM_LEVEL_RULES_SDD §7
# and FIELD_AND_PAGE_VISIBILITY_RULES_SDD §7.
_INGEST_MANIFEST: dict[RuleKind, str] = {
    RuleKind.VISIT_SCHEDULE: "VS rule (curated)",
    RuleKind.VALIDATION:     "Validation rule (curated)",
    RuleKind.EDIT_FORM:      "Edit form rule (curated)",
    RuleKind.DECISION:       "Decision rule (curated)",
    RuleKind.FORM_ELEMENT:   "Field rules (curated)",
}


# ── Porcelain: composite commands that orchestrate the surgical ones ─────────


def cmd_helpers(
    source: Path, root: Path, rules_config: Path | None, batch_size: int, skip_enrich: bool, prune: bool = False,
    health_modules: Path | None = None, avni_client: Path | None = None,
) -> int:
    """End-to-end helper refresh: sync → enrich-use-when → rebuild.

    Use after pulling new avni-models source or hand-editing helper files.
    Pass `--skip-enrich` to avoid the Haiku cost when you only want a fast
    sync + rebuild (e.g. when you'll annotate manually later).

    Each step exits non-zero on a hard failure; the chain stops at the first
    failing step so you can fix and retry without re-running successful work.
    """
    log.info("helpers: step 1/3 — sync from avni-models")
    rc = cmd_sync(source, root, rules_config, prune=prune, health_modules=health_modules, avni_client=avni_client)
    if rc:
        log.error("helpers: sync failed; stopping")
        return rc

    if skip_enrich:
        log.info("helpers: step 2/3 — enrich-use-when SKIPPED (--skip-enrich)")
    else:
        log.info("helpers: step 2/3 — enrich-use-when via Haiku")
        rc = cmd_enrich_use_when(source, root, batch_size, dry_run=False)
        if rc:
            log.error("helpers: enrich-use-when failed; stopping")
            return rc

    log.info("helpers: step 3/3 — rebuild embedding cache")
    rc = cmd_rebuild(root)
    if rc:
        log.error("helpers: rebuild failed")
        return rc

    log.info("helpers: done")
    return 0


def cmd_examples(xlsx: Path, tab: str, root: Path, rule_kind: str) -> int:
    """End-to-end example refresh: ingest-examples → rebuild.

    Use after editing the curated rules xlsx tab. Cheap to re-run — the
    rebuild step is content-hash-based, so unchanged examples are not
    re-embedded.
    """
    log.info("examples: step 1/2 — ingest-examples from xlsx")
    rc = cmd_ingest_examples(xlsx, tab, root, rule_kind)
    if rc:
        log.error("examples: ingest failed; stopping")
        return rc

    log.info("examples: step 2/2 — rebuild embedding cache")
    rc = cmd_rebuild(root)
    if rc:
        log.error("examples: rebuild failed")
        return rc

    log.info("examples: done")
    return 0


def cmd_examples_all(xlsx: Path, root: Path) -> int:
    """Ingest curated tabs for every wired RuleKind and rebuild once.

    Iterates `_INGEST_MANIFEST`, calling `cmd_ingest_examples` for each
    rule kind / tab pair. Skips any kind whose tab is missing from the
    workbook (logged as a warning). Single `cmd_rebuild` at the end —
    avoids re-embedding the catalog four times.

    See FORM_LEVEL_RULES_SDD §7.
    """
    if not xlsx.exists():
        log.error(f"xlsx not found: {xlsx}")
        return 2

    total_kinds = len(_INGEST_MANIFEST)
    for i, (kind, tab) in enumerate(_INGEST_MANIFEST.items(), start=1):
        log.info(f"examples-all: step {i}/{total_kinds + 1} — {kind.value} from tab {tab!r}")
        rc = cmd_ingest_examples(xlsx, tab, root, kind.value)
        if rc:
            log.warning(
                f"examples-all: ingest failed for {kind.value!r} "
                f"(tab {tab!r}); continuing with remaining kinds"
            )

    log.info(f"examples-all: step {total_kinds + 1}/{total_kinds + 1} — rebuild embedding cache")
    rc = cmd_rebuild(root)
    if rc:
        log.error("examples-all: rebuild failed")
        return rc

    log.info("examples-all: done")
    return 0


# ── `sync` ────────────────────────────────────────────────────────────────────

# Maps avni-models class names to (catalog file name, JS variable used in signatures).
_ENTITY_CLASSES: list[tuple[str, str, str]] = [
    ("Individual",       "individual.json",        "individual"),
    ("ProgramEnrolment", "program_enrolment.json", "programEnrolment"),
    ("ProgramEncounter", "program_encounter.json", "programEncounter"),
    ("AbstractEncounter","abstract_encounter.json","encounter"),
    ("Observation",      "observation.json",       "observation"),
    ("Concept",          "concept.json",           "concept"),
]


def cmd_sync(
    source: Path, root: Path, rules_config: Path | None, prune: bool = False,
    health_modules: Path | None = None, avni_client: Path | None = None,
) -> int:
    """Walk avni-models JS files and update the per-entity helper catalogs,
    then write the class member list the rule checker reads, with the parts
    the rules-config, avni-health-modules and avni-client checkouts give.

    Every failure returns 2 and names what was left unchanged:
    - Node or the JavaScript parser is not installed, or a record class or one
      of its parents cannot be read: nothing is written;
    - an entity class file is missing or cannot be read, or reads with no
      members: its catalog file is left as it is rather than emptied;
    - a catalog row names a member the source no longer declares: that file
      is left as it is unless `prune`, since the row may be a member the
      reader missed and its hand-written notes would be lost;
    - a checkout cannot be fully read (an export that cannot be followed or
      recorded, a module that does not parse), or a path given for it is not
      a checkout: its part is kept from the previous member list;
    - a part would be empty (no previous member list at the output path or
      at the one the checker reads);
    - anything else raised on the way (`_stop_cleanly` turns it into 2 on
      the command line).
    With no path given for a checkout and none at its default path, its part
    is kept from the previous member list, with a warning.
    """
    if not source.exists():
        log.error(f"avni-models source not found: {source}")
        return 2
    try:
        ensure_js_reader()
    except JsReaderUnavailable as exc:
        log.error(f"cannot read JavaScript sources: {exc}; nothing written")
        return 2
    record_classes = _record_class_catalog(source)
    broken = _incomplete_record_classes(record_classes)
    if broken:
        log.error(
            f"record class(es) or their parents could not be read: {broken}; nothing written "
            f"(the rule checker skips a class whose parents are missing)"
        )
        return 2

    entities_dir = root / "helpers" / "entities"
    entities_dir.mkdir(parents=True, exist_ok=True)

    total_methods = 0
    failed = False
    written: list[str] = []
    for class_name, file_name, var_name in _ENTITY_CLASSES:
        js_path = source / f"{class_name}.js"
        try:
            js_class = parse_class(js_path.read_text(encoding="utf-8"), class_name)
        except OSError as exc:
            log.error(f"could not read {js_path}: {exc}; {file_name} left unchanged")
            failed = True
            continue
        if js_class is None or not js_class.members:
            log.error(f"no members of class {class_name} could be read from {js_path}; {file_name} left unchanged")
            failed = True
            continue
        members = _public_members(js_class)

        out_path = entities_dir / file_name
        existing = _load_existing_helpers(out_path)
        merged, missing = _merge_helpers(class_name, var_name, members, existing, js_class)
        if missing and not prune:
            log.error(
                f"{class_name}: {len(missing)} catalog row(s) name a member the source does not declare: "
                f"{missing}; {file_name} left unchanged. Check the source, then re-run with --prune to drop them."
            )
            failed = True
            continue
        if missing:
            log.warning(f"{class_name}: pruned {len(missing)} row(s) not in source: {missing}")
        out_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        written.append(file_name)
        log.info(f"{file_name}: {len(merged)} method(s) ({len(members)} from source)")
        total_methods += len(merged)
    log.info(f"sync done — {total_methods} total method(s) across entities/")
    if failed and written:
        log.error(
            f"sync failed after writing {written}; fix the files named above, re-run sync, then "
            f"`avni-rules-kb rebuild` so the embedding cache matches the catalog"
        )

    out_path = root / CLASS_MEMBERS_FILE
    checkouts = {"rules-config": rules_config, _HEALTH_MODULES_SOURCE: health_modules, "avni-client": avni_client}
    parts: dict[str, _Part] = {}
    for part_source in _SOURCE_PARTS:
        parts[part_source.name], part_failed = _source_part(
            part_source, checkouts[part_source.name], out_path, record_classes,
        )
        failed = failed or part_failed
    catalog = _class_member_catalog(source, record_classes, parts)
    out_path.write_text(json.dumps(catalog, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    log.info(f"{CLASS_MEMBERS_FILE}: {len(catalog['classes'])} class(es)")
    if out_path.resolve() != DEFAULT_CLASS_MEMBERS_PATH.resolve():
        log.warning(
            f"{CLASS_MEMBERS_FILE} written to {out_path}; the rule checker reads only "
            f"{DEFAULT_CLASS_MEMBERS_PATH}, so copy it there once reviewed"
        )
    return 2 if failed else 0


def _incomplete_record_classes(classes: dict[str, dict[str, Any]]) -> list[str]:
    """Record classes missing from the catalog, or whose `extends` chain
    reaches a class that is not in it."""
    broken: list[str] = []
    for name in _RECORD_CLASSES:
        current: str | None = name
        seen: set[str] = set()
        while current is not None and current in classes and current not in seen:
            seen.add(current)
            current = classes[current].get("extends")
        if current is not None:
            broken.append(name if name not in classes else f"{name} (parent {current})")
    return broken


_SKIP_NAMES: frozenset[str] = frozenset({
    "constructor", "schema", "toString", "valueOf",
})
# What a rule reaches on a record instance. Static members are left out: a
# rule gets only `params` and `imports`, so `Individual.create(...)` throws a
# ReferenceError however it is written.
_CATALOGED_KINDS: frozenset[str] = frozenset({GETTER, METHOD})
def _checkout_help(name: str) -> str:
    return (
        f"{name} checkout at the commit the field app ships; without it its part of class_members.json is "
        f"kept from the previous file (a path given that is not a checkout fails the sync)."
    )
_PRUNE_HELP = (
    "Drop catalog rows whose member the source no longer shows. Without it such a row "
    "stops the sync for its file, so a member the reader missed cannot silently lose its notes."
)


# A parameter naming an app service (`{ conceptService, subjectService }`):
# a rule is never given one, so it cannot make the call.
_SERVICE_PARAMETER = re.compile(r"\b[A-Za-z_$][\w$]*Service\b")


def _not_for_rules(js_class: JsClass) -> set[str]:
    """Members the source shows that a rule cannot use on an instance."""
    return {
        name for name, member in js_class.members.items()
        if member.kind in (STATIC, STATIC_FIELD) or name.startswith("_") or name in _SKIP_NAMES
        or _needs_services(member)
    }


def _needs_services(member: ClassMember) -> bool:
    return _SERVICE_PARAMETER.search(member.params) is not None


def _public_members(js_class: JsClass) -> list[ClassMember]:
    """Getters and methods a rule may call on an instance, in source order."""
    return sorted(
        (
            member for member in js_class.members.values()
            if member.kind in _CATALOGED_KINDS
            and not member.name.startswith("_")
            and member.name not in _SKIP_NAMES
            and not _needs_services(member)
        ),
        key=lambda member: member.line,
    )


# ── Class member list for the rule checker ───────────────────────────────────

# The avni-models classes a rule's records are instances of. Parent classes
# are added by following `extends`.
_RECORD_CLASSES: tuple[str, ...] = (
    "Individual", "ProgramEnrolment", "ProgramEncounter", "Encounter",
    "AbstractEncounter", "Observation", "Concept",
)
_RULES_CONFIG_EXPORTS = "rules.js"


def _record_class_catalog(models_source: Path) -> dict[str, dict[str, Any]]:
    """Members of every record class and the classes they extend."""
    classes: dict[str, dict[str, Any]] = {}
    for class_name in _RECORD_CLASSES:
        _add_class_with_parents(classes, models_source / f"{class_name}.js", class_name, RECORD_SOURCE)
    return classes


@dataclass
class _Part:
    """One source checkout's share of the member list: the classes it adds
    (parents included), the top-level entries it owns, and the version read.
    `complete` is False when something it exports could not be read."""

    classes: dict[str, dict[str, Any]]
    entries: dict[str, Any]
    version: str
    complete: bool = True


@dataclass(frozen=True)
class _PartSource:
    """A checkout `sync` reads besides avni-models, and how its part of the
    member list is read, kept and judged empty."""

    name: str                 # also the `source` of the classes it adds and its key in `sources`
    option: str               # the sync option that names the checkout
    marker: str               # file, relative to the checkout, that shows it is one
    default_path: Callable[[], Path]
    read: Callable[[Path, dict[str, dict[str, Any]]], _Part]
    required_entry: str       # the entry that must not be empty
    class_maps: tuple[str, ...]  # entries whose values name classes of this part
    unchecked: str            # what the rule checker cannot check without the part


def _class_member_catalog(
    models_source: Path, record_classes: dict[str, dict[str, Any]], parts: dict[str, _Part],
) -> dict[str, Any]:
    """Members of every record class and of every class or `imports` value
    the other sources give a rule.

    Shape: `classes.<Class>` = `{source, extends, members: {name: kind}, open,
    needs_services: [method taking an app service], returns_self: [...],
    returns: {method: Class}}`; `rules_config_exports` maps an export name
    (`complicationsBuilder`) to its class; `imports_classes` maps an
    `imports` key (`common`) to the class recorded for its value;
    `rule_scope_globals` and `rule_runner_names` are the names a rule can use
    without declaring them (see `_client_part`).
    """
    classes = dict(record_classes)
    entries: dict[str, Any] = {}
    for part in parts.values():
        classes.update(part.classes)
        entries.update(part.entries)
    return {
        "generated_by": "avni-rules-kb sync",
        "sources": {"openchs-models": _package_version(models_source.parent),
                    **{name: part.version for name, part in parts.items()}},
        **entries,
        "classes": classes,
    }


def _source_part(
    source: _PartSource, checkout: Path | None, out_path: Path, record_classes: dict[str, dict[str, Any]],
) -> tuple[_Part, bool]:
    """The part `source` adds to the member list, and whether reading it
    failed. A checkout that cannot be fully read, or a given path that is
    not a checkout, fails and keeps the previous member list's part; with no
    path given and no checkout at the default one the previous part is kept
    with a warning. Keeping an empty part fails, since the checks that need
    it would be skipped."""
    given = checkout is not None
    checkout = checkout if given else source.default_path()
    failed = False
    if (checkout / source.marker).is_file():
        part = source.read(checkout, record_classes)
        if part.complete and part.entries.get(source.required_entry):
            return part, False
        log.error(
            f"{source.name} in {checkout} could not all be recorded (see above); its part of "
            f"{CLASS_MEMBERS_FILE} is kept from the previous member list"
        )
        failed = True
    else:
        message = f"{source.name} checkout not found at {checkout} (no {source.marker})"
        if given:
            log.error(f"{message}; its part of {CLASS_MEMBERS_FILE} is kept from the previous member list")
            failed = True
        else:
            log.warning(
                f"{message}; its part of {CLASS_MEMBERS_FILE} is kept from the previous member list. "
                f"Pass {source.option} to refresh it."
            )
    part = _previous_part(source, out_path, record_classes)
    if not part.entries.get(source.required_entry):
        log.error(
            f"{CLASS_MEMBERS_FILE} would have no {source.name} part, so {source.unchecked} would go unchecked; "
            f"pass {source.option} with a checkout"
        )
        failed = True
    return part, failed


def _previous_part(
    source: _PartSource, path: Path, record_classes: dict[str, dict[str, Any]],
) -> _Part:
    """The part `source` added to the member list already at `path` (or, when
    there is none, at the path the checker reads), less any class whose name
    a record class now has; empty when there is none."""
    if not path.exists() and DEFAULT_CLASS_MEMBERS_PATH.exists():
        log.info(f"no {CLASS_MEMBERS_FILE} at {path}; the {source.name} part is taken from {DEFAULT_CLASS_MEMBERS_PATH}")
        path = DEFAULT_CLASS_MEMBERS_PATH
    empty = _Part(classes={}, entries=_empty_entries(source.name), version="not synced")
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
        classes = {
            name: entry for name, entry in previous["classes"].items()
            if entry.get("source") == source.name and name not in record_classes
        }
        entries = {key: previous.get(key, empty_value) for key, empty_value in _empty_entries(source.name).items()}
        for key in source.class_maps:
            entries[key] = {name: cls for name, cls in entries.get(key, {}).items() if cls in classes}
        version = str(previous.get("sources", {}).get(source.name, "unknown"))
    except FileNotFoundError:
        log.warning(f"no previous member list at {path}; no {source.name} part kept")
        return empty
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning(f"no previous {source.name} part in {path} ({exc}); none kept")
        return empty
    return _Part(classes=classes, entries=entries, version=version)


# ── Following exports ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Unresolved:
    reason: str


@dataclass(frozen=True)
class _Export:
    """Where an export ends up: the module that declares it and what it is
    there (a class name, an `Instance`, `_NAMESPACE` for a whole module, or
    None for another value), with its kind when the module shows it."""

    module: Path
    value: str | Instance | None
    kind: str


_NAMESPACE = "*"
# Re-export chains longer than this are taken as a cycle.
_MAX_EXPORT_HOPS = 10


class _NotExported:
    """A name a module (and the modules it `export *`s) does not export."""


_NOT_EXPORTED = _NotExported()


class _ExportResolver:
    """Follows exports the way an ES module loader does: a name a module
    exports itself, a name it re-exports or imports and exports again, and a
    name one of its `export * from` modules exports. Every module path is
    relative to the module naming it."""

    def __init__(self) -> None:
        self._read: dict[Path, ModuleExports | _Unresolved] = {}

    def names(self, module: Path, _seen: frozenset[Path] = frozenset()) -> set[str] | _Unresolved:
        """Every name `module` exports, through its `export *` modules."""
        exports = self._exports(module)
        if isinstance(exports, _Unresolved):
            return exports
        names = set(exports.values)
        for star in exports.star_sources:
            target = self._target(module, star)
            if isinstance(target, _Unresolved):
                return target
            if target in _seen or len(_seen) >= _MAX_EXPORT_HOPS:
                return _Unresolved(f"`export * from {star!r}` in {module} loops or nests too deep")
            star_names = self.names(target, _seen | {module})
            if isinstance(star_names, _Unresolved):
                return star_names
            names.update(name for name in star_names if name != "default")
        return names

    def resolve(self, module: Path, name: str) -> _Export | _Unresolved | None:
        """Where `name`, exported by `module`, is declared; None (warned
        about) when the module does not export it, which is `undefined` at
        runtime."""
        found = self._find(module, name, 0)
        return self._missing(module, name) if found is _NOT_EXPORTED else found

    def _missing(self, module: Path, name: str) -> _Unresolved | None:
        """A name `module` does not export: unresolved when the module also
        exports through `module.exports`, which may hold it; otherwise
        `undefined` at runtime, warned about."""
        exports = self._exports(module)
        if not isinstance(exports, _Unresolved) and exports.commonjs:
            return _Unresolved(f"{module} exports through `module.exports`, which the reader does not follow")
        log.warning(f"{module} has no such export; {name} is undefined at runtime")
        return None

    def follow(self, module: Path, value: ExportValue, hops: int = 0) -> _Export | _Unresolved | None:
        """Where a value `module` binds is declared, following imports."""
        if not isinstance(value, ReExport):
            return _Export(module, value, UNKNOWN)
        target = self._target(module, value.module)
        if isinstance(target, _Unresolved):
            return target
        if value.imported == _NAMESPACE:
            return _Export(target, _NAMESPACE, FIELD)
        found = self._find(target, value.imported, hops + 1)
        return self._missing(target, value.exported) if found is _NOT_EXPORTED else found

    def _find(self, module: Path, name: str, hops: int) -> _Export | _Unresolved | _NotExported | None:
        if hops > _MAX_EXPORT_HOPS:
            return _Unresolved(f"more than {_MAX_EXPORT_HOPS} re-export hops reaching {name!r} in {module}")
        exports = self._exports(module)
        if isinstance(exports, _Unresolved):
            return exports
        if name in exports.values:
            value = exports.values[name]
            if isinstance(value, ReExport):
                return self.follow(module, value, hops)
            return _Export(module, value, exports.kinds.get(name, UNKNOWN))
        if name == "default":
            return _NOT_EXPORTED
        for star in exports.star_sources:
            target = self._target(module, star)
            if isinstance(target, _Unresolved):
                return target
            found = self._find(target, name, hops + 1)
            if found is not _NOT_EXPORTED:
                return found
        return _NOT_EXPORTED

    def _target(self, module: Path, relative: str) -> Path | _Unresolved:
        target = _module_file(module.parent, relative) if relative.startswith(".") else None
        return target if target is not None else _Unresolved(
            f"module {relative!r} (from {module}) is not a file in the checkout",
        )

    def _exports(self, module: Path) -> ModuleExports | _Unresolved:
        if module not in self._read:
            exports = module_exports(module.read_text(encoding="utf-8"))
            self._read[module] = exports if exports is not None else _Unresolved(f"{module} could not be parsed")
        return self._read[module]


# ── The parts of the member list ─────────────────────────────────────────────


def _rules_config_part(rules_config: Path, record_classes: dict[str, dict[str, Any]]) -> _Part:
    """Every class rules-config's `rules.js` exports, however it exports it.
    An export that is not a class (a function, an object) is not recorded;
    one whose module or class cannot be read leaves the part incomplete."""
    classes = dict(record_classes)
    exports: dict[str, str] = {}
    complete = True
    index = rules_config / _RULES_CONFIG_EXPORTS
    resolver = _ExportResolver()
    names = resolver.names(index)
    if isinstance(names, _Unresolved):
        log.error(f"rules-config exports: {names.reason}")
        names, complete = set(), False
    for name in sorted(names - {"default"}):
        found = resolver.resolve(index, name)
        if isinstance(found, _Unresolved):
            log.error(f"rules-config export {name}: {found.reason}")
            complete = False
        elif found is None or not isinstance(found.value, str) or found.value == _NAMESPACE:
            log.info(f"rules-config export {name}: not a class; not recorded")
        elif _add_class_with_parents(classes, found.module, found.value, "rules-config"):
            exports[name] = found.value
        else:
            log.error(f"rules-config export {name}: class {found.value} could not be recorded")
            complete = False
    own = {name: entry for name, entry in classes.items() if name not in record_classes}
    return _Part(classes=own, entries={"rules_config_exports": exports}, version=_git_head(rules_config),
                 complete=complete)


_HEALTH_MODULES_INDEX = "src/index.js"
# The `imports` keys avni-client's RuleEvaluationService.getImports() takes
# from avni-health-modules.
_HEALTH_MODULE_IMPORTS: tuple[str, ...] = ("common", "motherCalculations")
_HEALTH_MODULES_SOURCE = "avni-health-modules"


def _health_modules_part(checkout: Path, record_classes: dict[str, dict[str, Any]]) -> _Part:
    """A class per `imports` value avni-health-modules gives a rule, named
    `imports.<key>`: the members of the object `common` is built as, and
    the exports of the module `motherCalculations` is."""
    index = checkout / _HEALTH_MODULES_INDEX
    exported = commonjs_object_exports(index.read_text(encoding="utf-8"))
    resolver = _ExportResolver()
    classes: dict[str, dict[str, Any]] = {}
    imports_classes: dict[str, str] = {}
    complete = exported is not None
    if exported is None:
        log.error(f"{index} could not be parsed")
    for key in _HEALTH_MODULE_IMPORTS if exported is not None else ():
        if key not in exported:
            log.error(f"{index} does not put {key!r} in module.exports")
            complete = False
            continue
        found = resolver.follow(index, exported[key])
        members = _imports_value_members(resolver, found, key)
        if members is None:
            complete = False
            continue
        class_name = f"imports.{key}"
        if class_name in record_classes:
            log.error(f"{class_name} has the name of a record class; not recorded")
            complete = False
            continue
        classes[class_name] = members
        imports_classes[key] = class_name
    return _Part(classes=classes, entries={"imports_classes": imports_classes},
                 version=_package_version(checkout), complete=complete)


def _imports_value_members(
    resolver: _ExportResolver, found: _Export | _Unresolved | None, key: str,
) -> dict[str, Any] | None:
    """The class entry for an `imports` value: the members of an instance
    of a local constructor, or the exports of a module namespace; None
    (logged) when it is neither or cannot be read."""
    if isinstance(found, _Unresolved):
        log.error(f"imports.{key}: {found.reason}")
        return None
    if found is not None and isinstance(found.value, Instance):
        js_class = constructor_members(found.module.read_text(encoding="utf-8"), found.value.constructor)
        if js_class is None or not js_class.members:
            log.error(f"imports.{key}: no members of {found.value.constructor} in {found.module} could be read")
            return None
        members = {name: member.kind for name, member in sorted(js_class.members.items())}
        open_ = js_class.open
        needs_services = sorted(name for name, member in js_class.members.items() if _needs_services(member))
    elif found is not None and found.value == _NAMESPACE:
        names = resolver.names(found.module)
        if isinstance(names, _Unresolved):
            log.error(f"imports.{key}: {names.reason}")
            return None
        members = {}
        for name in sorted(names - {"default"}):
            member = resolver.resolve(found.module, name)
            if isinstance(member, _Unresolved):
                log.error(f"imports.{key}.{name}: {member.reason}")
                return None
            members[name] = member.kind if member is not None else UNKNOWN
        open_, needs_services = False, []
    else:
        log.error(f"imports.{key}: not an object the source shows the members of; not recorded")
        return None
    return {
        "source": _HEALTH_MODULES_SOURCE, "extends": None, "members": members, "open": open_,
        "needs_services": needs_services, "returns_self": [], "returns": {},
    }


# The file of avni-client that runs a form's rules with `eval`, and the
# sources searched for globals the app sets.
_RULE_RUNNER = "packages/openchs-android/src/service/RuleEvaluationService.js"
_CLIENT_SOURCES = "packages/openchs-android/src"
_GLOBAL_ASSIGNMENT = re.compile(r"\b(?:global|globalThis|window)\.([A-Za-z_$][\w$]*)\s*=(?!=)")


def _client_part(checkout: Path, record_classes: dict[str, dict[str, Any]]) -> _Part:
    """The names a rule can use without declaring them, besides JavaScript's
    and the platform's globals: `rule_scope_globals`, the globals the app
    itself sets (`global.x = …`), and `rule_runner_names`, the names the
    rule runner's module and its `eval`-calling functions declare, which a
    rule sees only where `eval` runs in the caller's scope."""
    runner = checkout / _RULE_RUNNER
    runner_names = eval_scope_names(runner.read_text(encoding="utf-8"))
    if runner_names is None:
        log.error(f"{runner} could not be parsed")
    app_globals: set[str] = set()
    for source_file in sorted((checkout / _CLIENT_SOURCES).rglob("*.js")):
        app_globals.update(_GLOBAL_ASSIGNMENT.findall(source_file.read_text(encoding="utf-8")))
    return _Part(
        classes={},
        entries={"rule_scope_globals": sorted(app_globals), "rule_runner_names": sorted(runner_names or ())},
        version=_git_head(checkout),
        complete=runner_names is not None,
    )


_SOURCE_PARTS: tuple[_PartSource, ...] = (
    _PartSource(
        name="rules-config", option="--rules-config", marker=_RULES_CONFIG_EXPORTS,
        default_path=lambda: _RULES_CONFIG_DEFAULT, read=_rules_config_part,
        required_entry="rules_config_exports", class_maps=("rules_config_exports",),
        unchecked="builder and RuleCondition calls",
    ),
    _PartSource(
        name=_HEALTH_MODULES_SOURCE, option="--health-modules", marker=_HEALTH_MODULES_INDEX,
        default_path=lambda: _HEALTH_MODULES_DEFAULT, read=_health_modules_part,
        required_entry="imports_classes", class_maps=("imports_classes",),
        unchecked="imports.common and imports.motherCalculations calls",
    ),
    _PartSource(
        name="avni-client", option="--avni-client", marker=_RULE_RUNNER,
        default_path=lambda: _AVNI_CLIENT_DEFAULT, read=_client_part,
        required_entry="rule_runner_names", class_maps=(),
        unchecked="names a rule uses without declaring them",
    ),
)


def _empty_entries(part_name: str) -> dict[str, Any]:
    """The top-level member-list entries a part owns, each empty."""
    return {
        "rules-config": {"rules_config_exports": {}},
        _HEALTH_MODULES_SOURCE: {"imports_classes": {}},
        "avni-client": {"rule_scope_globals": [], "rule_runner_names": []},
    }[part_name]


def _add_class_with_parents(
    classes: dict[str, dict[str, Any]], js_path: Path | None, class_name: str, source: str,
) -> bool:
    """Record `class_name` from `js_path` and the classes it extends. False
    when the class itself is not recorded; a parent that cannot be read
    leaves an `extends` the checker treats as incomplete. A class named like
    one already recorded from the other source is not recorded at all, so
    neither inherits the other's members."""
    added: list[str] = []
    while True:
        known = classes.get(class_name)
        if known is not None:
            if known["source"] == source:
                return True
            log.warning(f"{source} class {class_name} has the name of a {known['source']} class; not recorded")
            for name in added:
                del classes[name]
            return False
        if js_path is None or not js_path.is_file():
            log.warning(f"no module found for class {class_name} ({js_path}); not recorded")
            return bool(added)
        js = js_path.read_text(encoding="utf-8")
        js_class = parse_class(js, class_name)
        if js_class is None:
            log.warning(f"no class {class_name} in {js_path}")
            return bool(added)
        added.append(class_name)
        classes[class_name] = {
            "source": source,
            "extends": js_class.parent,
            "members": {name: member.kind for name, member in sorted(js_class.members.items())},
            "open": js_class.open,
            "needs_services": sorted(name for name, member in js_class.members.items() if _needs_services(member)),
            "returns_self": sorted(js_class.returns_self),
            "returns": dict(sorted(js_class.returns_class.items())),
        }
        if js_class.parent is None:
            return True
        parent_module = import_path(js, js_class.parent)
        if parent_module is None:
            log.warning(f"{class_name} extends {js_class.parent}, whose module is not imported; parent skipped")
            return True
        js_path = _module_file(js_path.parent, parent_module)
        class_name = js_class.parent


def _module_file(base: Path, relative: str) -> Path | None:
    """The file an ES import of `relative` from `base` loads: `<p>.js`,
    `<p>` when it already ends in `.js`, or `<p>/index.js`."""
    target = base / relative
    candidates = [target] if relative.endswith(".js") else [Path(f"{target}.js"), target / "index.js"]
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _package_version(package_dir: Path) -> str:
    try:
        return json.loads((package_dir / "package.json").read_text(encoding="utf-8")).get("version", "unknown")
    except (OSError, json.JSONDecodeError):
        return "unknown"


def _git_head(checkout: Path) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return completed.stdout.strip() or "unknown"


# Hand-curated annotations for the MVP set — the helpers SDD §6.1 names as
# required for day-one visit-schedule generation. Each entry overlays
# `use_when` + `example_snippet` on top of the regex-derived signature.
_MVP_ANNOTATIONS: dict[str, tuple[str, str]] = {
    # Individual
    "Individual.findLatestObservationFromPreviousEncounters": (
        "Read the latest observed value of a concept across encounters that "
        "occurred BEFORE `currentEncounter`. Look-back / trend rules.",
        "const last = individual.findLatestObservationFromPreviousEncounters('Risk', programEncounter);",
    ),
    "Individual.findLatestObservationInEntireEnrolment": (
        "Read the latest observed value of a concept across every encounter in "
        "every enrolment for this subject.",
        "const v = individual.findLatestObservationInEntireEnrolment('BP');",
    ),
    "Individual.hasEncounterOfType": (
        "True when at least one encounter of any of the given types exists.",
        "if (individual.hasEncounterOfType(['ANC'])) { /* ... */ }",
    ),
    "Individual.hasProgramEncounterOfType": (
        "True when at least one program-encounter of the given type exists.",
        "if (individual.hasProgramEncounterOfType('Delivery')) { /* ... */ }",
    ),
    "Individual.everScheduledEncountersOfType": (
        "All encounters of the given type ever scheduled for this subject "
        "(including completed and cancelled).",
        "const all = individual.everScheduledEncountersOfType('ANC');",
    ),
    "Individual.getEncounters": (
        "Subject's encounters. Pass `true` to include voided/cancelled.",
        "const encounters = individual.getEncounters(true);",
    ),
    # ProgramEnrolment
    "ProgramEnrolment.getEncounters": (
        "All encounters in this enrolment. Pass `true` to include voided/cancelled.",
        "const encs = programEnrolment.getEncounters(true);",
    ),
    "ProgramEnrolment.getEncountersOfType": (
        "All encounters of the given encounter-type name in this enrolment.",
        "const followups = programEnrolment.getEncountersOfType('Followup');",
    ),
    "ProgramEnrolment.hasEncounter": (
        "True when an encounter of the given name exists in this enrolment.",
        "if (programEnrolment.hasEncounter('SCD Followup Jan 2024')) { return scheduleBuilder.getAll(); }",
    ),
    "ProgramEnrolment.hasCompletedEncounterOfType": (
        "True when an encounter of the given type has been completed (has "
        "`encounterDateTime`).",
        "if (!programEnrolment.hasCompletedEncounterOfType('Baseline')) { /* schedule it */ }",
    ),
    "ProgramEnrolment.scheduledEncountersOfType": (
        "Encounters of the given type that are scheduled but not yet completed.",
        "const pending = programEnrolment.scheduledEncountersOfType('Followup');",
    ),
    "ProgramEnrolment.getObservationReadableValueInEntireEnrolment": (
        "Read the human-readable observed value of a concept across the whole "
        "enrolment.",
        "const result = programEnrolment.getObservationReadableValueInEntireEnrolment('Electrophoresis result');",
    ),
    # ProgramEncounter (delegates mostly to ProgramEnrolment)
    "ProgramEncounter.getObservationReadableValue": (
        "Read the human-readable value of a concept observed on THIS program "
        "encounter. First-arg string is the concept name.",
        "const risk = programEncounter.getObservationReadableValue('Risk');",
    ),
    # AbstractEncounter
    "AbstractEncounter.getObservationReadableValue": (
        "Read the human-readable value of a concept observed on this encounter.",
        "const bt = encounter.getObservationReadableValue('BT date');",
    ),
    "AbstractEncounter.findCancelEncounterObservationReadableValue": (
        "Read the human-readable value of a concept recorded on the "
        "cancellation form of this encounter (only on cancellation rule kinds).",
        "const reason = programEncounter.findCancelEncounterObservationReadableValue('Visit cancel reason');",
    ),
    "AbstractEncounter.getRealEventDate": (
        "Return `earliestVisitDateTime || encounterDateTime` — handles upload "
        "cases where earliest is null. Prefer over the inline `||` idiom.",
        "const visitDate = encounter.getRealEventDate();",
    ),
}


def _annotation_for(name: str) -> tuple[str, str]:
    """Return `(use_when, example_snippet)` for a method, empty when none."""
    return _MVP_ANNOTATIONS.get(name, ("", ""))


def _load_existing_helpers(path: Path) -> dict[str, dict[str, Any]]:
    """Read prior catalog (if any) keyed by `name` so merges preserve hand edits."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        log.warning(f"could not read {path}: {exc}")
        return {}
    except json.JSONDecodeError as exc:
        log.warning(f"{path} is not valid JSON ({exc}); ignoring prior catalog")
        return {}
    if isinstance(data, list):
        return {entry["name"]: entry for entry in data if entry.get("name")}
    return {}


def _merge_helpers(
    class_name: str,
    var_name: str,
    members: list[ClassMember],
    existing: dict[str, dict[str, Any]],
    js_class: JsClass,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Combine the members read from source with the existing catalog;
    returns the rows and the names of prior rows to drop only on `--prune`
    (the caller decides).

    The `signature` always comes from source, so a catalog row can never
    teach a call the class no longer takes. Precedence on `use_when` /
    `example_snippet`:
      1. Prior hand-written value wins.
      2. Otherwise, MVP annotation overlay (see _MVP_ANNOTATIONS).
      3. Otherwise, empty.
    Prior rows for members a rule cannot use on an instance (statics,
    private names, members taking an app service) are removed. A prior row
    for a member the class still declares, but not as a getter or method the
    source can show (a setter, a field, a member of unknown kind), is kept as
    it is. Any other prior row is returned for the caller to keep or prune.
    """
    not_for_rules = _not_for_rules(js_class)
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for member in members:
        name = f"{class_name}.{member.name}"
        seen.add(name)
        prior = existing.get(name, {})
        annot_use_when, annot_snippet = _annotation_for(name)
        entry: dict[str, Any] = {
            "name": name,
            "kind": member.kind,
            "signature": _derived_signature(var_name, member),
            "use_when": prior.get("use_when") or annot_use_when,
            "example_snippet": prior.get("example_snippet") or annot_snippet,
        }
        # `applies_to` is optional: omitted = applies to every RuleKind. Only
        # carry it forward when the prior catalog narrowed scope intentionally
        # (e.g. `imports/visit_schedule.json`).
        if prior.get("applies_to"):
            entry["applies_to"] = prior["applies_to"]
        merged.append(entry)
    unproduced = [name for name in existing if name not in seen]
    left_out = sorted(name for name in unproduced if name.split(".", 1)[-1] in not_for_rules)
    if left_out:
        log.info(f"{class_name}: removed {len(left_out)} row(s) a rule cannot use on an instance: {left_out}")
    still_declared = sorted(
        name for name in unproduced
        if name.split(".", 1)[-1] not in not_for_rules and name.split(".", 1)[-1] in js_class.members
    )
    if still_declared:
        log.info(
            f"{class_name}: kept {len(still_declared)} row(s) for members the source declares without showing "
            f"them as a getter or method: {still_declared}"
        )
        merged.extend(existing[name] for name in still_declared)
    missing = sorted(
        name for name in unproduced if name not in left_out and name not in still_declared
    )
    merged.sort(key=lambda e: e["name"])
    return merged, missing


def _derived_signature(var_name: str, member: ClassMember) -> str:
    if member.kind == GETTER:
        return f"{var_name}.{member.name}"
    return f"{var_name}.{member.name}({member.params})"


# ── `ingest-examples` ─────────────────────────────────────────────────────────


@dataclass
class _IngestStats:
    written: int = 0
    skipped: int = 0


def cmd_ingest_examples(xlsx: Path, tab: str, root: Path, rule_kind: str) -> int:
    """Read the curated rules tab and write one Markdown file per row.

    Columns are resolved by header name (case-insensitive). The curated
    tabs vary in shape — form-level tabs carry
    ``ORG name | Form name | Rule | Prompt`` while the Field-rules tab
    adds ``field_name`` and ``kind``. Both are handled by the same loop.

    A row whose rule the checker shows throws when it runs (a property
    called, a missing method, an undeclared name) is not written, and the
    file an earlier ingest wrote for it is removed, so the generator never
    copies a broken call from an example.
    """
    if not xlsx.exists():
        log.error(f"xlsx not found: {xlsx}")
        return 2
    try:
        workbook = openpyxl.load_workbook(xlsx, data_only=True)
    except Exception as exc:  # noqa: BLE001
        log.error(f"could not open {xlsx}: {exc}")
        return 2
    if tab not in workbook.sheetnames:
        log.error(f"tab {tab!r} not in workbook (have: {workbook.sheetnames})")
        return 2

    out_dir = root / "examples" / rule_kind
    out_dir.mkdir(parents=True, exist_ok=True)

    sheet = workbook[tab]
    rows_iter = sheet.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration:
        log.warning(f"tab {tab!r} is empty")
        return 0

    column_indices = _resolve_column_indices(header_row)
    if column_indices.get("rule") is None or column_indices.get("prompt") is None:
        log.error(
            f"tab {tab!r} missing required 'rule' or 'prompt' header "
            f"(have: {list(header_row)})"
        )
        return 2

    stats = _IngestStats()
    for row in rows_iter:
        if not row or not any(cell for cell in row if cell):
            continue
        org        = _cell_text(row, column_indices.get("org_name"))
        form       = _cell_text(row, column_indices.get("form_name"))
        field_name = _cell_text(row, column_indices.get("field_name"))
        rule_js    = _cell_text(row, column_indices["rule"])
        prompt     = _cell_text(row, column_indices["prompt"])
        kind       = _cell_text(row, column_indices.get("kind"))

        if not rule_js or not prompt:
            stats.skipped += 1
            log.warning(
                f"row skipped (org={org!r} form={form!r} "
                f"field={field_name!r}): empty rule or prompt"
            )
            continue

        slug_basis = f"{org}_{form}_{field_name}" if field_name else f"{org}_{form}"
        slug = _slug(slug_basis)
        path = out_dir / f"{slug}.md"

        defects = _runtime_defects(rule_js, rule_kind)
        if defects:
            stats.skipped += 1
            log.warning(
                f"row skipped (org={org!r} form={form!r} field={field_name!r}): the rule throws when it "
                f"runs, so it would teach a broken call: {defects}"
            )
            if path.exists():
                path.unlink()
                log.warning(f"removed {path}, the example an earlier ingest wrote for this row")
            continue

        entity_param = _derive_entity_param(rule_js) or "individual"
        encounter_types = _derive_encounter_types(rule_js)
        concepts = _derive_concepts(rule_js)

        path.write_text(
            _render_example(
                rule_kind, prompt, entity_param, encounter_types,
                concepts, org, rule_js,
                field_name=field_name or None,
                kind=kind or None,
            ),
            encoding="utf-8",
        )
        stats.written += 1

    log.info(f"ingest-examples done — wrote {stats.written}, skipped {stats.skipped}")
    return 0


# Checker warnings that show a rule throws on any form it is put on.
_RUNTIME_DEFECTS: tuple[str, ...] = (
    PROPERTY_CALLED_WARNING, UNKNOWN_METHOD_WARNING, UNDECLARED_NAME_WARNING, "JS parse error",
    "IIFE shape mismatch", "empty JS",
)


def _runtime_defects(js: str, rule_kind: str) -> list[str]:
    """What the rule checker finds that makes `js` throw whatever form it is
    on; the form is not known here, so `params.entity` is left untyped and
    only calls on values whose class is certain anyway are judged."""
    kind = RuleKind(rule_kind)
    spec = RuleSpec(rule_kind=kind, intent="", form_name="", form_type="Unknown")
    _ok, warnings = check(RuleResult(rule_kind=kind, js=js, confidence="high"), spec)
    return [warning for warning in warnings if warning.startswith(_RUNTIME_DEFECTS)]


def _resolve_column_indices(header_row: tuple) -> dict[str, int]:
    """Build a `{canonical_key → column_index}` map from the header row.

    Canonical keys are: ``org_name``, ``form_name``, ``field_name``,
    ``rule``, ``prompt``, ``kind``. Headers are matched case-insensitively
    against the known synonym table below; columns whose header maps to no
    known key are ignored. Missing columns return None for that key.
    """
    aliases: dict[str, tuple[str, ...]] = {
        "org_name":   ("org_name", "org name"),
        "form_name":  ("form_name", "form name"),
        "field_name": ("field_name", "field name"),
        "rule":       ("rule",),
        "prompt":     ("prompt",),
        "kind":       ("kind",),
    }
    out: dict[str, int] = {}
    for col, raw in enumerate(header_row):
        if raw is None:
            continue
        header_text = str(raw).strip().lower()
        if not header_text:
            continue
        for canonical, synonyms in aliases.items():
            if canonical in out:
                continue
            if header_text in synonyms:
                out[canonical] = col
                break
    return out


def _cell_text(row: tuple, idx: int | None) -> str:
    """Read a cell as stripped text. None / missing column → empty string."""
    if idx is None or idx >= len(row):
        return ""
    value = row[idx]
    if value is None:
        return ""
    return str(value).strip()


_PARAM_ENTITY_RE = re.compile(r"const\s+(\w+)\s*=\s*params\.entity")
_VS_BUILDER_RE = re.compile(r"VisitScheduleBuilder\s*\(\s*\{\s*(\w+)")
_ENCOUNTER_TYPE_PROPERTY_RE = re.compile(
    r"""encounterType\s*:\s*['"]([^'"]+)['"]""", re.DOTALL,
)
_CONCEPT_ACCESSOR_RE = concept_accessor_call_regex()


def _derive_entity_param(js: str) -> str:
    """Find the JS variable bound to `params.entity` (or the builder arg)."""
    match = _PARAM_ENTITY_RE.search(js)
    if match:
        return match.group(1)
    match = _VS_BUILDER_RE.search(js)
    if match:
        return match.group(1)
    return ""


def _derive_encounter_types(js: str) -> list[str]:
    """Collect encounter-type names from `encounterType: '...'` literals."""
    return sorted(set(_ENCOUNTER_TYPE_PROPERTY_RE.findall(js)))


def _derive_concepts(js: str) -> list[str]:
    """Collect concept names from observation-accessor first-arg literals."""
    return sorted(set(_CONCEPT_ACCESSOR_RE.findall(js)))


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    s = _SLUG_RE.sub("_", text.lower()).strip("_")
    return s or "example"


def _render_example(
    rule_kind: str,
    intent: str,
    entity_param: str,
    encounter_types: list[str],
    concepts: list[str],
    source_org: str,
    js: str,
    *,
    field_name: str | None = None,
    kind: str | None = None,
) -> str:
    """Render a single example Markdown file matching VISIT_SCHEDULE_RULE_SDD §6.2.

    Field-rule examples (FIELD_AND_PAGE_VISIBILITY_RULES_SDD §7) also carry
    the originating ``field_name`` and the behaviour ``kind`` tag
    (``visibility | value | validation | answerFilter``). Both are
    informational — the embedder still vectorises only ``intent`` — so
    callers can omit them for the form-level corpora.
    """
    payload: dict[str, Any] = {
        "rule_kind": rule_kind,
        "intent": intent,
        "entity_param": entity_param,
        "encounter_types": encounter_types,
        "concepts": concepts,
        "source_org": source_org,
    }
    if field_name:
        payload["field_name"] = field_name
    if kind:
        payload["kind"] = kind

    frontmatter = yaml.safe_dump(
        payload,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    return f"---\n{frontmatter}---\n```js\n{js}\n```\n"


# ── `rebuild` ─────────────────────────────────────────────────────────────────


def cmd_rebuild(root: Path) -> int:
    """Force a full re-embed of the catalog into `.embeddings.json`."""
    cache_path = root / ".embeddings.json"
    if cache_path.exists():
        cache_path.unlink()
    kb = KnowledgeBase(root=root)
    if not kb.helpers and not kb.examples:
        log.error("catalog is empty — populate helpers/ and examples/ first")
        return 2
    try:
        # `_ensure_catalog_vectors` walks every entry and embeds those missing
        # from the cache — which, post-unlink, is all of them.
        kb._ensure_catalog_vectors()  # noqa: SLF001
    except RuntimeError as exc:
        log.error(str(exc))
        return 2
    log.info(f"rebuild done — wrote {cache_path}")
    return 0


# ── `enrich-use-when` ─────────────────────────────────────────────────────────


class _MethodAnnotation(BaseModel):
    """One Haiku-authored annotation for a single method."""

    method: str
    use_when: str


class _ClassAnnotations(BaseModel):
    """Structured output schema for the per-batch Haiku call."""

    annotations: list[_MethodAnnotation] = Field(default_factory=list)


_ENRICH_SYSTEM_PROMPT = """\
You are documenting JavaScript methods on an avni-models class for an internal
rule-authoring catalog. For every method you receive, write ONE sentence
(maximum 20 words) describing when an Avni rule (visit schedule, validation,
eligibility, summary) would call it.

Rules for the annotations:
  - Lead with a verb in present tense (e.g. "Reads...", "Returns true when...",
    "Schedules..."). No "this method".
  - Be concrete. Reference what the method returns or mutates.
  - If a method is purely internal (CRUD mutation, serialization, framework
    plumbing, validation of registration fields), say so directly — e.g.
    "Appends an encounter — internal mutation, rarely called from rules."
  - Never invent parameters or behaviour the body doesn't show.
  - Never reference the class name or `params.entity` — readers know the context.

Return exactly one annotation per method, preserving the order received.
"""


def cmd_enrich_use_when(
    source: Path, root: Path, batch_size: int, dry_run: bool,
) -> int:
    """Fill empty `use_when` fields by asking Haiku to read each method body."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log.error("ANTHROPIC_API_KEY is not set")
        return 2
    if not source.exists():
        log.error(f"avni-models source not found: {source}")
        return 2
    try:
        ensure_js_reader()
    except JsReaderUnavailable as exc:
        log.error(f"cannot read JavaScript sources: {exc}")
        return 2

    entities_dir = root / "helpers" / "entities"
    if not entities_dir.exists():
        log.error(f"entities catalog not found at {entities_dir} — run sync first")
        return 2

    try:
        from langchain_anthropic import ChatAnthropic
        from langchain_core.messages import HumanMessage, SystemMessage
    except ImportError as exc:
        log.error(f"langchain-anthropic not installed: {exc}")
        return 2

    chat = ChatAnthropic(model="claude-haiku-4-5", max_tokens=4096)
    structured = chat.with_structured_output(_ClassAnnotations)

    grand_total = 0
    for class_name, file_name, _var in _ENTITY_CLASSES:
        js_path = source / f"{class_name}.js"
        catalog_path = entities_dir / file_name
        if not js_path.exists() or not catalog_path.exists():
            log.warning(f"skipping {class_name}: missing source or catalog")
            continue

        try:
            entries = json.loads(catalog_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning(f"could not read {catalog_path}: {exc}")
            continue
        if not isinstance(entries, list):
            log.warning(f"{catalog_path} is not a JSON array — skipping")
            continue

        parsed = parse_class(js_path.read_text(encoding="utf-8"), class_name)
        bodies = parsed.bodies if parsed is not None else {}
        targets: list[tuple[int, str, str]] = []  # (entry_index, method, body)
        for idx, entry in enumerate(entries):
            if entry.get("use_when"):
                continue
            name = entry.get("name", "")
            method = name.split(".", 1)[1] if "." in name else name
            body = bodies.get(method)
            if not body:
                continue
            targets.append((idx, method, body))

        if not targets:
            log.info(f"{file_name}: nothing to enrich")
            continue

        log.info(f"{file_name}: annotating {len(targets)} method(s)")
        for batch_start in range(0, len(targets), batch_size):
            batch = targets[batch_start:batch_start + batch_size]
            user_text = _render_enrich_user_prompt(class_name, batch)
            messages = [
                SystemMessage(content=[{
                    "type": "text",
                    "text": _ENRICH_SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }]),
                HumanMessage(content=user_text),
            ]
            try:
                result: _ClassAnnotations = structured.invoke(messages)  # type: ignore[assignment]
            except Exception as exc:  # noqa: BLE001
                log.warning(f"Haiku call failed for {class_name} batch "
                            f"{batch_start}: {exc}")
                continue

            by_method = {a.method: a.use_when.strip() for a in result.annotations}
            for entry_idx, method, _body in batch:
                annotation = by_method.get(method)
                if not annotation:
                    continue
                entries[entry_idx]["use_when"] = annotation
                grand_total += 1

        if dry_run:
            log.info(f"{file_name}: dry-run — not writing")
        else:
            catalog_path.write_text(
                json.dumps(entries, indent=2) + "\n", encoding="utf-8",
            )

    log.info(f"enrich-use-when done — populated {grand_total} annotation(s)")
    return 0


def _render_enrich_user_prompt(
    class_name: str, batch: list[tuple[int, str, str]],
) -> str:
    """Build the user message for one Haiku batch."""
    parts = [f"Class: {class_name}", ""]
    for _idx, method, body in batch:
        parts.append(f"### {method}")
        parts.append("```js")
        parts.append(body)
        parts.append("```")
        parts.append("")
    return "\n".join(parts)


if __name__ == "__main__":
    sys.exit(main())
