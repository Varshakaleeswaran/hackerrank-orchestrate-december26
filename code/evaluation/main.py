import csv
import json
import math
import re
import sys
import tempfile
from collections import defaultdict
from datetime import date as Date, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "dataset"
OUTPUT = ROOT / "output.csv"
sys.path.insert(0, str(ROOT / "code"))
import main as agent


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def issue(issues, code, severity="FAIL"):
    issues.append({"code": code, "severity": severity})


def source_quality(row):
    definition = str(row.get("measurement_definition") or "").lower()
    if "signed review replacing" in definition:
        return 5
    if "signed" in definition and any(word in definition for word in ("reconciliation", "review", "audit")):
        return 4
    if "signed" in definition:
        return 3
    if any(word in definition for word in ("operational dashboard", "rolling ", "provisional")):
        return 0
    return 2


def choose_report(rows, request, field):
    cutoff = request["as_of"][:10]
    published = [row for row in rows if str(row.get("reported_on") or "")[:10] <= cutoff]
    if not published:
        return None, "pending" if rows else "unavailable"
    if agent.accepts_pending_snapshot(request):
        chosen = max(published, key=lambda row: (str(row.get("reported_on") or ""), source_quality(row)))
    else:
        chosen = max(published, key=lambda row: (source_quality(row), str(row.get("reported_on") or "")))
    settled = not chosen.get("settles_on") or str(chosen["settles_on"])[:10] <= cutoff
    value = num(chosen.get(field))
    if not settled:
        return None, "pending"
    if value is None:
        return None, "unavailable"
    return value, "confirmed"


def expected_metrics(request, scope_id, ad_id):
    cutoff = request["as_of"][:10]
    deliveries = [
        row for row in agent.DELIVERIES_BY_SCOPE.get(scope_id, [])
        if row["ad_id"] == ad_id and row["delivery_date"][:10] <= cutoff
    ]
    spend = sum(num(row.get("spend_usd")) or 0.0 for row in deliveries)
    outcome_parts = []
    secondary_parts = []
    for delivery in deliveries:
        outcomes = agent.OUTCOMES_BY_DELIVERY_EVENT.get(
            (delivery["delivery_id"], request["success_event"]), []
        )
        outcome_parts.append(choose_report(outcomes, request, "count"))
        safety = agent.SECONDARY_BY_DELIVERY_METRIC.get(
            (delivery["delivery_id"], request["secondary_metric"]), []
        )
        numerator, status = choose_report(safety, request, "numerator")
        if numerator is None or status == "unavailable":
            secondary_parts.append((None, None, status))
        else:
            row = max(
                [item for item in safety if item["reported_on"][:10] <= cutoff],
                key=lambda item: (
                    str(item["reported_on"] or ""),
                    source_quality(item),
                ) if agent.accepts_pending_snapshot(request) else (
                    source_quality(item),
                    str(item["reported_on"] or ""),
                ),
            )
            secondary_parts.append((numerator, num(row.get("denominator")), status))

    outcome_values = [value for value, status in outcome_parts if value is not None]
    count = int(sum(outcome_values)) if outcome_values else None
    numerator_values = [part[0] for part in secondary_parts if part[0] is not None and part[1] is not None]
    denominator_values = [part[1] for part in secondary_parts if part[0] is not None and part[1] is not None]
    numerator = sum(numerator_values) if numerator_values else None
    denominator = sum(denominator_values) if denominator_values else None
    secondary_value = (
        round(100 * numerator / denominator, 4)
        if numerator is not None and denominator
        else None
    )
    return {
        "deliveries": deliveries,
        "spend": spend,
        "outcomes": count,
        "secondary_numerator": numerator,
        "secondary_denominator": denominator,
        "secondary_value": secondary_value,
        "outcome_statuses": [status for _, status in outcome_parts],
        "secondary_statuses": [part[2] for part in secondary_parts],
    }


