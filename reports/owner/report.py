# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Owner PBIR projection in the FUAM visual language.

Filters never substitute for independent table RLS: the model's WorkspaceOwner
role still limits every table to the viewer's current workspace grants.
"""
from __future__ import annotations

from analyzers.far_profile import ACTIVE_RULE_IDS, PROFILE_ID, PROFILE_SHA256
from reports.owner.gold import (CHANGE_NOTICE, FINDING_CHANGE, PARTIAL_NOTICE, RECOVERY_NOTICE, RECOVERY_READINESS,
                                STATIC_NOTICE)
from reports.owner.model import COVERAGE_TABLE, DETAIL_TABLE, FINDING_TABLE, REVIEW_TABLE, WORKSPACE_TABLE
from reports.powerbi.pbir import (BAD_FILL, SEVERITY_COLORS, STATUS_COLORS, THEME_ID,  # noqa: F401
                                  build_content_page, build_home_page, entities_of, make_id, page_filter,
                                  report_parts)

REPORT_KEY = "owner"
BRAND = "FAR Owner"
W, R, F, D, C = WORKSPACE_TABLE, REVIEW_TABLE, FINDING_TABLE, DETAIL_TABLE, COVERAGE_TABLE
_HOME = "home"
_SCOPED_ENTITIES = (R, F, D, C)
_SCOPE = (W, "workspace_name", "Authorized workspace")

_PAGE_INDEX = [
    ("fixfirst", "Fix first", "Failed controls and signals marked for review in your workspaces, most severe first."),
    ("overview", "Overview", "Failures by severity, dimension and workspace for the workspaces you administer."),
    ("findings", "My findings", "Every finding for your workspaces, with what it means, why it matters and how to fix it."),
    ("changes", "Changes", "What changed since the previous review: new issues, resolved ones and those still open."),
    ("recovery", "Recovery readiness", "Declared recovery objectives and restore tests of your critical workspaces."),
    ("workspaces", "My workspaces", "One row per workspace; right-click a workspace and drill through for its detail."),
    ("details", "Architectural inventory", "Approved per-item counters and pattern codes; no source code or free-form evidence."),
    ("coverage", "Evidence coverage", "What evidence was collected for your workspaces and what is missing or stale."),
]
_WORKSPACE_PAGE = "workspace"
INVENTORY_DETAIL_TYPES = ("finding_item", "item_inventory", "model_security", "model_security_role")
# Generic detail rows carry different facts on each page, so each page keeps to its own kind of row.
_DETAIL_SCOPE = {"changes": [FINDING_CHANGE], "recovery": [RECOVERY_READINESS], "details": list(INVENTORY_DETAIL_TYPES)}


def page_id(key: str) -> str:
    return make_id(REPORT_KEY, "page", key)


def _bar(title: str, entity: str, prop: str, value: str, *, fill: str | None = None,
         colors: dict[str, str] | None = None, weight: int = 1) -> dict:
    spec = {"kind": "barChart", "title": title, "category": (entity, prop), "values": [(W, value)], "weight": weight}
    if fill:
        spec["fill"] = fill
    if colors:
        spec["colors"] = colors
    return spec


def _donut(title: str, entity: str, prop: str, value: str, *, colors: dict[str, str] | None = None,
           weight: int = 1) -> dict:
    spec = {"kind": "donutChart", "title": title, "category": (entity, prop), "values": [(W, value)],
            "weight": weight}
    if colors:
        spec["colors"] = colors
    return spec


def _mix(title: str, category: tuple[str, str], series: tuple[str, str], value: str, *,
         colors: dict[str, str] | None = None, weight: int = 1) -> dict:
    spec = {"kind": "hundredPercentStackedBarChart", "title": title, "category": category, "series": series,
            "values": [(W, value)], "weight": weight}
    if colors:
        spec["colors"] = colors
    return spec


def _content_specs() -> dict[str, dict]:
    workspace = (W, "workspace_name")
    return {
        "fixfirst": dict(
            description="Start here. Failed controls are scored; signals are context worth a look. Right-click a workspace to drill through.",
            notice=PARTIAL_NOTICE,
            cards=[(W, "Scoped failures"), (W, "Scoped priority findings"), (W, "Scoped failing workspaces")],
            slicers=[_SCOPE, (F, "severity", "Severity")],
            slicer_row=2,
            tables=[dict(title="Failed controls: fix these first", entity=F, sort="severity", weight=6,
                         where=[(F, "status", ["fail"])],
                         columns=[workspace, "severity", "rule_id", "title", "affected_count", "next_action"]),
                    dict(title="Signals marked for review", entity=F, sort="rule_id", weight=4,
                         where=[(F, "review_suggested", ["Yes"])],
                         columns=[workspace, "rule_id", "title", "next_action"])]),
        "overview": dict(
            description="Latest run for your authorized workspaces only. There is no global score.",
            notice=PARTIAL_NOTICE,
            cards=[(W, "Scoped workspaces"), (W, "Scoped findings"), (W, "Scoped failures"),
                   (W, "Scoped priority findings"), (W, "Scoped signals")],
            slicers=[_SCOPE],
            chart_rows=[{"h": 300, "charts": [
                _bar("Failures by Severity", F, "severity", "Scoped failures", colors=SEVERITY_COLORS),
                _mix("Result Mix by Dimension", (F, "dimension"), (F, "status"), "Scoped findings",
                     colors=STATUS_COLORS, weight=2),
                _bar("Failures by Workspace", R, "workspace_name", "Scoped failures", fill=BAD_FILL)]}],
            tables=[dict(title="Assessment by workspace", entity=R, sort=workspace,
                         columns=[workspace, "run_timestamp", "owner_fail_count", "owner_finding_count",
                                  "assessment_status", "technical_evidence_status", "notice"])]),
        "findings": dict(
            description="What each result means and what to do next. Select a row to read why it matters and how to fix it. Controls are scored; signals are context.",
            notice=PARTIAL_NOTICE,
            cards=[(W, "Scoped findings"), (W, "Scoped failures"), (W, "Scoped priority findings"),
                   (W, "Scoped signals")],
            slicers=[_SCOPE, (F, "severity", "Severity"), (F, "status", "Status"), (F, "rule_kind", "Rule kind")],
            slicer_row=2,
            chart_rows=[{"h": 190, "charts": [
                _donut("Findings by Status", F, "status", "Scoped findings", colors=STATUS_COLORS),
                _bar("Failures by Severity", F, "severity", "Scoped failures", colors=SEVERITY_COLORS),
                _bar("Findings by Dimension", F, "dimension", "Scoped findings")]}],
            tables=[dict(title="Architecture findings", entity=F, sort="status", weight=7,
                         columns=[workspace, "rule_id", "title", "status", "severity", "affected_count",
                                  "next_action"]),
                    dict(kind="multiRowCard", title="Selected finding: what it means", entity=F, weight=3,
                         columns=["rule_id", "title", "status", "status_meaning", "next_action", "why_it_matters",
                                  "how_to_fix", "configure"])]),
        "changes": dict(
            description="Each finding of your workspaces against the previous review. Could not be assessed is a gap, never a fix.",
            notice=CHANGE_NOTICE,
            cards=[(W, "Scoped detail rows", "Changes listed"), (W, "Scoped workspaces")],
            slicers=[_SCOPE, (D, "signal_codes", "Change")],
            charts=[_bar("Findings by Change", D, "signal_codes", "Scoped detail rows"),
                    _bar("Changes by Workspace", R, "workspace_name", "Scoped detail rows")],
            tables=[dict(title="Changes since the previous review", entity=D, sort="signal_codes",
                         columns=[workspace, "item_name", "signal_codes", "detail"],
                         labels={"item_name": "Finding", "signal_codes": "Change", "detail": "What changed"})]),
        "recovery": dict(
            description="Critical workspaces only, as your organization declared them. Missing objectives or an old restore test need attention.",
            notice=RECOVERY_NOTICE,
            cards=[(W, "Scoped detail rows", "Critical workspaces"), (W, "Scoped workspaces")],
            slicers=[_SCOPE, (D, "signal_codes", "Readiness")],
            charts=[_bar("Critical Workspaces by Readiness", D, "signal_codes", "Scoped detail rows",
                         colors=STATUS_COLORS)],
            tables=[dict(title="Recovery readiness", entity=D, sort="item_name",
                         columns=["item_name", "signal_codes", "detail"],
                         labels={"item_name": "Workspace", "signal_codes": "Readiness", "detail": "Declared and observed"})]),
        "workspaces": dict(
            description="One row per authorized workspace in the latest run. Right-click a workspace and drill through to see everything about it.",
            notice=PARTIAL_NOTICE,
            cards=[(W, "Scoped workspaces"), (W, "Scoped failing workspaces"), (W, "Scoped missing evidence")],
            slicers=[_SCOPE],
            charts=[_bar("Failures by Workspace", R, "workspace_name", "Scoped failures", fill=BAD_FILL),
                    _bar("Findings by Workspace", R, "workspace_name", "Scoped findings"),
                    _bar("Workspaces by Technical Evidence", R, "technical_evidence_status", "Scoped workspaces")],
            tables=[dict(title="My workspaces", entity=R, sort=workspace,
                         columns=[workspace, "run_timestamp", "owner_fail_count", "owner_finding_count",
                                  "owner_detail_count", "assessment_status", "technical_evidence_status", "notice"])]),
        "details": dict(
            description="Counters and pattern codes. When role detail is enabled, also the names of each model's roles; never filters or members.",
            notice=STATIC_NOTICE,
            cards=[(W, "Scoped detail rows"), (W, "Scoped items")],
            slicers=[_SCOPE, (D, "item_type", "Item type")],
            charts=[_bar("Details by Item Type", D, "item_type", "Scoped detail rows"),
                    _bar("Details by Detail Type", D, "detail_type", "Scoped detail rows"),
                    _bar("Details by Workspace", R, "workspace_name", "Scoped detail rows")],
            tables=[dict(title="Architectural inventory", entity=D, sort="item_name",
                         columns=[workspace, "item_id", "item_name", "item_type", "detail_type",
                                  "detail", "notice"])]),
        "coverage": dict(
            description="Zero rows never implies successful collection.",
            notice=PARTIAL_NOTICE,
            cards=[(W, "Scoped coverage rows"), (W, "Scoped missing evidence")],
            slicers=[_SCOPE, (C, "collection_status", "Collection status")],
            charts=[_bar("Records by Collection Status", C, "collection_status", "Scoped coverage rows"),
                    _bar("Records by Freshness", C, "freshness_status", "Scoped coverage rows")],
            tables=[dict(title="Evidence coverage", entity=C, sort="collection_status",
                         columns=[workspace, "evidence_type", "collection_status", "source",
                                  "source_contract", "item_name", "observed_at", "freshness_status",
                                  "notice"])]),
    }


def _workspace_spec() -> dict:
    return dict(
        description="Everything for the workspace you drilled into: its findings, the items they point at and the evidence collected.",
        notice=PARTIAL_NOTICE,
        cards=[(W, "Scoped findings"), (W, "Scoped failures"), (W, "Scoped priority findings")],
        tables=[dict(title="Findings", entity=F, sort="status", weight=5,
                     columns=["rule_id", "title", "status", "severity", "next_action"]),
                dict(title="Items to review", entity=D, sort="item_name", weight=3,
                     where=[(D, "detail_type", ["finding_item"])],
                     columns=["item_name", "item_type", "detail"], labels={"detail": "Why"}),
                dict(title="Evidence", entity=C, sort="collection_status", weight=3,
                     columns=["evidence_type", "collection_status", "freshness_status"])])


def _locks(key: str) -> list[dict]:
    """Latest-run, profile and rule-logic locks; RLS remains the real entitlement boundary."""
    filters = [page_filter(key, R, "is_latest", ["true"], boolean=True)]
    for entity in _SCOPED_ENTITIES:
        filters += [page_filter(key, entity, "profile_id", [PROFILE_ID]),
                    page_filter(key, entity, "profile_sha256", [PROFILE_SHA256])]
    filters.append(page_filter(key, F, "rule_id", sorted(ACTIVE_RULE_IDS)))
    if key in _DETAIL_SCOPE:
        filters.append(page_filter(key, D, "detail_type", _DETAIL_SCOPE[key]))
    return filters


def _workspace_page(home_id: str) -> dict:
    """Hidden drill-through page: everything about the one workspace selected on another page."""
    canvas, meta = build_content_page(REPORT_KEY, _WORKSPACE_PAGE, "Workspace detail", brand=BRAND,
                                      home_page=home_id, back_button=True, **_workspace_spec())
    field = {"Column": {"Expression": {"SourceRef": {"Entity": W}}, "Property": "workspace_name"}}
    drill_filter = make_id(REPORT_KEY, _WORKSPACE_PAGE, "drill-filter")
    return {**meta, "name": page_id(_WORKSPACE_PAGE), "display": "Workspace detail", "visuals": canvas.visuals,
            "filters": [*_locks(_WORKSPACE_PAGE),
                        {"name": drill_filter, "type": "Categorical", "field": field, "howCreated": "Drillthrough"}],
            "drill": {"name": make_id(REPORT_KEY, _WORKSPACE_PAGE, "binding"),
                      "parameter": make_id(REPORT_KEY, _WORKSPACE_PAGE, "parameter"),
                      "filter": drill_filter, "field": field}}


def _pages() -> list[dict]:
    home_id = page_id(_HOME)
    home, meta = build_home_page(
        REPORT_KEY, "Home", brand=BRAND, headline="Workspace Owner Review",
        summary="Architecture findings and evidence coverage for the workspaces you administer. "
                "Access is limited to your current, expiring workspace-admin grant.",
        notice=PARTIAL_NOTICE,
        cards=[(W, "Scoped workspaces"), (W, "Scoped findings"), (W, "Scoped priority findings"),
               (W, "Scoped failing workspaces"), (W, "Scoped missing evidence"), (W, "Scoped coverage rows")],
        navigation=[(page_id(key), label, blurb, key) for key, label, blurb in _PAGE_INDEX],
        overview="Start with Fix first. Each page has a Home button, and any workspace name can be right-clicked to "
                 "drill through to its detail. Counts cover the latest run of the active profile for your authorized "
                 "workspaces only; there is no tenant score.")
    pages = [{**meta, "name": home_id, "display": "Home", "visuals": home.visuals, "filters": _locks(_HOME)}]
    specs = _content_specs()
    for key, label, _ in _PAGE_INDEX:
        canvas, meta = build_content_page(REPORT_KEY, key, label, brand=BRAND, home_page=home_id, **specs[key])
        pages.append({**meta, "name": page_id(key), "display": label, "visuals": canvas.visuals,
                      "filters": _locks(key)})
    pages.append(_workspace_page(home_id))
    return pages


def build_parts(semantic_model_id: str) -> list[dict[str, str]]:
    return report_parts(semantic_model_id, _pages())
