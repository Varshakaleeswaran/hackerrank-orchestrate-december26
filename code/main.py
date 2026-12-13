from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sqlite3
from collections import defaultdict
from datetime import date as Date, datetime as DateTime
from pathlib import Path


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


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_table(filename):
    table = Path(filename).stem
    with sqlite3.connect(str(DATA / filename)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM " + table)]


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def day(value):
    return str(value or "")[:10]


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def index_rows(rows, key):
    result = defaultdict(list)
    for row in rows:
        result[row[key]].append(row)
    return result


SCOPES = load_table("case_scopes.sqlite")
ADS = load_table("ads.sqlite")
LIMITS = load_table("ad_limits.sqlite")
DELIVERIES = load_table("delivery_report.sqlite")
OUTCOMES = load_table("outcome_reports.sqlite")
SECONDARY = load_table("secondary_reports.sqlite")
AB_TESTS = load_table("ab_tests.sqlite")
VIDEO_SEGMENTS = load_table("video_segment_metrics.sqlite")
REQUESTS = read_csv(DATA / "marketing_requests.csv")
SCOPE_BY_ID = {row["scope_id"]: row for row in SCOPES}
AD_BY_ID = {row["ad_id"]: row for row in ADS}
SCOPES_BY_CASE = index_rows(SCOPES, "case_id")
DELIVERIES_BY_SCOPE = index_rows(DELIVERIES, "scope_id")
OUTCOMES_BY_DELIVERY = index_rows(OUTCOMES, "delivery_id")
SECONDARY_BY_DELIVERY = index_rows(SECONDARY, "delivery_id")
LIMITS_BY_SCOPE_AD = defaultdict(list)
for _row in LIMITS:
    LIMITS_BY_SCOPE_AD[(_row["scope_id"], _row["ad_id"])].append(_row)
TESTS_BY_DELIVERY = index_rows(AB_TESTS, "delivery_id")
SEGMENTS_BY_DELIVERY = index_rows(VIDEO_SEGMENTS, "delivery_id")
TESTS_BY_ID = index_rows(AB_TESTS, "comparison_id")
DELIVERY_BY_ID = {row["delivery_id"]: row for row in DELIVERIES}
OUTCOMES_BY_DELIVERY_EVENT = defaultdict(list)
for _row in OUTCOMES:
    if _row.get("stage") == "outcome":
        OUTCOMES_BY_DELIVERY_EVENT[(_row["delivery_id"], _row["event"])].append(_row)
SECONDARY_BY_DELIVERY_METRIC = defaultdict(list)
for _row in SECONDARY:
    SECONDARY_BY_DELIVERY_METRIC[(_row["delivery_id"], _row["metric"])].append(_row)


def report_quality(row):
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


def accepts_pending_snapshot(request):
    text = request["question"].lower()
    return (
        "latest published snapshot even if reconciliation is pending" in text
        or "latest published audit snapshot even if reconciliation is pending" in text
    )


def select_report(rows, request, value_key):
    cutoff = day(request["as_of"])
    published = [row for row in rows if day(row.get("reported_on")) <= cutoff]
    if not published:
        return {
            "value": None,
            "status": "pending" if rows else "unavailable",
            "row": None,
            "refs": [],
        }

    if accepts_pending_snapshot(request):
        selected = max(published, key=lambda row: (day(row.get("reported_on")), report_quality(row)))
    else:
        selected = max(published, key=lambda row: (report_quality(row), day(row.get("reported_on"))))

    settled = not selected.get("settles_on") or day(selected["settles_on"]) <= cutoff
    value = number(selected.get(value_key))
    if not settled:
        status = "pending"
    elif value is None:
        status = "unavailable"
    else:
        status = "confirmed"
    return {
        "value": value,
        "status": status,
        "row": selected,
        "refs": [selected["report_id"]],
    }


def aggregate_outcomes(deliveries, request):
    parts = []
    for delivery in deliveries:
        rows = OUTCOMES_BY_DELIVERY_EVENT.get(
            (delivery["delivery_id"], request["success_event"]), []
        )
        parts.append(select_report(rows, request, "count"))

    values = [part["value"] for part in parts if part["value"] is not None]
    refs = [ref for part in parts for ref in part["refs"]]
    states = [part["status"] for part in parts]
    if not parts or all(state == "unavailable" for state in states):
        status = "unavailable"
    elif all(state == "confirmed" for state in states):
        status = "confirmed"
    elif any(state == "confirmed" for state in states):
        status = "partial_window"
    elif any(state == "pending" for state in states):
        status = "pending"
    else:
        status = "unavailable"
    return {
        "value": int(sum(values)) if values else None,
        "status": status,
        "refs": refs,
        "parts": parts,
    }


def aggregate_secondary(deliveries, request):
    parts = []
    for delivery in deliveries:
        rows = SECONDARY_BY_DELIVERY_METRIC.get(
            (delivery["delivery_id"], request["secondary_metric"]), []
        )
        part = select_report(rows, request, "numerator")
        if part["row"] is not None:
            part["denominator"] = number(part["row"].get("denominator"))
        else:
            part["denominator"] = None
        parts.append(part)

    usable = [
        part for part in parts
        if part["value"] is not None and part["denominator"] is not None
    ]
    numerator = sum(part["value"] for part in usable) if usable else None
    denominator = sum(part["denominator"] for part in usable) if usable else None
    metric_value = (
        round(numerator * 100.0 / denominator, 4)
        if numerator is not None and denominator
        else None
    )
    states = [part["status"] for part in parts]
    if not parts or not usable:
        status = "pending" if "pending" in states else "unavailable"
    elif all(state == "confirmed" for state in states):
        status = "confirmed"
    elif any(state == "confirmed" for state in states):
        status = "partial_window"
    elif any(state == "pending" for state in states):
        status = "pending"
    else:
        status = "unavailable"
    return {
        "value": metric_value,
        "numerator": numerator,
        "denominator": denominator,
        "status": status,
        "refs": [ref for part in parts for ref in part["refs"]],
        "parts": parts,
    }


def compare(value, operator, limit):
    if value is None or limit is None:
        return None
    if operator == "<":
        return value < limit
    if operator == "<=":
        return value <= limit
    if operator == ">":
        return value > limit
    if operator == ">=":
        return value >= limit
    if operator in ("=", "=="):
        return value == limit
    return None


def applicable_limits(scope_id, ad_id, request):
    cutoff = day(request["as_of"])
    rows = [
        row for row in LIMITS_BY_SCOPE_AD.get((scope_id, ad_id), [])
        if day(row.get("effective_on")) <= cutoff
        and day(row.get("reported_on")) <= cutoff
        and "not approved for the current booking" not in str(row.get("reason") or "").lower()
    ]
    return sorted(rows, key=lambda row: (day(row["effective_on"]), day(row["reported_on"])))


def latest_limit(scope_id, ad_id, request):
    rows = applicable_limits(scope_id, ad_id, request)
    return rows[-1] if rows else None


def parse_signed_term(text, ad_id):
    patterns = [
        r"\$([0-9][0-9,]*(?:\.[0-9]+)?)[^$\n]{0,100}\b" + re.escape(ad_id) + r"\b",
        r"\b" + re.escape(ad_id) + r"\b[^$\n]{0,100}\$([0-9][0-9,]*(?:\.[0-9]+)?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            return float(match.group(1).replace(",", ""))
    return None


def unit_contribution(candidate, request):
    question = request["question"]
    term = parse_signed_term(question, candidate["ad_id"])
    if term is not None:
        effective = re.search(
            r"(?:effective|published)(?:\s+and\s+effective)?\s+on\s+(\d{4}-\d{2}-\d{2})",
            question,
            re.I,
        )
        if effective and effective.group(1) > day(request["as_of"]):
            return None
        return term

    finance_rows = [
        row for row in applicable_limits(candidate["scope_id"], candidate["ad_id"], request)
        if "signed account finance terms" in str(row.get("reason") or "").lower()
    ]
    if finance_rows:
        reason = finance_rows[-1]["reason"]
        match = re.search(r"contribution(?:\s+is)?\s+\$([0-9][0-9,]*(?:\.[0-9]+)?)", reason, re.I)
        if match:
            return float(match.group(1).replace(",", ""))

    value = number(request.get("outcome_value_usd"))
    if value is not None:
        return value

    match = re.search(
        r"(?:signed\s+)?contribution(?:\s+is)?\s+\$([0-9][0-9,]*(?:\.[0-9]+)?)\s+per\s+(?:qualifying\s+)?(?:unit|order|outcome)",
        question,
        re.I,
    )
    return float(match.group(1).replace(",", "")) if match else None


def incentive_cost(request):
    value = number(request.get("incentive_cost_usd"))
    return value if value is not None else 0.0


def minimum_outcomes(request):
    match = re.search(r"require at least\s+(\d+)\s+confirmed outcomes?", request["question"], re.I)
    return int(match.group(1)) if match else None


def shared_caps(request):
    text = request["question"]
    match = re.search(
        r"shared cap covers\s+((?:ad_\d+(?:\s*(?:,|and)\s*)?)+)\s+together\."
        r"[\s\S]{0,180}?shared cap[\s\S]{0,80}?\$([0-9][0-9,]*(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if not match:
        return []
    effective = re.search(r"effective on\s+(\d{4}-\d{2}-\d{2})", text, re.I)
    if effective and effective.group(1) > day(request["as_of"]):
        return []
    return [{
        "ad_ids": set(re.findall(r"ad_\d+", match.group(1), re.I)),
        "cap": float(match.group(2).replace(",", "")),
        "source_id": "request:" + request["case_id"],
    }]


def creative_requirement(request):
    match = re.search(
        r"placement approval requires the shipped creative to use\s+(.+?)(?:\.|$)",
        request["question"],
        re.I,
    )
    if not match:
        return []
    phrase = match.group(1).strip().rstrip(".")
    return [part.strip() for part in re.split(r"\s+or\s+", phrase, flags=re.I) if part.strip()]


def normalized_words(value):
    return set(re.findall(r"[a-z0-9]+", str(value or "").lower()))


def matches_creative_requirement(ad, requirement):
    if not requirement:
        return True
    creative_text = " ".join(
        [ad.get("ad_copy") or "", ad.get("cta") or "", ad.get("media_path") or ""]
    )
    creative_words = normalized_words(creative_text)
    for alternative in requirement:
        words = normalized_words(alternative) - {
            "the", "a", "an", "to", "use", "creative", "copy", "shipped",
        }
        if words and len(words & creative_words) / len(words) >= 0.6:
            return True
    return False


def requested_regions(request, scopes):
    text = request["question"].lower()
    found = set()
    for scope in scopes:
        region = scope.get("region")
        if not region:
            continue
        if region.lower() in text:
            found.add(region)
            continue
        words = [
            word for word in re.findall(r"[a-z0-9]+", region.lower())
            if word not in {"greater", "designated", "city", "metro", "area", "region"}
        ]
        phrase = " ".join(words)
        if (len(words) >= 2 or (len(words) == 1 and len(words[0]) > 2)) and re.search(
            r"\b" + re.escape(phrase) + r"\b",
            re.sub(r"[^a-z0-9]+", " ", text),
        ):
            found.add(region)
    return found


def get_scope_cap(scope):
    cap = number(scope.get("max_spend_usd"))
    return max(0.0, cap or 0.0)


def build_candidate(scope, ad, deliveries, request):
    deliveries = [row for row in deliveries if day(row["delivery_date"]) <= day(request["as_of"])]
    if not deliveries:
        return None
    spend = sum(number(row.get("spend_usd")) or 0.0 for row in deliveries)
    outcomes = aggregate_outcomes(deliveries, request)
    safety = aggregate_secondary(deliveries, request)
    outcome_count = outcomes["value"]
    limit_rows = applicable_limits(scope["scope_id"], ad["ad_id"], request)
    limit_row = limit_rows[-1] if limit_rows else None
    scope_cap = get_scope_cap(scope)
    caps = [scope_cap]
    if limit_row:
        configured = number(limit_row.get("max_spend_usd"))
        if configured is not None:
            caps.append(max(0.0, configured))
        remaining_units = number(limit_row.get("remaining_capacity"))
        if remaining_units is not None and outcome_count and spend > 0:
            caps.append(max(0.0, remaining_units * spend / outcome_count))
    capacity = min(caps)
    cpo = spend / outcome_count if outcome_count and spend > 0 else None
    unit_value = unit_contribution(
        {"ad_id": ad["ad_id"], "scope_id": scope["scope_id"]}, request
    )
    incentive = incentive_cost(request)
    net_value = (
        outcome_count * (unit_value - incentive) - spend
        if outcome_count is not None and unit_value is not None
        else None
    )
    return {
        "ad_id": ad["ad_id"],
        "scope_id": scope["scope_id"],
        "scope": scope,
        "ad": ad,
        "deliveries": deliveries,
        "delivery_ids": [row["delivery_id"] for row in deliveries],
        "spend": spend,
        "outcomes": outcomes,
        "outcome_count": outcome_count,
        "secondary": safety,
        "cpo": cpo,
        "unit_value": unit_value,
        "incentive": incentive,
        "net_value": net_value,
        "capacity": capacity,
        "scope_cap": scope_cap,
        "limit_row": limit_row,
        "limit_rows": limit_rows,
        "references": [],
    }


def candidate_metric(candidate, request, full_booking=False):
    objective = request["objective"]
    count = candidate["outcome_count"]
    spend = candidate["spend"]
    primary_status = candidate["outcomes"]["status"]
    secondary = candidate["secondary"]
    limit = number(request.get("secondary_limit_pct"))
    operator = request.get("secondary_operator") or "<="
    meets = compare(secondary["value"], operator, limit)

    primary_value = None
    primary_unit = "confirmed outcomes"
    if objective == "cost_per_outcome":
        primary_value = candidate["cpo"]
        primary_unit = "USD per qualifying outcome"
    elif objective == "max_confirmed_outcomes":
        primary_value = count
    elif objective == "net_value":
        primary_value = candidate["net_value"]
        primary_unit = "USD net contribution"

    status = primary_status
    extra = {}
    if full_booking:
        price = candidate.get("booking_price")
        if count is not None and spend > 0 and price is not None:
            projected = int(math.floor(price * count / spend))
            contribution = candidate["unit_value"]
            if contribution is not None:
                primary_value = projected * (contribution - candidate["incentive"]) - price
                primary_unit = "USD projected net contribution"
                status = "projected"
                extra["projected_outcomes_at_reservation"] = projected
                extra["reservation_price_usd"] = round(price, 2)

    metric = {
        "ad_variant_id": candidate["ad_id"],
        "scope": {"scope_id": candidate["scope_id"]},
        "spend_usd": round(spend, 2),
        "qualifying_outcomes": count,
        "primary": {
            "name": objective,
            "value": round(primary_value, 4) if primary_value is not None else None,
            "unit": primary_unit,
            "status": status,
        },
        "secondary": {
            "name": request["secondary_metric"],
            "value": secondary["value"],
            "unit": "percent",
            "status": secondary["status"],
            "operator": operator,
            "limit": limit,
            "meets_limit": meets,
            "numerator": secondary["numerator"],
            "denominator": secondary["denominator"],
        },
        "historical_cost_per_outcome_usd": round(candidate["cpo"], 4) if candidate["cpo"] is not None else None,
    }
    if candidate["unit_value"] is not None:
        metric["signed_contribution_per_outcome_usd"] = candidate["unit_value"]
    if candidate["net_value"] is not None:
        metric["historical_net_contribution_usd"] = round(candidate["net_value"], 2)
        metric["net_contribution_per_ad_dollar"] = round(candidate["net_value"] / spend, 4) if spend else None
    metric.update(extra)
    return metric


def candidate_is_fundable(candidate, request, allow_pending_safety=False):
    if candidate["capacity"] <= 0 or candidate["spend"] <= 0:
        return False
    if candidate["outcomes"]["status"] != "confirmed" or not candidate["outcome_count"]:
        return False
    secondary = candidate["secondary"]
    if secondary["value"] is None:
        return False
    if secondary["status"] != "confirmed" and not (
        allow_pending_safety and accepts_pending_snapshot(request)
    ):
        return False
    limit = number(request.get("secondary_limit_pct"))
    operator = request.get("secondary_operator") or "<="
    meets = compare(secondary["value"], operator, limit)
    if limit is not None and meets is not True:
        return False
    minimum = minimum_outcomes(request)
    if minimum is not None and candidate["outcome_count"] < minimum:
        return False
    if request["objective"] == "net_value":
        if candidate["net_value"] is None or candidate["net_value"] <= 0:
            return False
    return True


def rank_key(candidate, request, full_booking=False):
    objective = request["objective"]
    if full_booking:
        value = candidate.get("projected_net_value")
        return (-(value if value is not None else -1e18), candidate["ad_id"], candidate["scope_id"])
    if objective == "cost_per_outcome":
        count = candidate["outcome_count"] or 0
        score = count / candidate["spend"] if candidate["spend"] else 0
        return (-score, candidate["ad_id"], candidate["scope_id"])
    if objective == "max_confirmed_outcomes":
        count = candidate["outcome_count"] or 0
        score = count / candidate["spend"] if candidate["spend"] else 0
        return (-score, candidate["ad_id"], candidate["scope_id"])
    score = (
        candidate["net_value"] / candidate["spend"]
        if candidate["spend"] and candidate["net_value"] is not None
        else -1e18
    )
    return (-score, candidate["ad_id"], candidate["scope_id"])


def source(refs, source_id, detail):
    if source_id:
        item = {"source_id": str(source_id), "detail": detail}
        if item not in refs:
            refs.append(item)


def add_candidate_evidence(candidate, request, refs):
    source(refs, candidate["scope_id"], "Eligible delivery scope and its market, audience, and spend cap.")
    for delivery in candidate["deliveries"]:
        source(
            refs,
            delivery["delivery_id"],
            "{} historical delivery in {}; spend ${:.2f}.".format(
                candidate["ad_id"], candidate["scope"].get("region") or "the recorded market",
                number(delivery.get("spend_usd")) or 0.0,
            ),
        )
    for report_id in candidate["outcomes"]["refs"]:
        source(refs, report_id, "Best qualifying-outcome snapshot available by the as_of cutoff.")
    for report_id in candidate["secondary"]["refs"]:
        source(refs, report_id, "Selected secondary-metric audit snapshot and its numerator/denominator.")
    for row in candidate["limit_rows"]:
        source(refs, row["limit_id"], "Applicable ad spend/capacity terms effective and reported by the cutoff.")


def format_time(milliseconds):
    seconds = int(milliseconds // 1000)
    return "{:02d}:{:02d}".format(seconds // 60, seconds % 60)


def best_video_segment(candidate, request):
    segments = []
    cutoff = day(request["as_of"])
    for delivery in candidate["deliveries"]:
        for segment in SEGMENTS_BY_DELIVERY.get(delivery["delivery_id"], []):
            if day(segment.get("reported_on")) > cutoff:
                continue
            starts = number(segment.get("playbacks_at_start"))
            clicks = number(segment.get("cta_clicks"))
            if starts and clicks is not None:
                segments.append((clicks / starts, segment, delivery))
    return max(segments, key=lambda item: (item[0], item[1]["segment_report_id"])) if segments else None


def wants_creative_or_test(request):
    text = request["question"].lower()
    cues = (
        "test next", "test the second variant", "propose a test", "recommend a test",
        "design a comparison", "recommend a text-only a/b test", "what to test",
        "creative edit", "what exactly should we keep visible", "would putting",
        "test whether", "test that ", "test the opening", "test the prompt",
        "what should we test", "what would change",
    )
    return any(cue in text for cue in cues)


def creative_recommendations(request, allocations, candidates, refs):
    if not allocations or not wants_creative_or_test(request):
        return []
    selected = next(
        candidate for candidate in candidates
        if candidate["ad_id"] == allocations[0]["ad_variant_id"]
        and candidate["scope_id"] == allocations[0]["scope"]["scope_id"]
    )
    ad = selected["ad"]
    text = request["question"].lower()
    segment = best_video_segment(selected, request)
    copy = (ad.get("ad_copy") or "").strip()
    cta = (ad.get("cta") or "").strip()
    if "what exactly should we keep visible" in text:
        change = "Keep the approved copy and CTA together: {!r}{}".format(
            copy, (" with CTA {!r}".format(cta)) if cta else ""
        )
        element = "copy and CTA"
        reference = copy
    elif segment:
        rate, row, _ = segment
        start = format_time(row["segment_start_ms"])
        end = format_time(row["segment_end_ms"])
        change = (
            "Test moving the observed {:s}–{:s} video segment to the opening; "
            "it produced {:.2f}% CTA clicks per playback start ({} clicks / {} starts). "
            "Keep the offer, audience, placement, and CTA fixed.".format(
                start, end, rate * 100,
                int(row["cta_clicks"]), int(row["playbacks_at_start"]),
            )
        )
        element = "video opening"
        reference = "{}–{}".format(start, end)
        source(refs, row["segment_report_id"], "Observed video-segment CTA engagement used to select the test window.")
    else:
        element = "copy"
        reference = copy or (ad.get("media_path") or "No text or media path recorded.")
        change = (
            "A/B test the requested creative change against the current copy; "
            "keep audience, placement, offer, and CTA fixed."
        )
    source(refs, ad["ad_id"], "Current campaign creative copy and CTA used as the control.")
    if ad.get("media_path"):
        source(refs, ad["media_path"], "Campaign creative asset associated with the selected ad.")
    return [{
        "ad_variant_id": ad["ad_id"],
        "element": element,
        "proposed_change": change,
        "reference": reference,
        "source_id": ad["ad_id"],
    }]


def extract_changed_element(rows):
    values = []
    for row in rows:
        text = str(row.get("changed_element") or "").strip()
        match = re.search(r"\b(changed|varied)\s+([^.]+)", text, re.I)
        if match:
            value = (match.group(1) + " " + match.group(2)).strip().rstrip(".")
        else:
            value = text.split(".")[0].strip()
        if value and value not in values:
            values.append(value)
    return values


def extract_held_fixed(rows):
    for row in rows:
        text = str(row.get("held_fixed") or "")
        match = re.search(r"\b(?:shared|held fixed|kept fixed)\s+(.+?)\.", text, re.I)
        if match:
            content = re.sub(r"\s+and\s+", ", ", match.group(1))
            values = [part.strip().rstrip(".") for part in content.split(",") if part.strip()]
            if values:
                return values
    return []


def describe_arm(arm_id, arm_rows, request, refs):
    deliveries = []
    for row in arm_rows:
        delivery = DELIVERY_BY_ID.get(row["delivery_id"])
        if delivery and day(delivery["delivery_date"]) <= day(request["as_of"]):
            ad = AD_BY_ID.get(delivery["ad_id"])
            if ad and ad["campaign_id"] == request["campaign_id"]:
                deliveries.append(delivery)
    if not deliveries:
        return None
    spend = sum(number(row.get("spend_usd")) or 0.0 for row in deliveries)
    primary = aggregate_outcomes(deliveries, request)
    secondary = aggregate_secondary(deliveries, request)
    count = primary["value"]
    cpo = spend / count if count and spend > 0 else None
    net_value = None
    if count is not None and request["objective"] == "net_value":
        terms = []
        for delivery in deliveries:
            ad = AD_BY_ID[delivery["ad_id"]]
            terms.append(unit_contribution(
                {"ad_id": ad["ad_id"], "scope_id": delivery["scope_id"]}, request
            ))
        if terms and all(value is not None for value in terms) and len(set(terms)) == 1:
            net_value = count * (terms[0] - incentive_cost(request)) - spend
    primary_value = cpo if request["objective"] == "cost_per_outcome" else count
    primary_unit = "USD per outcome" if request["objective"] == "cost_per_outcome" else "confirmed outcomes"
    if request["objective"] == "net_value":
        primary_value = net_value
        primary_unit = "USD net contribution"
    for part in primary["parts"]:
        for ref in part["refs"]:
            source(refs, ref, "Qualifying-outcome report for comparison arm {}.".format(arm_id))
    for part in secondary["parts"]:
        for ref in part["refs"]:
            source(refs, ref, "Secondary-metric report for comparison arm {}.".format(arm_id))
    return {
        "arm_id": arm_id,
        "delivery_ids": [row["delivery_id"] for row in deliveries],
        "spend_usd": round(spend, 2),
        "confirmed_outcomes": count,
        "primary_status": primary["status"],
        "primary_value": round(primary_value, 4) if primary_value is not None else None,
        "primary_unit": primary_unit,
        "net_contribution_per_ad_dollar": round(net_value / spend, 4) if net_value is not None and spend else None,
        "net_contribution_usd": round(net_value, 2) if net_value is not None else None,
        "cost_per_outcome_usd": round(cpo, 4) if cpo is not None else None,
        "secondary_value_pct": secondary["value"],
        "secondary_numerator": secondary["numerator"],
        "secondary_denominator": secondary["denominator"],
        "secondary_status": secondary["status"],
        "secondary_meets_limit": compare(
            secondary["value"],
            request.get("secondary_operator") or "<=",
            number(request.get("secondary_limit_pct")),
        ),
    }


def completed_comparisons(request, relevant_delivery_ids, refs):
    comparison_ids = sorted({
        row["comparison_id"]
        for delivery_id in relevant_delivery_ids
        for row in TESTS_BY_DELIVERY.get(delivery_id, [])
        if day(row.get("reported_on")) <= day(request["as_of"])
    })
    result = []
    for comparison_id in comparison_ids:
        rows = [
            row for row in TESTS_BY_ID[comparison_id]
            if day(row.get("reported_on")) <= day(request["as_of"])
        ]
        if len({row["arm_id"] for row in rows}) < 2:
            continue
        arm_ids = sorted({row["arm_id"] for row in rows})
        arm_results = []
        for arm_id in arm_ids:
            arm_rows = [row for row in rows if row["arm_id"] == arm_id]
            arm = describe_arm(arm_id, arm_rows, request, refs)
            if arm:
                arm_results.append(arm)
        if len(arm_results) < 2:
            continue
        changed = extract_changed_element(rows)
        held_fixed = extract_held_fixed(rows)
        pieces = []
        for arm in arm_results:
            summary = "arm {}: ${:.2f} spend".format(arm["arm_id"], arm["spend_usd"])
            if arm["confirmed_outcomes"] is not None:
                summary += ", {} confirmed outcomes".format(arm["confirmed_outcomes"])
                if arm["cost_per_outcome_usd"] is not None:
                    summary += ", ${:.2f} per outcome".format(arm["cost_per_outcome_usd"])
            else:
                summary += ", outcome evidence {}".format(arm["primary_status"])
            if arm["secondary_value_pct"] is not None:
                state = "passes" if arm["secondary_meets_limit"] else "fails"
                summary += ", secondary {:.2f}% ({} {} {}%)".format(
                    arm["secondary_value_pct"], state,
                    request.get("secondary_operator") or "<=",
                    request.get("secondary_limit_pct"),
                )
                if arm["secondary_numerator"] is not None and arm["secondary_denominator"]:
                    summary += " from {}/{}".format(
                        int(arm["secondary_numerator"]), int(arm["secondary_denominator"])
                    )
            else:
                summary += ", secondary evidence {}".format(arm["secondary_status"])
            pieces.append(summary)
        safety_passers = [
            arm for arm in arm_results
            if arm["secondary_meets_limit"] is True and arm["primary_status"] == "confirmed"
        ]
        if request["objective"] == "cost_per_outcome":
            safety_passers = [arm for arm in safety_passers if arm["cost_per_outcome_usd"] is not None]
            winner = min(safety_passers, key=lambda arm: arm["cost_per_outcome_usd"]) if safety_passers else None
        elif request["objective"] == "max_confirmed_outcomes":
            winner = max(safety_passers, key=lambda arm: arm["confirmed_outcomes"] or 0) if safety_passers else None
        else:
            safety_passers = [arm for arm in safety_passers if arm["net_contribution_per_ad_dollar"] is not None]
            winner = max(safety_passers, key=lambda arm: arm["net_contribution_per_ad_dollar"]) if safety_passers else None
        finding = ". ".join(pieces)
        if winner:
            finding += ". Among arms passing the secondary limit, {} best supports {}.".format(
                winner["arm_id"], request["objective"]
            )
        else:
            finding += ". No arm has both settled primary evidence and a passing secondary result."
        source(refs, comparison_id, "Completed comparison design and the arms assigned to it.")
        for row in rows:
            source(refs, row["arm_id"], "Arm assignment and recorded changed/held-fixed design.")
        result.append({
            "status": "analyzed",
            "comparison_id": comparison_id,
            "arms": [arm["arm_id"] for arm in arm_results],
            "arm_results": arm_results,
            "varied": changed,
            "held_fixed": held_fixed,
            "finding": finding + " The comparison is descriptive; interpret both metrics together.",
        })
    return result


def calendar_date(value, request):
    match = re.search(
        r"\b([A-Z][a-z]+)\s+(\d{1,2})(?:,?\s+(\d{4}))?\b",
        str(value or ""),
    )
    if not match:
        return None
    try:
        cutoff = Date.fromisoformat(day(request["as_of"]))
        parsed = DateTime.strptime(
            "{} {}".format(match.group(1), match.group(2)), "%B %d"
        ).date().replace(year=int(match.group(3) or cutoff.year))
    except ValueError:
        return None
    if not match.group(3) and parsed < cutoff:
        parsed = parsed.replace(year=parsed.year + 1)
    return parsed


def small_number(value):
    words = {
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
    }
    return int(value) if value.isdigit() else words.get(value.lower())


def signed_test_quote(request, candidates):
    question = request["question"].lower()
    regions = [
        candidate["scope"].get("region", "")
        for candidate in candidates
        if candidate["scope"].get("region", "").lower() in question
    ]
    for candidate in candidates:
        region = candidate["scope"].get("region", "")
        if not region or region not in regions:
            continue
        for row in candidate["limit_rows"]:
            reason = str(row.get("reason") or "")
            lowered = reason.lower()
            if "signed" in lowered and re.search(r"\$\s*\d", reason) and "arm" in lowered:
                return row
    return None


def quote_date(value, request):
    match = re.search(
        r"(?:test slot is|start)\s+([A-Z][a-z]+\s+\d{1,2}(?:,?\s+\d{4})?)",
        str(value or ""),
        re.I,
    )
    if not match:
        return None
    return calendar_date(match.group(1), request)


def test_cost(request, candidates, refs):
    text = request["question"]
    quote = signed_test_quote(request, candidates)
    quote_text = str(quote.get("reason") or "") if quote else ""
    match = re.search(
        r"requires?\s+at\s+least\s+\$([0-9][0-9,]*(?:\.[0-9]+)?)\s+of\s+media\s+per\s+arm",
        text,
        re.I,
    )
    if match:
        per_arm = float(match.group(1).replace(",", ""))
    else:
        match = re.search(
            r"(?:media floor is|media is)\s+\$([0-9][0-9,]*(?:\.[0-9]+)?)"
            r"\s+(?:for each arm|per arm)",
            quote_text,
            re.I,
        )
        if not match:
            return None
        per_arm = float(match.group(1).replace(",", ""))
    fee_match = re.search(
        r"(?:plus\s+a\s+one[- ]time\s+)?one[- ]time\s+\$([0-9][0-9,]*(?:\.[0-9]+)?)\s+setup\s+fee",
        text,
        re.I,
    )
    if not fee_match:
        fee_match = re.search(
            r"\$([0-9][0-9,]*(?:\.[0-9]+)?)\s+setup\s+fee", text, re.I
        )
    if not fee_match and quote_text:
        fee_match = re.search(
            r"(?:setup|readout setup)\s+is\s+\$([0-9][0-9,]*(?:\.[0-9]+)?)\s+once",
            quote_text,
            re.I,
        )
    fee = float(fee_match.group(1).replace(",", "")) if fee_match else 0.0
    terms = {
        "media_per_arm": per_arm,
        "one_time_fee": fee,
        "quote": quote,
    }
    if quote:
        source(refs, quote["limit_id"], "Signed test-slot price and feasibility terms.")
    return terms


def proposed_comparison(request, allocations, candidates, budget_left, refs):
    if not wants_creative_or_test(request):
        return None
    chosen = None
    if allocations:
        chosen = next(
            (
                candidate for candidate in candidates
                if candidate["ad_id"] == allocations[0]["ad_variant_id"]
                and candidate["scope_id"] == allocations[0]["scope"]["scope_id"]
            ),
            None,
        )
    text = request["question"]
    varied = "the requested creative change"
    patterns = [
        r"test that\s+(.+?)(?:\.| using the mature evidence|$)",
        r"tests whether\s+(.+?)(?:\.| using the mature evidence|$)",
        r"comparison that tests whether\s+(.+?)(?:\.| using the mature evidence|$)",
        r"a/b test for\s+(.+?)(?:\.| use the mature evidence|$)",
        r"propose a test that\s+(.+?)(?:\.| use the mature evidence|$)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            varied = match.group(1).strip().rstrip(".")
            break
    if "text-only a/b test" in text.lower():
        varied = "text-only workspace prompt versus the current format"

    arms = ["current approved creative", "requested creative variant"]
    held_fixed = ["eligible audience", "placement", "offer", "CTA", "measurement window"]
    decision_rule = (
        "Adopt the variant only if it improves {} and the {} {} {}% limit is satisfied "
        "on settled evidence.".format(
            request["objective"],
            request["secondary_metric"],
            request.get("secondary_operator") or "<=",
            request.get("secondary_limit_pct"),
        )
    )
    proposal = {
        "status": "proposed",
        "comparison_id": None,
        "arms": arms,
        "varied": [varied],
        "held_fixed": held_fixed,
        "decision_rule": decision_rule,
    }

    terms = test_cost(request, candidates, refs)
    if terms:
        per_arm = terms["media_per_arm"]
        fee = terms["one_time_fee"]
        estimate = 2 * per_arm + fee
        proposal.update({
            "estimated_cost_usd": round(estimate, 2),
            "available_for_test_usd": round(budget_left, 2),
            "fits_budget": budget_left + 0.001 >= estimate,
            "sample_size_or_arm_spend": round(per_arm, 2),
            "one_time_fees_usd": round(fee, 2),
        })
        if terms["quote"]:
            quote = terms["quote"]
            reason = str(quote.get("reason") or "")
            required_match = re.search(
                r"each arm must book\s+(\d+)|takes\s+(\d+)\s+unique eligible people per arm",
                reason,
                re.I,
            )
            available_match = re.search(
                r"(\d+)\s+(?:available|approved unique users available) per arm",
                reason,
                re.I,
            )
            daily_match = re.search(
                r"(\d+)\s+assigned per arm per day|assign\s+(\d+)\s+per arm each day",
                reason,
                re.I,
            )
            review_match = re.search(
                r"allow\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
                r"\s+days? after delivery",
                reason,
                re.I,
            )
            start_date = quote_date(reason, request)
            deadline_match = re.search(
                r"\bby\s+([A-Z][a-z]+\s+\d{1,2}(?:,?\s+\d{4})?)",
                text,
            )
            deadline = (
                calendar_date(deadline_match.group(1), request)
                if deadline_match else None
            )
            required = next(
                (int(value) for value in required_match.groups() if value),
                None,
            ) if required_match else None
            available = int(available_match.group(1)) if available_match else None
            daily = next(
                (int(value) for value in daily_match.groups() if value),
                None,
            ) if daily_match else None
            review_days = small_number(review_match.group(1)) if review_match else None
            if required is not None:
                proposal["sample_size_per_arm"] = required
            if available is not None:
                proposal["available_recipients_per_arm"] = available
            if daily is not None:
                proposal["recipients_per_arm_per_day"] = daily
            if required is not None and available is not None:
                proposal["fits_sample_capacity"] = available >= required
            if start_date and required and daily and review_days is not None:
                delivery_days = int(math.ceil(required / daily))
                result_date = Date.fromordinal(
                    start_date.toordinal() + delivery_days + review_days
                )
                proposal["test_start_date"] = start_date.isoformat()
                proposal["estimated_delivery_days"] = delivery_days
                proposal["reporting_review_days"] = review_days
                proposal["estimated_result_date"] = result_date.isoformat()
                if deadline:
                    proposal["result_deadline"] = deadline.isoformat()
                    proposal["fits_deadline"] = (
                        result_date <= deadline
                        and proposal.get("fits_sample_capacity", True)
                    )
            if proposal.get("fits_deadline") is None and deadline:
                proposal["result_deadline"] = deadline.isoformat()
                proposal["fits_deadline"] = None
            proposal["pricing_source_id"] = quote["limit_id"]
    deadline_mentioned = bool(re.search(
        r"(?:result|review|test)\s+(?:by|before)\s+|before the next flight|before the next launch",
        text,
        re.I,
    ))
    duration = re.search(r"(\d+)\s+days?\s+(?:of\s+)?(?:delivery|reporting|settlement)", text, re.I)
    if deadline_mentioned and duration:
        days = int(duration.group(1))
        try:
            due = Date.fromisoformat(day(request["as_of"]))
            deadline = Date.fromisoformat(day(request.get("decision_deadline")))
            fits = (due.toordinal() + days) <= deadline.toordinal()
        except ValueError:
            fits = None
        proposal["estimated_timing_days"] = days
        proposal["result_deadline"] = request.get("decision_deadline")
        proposal["fits_deadline"] = fits
    elif deadline_mentioned and request.get("decision_deadline"):
        proposal["result_deadline"] = request["decision_deadline"]
        proposal["fits_deadline"] = None
        proposal["timing_note"] = "The request gives a result deadline but no delivery/reporting duration to verify feasibility."

    if chosen:
        ad = chosen["ad"]
        if varied == "the requested creative change" and "test next" in text.lower():
            segment = best_video_segment(chosen, request)
            if segment:
                row = segment[1]
                varied = "opening with video segment {}–{}".format(
                    format_time(row["segment_start_ms"]),
                    format_time(row["segment_end_ms"]),
                )
            elif ad.get("ad_copy"):
                varied = "lead with the qualifying benefit in the current copy, then test against the current opening"
        source(refs, ad["ad_id"], "Current ad used as the control for the proposed comparison.")
        if ad.get("media_path"):
            source(refs, ad["media_path"], "Creative asset associated with the current control.")
    return proposal


def reference_benchmarks(request, refs):
    ids = set(re.findall(r"\bdelivery_\d+\b", request["question"]))
    result = []
    for delivery_id in sorted(ids):
        delivery = DELIVERY_BY_ID.get(delivery_id)
        if not delivery or day(delivery["delivery_date"]) > day(request["as_of"]):
            continue
        ad = AD_BY_ID.get(delivery["ad_id"])
        if not ad:
            continue
        primary = select_report(
            OUTCOMES_BY_DELIVERY_EVENT.get((delivery_id, request["success_event"]), []),
            request,
            "count",
        )
        count = primary["value"]
        spend = number(delivery.get("spend_usd")) or 0.0
        cpo = spend / count if count and spend else None
        scope = SCOPE_BY_ID.get(delivery["scope_id"], {})
        same_campaign = ad["campaign_id"] == request["campaign_id"]
        comparable = same_campaign and primary["status"] == "confirmed" and cpo is not None
        detail = (
            "Requested historical reference: campaign {}, {}, spend ${:.2f}, qualifying outcomes {}; "
            "{} for direct comparison with this case.".format(
                ad["campaign_id"], delivery_id, spend, count,
                "usable" if comparable else "not comparable (campaign/outcome evidence differs or is unsettled)",
            )
        )
        source(refs, delivery_id, detail)
        if primary["row"]:
            source(refs, primary["row"]["report_id"], "Outcome evidence for the requested reference delivery.")
        result.append({
            "delivery_id": delivery_id,
            "campaign_id": ad["campaign_id"],
            "region": scope.get("region"),
            "confirmed_outcomes": count,
            "spend_usd": round(spend, 2),
            "cost_per_outcome_usd": round(cpo, 4) if cpo is not None else None,
            "comparable": comparable,
        })
    return result


def build_case(request, brief_map):
    case_id = request["case_id"]
    campaign_id = request["campaign_id"]
    cutoff = day(request["as_of"])
    budget = number(request.get("budget_usd")) or 0.0
    question = request["question"]
    all_case_scopes = SCOPES_BY_CASE.get(case_id, [])
    scope_rows = [
        row for row in all_case_scopes
        if row.get("eligible") == 1
    ]
    regions = requested_regions(request, scope_rows)
    if regions:
        scope_rows = [row for row in scope_rows if row["region"] in regions]
    required_creative = creative_requirement(request)
    candidates = []
    grouped = defaultdict(list)
    for scope in scope_rows:
        for delivery in DELIVERIES_BY_SCOPE.get(scope["scope_id"], []):
            if day(delivery["delivery_date"]) > cutoff:
                continue
            ad = AD_BY_ID.get(delivery["ad_id"])
            if not ad or ad["campaign_id"] != campaign_id or ad.get("ad_source") != "campaign":
                continue
            if not matches_creative_requirement(ad, required_creative):
                continue
            grouped[(scope["scope_id"], ad["ad_id"])].append(delivery)

    for (scope_id, ad_id), deliveries in grouped.items():
        candidate = build_candidate(SCOPE_BY_ID[scope_id], AD_BY_ID[ad_id], deliveries, request)
        if candidate:
            candidates.append(candidate)

    full_booking = "reservations are full-budget alternatives" in question.lower()
    allow_pending = accepts_pending_snapshot(request)
    for candidate in candidates:
        candidate["booking_price"] = None
        if full_booking:
            limit_value = number(candidate["limit_row"].get("max_spend_usd")) if candidate["limit_row"] else None
            candidate["booking_price"] = min(
                limit_value if limit_value is not None else candidate["scope_cap"],
                candidate["scope_cap"],
                budget,
            )
            count = candidate["outcome_count"]
            if count is not None and candidate["spend"] > 0 and candidate["booking_price"] is not None:
                projected = int(math.floor(candidate["booking_price"] * count / candidate["spend"]))
                unit = candidate["unit_value"]
                candidate["projected_outcomes"] = projected
                candidate["projected_net_value"] = (
                    projected * (unit - candidate["incentive"]) - candidate["booking_price"]
                    if unit is not None else None
                )
            else:
                candidate["projected_net_value"] = None
        else:
            candidate["projected_net_value"] = None
        candidate["fundable"] = candidate_is_fundable(candidate, request, allow_pending)
        if full_booking:
            candidate["fundable"] = (
                candidate["fundable"]
                and candidate["booking_price"] is not None
                and candidate["booking_price"] > 0
                and candidate["booking_price"] <= budget
                and candidate["booking_price"] <= candidate["capacity"]
                and candidate["projected_net_value"] is not None
                and candidate["projected_net_value"] > 0
            )

    candidates.sort(key=lambda candidate: rank_key(candidate, request, full_booking))
    metrics = [candidate_metric(candidate, request, full_booking) for candidate in candidates]
    allocations = []
    remaining_budget = budget
    used_scope = defaultdict(float)
    used_ad_scope = defaultdict(float)
    caps = shared_caps(request)
    used_shared = [0.0 for _ in caps]
    candidate_by_key = {(c["ad_id"], c["scope_id"]): c for c in candidates}
    fundable = [candidate for candidate in candidates if candidate["fundable"]]

    for candidate in fundable:
        if full_booking and allocations:
            break
        key = (candidate["ad_id"], candidate["scope_id"])
        scope_available = max(0.0, candidate["scope_cap"] - used_scope[candidate["scope_id"]])
        ad_available = max(0.0, candidate["capacity"] - used_ad_scope[key])
        shared_available = budget
        for index, cap in enumerate(caps):
            if candidate["ad_id"] in cap["ad_ids"]:
                shared_available = min(shared_available, max(0.0, cap["cap"] - used_shared[index]))
        requested_amount = candidate["booking_price"] if full_booking else remaining_budget
        amount = min(remaining_budget, scope_available, ad_available, shared_available, requested_amount)
        amount = round(max(0.0, amount), 2)
        if amount <= 0:
            continue
        allocations.append({
            "ad_variant_id": candidate["ad_id"],
            "scope": {"scope_id": candidate["scope_id"]},
            "allocation_usd": amount,
        })
        remaining_budget = round(max(0.0, remaining_budget - amount), 2)
        used_scope[candidate["scope_id"]] += amount
        used_ad_scope[key] += amount
        for index, cap in enumerate(caps):
            if candidate["ad_id"] in cap["ad_ids"]:
                used_shared[index] += amount
        if remaining_budget <= 0:
            break

    refs = []
    brief = brief_map.get(campaign_id)
    if brief:
        lines = [
            line.strip().lstrip("- ").replace("**", "")
            for line in brief["text"].splitlines()
            if "primary metric" in line.lower() or "qualifying outcome" in line.lower()
        ]
        detail = "Campaign brief success criteria"
        if lines:
            detail += ": " + "; ".join(lines)
        source(refs, brief["source_id"], detail)
    for scope in all_case_scopes:
        if scope.get("eligible") != 1:
            detail = "Excluded: scope is marked ineligible for this request."
        elif get_scope_cap(scope) <= 0:
            detail = "Excluded: eligible scope has no positive spend cap."
        else:
            detail = "Eligible scope with a published market and spend cap."
        source(refs, scope["scope_id"], detail)
    for scope in scope_rows:
        source(refs, scope["scope_id"], "Eligible placement and scope-specific spend cap.")
    for candidate in candidates:
        add_candidate_evidence(candidate, request, refs)
    for cap in caps:
        source(refs, cap["source_id"], "Shared cap applied across ad variants: ${:.2f}.".format(cap["cap"]))

    all_delivery_ids = sorted({
        delivery["delivery_id"]
        for candidate in candidates
        for delivery in candidate["deliveries"]
    })
    comparisons = completed_comparisons(request, all_delivery_ids, refs)
    benchmarks = reference_benchmarks(request, refs)
    if benchmarks:
        comparisons.append({
            "status": "analyzed",
            "comparison_id": None,
            "arms": [entry["delivery_id"] for entry in benchmarks],
            "varied": ["historical delivery used as a benchmark, not a randomized creative test"],
            "held_fixed": [],
            "finding": "Benchmark comparability: " + "; ".join(
                "{} is {}".format(
                    entry["delivery_id"],
                    "comparable" if entry["comparable"] else "not comparable",
                )
                for entry in benchmarks
            ),
            "benchmark_results": benchmarks,
        })

    creative = creative_recommendations(request, allocations, candidates, refs)
    if wants_creative_or_test(request):
        proposal = proposed_comparison(request, allocations, candidates, remaining_budget, refs)
        if proposal and not any(item.get("status") == "proposed" for item in comparisons):
            comparisons.append(proposal)

    for allocation in allocations:
        candidate = candidate_by_key[(allocation["ad_variant_id"], allocation["scope"]["scope_id"])]
        if request["objective"] == "net_value" and candidate["net_value"] is not None:
            contribution_detail = (
                "Historical net contribution for this placement is ${:.2f} "
                "(${:.2f} per ad dollar).".format(
                    candidate["net_value"],
                    candidate["net_value"] / candidate["spend"] if candidate["spend"] else 0.0,
                )
            )
            source(refs, candidate["ad_id"], contribution_detail)

    region_summary = []
    for allocation in allocations:
        candidate = candidate_by_key[(allocation["ad_variant_id"], allocation["scope"]["scope_id"])]
        region_summary.append(
            "{} in {} ${:.2f}".format(
                candidate["ad_id"],
                candidate["scope"].get("region") or candidate["scope_id"],
                allocation["allocation_usd"],
            )
        )
    if allocations:
        rationale = "Fund " + "; ".join(region_summary) + "."
        if request["objective"] == "cost_per_outcome":
            rationale += " Rank by confirmed qualifying outcomes per historical ad dollar, subject to the {} {}% limit.".format(
                request.get("secondary_operator") or "<=",
                request.get("secondary_limit_pct"),
            )
        elif request["objective"] == "max_confirmed_outcomes":
            rationale += " Prioritize the highest confirmed outcome yield while respecting each placement cap."
        else:
            rationale += " Prioritize positive net contribution per historical ad dollar after incentives and media cost."
        if full_booking:
            chosen = candidate_by_key[(allocations[0]["ad_variant_id"], allocations[0]["scope"]["scope_id"])]
            rationale += " The full reservation projects {} qualifying outcomes and ${:.2f} net contribution.".format(
                chosen.get("projected_outcomes", 0), chosen.get("projected_net_value", 0.0)
            )
        if remaining_budget > 0:
            rationale += " Leave ${:.2f} unallocated because remaining candidates lack confirmed evidence, fail a limit, or have no approved capacity.".format(remaining_budget)
    else:
        rationale = (
            "No candidate met the as_of evidence, qualifying-outcome, secondary-limit, "
            "creative-approval, and capacity requirements; leave the ${:.2f} budget unallocated.".format(budget)
        )
    excluded = [
        scope for scope in all_case_scopes
        if scope.get("eligible") != 1 or get_scope_cap(scope) <= 0
    ]
    if excluded:
        exclusion_summary = [
            "{} ({})".format(
                scope.get("region") or scope["scope_id"],
                "ineligible" if scope.get("eligible") != 1 else "zero spend cap",
            )
            for scope in excluded[:3]
        ]
        rationale += " Excluded " + "; ".join(exclusion_summary) + "."

    return {
        "case_id": case_id,
        "allocations_json": compact(allocations),
        "unallocated_budget_usd": round(remaining_budget, 2),
        "decision_metrics_json": compact(metrics),
        "creative_recommendations_json": compact(creative),
        "comparisons_json": compact(comparisons),
        "evidence_refs_json": compact(refs),
        "rationale": rationale,
        "_trace": {
            "case_id": case_id,
            "as_of": cutoff,
            "candidate_count": len(candidates),
            "eligible_candidate_count": len(fundable),
            "allocations": allocations,
            "unallocated_budget_usd": round(remaining_budget, 2),
            "evidence_source_ids": [row["source_id"] for row in refs],
            "comparison_ids": [
                row["comparison_id"] for row in comparisons if row.get("comparison_id")
            ],
            "rationale": rationale,
        },
    }


def campaign_briefs():
    files = list((DATA / "campaign_briefs").glob("*.md"))
    brand_campaign = {}
    for ad in ADS:
        brand_campaign.setdefault(ad["campaign_id"], ad["brand"])
    by_campaign = {}
    for campaign_id, brand in brand_campaign.items():
        if re.sub(r"[^a-z]", "", str(brand).lower()) == "att":
            slug = "att"
        else:
            slug = "".join(re.findall(r"[a-z0-9]+", str(brand).lower().replace("&", "and")))
        path = DATA / "campaign_briefs" / (slug + ".md")
        if path.exists():
            by_campaign[campaign_id] = {
                "text": path.read_text(encoding="utf-8-sig"),
                "source_id": path.relative_to(ROOT).as_posix(),
            }
        else:
            compact_stem = lambda item: "".join(re.findall(r"[a-z0-9]+", item.stem.lower()))
            match = next((item for item in files if compact_stem(item) == slug), None)
            if match:
                by_campaign[campaign_id] = {
                    "text": match.read_text(encoding="utf-8-sig"),
                    "source_id": match.relative_to(ROOT).as_posix(),
                }
    return by_campaign


def run(requests, output_path, trace_path=None):
    briefs = campaign_briefs()
    rows = [build_case(request, briefs) for request in requests]
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REQUIRED, lineterminator="\n")
        writer.writeheader()
        writer.writerows({key: row[key] for key in REQUIRED} for row in rows)
    if trace_path:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        with trace_path.open("w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row["_trace"], ensure_ascii=False, separators=(",", ":")) + "\n")
    return rows


def main():
    parser = argparse.ArgumentParser(description="Generate evidence-backed campaign budget plans.")
    parser.add_argument("--input", type=Path, default=DATA / "marketing_requests.csv")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument(
        "--trace",
        type=Path,
        default=ROOT / "code" / "scored_traces" / "scored_cases.jsonl",
    )
    args = parser.parse_args()
    requests = read_csv(args.input)
    rows = run(requests, args.output, args.trace)
    print("Generated {} allocation records in {}".format(len(rows), args.output))


if __name__ == "__main__":
    main()