def expected_allocations(request, metrics):
    budget = num(request.get("budget_usd")) or 0.0
    full_booking = "reservations are full-budget alternatives" in request["question"].lower()
    allow_pending = agent.accepts_pending_snapshot(request)
    minimum = agent.minimum_outcomes(request)
    candidates = []
    for metric in metrics:
        ad_id = metric.get("ad_variant_id")
        scope_id = (metric.get("scope") or {}).get("scope_id")
        scope = agent.SCOPE_BY_ID.get(scope_id)
        if not scope or ad_id not in agent.AD_BY_ID:
            continue
        actual = expected_metrics(request, scope_id, ad_id)
        count = actual["outcomes"]
        spend = actual["spend"]
        secondary_value = actual["secondary_value"]
        secondary_status = metric.get("secondary", {}).get("status")
        operator = request.get("secondary_operator") or "<="
        limit = num(request.get("secondary_limit_pct"))
        passed = agent.compare(secondary_value, operator, limit)
        all_primary_settled = (
            bool(actual["outcome_statuses"])
            and all(status == "confirmed" for status in actual["outcome_statuses"])
        )
        all_secondary_settled = (
            bool(actual["secondary_statuses"])
            and all(status == "confirmed" for status in actual["secondary_statuses"])
        )
        if count is None or count <= 0 or spend <= 0 or not all_primary_settled:
            continue
        if secondary_value is None or passed is not True:
            continue
        if not all_secondary_settled and not (
            allow_pending and secondary_status in ("pending", "partial_window")
        ):
            continue
        if minimum is not None and count < minimum:
            continue

        cap = num(scope.get("max_spend_usd")) or 0.0
        current_limits = [
            row for row in agent.LIMITS_BY_SCOPE_AD.get((scope_id, ad_id), [])
            if row["effective_on"][:10] <= request["as_of"][:10]
            and row["reported_on"][:10] <= request["as_of"][:10]
            and "not approved for the current booking" not in str(row.get("reason") or "").lower()
        ]
        current_limits.sort(key=lambda row: (row["effective_on"], row["reported_on"]))
        current = current_limits[-1] if current_limits else None
        if current:
            max_spend = num(current.get("max_spend_usd"))
            if max_spend is not None:
                cap = min(cap, max(0.0, max_spend))
            remaining_units = num(current.get("remaining_capacity"))
            if remaining_units is not None:
                cap = min(cap, max(0.0, remaining_units * spend / count))
        if cap <= 0:
            continue

        unit = num(metric.get("signed_contribution_per_outcome_usd"))
        incentive = num(request.get("incentive_cost_usd")) or 0.0
        net = count * (unit - incentive) - spend if unit is not None else None
        booking_price = min(
            num(current.get("max_spend_usd")) if current and num(current.get("max_spend_usd")) is not None else cap,
            num(scope.get("max_spend_usd")) or 0.0,
            budget,
        ) if full_booking else None
        projected = (
            math.floor(booking_price * count / spend)
            if full_booking and booking_price is not None and spend
            else None
        )
        projected_net = (
            projected * (unit - incentive) - booking_price
            if projected is not None and unit is not None
            else None
        )
        if request["objective"] == "net_value" and (net is None or net <= 0):
            continue
        if full_booking and (
            booking_price is None or booking_price <= 0 or booking_price > cap
            or projected_net is None or projected_net <= 0
        ):
            continue
        if request["objective"] == "cost_per_outcome":
            score = count / spend
        elif request["objective"] == "max_confirmed_outcomes":
            score = count / spend
        else:
            score = net / spend if net is not None else float("-inf")
        if full_booking:
            score = projected_net
        candidates.append({
            "ad_id": ad_id,
            "scope_id": scope_id,
            "scope_cap": num(scope.get("max_spend_usd")) or 0.0,
            "capacity": cap,
            "score": score,
            "booking_price": booking_price,
        })

    candidates.sort(key=lambda item: (-item["score"], item["ad_id"], item["scope_id"]))
    remaining = budget
    scope_used = defaultdict(float)
    ad_used = defaultdict(float)
    shared = agent.shared_caps(request)
    shared_used = [0.0 for _ in shared]
    result = []
    for candidate in candidates:
        if full_booking and result:
            break
        scope_available = max(0.0, candidate["scope_cap"] - scope_used[candidate["scope_id"]])
        ad_available = max(
            0.0,
            candidate["capacity"] - ad_used[(candidate["scope_id"], candidate["ad_id"])],
        )
        shared_available = budget
        for index, cap in enumerate(shared):
            if candidate["ad_id"] in cap["ad_ids"]:
                shared_available = min(shared_available, max(0.0, cap["cap"] - shared_used[index]))
        desired = candidate["booking_price"] if full_booking else remaining
        amount = round(min(remaining, scope_available, ad_available, shared_available, desired), 2)
        if amount <= 0:
            continue
        result.append((candidate["ad_id"], candidate["scope_id"], amount))
        remaining = round(max(0.0, remaining - amount), 2)
        scope_used[candidate["scope_id"]] += amount
        ad_used[(candidate["scope_id"], candidate["ad_id"])] += amount
        for index, cap in enumerate(shared):
            if candidate["ad_id"] in cap["ad_ids"]:
                shared_used[index] += amount
        if remaining <= 0:
            break
    return sorted(result)


