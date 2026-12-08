# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Change impact (ARCH-021), capacity fit (OPS-011, OPS-012) and recovery readiness (REL-004, REL-005)."""
import copy
import json
from datetime import datetime, timezone

import pytest

from analyzers.far_review import _assess, _recommendation
from analyzers.rule_support import Context
from orchestration.review_config import (
    ROOT, capture, declared_profiles, local_configuration, read_yaml, validate_configuration,
)
from orchestration.rule_policy import evidence_demanded, resolve_rule
from reports.architecture_contract import architectural_findings
from reports.review_changes import changes, latest_earlier_run

PROD = "11111111-1111-1111-1111-111111111111"
TEST = "22222222-2222-2222-2222-222222222222"
OTHER = "33333333-3333-3333-3333-333333333333"
CAP_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CAP_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
MODEL = "c0000000-0000-4000-8000-000000000001"
SUBSCRIPTION = "44444444-4444-4444-4444-444444444444"
ARM = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/Microsoft.Fabric/capacities/alpha"
CAPTURED = "2026-12-01T08:00:00+00:00"
CONNECTION = {"workspace_id": OTHER, "lakehouse_id": TEST}


def configuration(scope=None, policy=None, planning=None, recovery=None, fuam=False, fca=False):
    values = copy.deepcopy(read_yaml(ROOT / "config" / "policy.yaml"))
    values["scope"].update({"production_workspace_ids": PROD, "nonproduction_workspace_ids": TEST, **(scope or {})})
    for group, update in (("policy", policy), ("planning", planning), ("recovery", recovery)):
        values[group].update(update or {})
    config = local_configuration()
    config["profiles"] = declared_profiles(values)
    for name, enabled in (("fuam", fuam), ("fca", fca)):
        config["sources"][name].update(enabled=enabled, **(CONNECTION if enabled else {}))
    validate_configuration(config)
    return config


def workspace(wid, capacity, name="workspace"):
    return {"id": wid, "name": name, "capacityId": capacity}


CAPACITIES = {"collectionComplete": True, "capacities": [
    {"id": CAP_A, "displayName": "alpha", "sku": "F64", "state": "Active", "region": "West Europe"},
    {"id": CAP_B, "displayName": "beta", "sku": "F8", "state": "Paused", "region": "North Europe"}]}
SCAN = {"collectionComplete": True, "workspaces": [
    {"id": PROD, "datasets": [{"id": MODEL, "upstreamDatasets": [{"targetDatasetId": "x", "groupId": TEST}]}]},
    {"id": OTHER, "dataflows": [{"objectId": "d0000000-0000-4000-8000-000000000002",
                                 "upstreamDataflows": [{"groupId": PROD}]}]},
    {"id": TEST}]}


def facts(entry):
    return {"captured_at_utc": CAPTURED, "rule_facts": entry}


def family(rows, **extra):
    return {"table": "t", "status": "collected", "freshness_status": "recent", "observed_at": CAPTURED,
            "rows": rows, **CONNECTION, **extra}


def evaluate(rule_id, subject, config, workspaces, enrichment=None, **raw):
    raw = {"capacity_metrics.json": CAPACITIES, "scanner.json": SCAN, **raw}
    ctx = Context({"configuration": config, "captured_at_utc": CAPTURED}, workspaces, raw, enrichment)
    return _assess(rule_id, subject, resolve_rule(config, rule_id, subject), ctx)


ESTATE = [workspace(PROD, CAP_A, "prod"), workspace(TEST, CAP_A, "test"), workspace(OTHER, CAP_A, "other")]


# --- ARCH-021 ----------------------------------------------------------------------------------

