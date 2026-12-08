# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Recovery readiness of the workspaces you declare critical.

Fabric exposes no capacity replication, backup or recovery objective through its APIs, so the review never
infers recoverability. REL-004 checks what you declare (objectives, a procedure and the date of the last restore
test); REL-005 points at what would slow a recovery: no source control, and upstream workspaces whose own
recovery is not declared, in another region or on a capacity that is not active.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from analyzers.change_impact_rules import capacities, lineage, normalize_region
from analyzers.rule_support import Context, listed
from orchestration.rule_policy import resolve_rule

Result = tuple[str, dict[str, Any]]
_SIGNAL = {"assessment_kind": "non_scored_context"}
_NOT_CRITICAL = ("not_applicable", {"reason_code": "not_declared_critical",
                                    "reason": "Evaluated for the workspaces in scope__critical_workspace_ids only."})
DECLARATIONS = (("rto_hours", "recovery_time_objective_undeclared"),
                ("rpo_hours", "recovery_point_objective_undeclared"),
                ("procedure_url", "recovery_procedure_undeclared"),
                ("restore_tested_on", "restore_test_undeclared"))


def _review_date(ctx: Context) -> date:
    return datetime.fromisoformat(str(ctx.snapshot["captured_at_utc"]).replace("Z", "+00:00")).date()


def readiness(ws: dict[str, Any], effective: dict[str, Any], ctx: Context) -> Result:
    """REL-004: a critical workspace has declared objectives, a procedure and a recent restore test."""
    declared = effective["declared"]
    if not declared["critical"]:
        status, evidence = _NOT_CRITICAL
        return status, dict(evidence)
    recovery = declared["recovery"]
    codes = [code for field, code in DECLARATIONS if field not in recovery]
    evidence: dict[str, Any] = {
        "assessment_kind": "declared_recovery_readiness", "rto_hours": recovery.get("rto_hours"),
        "rpo_hours": recovery.get("rpo_hours"), "procedure_declared": "procedure_url" in recovery,
        "restore_tested_on": recovery.get("restore_tested_on"),
        "restore_test_max_age_days": effective["thresholds"]["restore_test_max_age_days"],
    }
    if "restore_tested_on" in recovery:
        age = (_review_date(ctx) - date.fromisoformat(recovery["restore_tested_on"])).days
        if age < 0:
            return "unknown", {**evidence, "reason_code": "restore_test_date_in_future",
                               "reason": "The declared restore test date is after the review date."}
        evidence["restore_test_age_days"] = age
        if age > evidence["restore_test_max_age_days"]:
            codes.append("restore_test_outdated")
    return ("fail" if codes else "pass"), {
        **evidence, "signal_codes": codes,
        "reason": "Recovery is declared and tested." if not codes else "Part of the recovery declaration is missing or outdated.",
        "limitations": "What you declared, not a test the review ran. A pass does not prove that the objectives can be met.",
    }


def dependencies(ws: dict[str, Any], effective: dict[str, Any], ctx: Context) -> Result:
    """REL-005: what would slow the recovery of a critical workspace."""
    if not effective["declared"]["critical"]:
        status, evidence = _NOT_CRITICAL
        return status, {**_SIGNAL, **evidence}
    ws_id = str(ws["id"]).lower()
    codes: list[str] = []
    evidence: dict[str, Any] = dict(_SIGNAL)
    entries = (ctx.raw.get("git_integration.json") or {}).get("workspaces")
    git = next((row for row in entries if isinstance(row, dict)
                and str(row.get("workspaceId") or "").lower() == ws_id), None) if isinstance(entries, list) else None
    connected = git.get("connected") if git and not git.get("error") and isinstance(git.get("connected"), bool) else None
    evidence["git_connected"] = connected
    if connected is False:
        codes.append("not_in_source_control")
    known = capacities(ctx)
    capacity = str(ws.get("capacityId") or "").lower()
    home = known.get(capacity) if capacity else None
    if home is not None and home.get("state") != "Active":
        codes.append("capacity_not_active")
    others = [other for other in ctx.workspaces if str(other.get("id") or "").lower() != ws_id
              and capacity and str(other.get("capacityId") or "").lower() == capacity
              and resolve_rule(ctx.configuration, "REL-005", other)["declared"]["critical"]]
    evidence["critical_workspaces_on_same_capacity"] = len(others)
    if others:
        codes.append("capacity_hosts_other_critical_workspaces")
    edges = lineage(ctx.raw.get("scanner.json"))
    if edges is None:
        evidence["dependencies_known"] = False
    else:
        reviewed = {str(other.get("id") or "").lower(): other for other in ctx.workspaces}
        upstream = sorted({edge["upstream_workspace_id"] for edge in edges if edge["downstream_workspace_id"] == ws_id})
        undeclared = [group for group in upstream
                      if not resolve_rule(ctx.configuration, "REL-005", reviewed.get(group, {"id": group}))["declared"]["critical"]]

        def region(group: str) -> Any:
            hosting = str((reviewed.get(group) or {}).get("capacityId") or "").lower()
            return (known.get(hosting) or {}).get("region") if hosting else None

        here = (home or {}).get("region")
        elsewhere = [group for group in upstream if here and region(group)
                     and normalize_region(region(group)) != normalize_region(here)]
        evidence.update(dependencies_known=True, upstream_workspace_count=len(upstream),
                        upstream_without_declared_recovery=len(undeclared), upstream_in_other_region=len(elsewhere),
                        upstream_workspace_ids=listed(upstream))
        if undeclared:
            codes.append("depends_on_undeclared_recovery")
        if elsewhere:
            codes.append("depends_on_other_region")
    if connected is None and edges is None:
        return "missing_evidence", {**evidence, "reason_code": "recovery_dependencies_unavailable"}
    return "info", {**evidence, "signal_codes": codes, "review_recommended": bool(codes),
                    "limitations": "Source control, hosting and the upstream semantic models and dataflows in the review scope. "
                                   "Data replication, backups and copies outside Fabric are not seen."}
