# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Capacity fit: whether a Fabric F SKU suits the load FUAM observed, and what a planned SKU change would meet.

A result is a candidate to load-test, never a sizing decision. Only three aggregates per capacity are read
from FUAM (the share of time points above the SKU limit, the share above the headroom you set, and the
95th-percentile load as a share of the SKU). No compute value, time point, price or cost is read or stored.
FCA adds the regional capacity quota of the capacity's subscription when the capacity is mapped to its
Azure resource.
"""
from __future__ import annotations

from typing import Any

from analyzers.change_impact_rules import capacities, normalize_region
from analyzers.enrichment_rules import _facts as enrichment_facts
from analyzers.rule_support import Context, optional_facts
from orchestration.review_config import F_SKU_UNITS

Result = tuple[str, dict[str, Any]]
_SIGNAL = {"assessment_kind": "non_scored_context"}
# Fewer days of time points than this say too little about weekly peaks to suggest a different SKU.
MIN_OBSERVED_DAYS = 7
SKUS = tuple(sorted(F_SKU_UNITS, key=F_SKU_UNITS.get))
LIMITATIONS = ("A candidate to load-test before you change the SKU, not a sizing decision. Bursting, smoothing, "
               "growth, autoscale and on-demand workloads are not modelled, and no price or cost is considered.")


def _units(sku: Any) -> int | None:
    return F_SKU_UNITS.get(str(sku or "").upper())


def _load(entry: dict[str, Any] | None, capacity: str) -> dict[str, Any] | None:
    return next((row for row in (entry or {}).get("rows") or [] if row.get("capacity_id") == capacity), None)


def _load_gap(row: dict[str, Any] | None) -> str | None:
    if row is None or not row.get("timepoint_count") or row.get("p95_load_percent") is None:
        return "capacity_not_in_source"
    if row["observed_days"] < MIN_OBSERVED_DAYS:
        return "load_history_too_short"
    return None


def _fitting(p95_ratio: float, units: int, headroom: float, floor: int, above: int = 0) -> str:
    """The smallest SKU, not below the floor and larger than ``above`` units, whose headroom holds the observed load."""
    for sku in SKUS:
        size = F_SKU_UNITS[sku]
        if size >= floor and size > above and p95_ratio * units / size <= headroom:
            return sku
    return SKUS[-1]


def _quota(ctx: Context, capacity: str, region: Any, needed: int) -> dict[str, Any]:
    """Whether the capacity's subscription has regional capacity quota left for ``needed`` more capacity units."""
    entry = next((row for row in ctx.configuration["profiles"].get("capacities", []) if row["id"].lower() == capacity), {})
    resource = entry.get("arm_resource_id")
    facts, reason = optional_facts(ctx, "capacity_quota", "fca")
    if reason is None and not resource:
        reason = "capacity_resource_bridge_missing"
    if reason is not None:
        return {"quota_checked": False, "quota_reason": reason}
    subscription = resource.split("/")[2].lower()
    row = next((row for row in facts["rows"] if row["subscription_id"] == subscription
                and normalize_region(row["region"]) == normalize_region(region)), None)
    if row is None or row["quota_limit"] is None or row["quota_usage"] is None:
        return {"quota_checked": False, "quota_reason": "quota_not_in_source"}
    remaining = row["quota_limit"] - row["quota_usage"]
    return {"quota_checked": True, "quota_remaining_units": remaining, "quota_needed_units": needed,
            "quota_sufficient": remaining >= needed, "quota_observed_at": facts.get("observed_at")}


def _subject(ws: dict[str, Any], ctx: Context) -> tuple[str | None, dict[str, Any] | None]:
    capacity = str(ws.get("capacityId") or "").lower() or None
    return capacity, capacities(ctx).get(capacity) if capacity else None


