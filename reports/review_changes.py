# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Changes since the previous review: which findings are new, resolved, still open or no longer reviewed.

Two reviews are compared only when they ran the same rule logic (profile hash) and reviewed the same workspaces;
after an upgrade the first review has nothing comparable. A changed configuration is flagged, because a new
declaration can change a result without any change in the estate.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from analyzers.far_profile import PROFILE_ID, PROFILE_SHA256
from orchestration.rule_policy import aware_datetime

PREVIOUS_COLUMNS = ("run_id", "run_timestamp", "profile_id", "profile_sha256", "configuration_sha256",
                    "rule_id", "title", "dimension", "severity", "status", "evidence_json")


def subject(evidence: dict[str, Any]) -> tuple[str, str, str]:
    """(scope, id, name) of what a finding is about: a capacity, a workspace or the tenant."""
    if evidence.get("scope") == "capacity" and evidence.get("capacity_id"):
        return "capacity", str(evidence["capacity_id"]).lower(), str(evidence.get("capacity_name") or "")
    if evidence.get("workspace_id"):
        return "workspace", str(evidence["workspace_id"]).lower(), str(evidence.get("workspace_name") or "")
    return "tenant", "", "Tenant-wide"


def needs_attention(status: Any, evidence: dict[str, Any]) -> bool:
    """A failed control, or a signal that suggests a review."""
    return status == "fail" or (status == "info" and evidence.get("review_recommended") is True)


def _timestamp(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat() + ("" if value.tzinfo else "Z")
    return str(value) if value else None


def changes(current: list[dict[str, Any]], previous: list[dict[str, Any]],
            configuration_sha256: str | None) -> list[dict[str, Any]]:
    """One row per finding of either review, saying how it changed. Empty when no comparable review exists."""
    previous = [row for row in previous if row.get("profile_id") == PROFILE_ID and row.get("profile_sha256") == PROFILE_SHA256]
    runs = {row.get("run_id") for row in previous}
    if len(runs) != 1:
        return []
    run_id = next(iter(runs))
    run_timestamp = _timestamp(previous[0].get("run_timestamp"))
    configuration_changed = any(row.get("configuration_sha256") != configuration_sha256 for row in previous)
    before: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in previous:
        evidence = json.loads(row.get("evidence_json") or "{}")
        scope, identity, name = subject(evidence)
        before[(row["rule_id"], scope, identity)] = {**row, "evidence": evidence, "subject_name": name}
    rows = []
    seen = set()
    for finding in current:
        evidence = finding.get("evidence") or {}
        scope, identity, name = subject(evidence)
        key = (finding["rule_id"], scope, identity)
        seen.add(key)
        prior = before.get(key)
        now = needs_attention(finding.get("status"), evidence)
        then = prior is not None and needs_attention(prior.get("status"), prior["evidence"])
        # A finding that could not be assessed this time, including one a narrower review scope cannot judge,
        # is not a fixed one.
        assessable = (finding.get("status") not in {"unknown", "missing_evidence"}
                      and evidence.get("reason_code") != "review_scope_limited")
        change = ("still_open" if now and then else "new_issue" if now
                  else ("resolved" if assessable else "no_longer_assessed") if then
                  else "status_changed" if prior is not None and prior.get("status") != finding.get("status")
                  else "new_subject" if prior is None else "unchanged")
        rows.append({"rule_id": finding["rule_id"], "title": finding.get("title"), "dimension": finding.get("dimension"),
                     "severity": finding.get("severity"), "subject_scope": scope, "subject_id": identity,
                     "subject_name": name, "previous_status": prior.get("status") if prior else None,
                     "current_status": finding.get("status"), "change": change})
    for key, prior in sorted(before.items()):
        if key in seen:
            continue
        rows.append({"rule_id": prior["rule_id"], "title": prior.get("title"), "dimension": prior.get("dimension"),
                     "severity": prior.get("severity"), "subject_scope": key[1], "subject_id": key[2],
                     "subject_name": prior["subject_name"], "previous_status": prior.get("status"),
                     "current_status": None, "change": "no_longer_reviewed"})
    for row in rows:
        row.update(previous_run_id=run_id, previous_run_timestamp=run_timestamp, configuration_changed=configuration_changed,
                   workspace_id=row["subject_id"] if row["subject_scope"] == "workspace" else None,
                   workspace_name=row["subject_name"] if row["subject_scope"] == "workspace" else None)
    return rows


def latest_earlier_run(run_ids: list[str], captured_at: str, captured_at_of: Callable[[str], str | None],
                       scope_of: Callable[[str], Any] | None = None, scope: Any = None) -> str | None:
    """The run captured most recently before ``captured_at``; runs without a readable capture time are skipped.

    With ``scope_of``, only a run that reviewed the same workspaces counts: a review limited to chosen workspaces
    is never the baseline of a full review, nor the other way round, so out-of-scope findings never look new.
    """
    current = aware_datetime(captured_at)
    earlier = []
    for run_id in run_ids:
        if scope_of is not None and scope_of(run_id) != scope:
            continue
        stamp = captured_at_of(run_id)
        if stamp and aware_datetime(stamp) < current:
            earlier.append((aware_datetime(stamp), run_id))
    return max(earlier)[1] if earlier else None


def review_scope(run_dir: str | Path) -> frozenset[str] | None:
    """The workspaces a review was limited to (empty for a full review), from its evidence; None when unreadable.

    Read from the workspace inventory, or the scanner when there is none: both always record the run's scope,
    while some other evidence files do not.
    """
    from analyzers.far_review import _scope
    for name in ("workspace_inventory.json", "scanner.json"):
        try:
            provenance = json.loads((Path(run_dir) / "raw" / name).read_text(encoding="utf-8-sig")).get("_provenance")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(provenance, dict) and isinstance(provenance.get("workspace_scope"), str):
            return _scope(provenance["workspace_scope"])
    return None


def previous_findings(spark: Any, run_id: str, captured_at: str,
                      captured_at_of: Callable[[str], str | None],
                      scope_of: Callable[[str], Any] | None = None) -> list[dict[str, Any]]:
    """The Gold findings of the latest review captured before this one that ran the same rule logic, or none.

    Gold build times cannot order reviews, because rebuilding an older review stamps it with the current time, so
    each review is ordered by when its configuration was frozen (``captured_at_of``). With ``scope_of``, only a
    review of the same workspaces is a baseline.
    """
    from pyspark.sql import functions as F
    if not spark.catalog.tableExists("gold_findings"):
        return []
    table = spark.table("gold_findings").where(
        (F.col("run_id") != F.lit(run_id)) & (F.col("profile_id") == F.lit(PROFILE_ID))
        & (F.col("profile_sha256") == F.lit(PROFILE_SHA256)))
    chosen = latest_earlier_run([row["run_id"] for row in table.select("run_id").distinct().collect()],
                                captured_at, captured_at_of, scope_of, scope_of(run_id) if scope_of else None)
    if chosen is None:
        return []
    return [row.asDict() for row in table.where(F.col("run_id") == F.lit(chosen)).select(*PREVIOUS_COLUMNS).collect()]