def test_a_planned_move_reports_every_consequence_it_can_see():
    config = configuration(planning={"proposed_workspace_moves": f"{PROD}={CAP_B}"},
                           policy={"allowed_regions": "West Europe"},
                           scope={"nonproduction_capacity_ids": CAP_B})
    status, evidence = evaluate("ARCH-021", ESTATE[0], config, ESTATE)
    assert status == "info" and evidence["review_recommended"] is True
    assert evidence["signal_codes"] == ["proposed_capacity_not_active", "joins_nonproduction_capacity", "region_changes",
                                        "proposed_region_not_allowed", "adds_cross_region_dependencies"]
    assert (evidence["upstream_workspace_count"], evidence["downstream_workspace_count"],
            evidence["downstream_item_ids"]) == (1, 1, ["d0000000-0000-4000-8000-000000000002"])
    assert (evidence["cross_region_dependency_count_before"], evidence["cross_region_dependency_count_after"]) == (0, 2)


def test_a_move_that_concentrates_production_is_flagged():
    estate = [workspace(PROD, CAP_A), workspace(OTHER, CAP_B)]
    config = configuration(scope={"production_workspace_ids": f"{PROD} {OTHER}"},
                           planning={"proposed_workspace_moves": f"{OTHER}={CAP_A}"})
    _, evidence = evaluate("ARCH-021", estate[1], config, estate)
    assert evidence["production_share_on_proposed_capacity"] == 1.0
    assert "raises_production_concentration" in evidence["signal_codes"]


@pytest.mark.parametrize("target, expected", [(CAP_A, ("info", False)), ("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
                                                                         ("missing_evidence", None))])
def test_a_move_to_the_same_or_an_unknown_capacity(target, expected):
    config = configuration(planning={"proposed_workspace_moves": f"{PROD}={target}"})
    status, evidence = evaluate("ARCH-021", ESTATE[0], config, ESTATE)
    assert (status, evidence.get("review_recommended")) == expected


# --- OPS-011 and OPS-012 -----------------------------------------------------------------------

def load(capacity=CAP_A, p95=30.0, over=0, days=14, count=40320):
    return {"capacity_id": capacity, "timepoint_count": count, "observed_days": days, "over_limit_count": over,
            "above_headroom_count": over, "p95_load_percent": p95}


def capacity(cid=CAP_A):
    return {"id": None, "name": None, "capacityId": cid, "scope": "capacity"}


@pytest.mark.parametrize("row, minimum, fit, candidate", [
    (load(p95=150.0, over=4032), "", "larger_sku_candidate", "F128"),
    (load(p95=30.0), "", "smaller_sku_candidate", "F32"),
    (load(p95=30.0), "F64", "fits_current_sku", "F64"),
    (load(p95=70.0, over=10), "", "fits_current_sku", "F64"),
])
def test_capacity_fit_suggests_a_candidate_to_load_test(row, minimum, fit, candidate):
    from analyzers.far_profile import PROFILE_ID, PROFILE_SHA256
    config = configuration(fuam=True, planning={"minimum_capacity_skus": f"{CAP_A}={minimum}" if minimum else ""})
    status, evidence = evaluate("OPS-011", capacity(), config, ESTATE, facts({"capacity_load": family([row])}))
    assert (status, evidence["fit"], evidence["candidate_sku"]) == ("info", fit, candidate)
    assert evidence["review_recommended"] is (fit != "fits_current_sku")
    kept = architectural_findings([{"rule_id": "OPS-011", "status": status, "evidence": evidence,
                                    "profile_id": PROFILE_ID, "profile_sha256": PROFILE_SHA256}])
    assert {"p95_load_ratio", "over_limit_ratio", "candidate_sku"} <= set(kept[0]["evidence"])


def test_a_larger_candidate_is_checked_against_the_regional_quota():
    config = configuration(fuam=True, fca=True, scope={"capacity_arm_resource_ids": f"{CAP_A}={ARM}"})
    quota = family([{"subscription_id": SUBSCRIPTION, "region": "westeurope", "quota_limit": 256, "quota_usage": 64}])
    _, evidence = evaluate("OPS-011", capacity(), config, ESTATE, facts({
        "capacity_load": family([load(p95=150.0, over=4032)]), "capacity_quota": quota}))
    assert (evidence["quota_checked"], evidence["quota_needed_units"], evidence["quota_sufficient"]) == (True, 64, True)


