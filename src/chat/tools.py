"""
Agent tools exposed to the chat ReAct agent.

Each `@tool` returns a JSON-serialisable dict that the agent can read into
its messages. Tool I/O is the only bridge between the chat agent and the
bundle pipeline (or the bundle editor).
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from pathlib import Path
from typing import Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.types import Command

log = logging.getLogger(__name__)

from config import settings
from domain.bundle_editor import (
    AmbiguousFormError,
    BundleOrigin,
    apply_field_edits,
    classify_bundle,
    find_bundle_ids as _find_bundle_ids,
    list_bundle_fields as _list_bundle_fields,
    load_form_rule_context,
    split_pasted_ids,
    unlinked_forms_in_bundle,
)
from domain.docs.knowledge_base import DocsKnowledgeBase
from domain.generators import name_key, unlinked_form_names, unlinked_forms, unlinked_forms_error
from domain.rules.generator import RuleGenerator
from domain.rules.prompts import current_form_value_method, entity_param_for_form_type
from domain.rules.rule_spec import RuleKind, RuleResult, RuleSpec
from domain.rules.validator import (
    OFF_BUNDLE_WARNING,
    PROPERTY_CALLED_WARNING,
    UNKNOWN_METHOD_WARNING,
    WRONG_FORM_TYPE_WARNING,
)
from domain.rules.validator import validate_and_decide as _validate_and_decide
from domain.spreadsheets import find_spreadsheets
from domain.wording import first_names
from pipeline import initial_state
from pipeline.graph import build_phase1_graph, build_phase2_graph

# ── Pipeline graphs (compiled once, shared by every tool call) ───────────────
#
# Two-phase split avoids LangGraph 1.x's broken HITL machinery (dynamic
# `interrupt()` raised without persisting; `interrupt_before` hung inside
# ainvoke). Phase 1 parses + enriches and ends; if `pending_changes` is
# non-empty the tool stashes the state in `_saved_states` and returns
# `needs_confirmation`. On resume, the saved state is reloaded,
# `user_resolutions` is set, and Phase 2 finishes the build.
#
# In-process dict — state is lost on autopilot restart. Same v1 limitation
# documented in `AVNI_WEBAPP_INTEGRATION_SDD §8.2`. Cross-restart durability
# can be added later by pickling the dict to disk under autopilot_session_dir.

_phase1_graph = build_phase1_graph()
_phase2_graph = build_phase2_graph()
_rule_generator = RuleGenerator()
_docs_kb = DocsKnowledgeBase()
_saved_states: dict[str, dict] = {}
# Webapp session id that started each paused run, so one chat cannot resume
# (and take the bundle of) another chat's run.
_saved_state_owners: dict[str, str] = {}
# Chat-added fields each run was cleared to remove when it started; a field
# added while the run waits for confirmation needs its own go-ahead.
_run_cleared_chat_fields: dict[str, list] = {}


# ── Helpers ──────────────────────────────────────────────────────────────────


_NO_SPREADSHEET_ERROR = (
    "No spreadsheet has been uploaded. Ask the user to upload their "
    "scoping / modelling .xlsx files first."
)


def _session_of(config: RunnableConfig | None):
    """The webapp `ChatSession` for this tool call, or None in the REPL."""
    return (config or {}).get("configurable", {}).get("session")


_NO_BUNDLE_ERROR = (
    "No bundle available — the organisation's current setup is not loaded "
    "in this chat and none was built here."
)


def _resolve_bundle_path(bundle_path: str | None, config: RunnableConfig | None) -> str | None:
    """The webapp session's bundle, or the explicit `bundle_path` in the REPL.

    A webapp session only ever reads or edits its own bundle; a path the
    agent passes there is ignored.
    """
    session = _session_of(config)
    if session is not None:
        return str(session.bundle_path) if session.bundle_path else None
    return bundle_path or None


_SETUP_LOADING_ERROR = (
    "The organisation's current setup is still loading. Ask the user to try "
    "again in a moment."
)

_CHAT_FIELDS_REMOVED_BY_UPDATE = (
    "Not updated yet. An update from the spreadsheets removes every field "
    "they do not have, so any of these fields added in this chat that are "
    "not in the spreadsheets would be removed: {fields}."
)
_CHAT_FIELDS_LOST_BY_BUILD = (
    "Not built yet. A build is made from the spreadsheets only, so these "
    "fields added in this chat would not be in it unless the spreadsheets "
    "have them: {fields}."
)
_CHAT_FIELDS_NEXT_STEP = (
    " Tell the user, suggest adding them to the spreadsheet first, and call "
    "again with confirmed_chat_fields_may_be_removed=true only after they "
    "say to go ahead."
)


def _chat_fields_unconfirmed(session, confirmed: bool) -> bool:  # noqa: ANN001
    return bool(getattr(session, "fields_added_in_chat", None)) and not confirmed


def _chat_fields_error(session, template: str, fields: list | None = None) -> dict:  # noqa: ANN001
    listed = ", ".join(
        f"{form} › {name}" for form, name in (fields or session.fields_added_in_chat)
    )
    return {"status": "error", "error": template.format(fields=listed) + _CHAT_FIELDS_NEXT_STEP}


async def _run_and_report(initial: dict, thread_id: str, session, config) -> dict:  # noqa: ANN001
    """Run phase 1 (and phase 2 when nothing needs confirming) and report it.

    A run that pauses keeps which chat started it and which chat-added
    fields it was cleared to drop, so `resume_bundle` can check both.
    """
    result = await _run_phase1_then_pause_or_finish(initial, thread_id)
    if session is not None and result.get("status") == "needs_confirmation":
        _saved_state_owners[thread_id] = getattr(session, "session_id", "")
        _run_cleared_chat_fields[thread_id] = list(
            getattr(session, "fields_added_in_chat", None) or []
        )
    return _report_bundle(result, config)


_SEPARATE_BUILD_NOT_CONFIRMED_ERROR = (
    "Not built. The organisation's current setup could not be loaded, or its "
    "forms were set up outside Autopilot, so a build makes a separate new set "
    "of forms that uploading would add next to the existing ones (possible "
    "duplicate forms and questions). Tell the user this in plain words; call "
    "again with confirmed_separate_build=true only after they say to go ahead."
)

_UNUPDATABLE_BUNDLE_ERRORS = {
    BundleOrigin.NO_FORMS: (
        "The organisation's bundle has no forms yet, so there is nothing to "
        "update. Build the app from the spreadsheets instead."
    ),
    BundleOrigin.OTHER: (
        "The organisation's forms were set up outside Autopilot, so they "
        "cannot be updated from spreadsheets. Field changes can still be made "
        "by name; a build from the spreadsheets would make a separate new set "
        "of forms."
    ),
}


_UNREADABLE_BUNDLE_ERROR = (
    "The bundle could not be read; it is not a bundle ZIP file or folder."
)


def _new_thread_id(org: str) -> str:
    """Id of a build or update run; random so two chats for one org never share one."""
    return f"bundle-{org}-{int(time.time())}-{secrets.token_hex(4)}"


def _org_dirs(org: str, session) -> tuple[str, str]:  # noqa: ANN001
    """Spreadsheet and output folders: the chat's own in a webapp session,
    `<input_root>/<org>` and `<output_root>/<org>` in the REPL."""
    if session is not None:
        return str(session.input_dir), str(session.output_dir)
    return os.path.join(settings.input_root, org), os.path.join(settings.output_root, org)


def _has_spreadsheets(input_dir: str) -> bool:
    return bool(find_spreadsheets(input_dir))


def _unreadable_bundle(exc: FileNotFoundError) -> dict:
    """Error result for a bundle that cannot be opened; the path goes to the log only."""
    log.warning(f"unreadable bundle: {exc}")
    return {"status": "error", "error": _UNREADABLE_BUNDLE_ERROR}


def _report_bundle(result: dict, config: RunnableConfig | None) -> dict:
    """Keep server paths out of what the agent reads in a webapp session, and hand notes to the chat.

    The session takes the changed bundle's path and the result carries only
    `bundle_updated`; the chat service shows the bundle card from it. The
    session also takes the result's `notices`, which the chat service shows
    as they are, whatever the model says. The model reads the same notes as
    `already_shown_to_user`, to answer questions about them without
    repeating them; the forms an update left as they are travel only in
    those notes. The other lists the notes name stay in the result in full,
    as a note names at most ten. In the REPL the result keeps `zip_path` and `notices` for
    the person at the terminal.
    """
    session = _session_of(config)
    unlinked_by_uuid = result.pop("unlinked_form_uuids", None)
    if session is None:
        return result
    session.pending_notices = result.pop("notices", [])
    result.pop("forms_not_in_spreadsheets", None)
    if session.pending_notices:
        result["already_shown_to_user"] = list(session.pending_notices)
    zip_path = result.pop("zip_path", "")
    if zip_path:
        session.bundle_path = Path(zip_path)
        result["bundle_updated"] = True
        _carry_build_errors(session, result, unlinked_by_uuid or {})
        _track_fields_added_in_chat(session, result)
    return result


def _carry_build_errors(session, result: dict, built_unlinked: dict[str, str]) -> None:  # noqa: ANN001
    """Keep a build's unlinked-forms error on every later card of that bundle.

    A build that leaves forms unlinked is offered with that error, and the
    card holds back Upload to org while it has errors. A later field edit or
    update changes the same bundle but cannot link forms, and its own result
    carries no build errors, so without this its card would offer the upload.
    The forms are checked again in the bundle, so one that is gone (or
    linked) no longer counts. Only forms a build in this chat left unlinked
    count: an org's own setup can hold forms with no mapping on purpose.
    Forms are matched by UUID, as several forms can share a name. When the
    bundle cannot be read again the error is kept, so Upload stays held back.
    """
    if result.get("mode") == "generate":
        session.build_unlinked_forms = dict(built_unlinked)
        return
    earlier: dict[str, str] = getattr(session, "build_unlinked_forms", None) or {}
    if not earlier:
        return
    try:
        in_bundle = unlinked_forms_in_bundle(str(session.bundle_path))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"unlinked-forms check skipped, keeping the build's error: {exc}")
        in_bundle = earlier
    still = {uuid: name for uuid, name in earlier.items() if uuid in in_bundle}
    session.build_unlinked_forms = still
    if still:
        names = list(still.values())
        result["unlinked_forms"] = names
        result["errors"] = [*(result.get("errors") or []), unlinked_forms_error(names)]


def fields_added_after_edits(
    added: list[tuple[str, str]], operations: list[dict], applied: set[str],
) -> list[tuple[str, str]]:
    """The (form, field) pairs added in this chat that are still in the
    bundle under those names, after the applied `operations` in order.

    An add records the field; a remove of a recorded field forgets it, and a
    rename carries it to its new name, so an update never asks about a field
    the chat has already taken out, or names it by an old name. Names match
    the way field edits match them: case-folded, surrounding spaces ignored.
    """
    def key(form: str | None, name: str | None) -> tuple[str, str]:
        return (form or "").strip().lower(), (name or "").strip().lower()

    tracked = list(added)
    for op in operations:
        if op.get("op_id") not in applied:
            continue
        target, payload = op.get("target") or {}, op.get("payload") or {}
        form, kind = target.get("form", ""), op.get("kind")
        if kind == "field.add":
            name = payload.get("name", "")
            if key(form, name) not in {key(*f) for f in tracked}:
                tracked.append((form, name))
        elif kind == "field.remove":
            tracked = [f for f in tracked if key(*f) != key(form, target.get("field"))]
        elif kind == "field.rename":
            new_name = (payload.get("new_name") or "").strip()
            tracked = [
                (f[0], new_name) if key(*f) == key(form, target.get("field")) else f
                for f in tracked
            ]
    return tracked


def _track_fields_added_in_chat(session, result: dict) -> None:  # noqa: ANN001
    """Forget chat-added fields once a build or update has replaced or
    checked the bundle against the spreadsheets."""
    if result.get("mode") in ("generate", "edit_from_spec"):
        session.fields_added_in_chat = []



def _skipped_sheets_entry(state: dict) -> dict:
    """`skipped_sheets` for a result, left out when no sheet was skipped."""
    return {"skipped_sheets": list(state["skipped_sheets"])} if state.get("skipped_sheets") else {}


def _summarize(state: dict) -> dict:
    """Build the success-summary dict the chat agent reports.

    `notices` holds plain-words notes the user must see whatever the model
    says, on success and on error: sheets nothing was read from, and an
    update's forms left as they are. The web chat shows them itself.
    """
    cancel_count = sum(
        1 for f in state.get("mapping_specs", [])
        if "Cancellation" in f["name"]
    )
    main_forms = len(state.get("forms_json", [])) - cancel_count
    summary = {
        "status": "done",
        "mode": state.get("mode", "generate"),
        "org": state.get("org_name", ""),
        "subject_types": len(state.get("subject_types_json", [])),
        "programs": len(state.get("programs_json", [])),
        "encounter_types": len(state.get("encounter_types_json", [])),
        "main_forms": main_forms,
        "cancellation_forms": cancel_count,
        "concepts": len(state.get("concepts_json", [])),
        "form_mappings": len(state.get("form_mappings_json", [])),
        "zip_path": state.get("zip_path", ""),
        "applied_changes": state.get("applied_changes", []),
        "enrich_warnings": state.get("enrich_warnings", []),
        "parse_warnings": state.get("parse_warnings", []),
        "errors": state.get("errors", []),
        "notices": list(state.get("skipped_sheet_notes", [])),
        **_skipped_sheets_entry(state),
    }
    unread_selection_types = state.get("unread_selection_types") or []
    if unread_selection_types:
        summary["unread_selection_types"] = unread_selection_types
        summary["notices"].append(
            "These Selection Type cells were not understood, so the fields were "
            "read as single select: " + first_names(unread_selection_types)
            + ". Write Single Select or Multi Select there; once a field is "
            "uploaded, Avni cannot switch it to multi select."
        )
    if state.get("names_over_limit"):
        _shape_stopped_summary(summary, state)
    elif state.get("mode") == "edit_from_spec":
        _shape_edit_from_spec_summary(summary, state)
    elif summary["zip_path"]:
        _shape_generate_summary(summary, state)
    return summary


def _shape_stopped_summary(summary: dict, state: dict) -> None:
    """A build or update stopped before anything was written: say why."""
    for key in _SPEC_COUNT_KEYS:
        summary.pop(key, None)
    summary["status"] = "error"
    summary["zip_path"] = ""
    outcome = (
        "Nothing in the bundle was changed."
        if state.get("mode") == "edit_from_spec" else "The app was not built."
    )
    summary["error"] = " ".join([outcome, *summary["errors"]])


_NO_FORM_LINKED_ERROR = (
    "None of the forms could be linked to a subject type, program or visit "
    "type, so the app would have no screens to open them and the bundle is "
    "not offered. Try building again; if it fails again, ask the Avni team."
)


def _shape_generate_summary(summary: dict, state: dict) -> None:
    """Name forms the build could not link, and withhold a bundle that links none.

    Linking forms is done by the model alone; when that call is skipped or
    fails every form is left unlinked, and such a bundle must not be shown
    as ready.
    """
    forms = state.get("forms_json", [])
    mappings = state.get("form_mappings_json", [])
    unlinked = unlinked_form_names(forms, mappings)
    if not unlinked:
        return
    summary["unlinked_forms"] = unlinked
    summary["unlinked_form_uuids"] = unlinked_forms(forms, mappings)
    if len(unlinked) == len(forms):
        log.warning(f"build withheld: none of {len(forms)} form(s) linked")
        summary["status"] = "error"
        summary["error"] = _NO_FORM_LINKED_ERROR
        summary["zip_path"] = ""
        for key in _SPEC_COUNT_KEYS:
            summary.pop(key, None)
        return
    summary["errors"] = [*summary["errors"], unlinked_forms_error(unlinked)]


# Counts of the bundle built from the spreadsheets. An update applies only
# the diff, and a withheld build offers no bundle, so neither reports them.
_SPEC_COUNT_KEYS = (
    "subject_types", "programs", "encounter_types", "main_forms",
    "cancellation_forms", "concepts", "form_mappings",
)


def _fields_removed_by_update(state: dict) -> list[str]:
    """`Form › Field` for each field the update voided because the
    spreadsheets no longer have it."""
    applied = set((state.get("edit_result") or {}).get("applied") or [])
    return [
        f"{op['target'].get('form')} › {op['target'].get('field')}"
        for op in state.get("diff_ops") or []
        if op.get("kind") == "field.remove" and op.get("op_id") in applied
    ]


def _shape_edit_from_spec_summary(summary: dict, state: dict) -> None:
    """Report what an update applied, what it could not, and whether it changed anything.

    `zip_path` is set only when the bundle changed, so the bundle card is
    shown only then. Forms of the bundle that the spreadsheets do not
    mention are named, so "nothing changed" is never read as "matches".
    """
    for key in _SPEC_COUNT_KEYS:
        summary.pop(key, None)
    summary["edit_result"] = state.get("edit_result", {})
    unmatched = state.get("unmatched_forms") or []
    summary["unmatched_forms"] = unmatched
    not_in_spreadsheets = state.get("forms_not_in_spec") or []
    summary["forms_not_in_spreadsheets"] = not_in_spreadsheets
    errors = list(summary["errors"])
    if unmatched:
        errors.append(
            "These spreadsheet forms are not in the current bundle, and an "
            "update cannot add new forms, so they were left out: "
            + ", ".join(unmatched) + "."
        )
    summary["errors"] = errors
    left_as_they_are = (
        "These forms are in the app but not in the spreadsheets, and an update "
        "does not remove forms, so they were left as they are: "
        + ", ".join(not_in_spreadsheets) + "."
        if not_in_spreadsheets else ""
    )
    if left_as_they_are:
        summary["notices"].append(left_as_they_are)
    name_clashes = state.get("name_clashes") or []
    if name_clashes:
        summary["name_clashes"] = name_clashes
        summary["notices"].append(
            "These spreadsheet rows were left out, as Avni shows two names that "
            "differ only in capitals as one question: " + first_names(name_clashes)
            + ". Rename one row of each pair and update again."
        )
    pages_not_added = state.get("pages_not_added") or []
    if pages_not_added:
        summary["pages_not_added"] = pages_not_added
        summary["notices"].append(
            "These pages are new in the spreadsheets, and an update does not add "
            "pages, so they and their fields were left out: "
            + first_names(pages_not_added) + "."
        )
    pages_not_removed = state.get("pages_not_removed") or []
    if pages_not_removed:
        summary["pages_not_removed"] = pages_not_removed
        summary["notices"].append(
            "These pages are in the app but not in the spreadsheets, and an update "
            "does not remove pages, so they and their fields were left as they are: "
            + first_names(pages_not_removed) + "."
        )
    on_another_page = state.get("fields_on_another_page") or []
    if on_another_page:
        summary["fields_on_another_page"] = on_another_page
        summary["notices"].append(
            "These fields are on another page in the spreadsheets, and an update "
            "does not move fields between pages, so they were left on their page: "
            + first_names(on_another_page) + "."
        )
    unapplied = state.get("unapplied_changes") or []
    if unapplied:
        summary["unapplied_changes"] = unapplied
        summary["notices"].append(
            "These fields are changed in the spreadsheets in a way an update does "
            "not apply, so the app keeps them as they were: " + first_names(unapplied)
            + ". An update does not add options to an existing field or change its "
            "mandatory setting, data type, unit or limits."
        )
    entities_not_added = state.get("entities_not_added") or []
    if entities_not_added:
        summary["entities_not_added"] = entities_not_added
        summary["notices"].append(
            "These are new in the spreadsheets, and an update does not add subject "
            "types, programs or visit types, so they were left out: "
            + first_names(entities_not_added) + "."
        )
    selection_differences = state.get("selection_type_differences") or []
    if selection_differences:
        summary["selection_type_differences"] = selection_differences
        summary["notices"].append(
            f"{len(selection_differences)} field(s) are set differently in the "
            "spreadsheets, and the update left them as they are: "
            + first_names(selection_differences)
            + ". Avni cannot switch a field it already has between single and "
            "multi select, as answers already saved would change shape."
        )
    removed = _fields_removed_by_update(state)
    if removed:
        summary["removed_fields"] = removed
        summary["notices"].append(
            "These fields are not in the spreadsheets, so the update removed "
            "them from the app: " + first_names(removed)
            + ". To keep one, add it to the spreadsheet and update again."
        )
    if summary["zip_path"]:
        return
    matched_forms = len(state.get("forms_json", [])) - len(unmatched)
    if not errors and not_in_spreadsheets and matched_forms == 0:
        errors.append("None of the app's forms are in the spreadsheets, so there was nothing to update.")
    if errors:
        summary["status"] = "error"
        summary["error"] = " ".join(["Nothing in the bundle was changed.", *errors])
    else:
        summary["no_changes"] = True
        summary["message"] = _no_changes_message(
            fields_not_applied=bool(unapplied),
            entities_left_out=bool(entities_not_added),
            selection_differs=bool(selection_differences),
            rows_left_out=bool(name_clashes),
            pages_left=bool(pages_not_added or pages_not_removed),
            fields_on_another_page=bool(on_another_page),
            other_forms_left=bool(left_as_they_are),
        )


# What an update leaves as it is, said whenever it changed nothing. Worded
# so it does not suggest the spreadsheets hold such a change; the ones found
# are named in the result's notices.
_NOT_APPLIED_BY_UPDATES = (
    "An update adds, removes and reorders fields on a page; it does not change "
    "an existing field's options, mandatory setting, data type, unit or limits, "
    "or add or remove pages, and does not add subject types, programs or visit types."
)


def _no_changes_message(*, fields_not_applied: bool, entities_left_out: bool, selection_differs: bool,
                        rows_left_out: bool, pages_left: bool, fields_on_another_page: bool,
                        other_forms_left: bool) -> str:
    """Why an update that wrote nothing changed nothing. Never says the app
    matches the spreadsheets: an update does not apply every kind of change."""
    reasons = [
        *(["the field changes listed were not applied"] if fields_not_applied else []),
        *(["the new subject types, programs or visit types listed were left out"]
          if entities_left_out else []),
        *(["the fields set differently for single or multi select were left as "
           "they are, as Avni cannot switch a field it already has"] if selection_differs else []),
        *(["the spreadsheet rows whose names differ from another only in capitals "
           "were left out"] if rows_left_out else []),
        *(["the page changes listed were not applied"] if pages_left else []),
        *(["the fields the spreadsheets put on another page were left on their "
           "page"] if fields_on_another_page else []),
        *(["the app's forms that are not in the spreadsheets were left as they are"]
          if other_forms_left else []),
    ]
    if reasons:
        return f"Nothing was changed: {'; '.join(reasons)}. {_NOT_APPLIED_BY_UPDATES}"
    return (f"Nothing was changed: the spreadsheets add, remove or reorder no field. "
            f"{_NOT_APPLIED_BY_UPDATES}")


async def _run_phase1_then_pause_or_finish(initial: dict, thread_id: str) -> dict:
    """Run phase 1; if `pending_changes` is non-empty, save state and return
    needs_confirmation. Otherwise run phase 2 to completion and summarize.

    `ainvoke` (not `invoke`) so the call stays in the chat agent's event loop.
    With sync `invoke` LangChain wraps sync tools in a thread executor, where
    LangGraph 1.x's internal awaits would have no event loop.
    """
    phase1_state = await _phase1_graph.ainvoke(initial)
    if phase1_state.get("entity_spec") is None:
        errors = phase1_state.get("errors") or ["The spreadsheets could not be read."]
        log.info(f"phase1-aborted thread_id={thread_id} errors={len(errors)}")
        return {
            "status": "error",
            "error": " ".join(errors),
            "notices": list(phase1_state.get("skipped_sheet_notes") or []),
            **_skipped_sheets_entry(phase1_state),
        }
    pending = phase1_state.get("pending_changes") or []
    log.info(
        "phase1-done thread_id=%s pending=%d errors=%d",
        thread_id, len(pending), len(phase1_state.get("errors") or []),
    )

    if pending:
        _saved_states[thread_id] = phase1_state
        return {
            "status": "needs_confirmation",
            "thread_id": thread_id,
            "payload": {
                "kind": "confirm_changes",
                "org": phase1_state.get("org_name", ""),
                "changes": pending,
            },
        }

    # No HITL required — fast-path straight to phase 2.
    return await _run_phase2(phase1_state, thread_id)


async def _run_phase2(phase1_state: dict, thread_id: str) -> dict:
    log.info(
        "phase2-start thread_id=%s resolutions=%d",
        thread_id, len(phase1_state.get("user_resolutions") or {}),
    )
    final_state = await _phase2_graph.ainvoke(phase1_state)
    log.info(
        "phase2-done thread_id=%s zip=%s errors=%d",
        thread_id,
        bool(final_state.get("zip_path")),
        len(final_state.get("errors") or []),
    )
    return _summarize(final_state)


# ── Tools ────────────────────────────────────────────────────────────────────


@tool
async def generate_bundle(
    org: str,
    user_instructions: str | None = None,
    confirmed_separate_build: bool = False,
    confirmed_chat_fields_may_be_removed: bool = False,
    config: RunnableConfig = None,
) -> dict:
    """Start an Avni bundle generation for a specific org.

    Reads the org's uploaded .xlsx files and builds a new bundle with new
    UUIDs. The deterministic parser runs first,
    then Claude (Haiku) enriches each form's spec — fixing option splits,
    inferring missing data types, predicting min/max bounds, etc.

    If any refinement requires user confirmation (long-name shortening,
    duplicate-field disambiguation, min/max bounds, user-driven add/remove),
    the pipeline pauses and this tool returns a `needs_confirmation` payload.
    The agent should present the proposed changes to the user, gather their
    answers as a `{change_id: "yes"|"no"|"edit:<value>"}` dict, then call
    `resume_bundle(thread_id, resolutions)` to finish the run.

    Args:
        org: Org subfolder name, case-insensitive (e.g. 'srijan').
        user_instructions: Optional natural-language instruction passed to
            the LLM enrichment step (e.g. "also add a Sponsor field to
            Pregnancy Enrolment").
        confirmed_separate_build: Set to true only after the user has heard
            that this build is separate from the organisation's existing
            forms and still wants it. Required when the organisation's setup
            could not be loaded or its forms were set up outside Autopilot.
        confirmed_chat_fields_may_be_removed: Set to true only after the user
            has heard that fields added in this chat are not carried into a
            build from the spreadsheets, and still wants it. Required when
            fields were added in this chat; the tool names them.
    """
    org = org.strip().lower()
    session = _session_of(config)
    input_dir, output_dir = _org_dirs(org, session)
    if not _has_spreadsheets(input_dir):
        return {"status": "error", "error": _NO_SPREADSHEET_ERROR}
    if session is not None:
        if session.org_setup_loading:
            return {"status": "error", "error": _SETUP_LOADING_ERROR}
        if session.build_needs_confirmation and not confirmed_separate_build:
            return {"status": "error", "error": _SEPARATE_BUILD_NOT_CONFIRMED_ERROR}
        if _chat_fields_unconfirmed(session, confirmed_chat_fields_may_be_removed):
            return _chat_fields_error(session, _CHAT_FIELDS_LOST_BY_BUILD)

    thread_id = _new_thread_id(org)
    if session is not None:
        # Each build gets its own folder: the pipeline writes `<Org>.zip`,
        # and a build that is withheld must not overwrite the bundle the
        # chat already has.
        output_dir = os.path.join(output_dir, thread_id)
    initial = initial_state(org, input_dir, output_dir, user_instructions)
    return await _run_and_report(initial, thread_id, session, config)


@tool
async def edit_bundle_from_spec(
    org: str,
    user_instructions: str | None = None,
    confirmed_chat_fields_may_be_removed: bool = False,
    config: RunnableConfig = None,
) -> dict:
    """Update the org's existing bundle from the current source .xlsx (the spec).

    Reads the org's uploaded .xlsx files, re-runs the deterministic parser and
    the LLM enrichment pass (may pause for user confirmation of long-name
    shortenings / duplicate-field disambiguations — same as generate_bundle),
    then diffs the regenerated desired bundle against the existing bundle and
    applies the resulting field-level edits (add / remove / reorder)
    atomically. Pages are neither added nor removed, and fields are not moved
    between pages. An existing field's single/multi select setting is never
    changed, and rows whose names differ from another only in capitals are
    left out; the result names these. In a webapp session the existing
    bundle is the org's current setup loaded at the start of the chat, or the
    bundle built in this chat.

    Field UUIDs are preserved across the edit. Removed fields are voided so
    Avni soft-deletes the records on re-upload; surviving fields keep their
    UUIDs and observation history.

    If LLM enrichment proposes any changes, the pipeline pauses and this
    tool returns `needs_confirmation`. Resume with the existing
    `resume_bundle(thread_id, resolutions)` — same as for generate_bundle.

    Any field the spreadsheets do not have is removed, including fields
    added in this chat. When fields were added in this chat the tool first
    returns an error naming them; call again with
    `confirmed_chat_fields_may_be_removed=true` once the user agrees.

    Args:
        org: Org subfolder name, case-insensitive (e.g. 'srijan').
        user_instructions: Optional natural-language instruction passed to
            the LLM enrichment step.
        confirmed_chat_fields_may_be_removed: Set to true only after the user
            has heard which fields added in this chat the update may remove
            and still wants it.
    """
    org = org.strip().lower()
    session = _session_of(config)
    input_dir, output_dir = _org_dirs(org, session)
    if session is not None:
        bundle_path = str(session.bundle_path) if session.bundle_path else ""
    else:
        bundle_path = os.path.join(settings.output_root, org, f"{org.capitalize()}.zip")
    if not _has_spreadsheets(input_dir):
        return {"status": "error", "error": _NO_SPREADSHEET_ERROR}
    if session is not None and session.org_setup_loading:
        return {"status": "error", "error": _SETUP_LOADING_ERROR}
    if not bundle_path or not os.path.exists(bundle_path):
        return {
            "status": "error",
            "error": (
                "The organisation has no bundle to update — its current setup "
                "is not loaded in this chat and none was built here. Do not "
                "build a new one without telling the user why and asking."
            ),
        }
    try:
        origin = classify_bundle(bundle_path)
    except FileNotFoundError as exc:
        return _unreadable_bundle(exc)
    if origin is not BundleOrigin.AUTOPILOT:
        return {"status": "error", "error": _UNUPDATABLE_BUNDLE_ERRORS[origin]}
    if session is not None and _chat_fields_unconfirmed(
        session, confirmed_chat_fields_may_be_removed,
    ):
        return _chat_fields_error(session, _CHAT_FIELDS_REMOVED_BY_UPDATE)

    thread_id = _new_thread_id(org)
    initial = initial_state(
        org, input_dir, output_dir, user_instructions,
        mode="edit_from_spec", bundle_path=bundle_path,
    )
    return await _run_and_report(initial, thread_id, session, config)


@tool
async def resume_bundle(
    thread_id: str,
    resolutions: dict[str, str],
    confirmed_chat_fields_may_be_removed: bool = False,
    config: RunnableConfig = None,
) -> dict:
    """Resume a paused bundle run after the user confirms pending changes.

    Args:
        thread_id: The id returned in the prior `generate_bundle` /
            `resume_bundle` `needs_confirmation` response.
        resolutions: A dict mapping each `change_id` to one of:
            "yes"               — apply Claude's proposed `after`
            "no"                — skip this change
            "edit:<new_value>"  — apply with a user-provided override
        confirmed_chat_fields_may_be_removed: Set to true only after the
            user agreed that fields added in this chat while the run waited
            may be removed (the tool names them when it applies).
    """
    session = _session_of(config)
    owner = _saved_state_owners.get(thread_id)
    if session is not None and owner is not None and owner != getattr(session, "session_id", ""):
        log.warning(f"resume_bundle thread_id={thread_id} belongs to another session")
        return {"status": "error", "code": "E_NOT_THIS_CHAT", "error": (
            f"thread_id={thread_id!r} is not a run of this chat. Use the "
            "thread_id from this chat's own needs_confirmation result; do not "
            "start a new run because of this."
        )}
    if session is not None and thread_id in _saved_states:
        cleared = _run_cleared_chat_fields.get(thread_id, [])
        added_since = [f for f in session.fields_added_in_chat if f not in cleared]
        if added_since and not confirmed_chat_fields_may_be_removed:
            template = (
                _CHAT_FIELDS_REMOVED_BY_UPDATE
                if _saved_states[thread_id].get("mode") == "edit_from_spec"
                else _CHAT_FIELDS_LOST_BY_BUILD
            )
            return _chat_fields_error(session, template, added_since)
    saved = _saved_states.pop(thread_id, None)
    _saved_state_owners.pop(thread_id, None)
    _run_cleared_chat_fields.pop(thread_id, None)
    log.info(
        "resume_bundle thread_id=%s found_saved=%s n_resolutions=%d",
        thread_id, saved is not None, len(resolutions or {}),
    )
    if saved is None:
        return {
            "status": "error",
            "code": "E_NO_CHECKPOINT",
            "error": (
                f"The paused bundle run for thread_id={thread_id!r} is gone "
                "(likely a service restart). The pending changes the user "
                "decided on cannot be applied — the run that produced them "
                "no longer exists. Tell the user the previous run was lost "
                "and ask whether they want to start a NEW run. Do NOT call "
                "generate_bundle without the user's explicit confirmation, "
                "and do NOT claim you can carry their previous decisions "
                "forward — you cannot."
            ),
        }
    saved["user_resolutions"] = resolutions or {}
    return _report_bundle(await _run_phase2(saved, thread_id), config)


@tool
def list_bundle_fields(
    bundle_path: str | None = None,
    form_name: str | None = None,
    form_uuid: str | None = None,
    ids: list[str] | None = None,
    config: RunnableConfig = None,
) -> dict:
    """Inspect a bundle (ZIP or unpacked directory) and return a compact
    summary of its forms, sections, and fields. Deleted forms are left out.
    Coded fields include their `answers` list.

    Three ways to call it:
    - No `form_name`, `form_uuid` or `ids`: every form, with no IDs. Each
      form has `usedIn`: one entry per form mapping with the `subjectType`,
      `program` and `encounterType` the form is used for (keys absent when
      they do not apply). A form whose name another form shares also has its
      `uuid`, so the copies can be told apart. Call this once per chat; it
      stays in the conversation, so read it again from there. In the webapp
      a repeat call on an unchanged app returns only `unchanged` and a
      `note`. The list is the setup as downloaded when the chat opened (plus
      changes made in this chat), not a fresh read of the server.
    - `form_name` (plus `form_uuid` when several forms share the name): that
      form only, with its `uuid` and each field's form element `uuid` and
      `conceptUuid`. Use it when you need IDs for one form.
    - `ids`: IDs the user pasted, as given (any case, quoted, or several in
      one entry joined by commas or spaces). Returns `matches`, keyed by the
      cleaned lower-case ID: for each ID the form,
      page (`section`) and field it belongs to and whether it matched a
      form, a field (form element) or a concept; an empty list when nothing
      matches. `formDeleted` marks a match found only on a deleted form.

    Rules read a field's value by `conceptName`, which can differ from the
    question `name`. Use this output to answer which subject type, program
    or visit type a form belongs to and to fill in IDs yourself — never ask
    the user for an ID or a mapping this tool can give.

    Use this BEFORE any tool that takes bundle names as arguments so your
    call uses real names from the bundle. The user often types informally —
    "supporting family", "marital", "baseline form" — but the bundle stores
    exact phrasings. Match is EXACT downstream (case + punctuation), so
    ground your args against this tool's output first.

    In a webapp session omit `bundle_path` — the session's bundle (the org's
    current setup, or the bundle built in this chat) is always used.

    Args:
        bundle_path: Path to a bundle ZIP file or an unpacked bundle directory.
            Ignored in a webapp session; required in the REPL.
        form_name: Exact name of one form whose IDs you need.
        form_uuid: The form's `uuid`, only when several forms share the name.
        ids: IDs the user pasted, to match to forms and fields.
    """
    resolved = _resolve_bundle_path(bundle_path, config)
    if not resolved:
        return {"status": "error", "error": _NO_BUNDLE_ERROR}
    form_uuid = (form_uuid or "").strip() or None
    if form_name is not None and not form_name.strip():
        if not form_uuid:
            return {"status": "error", "error": "Form name is empty."}
        form_name = None
    if ids is not None:
        if not split_pasted_ids(ids):
            return {"status": "error", "error": "No IDs given to look up."}
        if form_name or form_uuid:
            return {"status": "error", "error": (
                "Pass either ids or form_name/form_uuid, not both: ids are "
                "matched across every form."
            )}
    full_list = ids is None and form_name is None and form_uuid is None
    session = _session_of(config)
    snapshot = _bundle_snapshot_key(resolved)
    if full_list and session is not None and snapshot is not None \
            and getattr(session, "fields_listed_for", None) == snapshot:
        return {"status": "done", "result": {
            "unchanged": True, "note": _FIELD_LIST_UNCHANGED_NOTE,
        }}
    try:
        if ids is not None:
            fields = _find_bundle_ids(resolved, ids)
        else:
            fields = _list_bundle_fields(resolved, form_name, form_uuid)
    except FileNotFoundError as exc:
        return _unreadable_bundle(exc)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": str(exc)}
    fields.pop("bundle_path", None)
    if (form_name or form_uuid) and ids is None and not fields["forms"]:
        missing = f"{form_name!r} with uuid {form_uuid!r}" if form_uuid else repr(form_name)
        return {"status": "error", "error": f"No form {missing} in the bundle."}
    if full_list and session is not None and snapshot is not None:
        session.fields_listed_for = snapshot
    return {"status": "done", "result": fields}


_FIELD_LIST_UNCHANGED_NOTE = (
    "The app has not changed since the full field list was last returned in "
    "this chat; read it from there. It is the organisation's setup as "
    "downloaded when this chat opened, plus changes made in this chat. "
    "Changes made in App Designer since the chat opened are not in it; to "
    "see them the user starts a new chat."
)


def _bundle_snapshot_key(bundle_path: str) -> tuple | None:
    """Identity of a bundle ZIP's current contents, or None for a directory."""
    try:
        stat = os.stat(bundle_path)
    except OSError:
        return None
    if not os.path.isfile(bundle_path):
        return None
    return (os.path.abspath(bundle_path), stat.st_mtime_ns, stat.st_size)


