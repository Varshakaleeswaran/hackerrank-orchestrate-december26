from pathlib import Path
import csv
import json
import sqlite3
from datetime import datetime

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "dataset"
OUTPUT = ROOT / "output.csv"
EVAL_DIR = Path(__file__).resolve().parent
EVAL_DIR.mkdir(parents=True, exist_ok=True)

def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))

def load_db(name, query):
    conn = sqlite3.connect(str(DATA / name))
    conn.row_factory = sqlite3.Row
    result = [dict(x) for x in conn.execute(query)]
    conn.close()
    return result

def date(v):
    return str(v or "")[:10]

def number(v):
    try:
        return float(v)
    except (ValueError, TypeError):
        return None

requests = {r["case_id"]: r for r in read_csv(DATA / "marketing_requests.csv")}
outputs = read_csv(OUTPUT)

scopes = load_db("case_scopes.sqlite", "SELECT * FROM case_scopes")
ads = load_db("ads.sqlite", "SELECT * FROM ads")
limits = load_db("ad_limits.sqlite", "SELECT * FROM ad_limits")

scope_map = {s["scope_id"]: s for s in scopes}
ad_map = {a["ad_id"]: a for a in ads}

verdicts = []
summary = {
    "total": len(outputs),
    "pass": 0,
    "review": 0,
    "fail": 0,
    "issues": {}
}

def add_issue(issues, key):
    issues.append(key)
    summary["issues"][key] = summary["issues"].get(key, 0) + 1