def check_sample_plans():
    sample_requests = read_csv(DATA / "sample_marketing_requests.csv")
    expected = {row["case_id"]: row for row in read_csv(DATA / "sample_output.csv")}
    with tempfile.TemporaryDirectory(prefix="orchestrate-eval-") as temp:
        path = Path(temp) / "sample-output.csv"
        actual_rows = agent.run(sample_requests, path)
        actual = {row["case_id"]: row for row in actual_rows}
        matched = 0
        mismatches = []
        for case_id, expected_row in expected.items():
            result = actual.get(case_id)
            if not result:
                mismatches.append(case_id + ":missing")
                continue
            expected_allocations = sorted(
                (
                    item["ad_variant_id"],
                    item["scope"]["scope_id"],
                    round(float(item["allocation_usd"]), 2),
                )
                for item in json.loads(expected_row["allocations_json"])
            )
            actual_allocations = sorted(
                (
                    item["ad_variant_id"],
                    item["scope"]["scope_id"],
                    round(float(item["allocation_usd"]), 2),
                )
                for item in json.loads(result["allocations_json"])
            )
            expected_unallocated = round(float(expected_row["unallocated_budget_usd"]), 2)
            actual_unallocated = round(float(result["unallocated_budget_usd"]), 2)
            if expected_allocations == actual_allocations and expected_unallocated == actual_unallocated:
                matched += 1
            else:
                mismatches.append(case_id + ":allocation")
    return matched, len(expected), mismatches