@tool
def edit_bundle_fields(
    operations: list[dict],
    bundle_path: str | None = None,
    config: RunnableConfig = None,
) -> dict:
    """Add, rename, or remove fields in an already-generated bundle ZIP.

    Each operation has shape:
      {
        "op_id":  "<your-id>",
        "kind":   "field.add" | "field.rename" | "field.remove",
        "target": { "form": "...", "section": "...", "field": "..."?,
                    "field_uuid": "..."?, "form_uuid": "..."? },
        "payload": { ... }     # kind-specific
      }

    Pass `form_uuid` only when the field list shows the form's `uuid`
    (another form, possibly deleted, shares its name). For field.rename and
    field.remove, `field_uuid` (a field's `uuid` from the single-form field
    list) picks the field when two live fields in the section share a name;
    `field` may then be omitted.

    field.add payload: name (required), dataType (default 'Text'),
      mandatory?, options? (required for Coded), selectionType?, unit?, min?,
      max?.
    field.rename payload: new_name (required).
    field.remove payload: empty.

    A field's single/multi select setting cannot be switched: avni-server
    refuses that on a field it already has, as saved answers would change
    shape. Give `selectionType` when adding a field; re-adding a removed
    field keeps its setting, and asking for the other one is rejected
    ('not_allowed').

    Options and field names the organisation already has as concepts keep
    the organisation's concept. A field named like one of its concepts must
    have that concept's data type and, for Coded, its options; otherwise the
    op is rejected ('not_allowed') with a hint.

    Matching is case-folded + whitespace-stripped EXACT (no fuzzy). On a
    mismatch the op is rejected with kind 'not_found' / 'ambiguous_target' /
    'duplicate_name' / 'schema'; a rejection's `hint` says how to retry
    (e.g. pass field_uuid). Tell the user every entry of `warnings`.

    Removes set `voided: true` on the form element so the server soft-deletes
    the corresponding record on re-upload. Re-adding the same field name later
    reinstates the original element (UUID preserved).

    When at least one form or concept was changed, the chat shows the bundle
    card with its Download button (the result carries `bundle_updated` in a
    webapp session, or the edited bundle's `zip_path` in the REPL).

    In a webapp session omit `bundle_path` — the session's bundle (the org's
    current setup, or the bundle built in this chat) is always used.

    Args:
        operations: List of edit operation dicts (see above).
        bundle_path: Bundle ZIP or unpacked directory. Ignored in a webapp
            session; required in the REPL.
    """
    resolved = _resolve_bundle_path(bundle_path, config)
    if not resolved:
        return {"status": "error", "error": _NO_BUNDLE_ERROR}
    try:
        result = apply_field_edits(resolved, operations)
    except FileNotFoundError as exc:
        return _unreadable_bundle(exc)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"unexpected: {exc}"}
    response = {"status": "done", "result": result.model_dump(exclude={"bundle_path"})}
    if result.forms_modified or result.concepts_appended:
        response["zip_path"] = resolved
    session = _session_of(config)
    if session is not None:
        session.fields_added_in_chat = fields_added_after_edits(
            getattr(session, "fields_added_in_chat", None) or [],
            operations,
            set(result.applied),
        )
    return _report_bundle(response, config)