for out in outputs:
    case_id = out["case_id"]
    req = requests.get(case_id)
    issues = []
    checks = []

    if not req:
        issues.append("unknown_case_id")
        verdict = "FAIL"
        verdicts.append({
            "case_id": case_id,
            "verdict": verdict,
            "issues": issues
        })
        continue

    budget = number(req["budget_usd"]) or 0
    cutoff = date(req["as_of"])

    try:
        allocations = json.loads(out["allocations_json"])
        metrics = json.loads(out["decision_metrics_json"])
        creative = json.loads(out["creative_recommendations_json"])
        comparisons = json.loads(out["comparisons_json"])
        evidence = json.loads(out["evidence_refs_json"])

        for name, value in [
            ("allocations", allocations),
            ("decision_metrics", metrics),
            ("creative_recommendations", creative),
            ("comparisons", comparisons),
            ("evidence_refs", evidence)
        ]:
            if not isinstance(value, list):
                issues.append("invalid_" + name + "_array")

    except Exception:
        allocations = []
        issues.append("invalid_json")

    allocated = 0.0

    for a in allocations:
        amount = number(a.get("allocation_usd"))
        amount = amount if amount is not None else 0.0
        allocated += amount

        ad_id = a.get("ad_variant_id")
        scope_id = (a.get("scope") or {}).get("scope_id")

        if ad_id not in ad_map:
            issues.append("unknown_ad")
            continue

        if ad_map[ad_id]["campaign_id"] != req["campaign_id"]:
            issues.append("wrong_campaign_ad")

        scope = scope_map.get(scope_id)
        if not scope:
            issues.append("unknown_scope")
            continue

        if scope["case_id"] != case_id:
            issues.append("scope_wrong_case")

        if scope["eligible"] != 1:
            issues.append("scope_not_eligible")

        cap = number(scope.get("max_spend_usd"))
        if cap is None or cap <= 0:
            issues.append("scope_missing_or_zero_cap")
        elif amount > cap + 0.01:
            issues.append("scope_cap_exceeded")

        matching = [
            x for x in limits
            if x["scope_id"] == scope_id
            and x["ad_id"] == ad_id
            and date(x.get("reported_on")) <= cutoff
            and date(x.get("effective_on")) <= cutoff
        ]

        if matching:
            matching.sort(
                key=lambda x: (
                    date(x.get("effective_on")),
                    date(x.get("reported_on"))
                ),
                reverse=True
            )
            latest = matching[0]
            max_spend = number(latest.get("max_spend_usd"))
            remaining = number(latest.get("remaining_capacity"))

            if max_spend is not None and amount > max_spend + 0.01:
                issues.append("ad_limit_exceeded")

            if remaining is not None and amount > remaining + 0.01:
                issues.append("remaining_capacity_exceeded")

    unallocated = number(out["unallocated_budget_usd"])
    if unallocated is None:
        issues.append("invalid_unallocated_budget")
        unallocated = 0

    if allocated > budget + 0.01:
        issues.append("total_budget_exceeded")

    if abs(allocated + unallocated - budget) > 0.02:
        issues.append("budget_reconciliation_error")

    if len(allocations) > 1:
        issues.append("multiple_allocation_records")

    if not evidence and allocations:
        issues.append("allocation_without_evidence")

    for metric in metrics:
        ad_id = metric.get("ad_variant_id")
        scope_id = metric.get("scope_id") or (metric.get("scope") or {}).get("scope_id")
        if ad_id not in ad_map:
            issues.append("metric_unknown_ad")
        if scope_id not in scope_map:
            issues.append("metric_unknown_scope")
        secondary_metric = metric.get("secondary") or {}
        secondary_value = number(secondary_metric.get("value"))
        secondary_limit = number(secondary_metric.get("limit"))
        meets_limit = secondary_metric.get("meets_limit")
        if secondary_limit is not None and secondary_value is not None:
            should_pass = secondary_value <= secondary_limit
            if meets_limit is not should_pass:
                issues.append("secondary_limit_check_mismatch")

    for ref in evidence:
        if not isinstance(ref, dict) or not ref.get("source_id") or not ref.get("detail"):
            issues.append("invalid_evidence_ref")

    for comparison in comparisons:
        if comparison.get("status") not in ("analyzed", "proposed"):
            issues.append("invalid_comparison_status")
        if comparison.get("status") == "analyzed" and not comparison.get("finding"):
            issues.append("analyzed_comparison_missing_finding")

    if issues:
        verdict = "REVIEW"
        summary["review"] += 1
        for issue in set(issues):
            add_issue([], issue)
    else:
        verdict = "PASS"
        summary["pass"] += 1

    verdicts.append({
        "case_id": case_id,
        "verdict": verdict,
        "allocated_usd": round(allocated, 2),
        "unallocated_usd": round(unallocated, 2),
        "issues": sorted(set(issues)),
        "checks": [
            "budget_reconciliation",
            "campaign_ad_match",
            "scope_case_match",
            "scope_eligibility",
            "scope_capacity",
            "applicable_ad_limits",
            "evidence_presence"
        ]
    })

summary["fail"] = summary["total"] - summary["pass"] - summary["review"]

with (EVAL_DIR / "verdicts.json").open("w", encoding="utf-8") as f:
    json.dump(verdicts, f, indent=2)

with (EVAL_DIR / "evaluation.md").open("w", encoding="utf-8") as f:
    f.write("# Evaluation Report\n\n")
    f.write("Generated: " + datetime.now().astimezone().isoformat() + "\n\n")
    f.write("| Result | Cases |\n|---|---:|\n")
    f.write("| PASS | " + str(summary["pass"]) + " |\n")
    f.write("| REVIEW | " + str(summary["review"]) + " |\n")
    f.write("| FAIL | " + str(summary["fail"]) + " |\n")
    f.write("| TOTAL | " + str(summary["total"]) + " |\n\n")
    f.write("## Issue counts\n\n")
    for k, v in sorted(summary["issues"].items()):
        f.write("- " + k + ": " + str(v) + "\n")
    f.write("\n## Per-case verdicts\n\n")
    for v in verdicts:
        f.write("- **" + v["case_id"] + "** — " + v["verdict"])
        if v["issues"]:
            f.write(": " + ", ".join(v["issues"]))
        f.write("\n")

print(json.dumps(summary, indent=2))
print("\nCreated:", EVAL_DIR / "evaluation.md")
print("Created:", EVAL_DIR / "verdicts.json")