def capacity_fit(ws: dict[str, Any], effective: dict[str, Any], ctx: Context) -> Result:
    """OPS-011: whether the observed load suggests a larger or a smaller F SKU to load-test."""
    gap, entry = enrichment_facts("OPS-011", "capacity_load", ctx)
    if gap is not None:
        return gap
    capacity, row = _subject(ws, ctx)
    if capacity is None:
        return "not_applicable", {**_SIGNAL, "reason_code": "no_dedicated_capacity",
                                  "reason": "No reviewed workspace runs on a capacity."}
    if row is None:
        return "missing_evidence", {**entry["_base"], **_SIGNAL, "reason_code": "capacity_not_in_inventory"}
    units = _units(row.get("sku"))
    if units is None:
        return "not_applicable", {**entry["_base"], **_SIGNAL, "reason_code": "sku_not_evaluated", "current_sku": row.get("sku"),
                                  "reason": "Only Fabric F SKUs are compared; trial, Premium and embedded SKUs are not."}
    load = _load(entry, capacity)
    if (reason := _load_gap(load)) is not None:
        return "missing_evidence", {**entry["_base"], **_SIGNAL, "reason_code": reason, "current_sku": row.get("sku"),
                                    "minimum_observed_days": MIN_OBSERVED_DAYS}
    thresholds = effective["thresholds"]
    headroom, over_max = thresholds["capacity_fit_headroom_ratio"], thresholds["capacity_fit_over_limit_max_ratio"]
    minimum = effective["declared"]["minimum_sku"]
    floor = _units(minimum) or F_SKU_UNITS[SKUS[0]]
    p95 = load["p95_load_percent"] / 100
    over = load["over_limit_count"] / load["timepoint_count"]
    current = str(row["sku"]).upper()
    if over > over_max:
        fit, candidate = "larger_sku_candidate", _fitting(p95, units, headroom, floor, above=units)
    elif load["over_limit_count"] == 0 and F_SKU_UNITS[_fitting(p95, units, headroom, floor)] < units:
        fit, candidate = "smaller_sku_candidate", _fitting(p95, units, headroom, floor)
    elif units < floor:
        fit, candidate = "below_declared_minimum", minimum
    else:
        fit, candidate = "fits_current_sku", current
    evidence = {**entry["_base"], **_SIGNAL, "current_sku": current, "candidate_sku": candidate, "fit": fit,
                "minimum_sku": minimum, "p95_load_ratio": round(p95, 3), "over_limit_ratio": round(over, 4),
                "above_headroom_ratio": round(load["above_headroom_count"] / load["timepoint_count"], 4),
                "headroom_ratio": headroom, "review_above": over_max, "observed_days": load["observed_days"],
                "window_days": entry.get("window_days")}
    if F_SKU_UNITS[candidate] > units:
        evidence.update(_quota(ctx, capacity, row.get("region"), F_SKU_UNITS[candidate] - units))
    return "info", {**evidence, "review_recommended": fit != "fits_current_sku", "limitations": LIMITATIONS}


def proposed_sku(ws: dict[str, Any], effective: dict[str, Any], ctx: Context) -> Result:
    """OPS-012: what a planned F SKU would meet: the declared minimum, the observed load and the regional quota."""
    proposed = effective["declared"]["proposed_sku"]
    if not proposed:
        return "not_applicable", {**_SIGNAL, "reason_code": "no_proposed_sku",
                                  "reason": "Declare the SKU in planning__proposed_capacity_skus to assess it."}
    capacity, row = _subject(ws, ctx)
    if row is None:
        return "missing_evidence", {**_SIGNAL, "reason_code": "capacity_not_in_inventory", "proposed_sku": proposed}
    current, units, size = row.get("sku"), _units(row.get("sku")), F_SKU_UNITS[proposed]
    minimum = effective["declared"]["minimum_sku"]
    headroom = effective["thresholds"]["capacity_fit_headroom_ratio"]
    codes: list[str] = []
    gaps: list[str] = []
    evidence: dict[str, Any] = {**_SIGNAL, "current_sku": current, "proposed_sku": proposed, "minimum_sku": minimum,
                                "headroom_ratio": headroom}
    if minimum and size < F_SKU_UNITS[minimum]:
        codes.append("below_declared_minimum")
    if units is None:
        gaps.append("current_sku_not_comparable")
    elif size < units:
        facts, reason = optional_facts(ctx, "capacity_load")
        load = _load(facts, capacity) if facts else None
        reason = reason or _load_gap(load)
        if reason is not None:
            gaps.append(reason)
        else:
            projected = load["p95_load_percent"] / 100 * units / size
            evidence.update(projected_p95_load_ratio=round(projected, 3), observed_days=load["observed_days"])
            if projected > headroom or load["over_limit_count"] > 0:
                codes.append("observed_load_exceeds_headroom")
    elif size > units:
        quota = _quota(ctx, capacity, row.get("region"), size - units)
        evidence.update(quota)
        if quota["quota_checked"] and not quota["quota_sufficient"]:
            codes.append("regional_quota_insufficient")
        elif not quota["quota_checked"] and quota["quota_reason"] != "source_not_enabled":
            gaps.append(quota["quota_reason"])
    verdict = ("conflicts" if codes else "insufficient_evidence" if gaps
               else "no_change" if units == size else "eligible_for_load_test")
    return "info", {**evidence, "verdict": verdict, "signal_codes": codes, "evidence_gaps": gaps,
                    "review_recommended": verdict in {"conflicts", "insufficient_evidence"}, "limitations": LIMITATIONS}