@tool
def suggest_form_rule(
    form_name: str,
    rule_kind: Literal[
        "visitScheduleRule",
        "validationRule",
        "editFormRule",
        "decisionRule",
    ],
    intent: str,
    form_uuid: str | None = None,
    config: RunnableConfig = None,
) -> dict:
    """Generate a form-level rule JS from a natural-language intent.

    Does NOT write to the bundle. On `status: "suggested"` the checked JS is in
    `js`; render it to the user as a fenced ```javascript code block. On
    `status: "rejected"` no JS is returned — relay the `warnings` instead.

    `rule_kind` picks which Avni rule field on the form JSON is targeted:

      - "visitScheduleRule"  → when the next visit should be scheduled
      - "validationRule"     → block-save messages when the form has bad data
      - "editFormRule"       → who/when an already-saved form can be edited
      - "decisionRule"       → values to write into concepts at submit time

    Eligibility rules (programme, visit, member addition) are not form rules
    and no tool covers them; do not map them to any of these kinds.

    Before calling this, ground the user's intent against the bundle. The
    user usually phrases informally — short form names, paraphrased field
    names, casual answer wording. Call `list_bundle_fields` first to discover
    exact form names, concept names, encounter type names, and coded-answer
    strings. Echo the resolved names back to the user when confirming so they
    catch any mis-mapping before acting on the suggestion.
    When the user asks to send the request straight to this tool, skip
    `list_bundle_fields` and call it with their names. An unknown form
    returns an error, and a rule that reads a field not on the form is
    rejected. When several forms share the name, the one used in the app
    (mapped to a subject type, program or visit type) is picked; if more
    than one is used, an error lists each copy's `uuid` and `usedIn` —
    ask the user which one is meant and call again with its `form_uuid`.

    Args:
        form_name: Exact name of the form (matches `form.name` in the bundle).
        form_uuid: The form's `uuid` from `list_bundle_fields`, only when
            several forms share `form_name`; otherwise leave it out.
        rule_kind: One of "visitScheduleRule", "validationRule",
            "editFormRule", "decisionRule".
        intent: Natural-language description of what the rule should DO, not
            how. e.g. "block saving when age < 18 or > 60" for a validation
            rule, "only the user who created the form can edit it" for an
            edit-form rule.
    """
    session = (config or {}).get("configurable", {}).get("session") if config else None
    bundle_path = str(session.bundle_path) if session and session.bundle_path else None
    if not bundle_path:
        return {"status": "error", "error": "No bundle available for this session."}

    try:
        kind = RuleKind(rule_kind)
    except ValueError:
        return {
            "status": "error",
            "error": (
                f"unknown rule_kind {rule_kind!r}; expected one of: "
                f"{[k.value for k in RuleKind]}"
            ),
        }

    try:
        context = load_form_rule_context(bundle_path, form_name, form_uuid)
    except AmbiguousFormError as exc:
        return {"status": "error", "error": str(exc), "forms": exc.candidates}
    except FileNotFoundError as exc:
        return _unreadable_bundle(exc)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"unexpected: {exc}"}

    if context is None:
        missing = f"{form_name!r} with uuid {form_uuid!r}" if form_uuid else repr(form_name)
        return {"status": "error", "error": f"form not found in bundle: {missing}"}

    spec = RuleSpec(
        rule_kind=kind,
        intent=intent,
        form_name=form_name,
        form_type=context["form_type"],
        subject_type=context["subject_type"],
        program=context["program"],
        encounter_type=context["encounter_type"],
        available_concepts=context["available_concepts"],
        available_encounter_types=context["available_encounter_types"],
        available_programs=context["available_programs"],
        concept_answers=context.get("concept_answers", {}),
        question_names_by_concept=context.get("question_names_by_concept", {}),
        question_group_children=context.get("question_group_children", {}),
        question_group_answers=context.get("question_group_answers", {}),
        repeatable_question_groups=context.get("repeatable_question_groups", {}),
    )

    result, ok, warnings = _generate_and_check(spec)

    if not ok:
        return {
            "status": "rejected",
            "form_name": form_name,
            "rule_kind": kind.value,
            "confidence": result.confidence,
            "warnings": warnings,
        }

    return {
        "status": "suggested",
        "form_name": form_name,
        "rule_kind": kind.value,
        "js": result.js,
        "confidence": result.confidence,
        "used_helpers": result.used_helpers,
        "referenced_concepts": result.referenced_concepts,
        "referenced_encounter_types": result.referenced_encounter_types,
        "warnings": warnings,
    }