@pytest.mark.parametrize("row, cid, status, code", [
    (load(days=3), CAP_A, "missing_evidence", "load_history_too_short"),
    (None, CAP_A, "missing_evidence", "capacity_not_in_source"),
])
def test_capacity_fit_never_guesses_from_too_little_load(row, cid, status, code):
    result = evaluate("OPS-011", capacity(cid), configuration(fuam=True), ESTATE,
                      facts({"capacity_load": family([row] if row else [])}))
    assert (result[0], result[1]["reason_code"]) == (status, code)


def test_capacity_fit_skips_skus_that_are_not_fabric_f_skus():
    trial = {"collectionComplete": True, "capacities": [{"id": CAP_A, "sku": "FT1", "state": "Active"}]}
    status, evidence = evaluate("OPS-011", capacity(), configuration(fuam=True), ESTATE,
                                facts({"capacity_load": family([load()])}), **{"capacity_metrics.json": trial})
    assert (status, evidence["reason_code"]) == ("not_applicable", "sku_not_evaluated")


@pytest.mark.parametrize("proposed, minimum, enrichment, fca, verdict, codes", [
    ("F32", "F64", {}, False, "conflicts", ["below_declared_minimum"]),
    ("F32", "", {"capacity_load": family([load(p95=45.0)])}, False, "conflicts", ["observed_load_exceeds_headroom"]),
    ("F32", "", {"capacity_load": family([load(p95=30.0)])}, False, "eligible_for_load_test", []),
    ("F32", "", None, False, "insufficient_evidence", []),
    ("F128", "", None, False, "eligible_for_load_test", []),
    ("F128", "", {"capacity_quota": family([{"subscription_id": SUBSCRIPTION, "region": "westeurope",
                                             "quota_limit": 96, "quota_usage": 64}])}, True, "conflicts",
     ["regional_quota_insufficient"]),
    ("F64", "", None, False, "no_change", []),
])
def test_a_planned_sku_is_judged_against_minimum_load_and_quota(proposed, minimum, enrichment, fca, verdict, codes):
    config = configuration(fuam=enrichment is not None and "capacity_load" in enrichment, fca=fca,
                           scope={"capacity_arm_resource_ids": f"{CAP_A}={ARM}"},
                           planning={"proposed_capacity_skus": f"{CAP_A}={proposed}",
                                     "minimum_capacity_skus": f"{CAP_A}={minimum}" if minimum else ""})
    status, evidence = evaluate("OPS-012", capacity(), config, ESTATE, facts(enrichment) if enrichment else None)
    assert (status, evidence["verdict"], evidence["signal_codes"]) == ("info", verdict, codes)
    assert evidence["review_recommended"] is (verdict in {"conflicts", "insufficient_evidence"})


def test_a_capacity_without_a_planned_sku_is_not_applicable():
    status, evidence = evaluate("OPS-012", capacity(), configuration(), ESTATE)
    assert (status, evidence["reason_code"]) == ("not_applicable", "no_proposed_sku")


# --- REL-004 and REL-005 -----------------------------------------------------------------------

RECOVERED = {"recovery_time_objective_hours": f"{PROD}=4", "recovery_point_objective_hours": f"{PROD}=24",
             "procedure_urls": f"{PROD}=https://contoso.sharepoint.com/recovery",
             "last_restore_test_dates": f"{PROD}=2026-09-01"}


