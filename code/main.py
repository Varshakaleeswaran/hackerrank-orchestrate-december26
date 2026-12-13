from pathlib import Path
import csv
import json
import re
import sqlite3


ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "dataset"
OUTPUT = ROOT / "output.csv"
REQUIRED = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def read_csv(name):
    with (DATA / name).open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_table(name):
    connection = sqlite3.connect(str(DATA / name))
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute("SELECT * FROM " + name.replace(".sqlite", ""))]
    finally:
        connection.close()


def date(value):
    return str(value or "")[:10]


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


scopes = load_table("case_scopes.sqlite")
ads = load_table("ads.sqlite")
limits = load_table("ad_limits.sqlite")
deliveries = load_table("delivery_report.sqlite")
outcomes = load_table("outcome_reports.sqlite")
secondary = load_table("secondary_reports.sqlite")
comparisons = load_table("ab_tests.sqlite")

scope_by_id = {row["scope_id"]: row for row in scopes}
ad_by_id = {row["ad_id"]: row for row in ads}


def latest_limit(scope_id, ad_id, cutoff):
    matches = [
        row for row in limits
        if row["scope_id"] == scope_id
        and row["ad_id"] == ad_id
        and date(row["effective_on"]) <= cutoff
        and date(row["reported_on"]) <= cutoff
    ]
    return max(matches, key=lambda row: (date(row["effective_on"]), date(row["reported_on"]))) if matches else None


def confirmed_outcomes(delivery_id, event, cutoff):
    rows = [
        row for row in outcomes
        if row["delivery_id"] == delivery_id
        and row["event"] == event
        and date(row["reported_on"]) <= cutoff
        and (not row["settles_on"] or date(row["settles_on"]) <= cutoff)
    ]
    count = sum(number(row["count"]) or 0 for row in rows)
    refs = [row["report_id"] for row in rows]
    return int(count), refs


def secondary_status(delivery_id, metric, cutoff):
    rows = [
        row for row in secondary
        if row["delivery_id"] == delivery_id
        and row["metric"] == metric
        and date(row["reported_on"]) <= cutoff
        and (not row["settles_on"] or date(row["settles_on"]) <= cutoff)
    ]
    if not rows:
        return None, None, None
    numerator = sum(number(row["numerator"]) or 0 for row in rows)
    denominator = sum(number(row["denominator"]) or 0 for row in rows)
    value = round(numerator * 100 / denominator, 4) if denominator else None
    return value, "confirmed" if value is not None else "unavailable", [row["report_id"] for row in rows]


def parse_incentive(request):
    value = number(request.get("incentive_cost_usd"))
    if value is not None:
        return value
    match = re.search(r"incentive(?:\s+cost)?[^$]*\$([0-9]+(?:\.[0-9]+)?)", request["question"], re.I)
    return number(match.group(1)) if match else 0.0


def parse_signed_terms(question, ad_id):
    match = re.search(r"\$([0-9]+(?:\.[0-9]+)?)[\s\S]{0,100}" + re.escape(ad_id), question, re.I)
    if match:
        return number(match.group(1))
    match = re.search(re.escape(ad_id) + r"[^$]*\$([0-9]+(?:\.[0-9]+)?)", question, re.I)
    return number(match.group(1)) if match else None


def generate_comparisons(request, candidate_deliveries):
    cutoff = date(request["as_of"])
    relevant_ids = {row["delivery_id"] for row in candidate_deliveries}
    comparison_ids = sorted({
        row["comparison_id"] for row in comparisons
        if row["delivery_id"] in relevant_ids
        and date(row["reported_on"]) <= cutoff
    })
    result = []
    for comparison_id in comparison_ids:
        arms = [row for row in comparisons if row["comparison_id"] == comparison_id]
        arm_objects = []
        varied = set()
        held_fixed = set()
        for arm in arms:
            arm_deliveries = [
                row for row in deliveries
                if row["delivery_id"] == arm["delivery_id"] and date(row["delivery_date"]) <= cutoff
            ]
            if not arm_deliveries:
                continue
            delivery = arm_deliveries[0]
            outcomes_count, _ = confirmed_outcomes(delivery["delivery_id"], request["success_event"], cutoff)
            spend = number(delivery["spend_usd"]) or 0.0
            arm_objects.append({
                "arm_id": arm["arm_id"],
                "confirmed_outcomes": outcomes_count,
                "spend_usd": round(spend, 2),
                "cost_per_outcome": round(spend / outcomes_count, 4) if outcomes_count else None,
            })
            if arm["changed_element"]:
                varied.add(arm["changed_element"])
            if arm["held_fixed"]:
                held_fixed.add(arm["held_fixed"])
        if arm_objects:
            result.append({
                "status": "analyzed",
                "comparison_id": comparison_id,
                "arms": arm_objects,
                "varied": sorted(varied),
                "held_fixed": sorted(held_fixed),
                "finding": "Use each arm's confirmed qualifying outcomes and settled secondary evidence only by the cutoff.",
            })
    return result