@tool
def suggest_form_element_rule(
    form_name: str,
    page_name: str,
    field_name: str,
    intent: str,
    form_uuid: str | None = None,
    config: RunnableConfig = None,
) -> dict:
    """Generate a field-level rule JS from a natural-language intent.

    Does NOT write to the bundle. On `status: "suggested"` the checked JS is in
    `js`; render it to the user as a fenced ```javascript code block. On
    `status: "rejected"` no JS is returned — relay the `warnings` instead.

    Targets `form.formElementGroups[<page>].formElements[<field>].rule`.
    The behaviour mix (visibility / value / validation / answer-filter) is
    dictated by the intent text — examples:

      - "show this only when 'Consent given' is Yes"
      - "pre-fill with the value of 'Mobile number' from registration"
      - "block save when the date is in the past"
      - "only allow 'C-section' and 'Assisted' when 'Place of delivery' is Hospital"

    Before calling this, ground the user's intent against the bundle. Short
    form names, paraphrased field/page names, and casual answer wording are
    common — e.g. the user may say "yes" when the bundle answer is "Yes", or
    "place of birth" when the field is "Place of delivery". Call
    `list_bundle_fields` first to discover exact form, page, field, and
    coded-answer names. Echo the resolved names back to the user when
    confirming so any mis-mapping is caught before acting on the suggestion.
    When the user asks to send the request straight to this tool, skip
    `list_bundle_fields` and call it with their names. An unknown form
    returns an error, and a rule that reads a field not on the form is
    rejected. When several forms share the name, the one used in the app
    (mapped to a subject type, program or visit type) is picked; if more
    than one is used, an error lists each copy's `uuid` and `usedIn` —
    ask the user which one is meant and call again with its `form_uuid`.

    Args:
        form_name: Exact name of the form (matches `form.name` in the bundle).
        form_uuid: The form's `uuid` from `list_bundle_fields`, only when
            several forms share `form_name`; otherwise leave it out.
        page_name: Exact name of the page (matches `formElementGroups[i].name`).
        field_name: Exact name of the field (matches
            `formElementGroups[i].formElements[j].name`).
        intent: Natural-language description of what the rule should DO,
            not how. Any concept, field, or coded-answer names referenced
            in the intent must match the bundle EXACTLY — quote them as
            they appear in `list_bundle_fields` output (e.g. use 'Yes'
            not 'yes', 'Place of delivery' not 'where delivery happened').
            Name the fields the rule reads by their `conceptName` (rules read
            values by concept name), and say "this field" only for the field
            the rule is set on.
            Mixing behaviours is fine: a single intent can ask for
            visibility AND a default value AND validation — they all land
            in the same `FormElementStatus` return.
            Examples:
              - "show only when 'Consent given' is Yes"
              - "pre-fill with the value of 'Mobile number' from registration"
              - "block save when the date is before today"
              - "only allow 'C-section' and 'Assisted delivery' when
                 'Place of delivery' is Hospital"
    """
    session = (config or {}).get("configurable", {}).get("session") if config else None
    bundle_path = str(session.bundle_path) if session and session.bundle_path else None
    if not bundle_path:
        return {"status": "error", "error": "No bundle available for this session."}

    try:
        context = load_form_rule_context(bundle_path, form_name, form_uuid)
    except AmbiguousFormError as exc:
        return {"status": "error", "error": str(exc), "forms": exc.candidates}
    except FileNotFoundError as exc:
        return _unreadable_bundle(exc)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"unexpected: {exc}"}

    if context is None:
        missing = f"{form_name!r} with uuid {form_uuid!r}" if form_uuid else repr(form_name)
        return {"status": "error", "error": f"form not found in bundle: {missing}"}

    spec = RuleSpec(
        rule_kind=RuleKind.FORM_ELEMENT,
        intent=intent,
        form_name=form_name,
        form_type=context["form_type"],
        subject_type=context["subject_type"],
        program=context["program"],
        encounter_type=context["encounter_type"],
        available_concepts=context["available_concepts"],
        available_encounter_types=context["available_encounter_types"],
        available_programs=context["available_programs"],
        concept_answers=context.get("concept_answers", {}),
        question_names_by_concept=context.get("question_names_by_concept", {}),
        question_group_children=context.get("question_group_children", {}),
        question_group_answers=context.get("question_group_answers", {}),
        repeatable_question_groups=context.get("repeatable_question_groups", {}),
        target_question_group=context.get("question_group_by_question", {}).get(page_name, {}).get(field_name),
        target_field_question=field_name,
        target_field_concept=context.get("concept_by_question", {}).get(page_name, {}).get(field_name),
    )


    result, ok, warnings = _generate_and_check(spec)

    if not ok:
        return {
            "status": "rejected",
            "form_name": form_name,
            "page_name": page_name,
            "field_name": field_name,
            "rule_kind": RuleKind.FORM_ELEMENT.value,
            "confidence": result.confidence,
            "warnings": warnings,
        }

    return {
        "status": "suggested",
        "form_name": form_name,
        "page_name": page_name,
        "field_name": field_name,
        "rule_kind": RuleKind.FORM_ELEMENT.value,
        "js": result.js,
        "confidence": result.confidence,
        "used_helpers": result.used_helpers,
        "referenced_concepts": result.referenced_concepts,
        "referenced_encounter_types": result.referenced_encounter_types,
        "warnings": warnings,
    }