@pytest.mark.parametrize("recovery, status, codes", [
    (RECOVERED, "pass", []),
    ({**RECOVERED, "procedure_urls": ""}, "fail", ["recovery_procedure_undeclared"]),
    ({**RECOVERED, "last_restore_test_dates": f"{PROD}=2026-01-15"}, "fail", ["restore_test_outdated"]),
    ({}, "fail", ["recovery_time_objective_undeclared", "recovery_point_objective_undeclared",
                  "recovery_procedure_undeclared", "restore_test_undeclared"]),
])
def test_recovery_readiness_checks_what_you_declare(recovery, status, codes):
    config = configuration(scope={"critical_workspace_ids": PROD}, recovery=recovery)
    result, evidence = evaluate("REL-004", ESTATE[0], config, ESTATE)
    assert (result, evidence["signal_codes"]) == (status, codes)
    if status == "fail":
        assert "recovery" in _recommendation(result, False, evidence)


def test_a_restore_test_after_the_review_date_is_unknown_never_a_pass():
    config = configuration(scope={"critical_workspace_ids": PROD},
                           recovery={**RECOVERED, "last_restore_test_dates": f"{PROD}=2026-12-24"})
    status, evidence = evaluate("REL-004", ESTATE[0], config, ESTATE)
    assert (status, evidence["reason_code"]) == ("unknown", "restore_test_date_in_future")


@pytest.mark.parametrize("rule_id", ["REL-004", "REL-005"])
def test_recovery_rules_are_not_applicable_unless_declared_critical(rule_id):
    status, evidence = evaluate(rule_id, ESTATE[0], configuration(), ESTATE)
    assert (status, evidence["reason_code"]) == ("not_applicable", "not_declared_critical")


def test_recovery_dependencies_point_at_what_would_slow_a_recovery():
    config = configuration(scope={"critical_workspace_ids": f"{PROD} {OTHER}"})
    git = {"workspaces": [{"workspaceId": PROD, "connected": False}]}
    status, evidence = evaluate("REL-005", ESTATE[0], config, ESTATE, **{"git_integration.json": git})
    assert status == "info" and evidence["review_recommended"] is True
    assert evidence["signal_codes"] == ["not_in_source_control", "capacity_hosts_other_critical_workspaces",
                                        "depends_on_undeclared_recovery"]
    unknown = evaluate("REL-005", ESTATE[0], config, ESTATE, **{"scanner.json": {"collectionComplete": False}})
    assert (unknown[0], unknown[1]["reason_code"]) == ("missing_evidence", "recovery_dependencies_unavailable")


# --- evidence demand ---------------------------------------------------------------------------

def test_new_rules_read_evidence_only_for_what_you_declare():
    config = configuration(scope={"critical_workspace_ids": PROD},
                           planning={"proposed_workspace_moves": f"{PROD}={CAP_B}",
                                     "proposed_capacity_skus": f"{CAP_A}=F32"})
    for rule_id in ("ARCH-021", "REL-004", "REL-005"):
        assert evidence_demanded(rule_id, resolve_rule(config, rule_id, workspace(PROD, CAP_A))) is True
        assert evidence_demanded(rule_id, resolve_rule(config, rule_id, workspace(TEST, CAP_B))) is False
    assert evidence_demanded("OPS-012", resolve_rule(config, "OPS-012", workspace(TEST, CAP_A))) is True
    assert evidence_demanded("OPS-012", resolve_rule(config, "OPS-012", workspace(TEST, CAP_B))) is False


# --- changes since the previous review ---------------------------------------------------------

def row(rule, status, subject=PROD, **evidence):
    return {"rule_id": rule, "status": status, "title": rule, "dimension": "reliability", "severity": "high",
            "evidence": {"workspace_id": subject, "workspace_name": "prod", **evidence}}


def previous(*findings, profile=None, configuration_sha="config"):
    from analyzers.far_profile import PROFILE_ID, PROFILE_SHA256
    return [{"run_id": "earlier", "run_timestamp": datetime(2026, 11, 1, tzinfo=timezone.utc),
             "profile_id": PROFILE_ID, "profile_sha256": profile or PROFILE_SHA256, "configuration_sha256": configuration_sha,
             "rule_id": f["rule_id"], "title": f["title"], "dimension": f["dimension"], "severity": f["severity"],
             "status": f["status"], "evidence_json": json.dumps(f["evidence"])} for f in findings]