def build_case(request):
    case_id = request["case_id"]
    campaign_id = request["campaign_id"]
    cutoff = date(request["as_of"])
    budget = number(request["budget_usd"]) or 0.0
    limit = number(request["secondary_limit_pct"])
    candidates = []
    evidence = []

    case_scopes = [
        row for row in scopes
        if row["case_id"] == case_id and row["eligible"] == 1
    ]
    for scope in case_scopes:
        scope_deliveries = [
            row for row in deliveries
            if row["scope_id"] == scope["scope_id"]
            and date(row["delivery_date"]) <= cutoff
            and row["ad_id"] in ad_by_id
            and ad_by_id[row["ad_id"]]["campaign_id"] == campaign_id
        ]
        for delivery in scope_deliveries:
            ad_id = delivery["ad_id"]
            outcome_count, outcome_refs = confirmed_outcomes(delivery["delivery_id"], request["success_event"], cutoff)
            secondary_value, secondary_status_value, secondary_refs = secondary_status(
                delivery["delivery_id"], request["secondary_metric"], cutoff
            )
            if secondary_value is None or limit is None or secondary_value > limit:
                continue

            spend = number(delivery["spend_usd"]) or 0.0
            limit_row = latest_limit(scope["scope_id"], ad_id, cutoff)
            remaining = number(limit_row["remaining_capacity"]) if limit_row else None
            max_spend = number(scope["max_spend_usd"]) or 0.0
            if remaining is not None:
                max_spend = min(max_spend, remaining)

            if limit_row:
                configured = number(limit_row["max_spend_usd"])
                if configured is not None:
                    max_spend = min(max_spend, configured)

            if max_spend <= 0 or outcome_count <= 0:
                continue

            cost_per_outcome = spend / outcome_count if outcome_count else None
            signed_term = parse_signed_terms(request["question"], ad_id)
            incentive = parse_incentive(request)
            net_value = None
            if signed_term is not None:
                net_value = outcome_count * (signed_term - incentive)

            candidates.append({
                "ad_id": ad_id,
                "scope_id": scope["scope_id"],
                "delivery": delivery,
                "outcome_count": outcome_count,
                "spend": spend,
                "cost_per_outcome": cost_per_outcome,
                "secondary_value": secondary_value,
                "secondary_status": secondary_status_value,
                "max_spend": max_spend,
                "net_value": net_value,
                "outcome_refs": outcome_refs,
                "secondary_refs": secondary_refs,
            })

    objective = request["objective"]
    if objective == "cost_per_outcome":
        candidates.sort(key=lambda row: (row["cost_per_outcome"], -row["outcome_count"], row["ad_id"], row["scope_id"]))
    elif objective == "max_confirmed_outcomes":
        candidates.sort(key=lambda row: (-row["outcome_count"], row["cost_per_outcome"], row["ad_id"], row["scope_id"]))
    elif objective == "net_value":
        candidates.sort(key=lambda row: (-(row["net_value"] if row["net_value"] is not None else -1e18), row["cost_per_outcome"], row["ad_id"], row["scope_id"]))

    allocations = []
    decision_metrics = []
    refs = []
    candidate_deliveries = []
    chosen = candidates[0] if candidates else None
    if chosen:
        amount = min(budget, chosen["max_spend"])
        if amount > 0:
            allocations.append({
                "ad_variant_id": chosen["ad_id"],
                "scope": {"scope_id": chosen["scope_id"]},
                "allocation_usd": round(amount, 2),
            })
            projected = int(amount / chosen["spend"] * chosen["outcome_count"]) if chosen["spend"] > 0 else 0
            decision_metrics.append({
                "ad_variant_id": chosen["ad_id"],
                "scope_id": chosen["scope_id"],
                "primary": {
                    "name": request["success_event"],
                    "value": chosen["outcome_count"],
                    "unit": "confirmed outcomes",
                    "status": "confirmed",
                },
                "secondary": {
                    "name": request["secondary_metric"],
                    "value": chosen["secondary_value"],
                    "unit": "percent",
                    "operator": request["secondary_operator"],
                    "limit": limit,
                    "meets_limit": chosen["secondary_value"] <= limit,
                    "status": chosen["secondary_status"],
                },
                "historical_cost_per_outcome_usd": round(chosen["cost_per_outcome"], 4) if chosen["cost_per_outcome"] is not None else None,
                "projected_outcomes_at_allocation": projected,
                "projection_status": "projected",
            })
            refs.extend(
                {"source_id": report_id, "detail": "Confirmed qualifying outcome report used at the cutoff."}
                for report_id in chosen["outcome_refs"]
            )
            refs.extend(
                {"source_id": report_id, "detail": "Settled secondary metric used to check the requested limit."}
                for report_id in chosen["secondary_refs"]
            )
            refs.append({"source_id": chosen["delivery"]["delivery_id"], "detail": "Eligible historical delivery and spend used for the allocation."})
            candidate_deliveries = [chosen["delivery"]]

    unallocated = round(max(budget - sum(row["allocation_usd"] for row in allocations), 0.0), 2)

    creative = []
    if chosen:
        ad = ad_by_id[chosen["ad_id"]]
        creative.append({
            "ad_variant_id": chosen["ad_id"],
            "element": "copy",
            "proposed_change": "Retain the evidenced ad copy until a controlled creative change is measured.",
            "reference": ad["ad_copy"],
        })
        if ad["media_path"]:
            refs.append({"source_id": ad["media_path"], "detail": "Supplied creative asset supports the retained or reviewed creative."})

    comparisons_json = generate_comparisons(request, candidate_deliveries)
    if chosen:
        rationale = (
            f"Selected the eligible {chosen['ad_id']} placement in {chosen['scope_id']} using confirmed "
            f"{request['success_event']} evidence and a settled {request['secondary_metric']} of "
            f"{chosen['secondary_value']}%, within the {limit}% limit."
        )
    else:
        rationale = (
            f"No eligible candidate had sufficient settled {request['success_event']} evidence, positive spend capacity, "
            f"and a {request['secondary_metric']} within the {limit}% limit as of {cutoff}; budget remains unallocated."
        )

    unique_refs = []
    seen_refs = set()
    for ref in refs:
        key = (ref["source_id"], ref["detail"])
        if key not in seen_refs:
            seen_refs.add(key)
            unique_refs.append(ref)

    return {
        "case_id": case_id,
        "allocations_json": compact(allocations),
        "unallocated_budget_usd": unallocated,
        "decision_metrics_json": compact(decision_metrics),
        "creative_recommendations_json": compact(creative),
        "comparisons_json": compact(comparisons_json),
        "evidence_refs_json": compact(unique_refs),
        "rationale": rationale,
    }


requests = read_csv("marketing_requests.csv")
rows = [build_case(request) for request in requests]

with OUTPUT.open("w", encoding="utf-8", newline="") as handle:
    writer = csv.DictWriter(handle, fieldnames=REQUIRED, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)

trace_dir = ROOT / "code" / "scored_traces"
trace_dir.mkdir(parents=True, exist_ok=True)
with (trace_dir / "scored_cases.jsonl").open("w", encoding="utf-8", newline="\n") as handle:
    for row in rows:
        trace = {
            "case_id": row["case_id"],
            "as_of": next(request["as_of"] for request in requests if request["case_id"] == row["case_id"]),
            "allocation_count": len(json.loads(row["allocations_json"])),
            "unallocated_budget_usd": row["unallocated_budget_usd"],
            "rationale": row["rationale"],
        }
        handle.write(json.dumps(trace, ensure_ascii=False, separators=(",", ":")) + "\n")

print("PASS: generated", len(rows), "scored allocation records")
print("PASS: wrote", OUTPUT)
