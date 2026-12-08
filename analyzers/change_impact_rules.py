# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Change impact: the workspaces that depend on each other and what a planned workspace move would change.

Dependencies are read from the administrator scan: semantic models and dataflows that read from a semantic
model or dataflow in another workspace, exactly as ARCH-014 and REL-003 read them. Only workspaces in the
review scope are seen, so a consumer outside it is never counted.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from analyzers.rule_support import Context, declared_environment, listed
from orchestration.rule_policy import resolve_rule

Result = tuple[str, dict[str, Any]]
_SIGNAL = {"assessment_kind": "non_scored_context"}
# Upstream links the scanner returns, by the collection that holds the consuming item.
_UPSTREAM = (("datasets", "upstreamDatasets", "SemanticModel"), ("dataflows", "upstreamDataflows", "Dataflow"))
NOT_PRODUCTION_GRADE = frozenset({"Trial", "Premium Per User", "Embedded"})


def capacity_kind(sku: Any) -> str:
    value = str(sku or "").upper()
    return next((label for prefix, label in (
        ("FT", "Trial"), ("F", "Fabric"), ("PP", "Premium Per User"),
        ("P", "Premium"), ("A", "Embedded"), ("EM", "Embedded")) if value.startswith(prefix)), "Unknown")


def normalize_region(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def lineage(scan: dict[str, Any] | None) -> list[dict[str, str]] | None:
    """One row per item that reads from another workspace, per workspace it reads from; None when the scan is incomplete."""
    if not isinstance(scan, dict) or scan.get("collectionComplete") is not True or not isinstance(scan.get("workspaces"), list):
        return None
    edges: list[dict[str, str]] = []
    for workspace in scan["workspaces"]:
        if not isinstance(workspace, dict) or not workspace.get("id"):
            continue
        home = str(workspace["id"]).lower()
        for collection, key, kind in _UPSTREAM:
            for row in workspace.get(collection) or []:
                if not isinstance(row, dict):
                    continue
                item = str(row.get("id") or row.get("objectId") or "").lower()
                groups = {str(link.get("groupId") or "").lower() for link in row.get(key) or [] if isinstance(link, dict)}
                for upstream in sorted(group for group in groups if group and group != home):
                    edges.append({"downstream_workspace_id": home, "downstream_item_id": item,
                                  "downstream_item_kind": kind, "upstream_workspace_id": upstream})
    return edges


def capacities(ctx: Context) -> dict[str, dict[str, Any]]:
    rows = (ctx.raw.get("capacity_metrics.json") or {}).get("capacities")
    return {str(row.get("id") or "").lower(): row for row in rows or []
            if isinstance(row, dict) and row.get("id")} if isinstance(rows, list) else {}


def _declared_capacity_environment(ctx: Context, capacity: str) -> str | None:
    entry = next((row for row in ctx.configuration["profiles"].get("capacities", []) if row["id"].lower() == capacity), {})
    return (entry.get("profile") or {}).get("environment")


def _concentration(ctx: Context, ws_id: str, target: str) -> tuple[float | None, float | None]:
    """Share of declared production workspaces on the proposed capacity, before and after the move."""
    production = [ws for ws in ctx.workspaces if declared_environment(ctx, ws) == "production"]
    before = Counter(str(ws.get("capacityId") or "").lower() for ws in production if ws.get("capacityId"))
    after = Counter(target if str(ws["id"]).lower() == ws_id else str(ws.get("capacityId") or "").lower()
                    for ws in production if ws.get("capacityId") or str(ws["id"]).lower() == ws_id)
    hosted_before, hosted_after = sum(before.values()), sum(after.values())
    return (before[target] / hosted_before if hosted_before else None,
            after[target] / hosted_after if hosted_after >= 2 else None)


def proposed_move(ws: dict[str, Any], effective: dict[str, Any], ctx: Context) -> Result:
    """ARCH-021: what moving a workspace to the capacity you declared would change."""
    target = effective["declared"]["proposed_capacity_id"]
    if not target:
        return "not_applicable", {**_SIGNAL, "reason_code": "no_move_declared",
                                  "reason": "Declare the move in planning__proposed_workspace_moves to assess it."}
    ws_id, target = str(ws["id"]).lower(), target.lower()
    current = str(ws.get("capacityId") or "").lower() or None
    base = {**_SIGNAL, "current_capacity_id": current, "proposed_capacity_id": target}
    if current == target:
        return "info", {**base, "signal_codes": [], "review_recommended": False,
                        "reason": "The workspace already runs on the proposed capacity."}
    known = capacities(ctx)
    row = known.get(target)
    if row is None:
        return "missing_evidence", {**base, "reason_code": "proposed_capacity_not_found",
                                    "reason": "The proposed capacity is not among the capacities the review could read."}
    codes: list[str] = []
    environment = declared_environment(ctx, ws)
    if row.get("state") != "Active":
        codes.append("proposed_capacity_not_active")
    kind = capacity_kind(row.get("sku"))
    if environment == "production" and kind in NOT_PRODUCTION_GRADE:
        codes.append("proposed_capacity_not_production_grade")
    hosted = [other for other in ctx.workspaces if str(other.get("id") or "").lower() != ws_id
              and str(other.get("capacityId") or "").lower() == target]
    hosted_environments = {declared_environment(ctx, other) for other in hosted}
    target_environment = _declared_capacity_environment(ctx, target)
    if environment == "production" and ("nonproduction" in hosted_environments or target_environment == "nonproduction"):
        codes.append("joins_nonproduction_capacity")
    if environment == "nonproduction" and ("production" in hosted_environments or target_environment == "production"):
        codes.append("joins_production_capacity")
    current_region = (known.get(current) or {}).get("region") if current else None
    proposed_region = row.get("region")
    if current_region and proposed_region and normalize_region(current_region) != normalize_region(proposed_region):
        codes.append("region_changes")
    regions_policy = resolve_rule(ctx.configuration, "ARCH-007", ws)["policy"]
    allowed = regions_policy.get("allowed_regions") if regions_policy.get("required") else None
    if allowed and proposed_region and normalize_region(proposed_region) not in {normalize_region(v) for v in allowed}:
        codes.append("proposed_region_not_allowed")
    evidence: dict[str, Any] = {
        **base, "proposed_capacity_name": row.get("displayName") or row.get("name"),
        "proposed_capacity_sku": row.get("sku"), "proposed_capacity_state": row.get("state"),
        "current_region": current_region, "proposed_region": proposed_region,
    }
    edges = lineage(ctx.raw.get("scanner.json"))
    if edges is None:
        evidence.update(dependencies_known=False)
    else:
        upstream = {edge["upstream_workspace_id"] for edge in edges if edge["downstream_workspace_id"] == ws_id}
        downstream = [edge for edge in edges if edge["upstream_workspace_id"] == ws_id]
        consumers = {edge["downstream_workspace_id"] for edge in downstream}
        reviewed = {str(other.get("id") or "").lower(): other for other in ctx.workspaces}

        def region_of(workspace_id: str) -> str | None:
            capacity = str((reviewed.get(workspace_id) or {}).get("capacityId") or "").lower()
            return (known.get(capacity) or {}).get("region") if capacity else None

        def crossing(region: Any) -> int:
            return sum(1 for partner in upstream | consumers
                       if region and region_of(partner) and normalize_region(region_of(partner)) != normalize_region(region))

        before, after = crossing(current_region), crossing(proposed_region)
        if after > before:
            codes.append("adds_cross_region_dependencies")
        declared = {partner: resolve_rule(ctx.configuration, "REL-005", reviewed.get(partner, {"id": partner}))
                    for partner in consumers}
        evidence.update(
            dependencies_known=True, upstream_workspace_count=len(upstream), downstream_workspace_count=len(consumers),
            downstream_item_count=len({edge["downstream_item_id"] for edge in downstream}),
            downstream_item_ids=listed(edge["downstream_item_id"] for edge in downstream),
            downstream_production_workspace_count=sum(value["environment"] == "production" for value in declared.values()),
            downstream_critical_workspace_count=sum(value["declared"]["critical"] for value in declared.values()),
            cross_region_dependency_count_before=before, cross_region_dependency_count_after=after,
        )
    if environment == "production":
        share_before, share_after = _concentration(ctx, ws_id, target)
        maximum = effective["thresholds"]["capacity_concentration_max_ratio"]
        evidence.update(production_share_on_proposed_capacity=round(share_after, 3) if share_after is not None else None,
                        review_above=maximum)
        if share_after is not None and share_after > maximum and share_after > (share_before or 0):
            codes.append("raises_production_concentration")
    return "info", {**evidence, "signal_codes": codes, "review_recommended": bool(codes),
                    "limitations": "A planning aid from metadata, not a migration test. Dependencies are semantic models and "
                                   "dataflows that read from another workspace in the review scope; consumers outside it, "
                                   "reports and pipelines are not seen."}