_DOCS_UNAVAILABLE_NOTE = (
    "The Avni docs could not be searched just now. Tell the user so and do "
    "not answer the question from memory."
)

_DOCS_NO_MATCH_NOTE = (
    "No docs entry matches this question. Tell the user the Avni docs do not "
    "cover it; do not answer it from memory."
)

_DOCS_EXCERPTS_NOTE = (
    "Answer only with what these excerpts say and name the title of each "
    "entry used. If none of them answers the question, tell the user the "
    "Avni docs do not cover it; do not fill the gap from memory."
)


@tool
def answer_avni_question(question: str) -> dict:
    """Search the Avni docs for excerpts that answer a question about Avni.

    Returns up to five entries (`title` + `content`) ranked by similarity and
    a `note` on how to use them. Entries too far from the question are left
    out; an empty `excerpts` list means the docs were not searched or no
    entry is close enough. A returned entry may still not answer the
    question, so read it before relying on it.

    Args:
        question: A natural-language question about Avni.
    """
    if not os.environ.get("VOYAGE_API_KEY"):
        log.warning("Docs KB search skipped: VOYAGE_API_KEY not configured")
        return {"excerpts": [], "note": _DOCS_UNAVAILABLE_NOTE}
    try:
        entries = _docs_kb.retrieve(
            question, top_k=5, min_relevance=settings.docs_min_relevance,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(f"Docs KB retrieve failed: {exc}")
        return {"excerpts": [], "note": _DOCS_UNAVAILABLE_NOTE}

    if not entries:
        return {"excerpts": [], "note": _DOCS_NO_MATCH_NOTE}

    return {
        "excerpts": [{"title": e.title, "content": e.body} for e in entries],
        "note": _DOCS_EXCERPTS_NOTE,
    }


TOOLS = [
    generate_bundle,
    edit_bundle_from_spec,
    resume_bundle,
    list_bundle_fields,
    edit_bundle_fields,
    suggest_form_rule,
    suggest_form_element_rule,
    answer_avni_question,
]


def _generate_and_check(spec: RuleSpec) -> tuple[RuleResult, bool, list[str]]:
    """Generate a rule and validate it, regenerating once when the rule passes
    the form's record under another form type's key.

    That rejection means the generator copied the key from an example built
    for another form type, which a second attempt told the reason fixes. Both
    attempts use the examples retrieved once for the user's own intent, so
    the reason does not steer retrieval. A rule that also reads a name not in
    the bundle is not regenerated: a retry could swap in another field and
    suggest a rule the user did not ask for.
    """
    try:
        context = _rule_generator.retrieve(spec)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"KB retrieve failed for {spec.rule_kind.value} rule on {spec.form_name!r}: {exc}")
        result = _rule_generator.generate(spec)
        ok, warnings = _validate_and_decide(result, spec)
        return result, ok, warnings

    result = _rule_generator.generate(spec, context=context)
    ok, warnings = _validate_and_decide(result, spec)
    if ok or not _is_wrong_form_type_only(warnings):
        return result, ok, warnings

    entity_param = entity_param_for_form_type(spec.form_type)
    reasons = "; ".join(w for w in warnings if w.startswith(_REASONS_PASSED_TO_A_FORM_TYPE_RETRY))
    log.info(f"Regenerating {spec.rule_kind.value} rule for {spec.form_name!r}: {reasons}")
    retry_spec = spec.model_copy(update={
        "intent": (
            f"{spec.intent}\n\nThe previous attempt was rejected: {reasons}. "
            f"Pass the form's record as `{entity_param}` to every rulesConfig builder and RuleCondition, "
            f"and read this form's answers with `{current_form_value_method(spec.form_type)}`."
        ),
    })
    retry_result = _rule_generator.generate(retry_spec, context=context)
    retry_ok, retry_warnings = _validate_and_decide(retry_result, spec)
    return retry_result, retry_ok, retry_warnings


# The one retry runs only for a wrong form type. Member-call errors seen with
# it are passed on in the retry's reasons, since they often follow from the
# wrong form type (a method of the other form's record); on their own they
# are reported, not retried.
_REASONS_PASSED_TO_A_FORM_TYPE_RETRY: tuple[str, ...] = (
    WRONG_FORM_TYPE_WARNING, PROPERTY_CALLED_WARNING, UNKNOWN_METHOD_WARNING,
)


def _is_wrong_form_type_only(warnings: list[str]) -> bool:
    return (
        any(w.startswith(WRONG_FORM_TYPE_WARNING) for w in warnings)
        and not any(w.startswith(OFF_BUNDLE_WARNING) for w in warnings)
    )