def test_each_finding_says_how_it_changed_since_the_previous_review():
    current = [row("REL-004", "fail"), row("OPS-001", "pass"), row("ARCH-009", "info", review_recommended=True),
               row("GOV-001", "unknown")]
    earlier = previous(row("REL-004", "fail"), row("OPS-001", "fail"), row("GOV-001", "pass"),
                       row("ARCH-017", "info", subject=OTHER, review_recommended=True))
    result = {(r["rule_id"], r["subject_id"]): r for r in changes(current, earlier, "config")}
    assert {key: r["change"] for key, r in result.items()} == {
        ("REL-004", PROD): "still_open", ("OPS-001", PROD): "resolved", ("ARCH-009", PROD): "new_issue",
        ("GOV-001", PROD): "status_changed", ("ARCH-017", OTHER): "no_longer_reviewed"}
    assert all(r["previous_run_id"] == "earlier" and r["configuration_changed"] is False for r in result.values())


@pytest.mark.parametrize("status", ["unknown", "missing_evidence"])
def test_an_issue_that_cannot_be_assessed_now_is_never_reported_as_resolved(status):
    result = changes([row("SEC-006", status)], previous(row("SEC-006", "fail")), "config")
    assert [r["change"] for r in result] == ["no_longer_assessed"]


def test_an_issue_a_targeted_review_cannot_judge_is_never_reported_as_resolved():
    current = [row("REL-001", "not_applicable", reason_code="review_scope_limited"),
               row("OPS-001", "not_applicable", reason_code="no_dedicated_capacity")]
    earlier = previous(row("REL-001", "info", review_recommended=True), row("OPS-001", "fail"))
    assert {r["rule_id"]: r["change"] for r in changes(current, earlier, "config")} == {
        "REL-001": "no_longer_assessed", "OPS-001": "resolved"}


def test_the_previous_review_is_the_latest_one_captured_before_this_one():
    captured = {"older": "2026-10-01T00:00:00+00:00", "newer": "2026-12-05T00:00:00+00:00",
                "unreadable": None, "oldest": "2026-09-01T00:00:00Z"}
    assert latest_earlier_run(list(captured), "2026-11-01T00:00:00+00:00", captured.get) == "older"
    assert latest_earlier_run(list(captured), "2026-08-01T00:00:00+00:00", captured.get) is None


def test_a_full_review_is_never_compared_with_a_targeted_one(tmp_path):
    from reports.review_changes import review_scope
    wid = "71fd556f-ebeb-4260-a07e-a1aca47178de"
    for run, scope in (("full", ""), ("targeted", wid.upper()), ("unreadable", None)):
        (tmp_path / run / "raw").mkdir(parents=True)
        if scope is not None:
            # An evidence file without the run scope must not decide it.
            (tmp_path / run / "raw" / "access_grants.json").write_text(json.dumps({"_provenance": {"workspace_scope": ""}}))
            (tmp_path / run / "raw" / "scanner.json").write_text(json.dumps({"_provenance": {"workspace_scope": scope}}))
    scope = lambda run: review_scope(tmp_path / run)
    captured = {"full": "2026-10-01T00:00:00Z", "targeted": "2026-11-01T00:00:00Z", "unreadable": "2026-11-15T00:00:00Z"}
    assert latest_earlier_run(list(captured), "2026-12-01T00:00:00Z", captured.get, scope, frozenset()) == "full"
    assert latest_earlier_run(list(captured), "2026-12-01T00:00:00Z", captured.get, scope, frozenset({wid})) == "targeted"


def test_reviews_with_other_rule_logic_are_never_compared():
    assert changes([row("REL-004", "fail")], previous(row("REL-004", "pass"), profile="older"), "config") == []
    assert changes([row("REL-004", "fail")], [], "config") == []
    flagged = changes([row("REL-004", "fail")], previous(row("REL-004", "pass"), configuration_sha="other"), "config")
    assert flagged[0]["configuration_changed"] is True