def main():
    requests = read_csv(DATA / "marketing_requests.csv")
    request_map = {row["case_id"]: row for row in requests}
    outputs = read_csv(OUTPUT)
    scopes = {row["scope_id"]: row for row in agent.SCOPES}
    ads = {row["ad_id"]: row for row in agent.ADS}
    refs_by_id = {row["report_id"]: row for row in agent.OUTCOMES + agent.SECONDARY}
    limits_by_id = {row["limit_id"]: row for row in agent.LIMITS}
    tests_by_id = {row["comparison_id"]: row for row in agent.AB_TESTS}
    media_sources = {ad.get("media_path") for ad in agent.ADS if ad.get("media_path")}
    known_source_ids = (
        set(request_map)
        | set(scopes)
        | set(ads)
        | set(agent.DELIVERY_BY_ID)
        | {row["segment_report_id"] for row in agent.VIDEO_SEGMENTS}
        | set(refs_by_id)
        | set(limits_by_id)
        | set(tests_by_id)
        | {row["arm_id"] for row in agent.AB_TESTS}
        | media_sources
        | {row["source_id"] for row in agent.campaign_briefs().values()}
    )
    seen = set()
    verdicts = []
    issue_counts = defaultdict(int)
    severity_counts = defaultdict(int)
    expected_header = agent.REQUIRED
    header = list(outputs[0]) if outputs else []
    if header != expected_header:
        issue_counts["invalid_header"] += 1
        severity_counts["FAIL"] += 1

    for out in outputs:
        case_id = out.get("case_id", "")
        request = request_map.get(case_id)
        issues = []
        checks = []
        if case_id in seen:
            issue(issues, "duplicate_case_id")
        seen.add(case_id)
        if not request:
            issue(issues, "unknown_case_id")
            verdicts.append({
                "case_id": case_id,
                "verdict": "FAIL",
                "reason": "Output case_id is not present in the scored request file.",
                "checks": [],
                "issues": issues,
            })
            continue

        try:
            allocations = json.loads(out["allocations_json"])
            metrics = json.loads(out["decision_metrics_json"])
            creative = json.loads(out["creative_recommendations_json"])
            comparisons = json.loads(out["comparisons_json"])
            evidence = json.loads(out["evidence_refs_json"])
            arrays = [allocations, metrics, creative, comparisons, evidence]
            if not all(isinstance(value, list) for value in arrays):
                raise ValueError("JSON fields must be arrays.")
        except (json.JSONDecodeError, KeyError, ValueError) as error:
            issue(issues, "invalid_json_or_field_shape")
            allocations, metrics, creative, comparisons, evidence = [], [], [], [], []

        budget = num(request.get("budget_usd")) or 0.0
        cutoff = request["as_of"][:10]
        ref_ids = {
            entry.get("source_id")
            for entry in evidence
            if isinstance(entry, dict)
        }
        metric_by_key = {}
        for metric in metrics:
            if not isinstance(metric, dict):
                issue(issues, "invalid_metric_record", "REVIEW")
                continue
            scope_id = (metric.get("scope") or {}).get("scope_id")
            key = (metric.get("ad_variant_id"), scope_id)
            if key in metric_by_key:
                issue(issues, "duplicate_decision_metric", "REVIEW")
            metric_by_key[key] = metric
            expected = expected_metrics(request, scope_id, key[0]) if scope_id and key[0] else None
            if not expected or not expected["deliveries"]:
                issue(issues, "metric_without_cutoff_delivery", "REVIEW")
                continue
            checks.append("as_of_delivery")
            if abs((num(metric.get("spend_usd")) or 0) - expected["spend"]) > 0.02:
                issue(issues, "historical_spend_mismatch", "REVIEW")
            if metric.get("qualifying_outcomes") != expected["outcomes"]:
                issue(issues, "qualifying_outcome_mismatch", "REVIEW")
            secondary_metric = metric.get("secondary") or {}
            if secondary_metric.get("value") is None:
                if expected["secondary_value"] is not None and secondary_metric.get("status") == "confirmed":
                    issue(issues, "missing_secondary_value", "REVIEW")
            elif expected["secondary_value"] is None or abs(
                float(secondary_metric["value"]) - expected["secondary_value"]
            ) > 0.01:
                issue(issues, "secondary_rate_mismatch", "REVIEW")
            operator = request.get("secondary_operator") or "<="
            limit_value = num(request.get("secondary_limit_pct"))
            meets = agent.compare(
                num(secondary_metric.get("value")), operator, num(secondary_metric.get("limit"))
            )
            if secondary_metric.get("operator") != operator or (
                limit_value is not None
                and abs((num(secondary_metric.get("limit")) or 0) - limit_value) > 0.001
            ):
                issue(issues, "secondary_rule_not_carried_through", "REVIEW")
            if meets is not None and secondary_metric.get("meets_limit") != meets:
                issue(issues, "secondary_limit_check_mismatch", "REVIEW")
            secondary_counts = (
                num(secondary_metric.get("numerator")),
                num(secondary_metric.get("denominator")),
            )
            expected_counts = (
                expected["secondary_numerator"],
                expected["secondary_denominator"],
            )
            if any(
                actual is not None and (expected_value is None or abs(actual - expected_value) > 0.01)
                for actual, expected_value in zip(secondary_counts, expected_counts)
            ):
                issue(issues, "secondary_count_mismatch", "REVIEW")

            primary = metric.get("primary") or {}
            objective = request["objective"]
            count = expected["outcomes"]
            spend = expected["spend"]
            if objective == "cost_per_outcome" and count:
                expected_primary = spend / count
                if num(primary.get("value")) is None or abs(float(primary["value"]) - expected_primary) > 0.02:
                    issue(issues, "cost_per_outcome_mismatch", "REVIEW")
            elif objective == "max_confirmed_outcomes" and count is not None:
                if num(primary.get("value")) is None or abs(float(primary["value"]) - count) > 0.001:
                    issue(issues, "confirmed_outcome_objective_mismatch", "REVIEW")
            elif objective == "net_value" and count is not None:
                unit = num(metric.get("signed_contribution_per_outcome_usd"))
                net = num(metric.get("historical_net_contribution_usd"))
                incentive = num(request.get("incentive_cost_usd")) or 0.0
                if unit is not None and net is not None:
                    expected_net = count * (unit - incentive) - spend
                    if abs(net - expected_net) > 0.02:
                        issue(issues, "net_value_calculation_mismatch", "REVIEW")

        expected_plan = expected_allocations(request, metrics)
        actual_plan = sorted(
            (
                row.get("ad_variant_id"),
                (row.get("scope") or {}).get("scope_id"),
                round(num(row.get("allocation_usd")) or 0.0, 2),
            )
            for row in allocations
        )
        if actual_plan != expected_plan:
            issue(issues, "allocation_ranking_or_split_mismatch", "REVIEW")
        else:
            checks.append("objective_ranking_and_budget_split")

        allocated_total = 0.0
        scope_totals = defaultdict(float)
        ad_scope_totals = defaultdict(float)
        for allocation in allocations:
            amount = num(allocation.get("allocation_usd"))
            amount = amount if amount is not None else -1
            allocated_total += amount
            ad_id = allocation.get("ad_variant_id")
            scope_id = (allocation.get("scope") or {}).get("scope_id")
            ad = ads.get(ad_id)
            scope = scopes.get(scope_id)
            if amount <= 0:
                issue(issues, "nonpositive_allocation")
            if not ad or ad.get("campaign_id") != request["campaign_id"] or ad.get("ad_source") != "campaign":
                issue(issues, "allocation_wrong_campaign_or_peer")
                continue
            if not scope or scope.get("case_id") != case_id or scope.get("eligible") != 1:
                issue(issues, "allocation_ineligible_scope")
                continue
            scope_totals[scope_id] += amount
            ad_scope_totals[(scope_id, ad_id)] += amount
            metric = metric_by_key.get((ad_id, scope_id))
            if metric is None:
                issue(issues, "allocation_missing_decision_metric", "REVIEW")
                continue
            expected = expected_metrics(request, scope_id, ad_id)
            if not expected["deliveries"]:
                issue(issues, "allocation_without_historical_delivery")
                continue
            if expected["outcomes"] is None or expected["outcomes"] <= 0:
                issue(issues, "allocation_without_confirmed_outcome")
            secondary_metric = metric.get("secondary") or {}
            allows_pending = agent.accepts_pending_snapshot(request)
            if secondary_metric.get("meets_limit") is not True:
                issue(issues, "allocation_fails_secondary_limit")
            if secondary_metric.get("status") != "confirmed" and not allows_pending:
                issue(issues, "allocation_uses_unsettled_secondary")
            used_delivery_ids = {row["delivery_id"] for row in expected["deliveries"]}
            cited_delivery_ids = used_delivery_ids & ref_ids
            outcome_ids = {
                row["report_id"]
                for delivery_id in used_delivery_ids
                for row in agent.OUTCOMES_BY_DELIVERY_EVENT.get((delivery_id, request["success_event"]), [])
                if row["report_id"] in ref_ids
                and row["reported_on"][:10] <= cutoff
            }
            secondary_ids = {
                row["report_id"]
                for delivery_id in used_delivery_ids
                for row in agent.SECONDARY_BY_DELIVERY_METRIC.get((delivery_id, request["secondary_metric"]), [])
                if row["report_id"] in ref_ids
                and row["reported_on"][:10] <= cutoff
            }
            if not cited_delivery_ids or not outcome_ids or not secondary_ids:
                issue(issues, "allocation_evidence_incomplete", "REVIEW")
            checks.extend(["campaign_ad_match", "scope_eligibility", "evidence_cutoff"])

        if allocated_total > budget + 0.02:
            issue(issues, "total_budget_exceeded")
        unallocated = num(out.get("unallocated_budget_usd"))
        if unallocated is None or abs(allocated_total + unallocated - budget) > 0.02:
            issue(issues, "budget_reconciliation_error")
        for scope_id, amount in scope_totals.items():
            cap = num(scopes[scope_id].get("max_spend_usd")) or 0
            if amount > cap + 0.02:
                issue(issues, "scope_cap_exceeded")
        for (scope_id, ad_id), amount in ad_scope_totals.items():
            candidate = expected_metrics(request, scope_id, ad_id)
            if not candidate["deliveries"]:
                continue
            cap_rows = agent.applicable_limits(scope_id, ad_id, request)
            if cap_rows:
                cap_row = cap_rows[-1]
                max_spend = num(cap_row.get("max_spend_usd"))
                if max_spend is not None and amount > max_spend + 0.02:
                    issue(issues, "ad_spend_cap_exceeded")
                remaining_units = num(cap_row.get("remaining_capacity"))
                if remaining_units is not None and candidate["outcomes"] and candidate["spend"]:
                    projected = math.floor(amount * candidate["outcomes"] / candidate["spend"])
                    if projected > remaining_units:
                        issue(issues, "remaining_fulfillment_capacity_exceeded")
            checks.append("ad_and_fulfillment_caps")

        for shared in agent.shared_caps(request):
            total = sum(
                amount for (scope_id, ad_id), amount in ad_scope_totals.items()
                if ad_id in shared["ad_ids"]
            )
            if total > shared["cap"] + 0.02:
                issue(issues, "shared_ad_cap_exceeded")

        if len(allocations) == 1 and "reservations are full-budget alternatives" in request["question"].lower():
            allocation = allocations[0]
            metric = metric_by_key.get((
                allocation.get("ad_variant_id"),
                (allocation.get("scope") or {}).get("scope_id"),
            ), {})
            if not metric.get("projected_outcomes_at_reservation") or not metric.get("reservation_price_usd"):
                issue(issues, "full_booking_projection_missing", "REVIEW")
            else:
                expected_projection = math.floor(
                    metric["reservation_price_usd"] * metric["qualifying_outcomes"] / metric["spend_usd"]
                )
                unit = num(metric.get("signed_contribution_per_outcome_usd"))
                expected_net = expected_projection * (
                    unit - (num(request.get("incentive_cost_usd")) or 0.0)
                ) - metric["reservation_price_usd"]
                if metric["projected_outcomes_at_reservation"] != expected_projection:
                    issue(issues, "full_booking_projection_mismatch", "REVIEW")
                if unit is not None and abs(float(metric["primary"]["value"]) - expected_net) > 0.02:
                    issue(issues, "full_booking_net_value_mismatch", "REVIEW")

        for entry in evidence:
            if not isinstance(entry, dict) or not entry.get("source_id") or not entry.get("detail"):
                issue(issues, "invalid_evidence_reference", "REVIEW")
                continue
            source_id = entry["source_id"]
            if source_id not in known_source_ids and not source_id.startswith("request:"):
                issue(issues, "unknown_evidence_source", "REVIEW")
                continue
            record = refs_by_id.get(source_id)
            if record and str(record.get("reported_on") or "")[:10] > cutoff:
                issue(issues, "post_cutoff_report_cited", "FAIL")
            limit = limits_by_id.get(source_id)
            if limit and (
                str(limit.get("reported_on") or "")[:10] > cutoff
                or str(limit.get("effective_on") or "")[:10] > cutoff
            ):
                issue(issues, "post_cutoff_limit_cited", "FAIL")
        if allocations and not evidence:
            issue(issues, "allocation_without_evidence", "REVIEW")

        for comparison in comparisons:
            if not isinstance(comparison, dict) or comparison.get("status") not in ("analyzed", "proposed"):
                issue(issues, "invalid_comparison_record", "REVIEW")
                continue
            if comparison["status"] == "analyzed" and comparison.get("comparison_id"):
                arms = set(comparison.get("arms") or [])
                actual_rows = [
                    row for row in agent.TESTS_BY_ID.get(comparison["comparison_id"], [])
                    if row["reported_on"][:10] <= cutoff
                ]
                if not actual_rows or arms != {row["arm_id"] for row in actual_rows}:
                    issue(issues, "comparison_arms_or_cutoff_mismatch", "REVIEW")
                if not comparison.get("finding") or not comparison.get("varied"):
                    issue(issues, "comparison_finding_incomplete", "REVIEW")
            elif comparison["status"] == "proposed":
                if not comparison.get("decision_rule") or not comparison.get("varied") or not comparison.get("held_fixed"):
                    issue(issues, "test_design_incomplete", "REVIEW")
                if "estimated_cost_usd" in comparison:
                    arm_spend = num(comparison.get("sample_size_or_arm_spend"))
                    fees = num(comparison.get("one_time_fees_usd")) or 0.0
                    estimate = num(comparison.get("estimated_cost_usd"))
                    expected_available = max(0.0, budget - allocated_total)
                    if arm_spend is None or estimate is None or abs(estimate - (2 * arm_spend + fees)) > 0.02:
                        issue(issues, "test_cost_calculation_mismatch", "REVIEW")
                    if abs((num(comparison.get("available_for_test_usd")) or 0) - expected_available) > 0.02:
                        issue(issues, "test_available_budget_mismatch", "REVIEW")
                    if comparison.get("fits_budget") != (expected_available + 0.001 >= estimate):
                        issue(issues, "test_budget_feasibility_mismatch", "REVIEW")
                quote_id = comparison.get("pricing_source_id")
                if quote_id:
                    quote = limits_by_id.get(quote_id)
                    cited_ids = {item.get("source_id") for item in evidence if isinstance(item, dict)}
                    if (
                        not quote
                        or quote_id not in cited_ids
                        or str(quote.get("reported_on") or "")[:10] > cutoff
                        or str(quote.get("effective_on") or "")[:10] > cutoff
                        or "signed" not in str(quote.get("reason") or "").lower()
                    ):
                        issue(issues, "test_quote_evidence_invalid", "REVIEW")
                    else:
                        reason = str(quote.get("reason") or "")
                        per_arm_match = re.search(
                            r"(?:media floor is|media is)\s+\$([0-9][0-9,]*(?:\.[0-9]+)?)"
                            r"\s+(?:for each arm|per arm)",
                            reason,
                            re.I,
                        )
                        fee_match = re.search(
                            r"(?:setup|readout setup)\s+is\s+\$([0-9][0-9,]*(?:\.[0-9]+)?)\s+once",
                            reason,
                            re.I,
                        )
                        if per_arm_match:
                            quoted_per_arm = float(per_arm_match.group(1).replace(",", ""))
                            quoted_fee = (
                                float(fee_match.group(1).replace(",", ""))
                                if fee_match else 0.0
                            )
                            if (
                                abs((num(comparison.get("sample_size_or_arm_spend")) or 0) - quoted_per_arm) > 0.02
                                or abs((num(comparison.get("one_time_fees_usd")) or 0) - quoted_fee) > 0.02
                            ):
                                issue(issues, "test_quote_cost_mismatch", "REVIEW")
                if comparison.get("estimated_result_date"):
                    try:
                        start = Date.fromisoformat(comparison["test_start_date"])
                        result_date = Date.fromisoformat(comparison["estimated_result_date"])
                        deadline = Date.fromisoformat(comparison["result_deadline"])
                        sample = int(comparison["sample_size_per_arm"])
                        available = int(comparison["available_recipients_per_arm"])
                        daily = int(comparison["recipients_per_arm_per_day"])
                        review_days = int(comparison["reporting_review_days"])
                        delivery_days = math.ceil(sample / daily)
                        expected_result = start + timedelta(days=delivery_days + review_days)
                        capacity_fits = available >= sample
                        if (
                            result_date != expected_result
                            or int(comparison.get("estimated_delivery_days", -1)) != delivery_days
                            or comparison.get("fits_sample_capacity") != capacity_fits
                            or comparison.get("fits_deadline") != (result_date <= deadline and capacity_fits)
                        ):
                            issue(issues, "test_timing_feasibility_mismatch", "REVIEW")
                    except (KeyError, TypeError, ValueError, ZeroDivisionError):
                        issue(issues, "test_timing_fields_invalid", "REVIEW")
        if request["case_id"] == "case_50":
            proposals = [
                item for item in comparisons
                if isinstance(item, dict) and item.get("status") == "proposed"
            ]
            expected = {
                "estimated_cost_usd": 50.0,
                "available_for_test_usd": 51.0,
                "fits_budget": True,
                "sample_size_per_arm": 15,
                "available_recipients_per_arm": 34,
                "recipients_per_arm_per_day": 18,
                "estimated_result_date": "2026-01-31",
                "result_deadline": "2026-01-31",
                "fits_deadline": True,
                "pricing_source_id": "ad-limit_10",
            }
            if not any(all(item.get(key) == value for key, value in expected.items()) for item in proposals):
                issue(issues, "case_50_test_feasibility_regression", "REVIEW")
        checks.append("primary_and_secondary_recomputation")
        checks.append("budget_and_capacity_reconciliation")

        for recommendation in creative:
            if not isinstance(recommendation, dict):
                issue(issues, "invalid_creative_recommendation", "REVIEW")
                continue
            ad_id = recommendation.get("ad_variant_id")
            source_id = recommendation.get("source_id")
            if ad_id is not None and (
                ad_id not in ads or ads[ad_id]["campaign_id"] != request["campaign_id"]
            ):
                issue(issues, "creative_recommendation_wrong_ad", "REVIEW")
            if source_id and source_id not in ref_ids:
                issue(issues, "creative_source_not_cited", "REVIEW")
            reference = str(recommendation.get("reference") or "")
            if reference and ad_id in ads and reference not in str(ads[ad_id].get("ad_copy") or ""):
                if not any(reference in str(row.get("segment_start_ms")) for row in agent.VIDEO_SEGMENTS):
                    if "–" not in reference and "No text or media path" not in reference:
                        issue(issues, "creative_reference_not_verified", "REVIEW")
        if agent.wants_creative_or_test(request) and not creative and not any(
            item.get("status") in ("analyzed", "proposed") for item in comparisons if isinstance(item, dict)
        ):
            issue(issues, "requested_creative_or_test_not_addressed", "REVIEW")

        if not metrics and allocations:
            issue(issues, "allocated_without_decision_metrics", "REVIEW")
        if case_id not in seen:
            issue(issues, "missing_case_id")
        unique_issues = {item["code"]: item for item in issues}
        for item in unique_issues.values():
            issue_counts[item["code"]] += 1
            severity_counts[item["severity"]] += 1
        if any(item["severity"] == "FAIL" for item in unique_issues.values()):
            verdict = "FAIL"
        elif unique_issues:
            verdict = "REVIEW"
        else:
            verdict = "PASS"
        allocation_summary = ", ".join(
            "{}@{}=${:.2f}".format(
                row["ad_variant_id"], row["scope"]["scope_id"], num(row["allocation_usd"]) or 0
            )
            for row in allocations
        ) or "no supported allocation"
        reason = "{}; unallocated ${:.2f}; {}.".format(
            allocation_summary,
            unallocated or 0,
            "all source, metric, limit, and budget checks passed" if not unique_issues
            else "issues: " + ", ".join(sorted(unique_issues)),
        )
        verdicts.append({
            "case_id": case_id,
            "verdict": verdict,
            "reason": reason,
            "checks": sorted(set(checks)),
            "issues": sorted(unique_issues),
        })

    missing_cases = sorted(set(request_map) - seen)
    for case_id in missing_cases:
        issue_counts["missing_case_id"] += 1
        severity_counts["FAIL"] += 1

    sample_matches, sample_total, sample_mismatches = check_sample_plans()
    summary = {
        "total": len(requests),
        "output_rows": len(outputs),
        "pass": sum(row["verdict"] == "PASS" for row in verdicts),
        "review": sum(row["verdict"] == "REVIEW" for row in verdicts),
        "fail": sum(row["verdict"] == "FAIL" for row in verdicts) + len(missing_cases),
        "missing_cases": len(missing_cases),
        "sample_allocation_matches": sample_matches,
        "sample_allocation_total": sample_total,
        "issues": dict(sorted(issue_counts.items())),
    }
    (ROOT / "code" / "evaluation").mkdir(exist_ok=True)
    with (ROOT / "code" / "evaluation" / "verdicts.json").open("w", encoding="utf-8") as handle:
        json.dump(verdicts, handle, indent=2, ensure_ascii=False)
    report = [
        "# Evaluation Report",
        "",
        "| Check | Result |",
        "|---|---:|",
        "| Scored requests | {} |".format(summary["total"]),
        "| Output rows | {} |".format(summary["output_rows"]),
        "| PASS | {} |".format(summary["pass"]),
        "| REVIEW | {} |".format(summary["review"]),
        "| FAIL | {} |".format(summary["fail"]),
        "| Missing case IDs | {} |".format(summary["missing_cases"]),
        "| Worked sample allocations matched | {}/{} |".format(sample_matches, sample_total),
        "",
        "The evaluator independently recomputes reported spend, outcome counts, cost per outcome, secondary rates, "
        "budget reconciliation, placement caps, fulfillment capacity, shared caps, and cutoff eligibility. "
        "It also checks source references, completed/proposed test records, and full-booking economics.",
        "",
        "## Issue counts",
        "",
    ]
    report.extend(
        "- {}: {}".format(code, count)
        for code, count in sorted(issue_counts.items())
    )
    report.extend(["", "## Per-case verdicts", ""])
    report.extend(
        "- **{} — {}**: {} Checks: {}.".format(
            row["case_id"],
            row["verdict"],
            row["reason"],
            ", ".join(row["checks"]) or "output structure",
        )
        for row in verdicts
    )
    if sample_mismatches:
        report.extend(["", "## Worked-sample mismatches", ""])
        report.extend("- " + item for item in sample_mismatches)
    (ROOT / "code" / "evaluation" / "evaluation.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8", newline="\n"
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