# --- Gold --------------------------------------------------------------------------------------

def test_gold_holds_dependency_impact_capacity_fit_and_recovery_readiness(tmp_path, monkeypatch):
    from analyzers.far_profile import PROFILE_ID, PROFILE_SHA256
    from reports.gold_layer import build_gold
    config = configuration(scope={"critical_workspace_ids": f"{PROD} {OTHER}"}, recovery=RECOVERED,
                           planning={"proposed_capacity_skus": f"{CAP_A}=F32"})
    snapshot = capture(tmp_path, config)
    monkeypatch.setenv("FAR_CONFIG_SNAPSHOT", str(snapshot))
    monkeypatch.delenv("WORKSPACE_IDS", raising=False)
    raw = tmp_path / "raw"
    raw.mkdir()
    meta = {"profile_id": PROFILE_ID, "profile_sha256": PROFILE_SHA256, "configuration_sha256": "config"}
    payloads = {"run_manifest.json": meta, "capacity_metrics.json": CAPACITIES, "scanner.json": SCAN,
                "workspace_inventory.json": {"workspaceListComplete": True, "workspaces": [
                    {**w, "items": [], "itemsComplete": True, "users": [], "usersComplete": True} for w in ESTATE]}}
    for name, payload in payloads.items():
        (raw / name).write_text(json.dumps(payload), encoding="utf-8")
    base = {**meta, "dimension": "reliability", "severity": "high", "title": "t", "recommendation": "r"}
    findings = [
        {**base, "rule_id": "REL-004", "status": "pass", "evidence": {"workspace_id": PROD, "restore_test_age_days": 91}},
        {**base, "rule_id": "REL-005", "status": "info", "evidence": {"workspace_id": PROD, "git_connected": False,
                                                                     "signal_codes": ["not_in_source_control"],
                                                                     "review_recommended": True}},
        {**base, "rule_id": "OPS-012", "status": "info", "evidence": {
            "scope": "capacity", "capacity_id": CAP_A, "capacity_name": "alpha", "proposed_sku": "F32",
            "verdict": "conflicts", "signal_codes": ["observed_load_exceeds_headroom"], "evidence_gaps": [],
            "review_recommended": True}},
    ]
    tables = build_gold(findings, raw, run_id="now", run_timestamp="2026-12-01T09:00:00Z", check_remote=False,
                        previous_findings=previous(row("REL-004", "fail")))
    edges = {(r["upstream_workspace_id"], r["downstream_workspace_id"]): r for r in tables["gold_dependency_impact"]}
    assert set(edges) == {(TEST, PROD), (PROD, OTHER)}
    assert (edges[(PROD, OTHER)]["upstream_critical"], edges[(PROD, OTHER)]["downstream_critical"],
            edges[(TEST, PROD)]["upstream_environment"]) == (True, True, "nonproduction")
    assert edges[(PROD, OTHER)]["dependency_key"] and edges[(PROD, OTHER)]["upstream_workspace_key"] == f"now|{PROD}"
    fit = {r["capacity_id"]: r for r in tables["gold_capacity_fit"]}
    assert (fit[CAP_A]["proposal_verdict"], fit[CAP_A]["proposal_codes"], fit[CAP_A]["review_suggested"]) == (
        "conflicts", "observed_load_exceeds_headroom", "Yes")
    recovery = {r["workspace_id"]: r for r in tables["gold_recovery_readiness"]}
    assert (recovery[PROD]["readiness_status"], recovery[PROD]["rto_hours"], recovery[PROD]["git_connected"],
            recovery[PROD]["review_suggested"]) == ("pass", 4.0, False, "Yes")
    assert recovery[OTHER]["readiness_status"] == "not_in_review"
    assert [r["change"] for r in tables["gold_finding_changes"] if r["rule_id"] == "REL-004"] == ["resolved"]
