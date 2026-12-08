"""User-facing views of an immutable reconciliation run."""
from __future__ import annotations

import json
from decimal import Decimal

from .reconcile.sources import RunSourceRows, location_text

EVIDENCE_PENDING = {"MISSING", "CONFLICT"}
EVIDENCE_NOTES = {
    "COMPLETE": "履约与费用凭证未标记缺漏，适用费率另行核对",
    "MISSING": "履约或费用凭证有缺项",
    "CONFLICT": "履约或费用凭证存在冲突",
}
ISSUE_GUIDANCE = {
    "AMOUNT_HIGH": ("账单金额高于按已确认规则计算的应计金额",
                    "对照原账单行及费率条款，请承运商核对计费依据。"),
    "AMOUNT_LOW": ("账单金额低于按已确认规则计算的应计金额",
                   "核对有无少列费用、部分入账或跨期入账。"),
    "DUPLICATE_SUSPECT": ("同一核算组有多笔正项，疑似重复计费",
                          "逐条核对原账单行的费用事件和计费依据。"),
    "HISTORICAL_DUPLICATE_CANDIDATE": ("所提供历史范围内发现同车次记录",
                                       "对照上期原账单核对同一费用是否已入账。"),
    "RATE_NOT_FOUND": ("缺少适用的已确认费率", "补充服务日对应线路、车型、费用项的合同费率表及生效日期，并确认条款。"),
    "RATE_AMBIGUOUS": ("有多条费率同时适用", "核对重叠费率条款和适用日期，确认这一笔应使用的版本。"),
    "RULE_UNCONFIRMED": ("适用费率待人工确认", "请经办人核对并确认本笔适用的合同费率条款。"),
    "BASIS_MISMATCH": ("账单与合同的金额口径不一致", "补齐账单与合同中的币种、含税或未税口径，并逐项核对。"),
    "MISSING_RECEIPT": ("实报费用缺少有效票据", "补充该车次和费用事件的有效票据，核对票面金额与事件编号。"),
    "WAIT_EVIDENCE_INVALID": ("等待时间缺失、未经确认或顺序有误", "补充等待事件的进出场时间和对应记录，并核对时间顺序。"),
    "MISSING_POD": ("缺少对应履约凭证", "补充与该车次对应的签收或履约凭证。"),
    "POD_CONFLICT": ("履约凭证存在冲突", "核对互相矛盾的履约凭证，标明有效凭证及依据。"),
    "WEIGHT_CONFLICT": ("账单与运单的重量不一致", "对照原始称重单复核账单与运单的两组重量及单位，确认哪条记录需更正。"),
    "WEIGHT_EVIDENCE_MISSING": ("重量、单位或称重材料不完整", "补齐有效的重量数值、计量单位和对应称重记录，再与运单核对。"),
    "UNMATCHED": ("缺少可对应的运单", "提供账单行对应的运单或运输执行记录。"),
    "AMBIGUOUS": ("有多个候选运单", "核对候选运单，人工确认与该账单行对应的车次。"),
    "CONFLICT": ("账单与运输台账的关键字段冲突", "复核账单与运输台账的主体、车次及服务段。"),
    "REVERSAL_INVALID": ("冲销金额或对应的原账单行待核", "补齐冲销所指向的原账单行并核对金额。"),
    "TRIP_NOT_EXECUTED": ("运输台账未显示该车次已执行", "核对车次执行状态及实际履约记录。"),
    "UNSUPPORTED_FORMULA": ("费用公式需要经办人复算", "核对合同公式，交由经办人复算超出引擎范围的费用。"),
}


def yuan(minor: int | None) -> Decimal | None:
    return Decimal(minor).scaleb(-2) if minor is not None else None


def format_yuan(minor: int | None, *, unknown: str = "未知", signed: bool = False) -> str:
    if minor is None:
        return unknown
    return format(yuan(minor), "+,.2f" if signed and minor > 0 else ",.2f")


def build_overview(summary: dict, results: list[dict], *, amount_complete: bool) -> dict:
    """Amount coverage is based on bill lines. Pending evidence overlaps comparisons."""
    pending = [r for r in results if r["evidence_status"] in EVIDENCE_PENDING]
    pending_comparable = [r for r in pending if r["comparison_status"] == "COMPARABLE"]
    denominator = summary.get("abs_total_billed_minor")
    numerator = summary.get("abs_comparable_billed_minor")
    group_count = summary.get("group_count")
    comparable_count = summary.get("comparable_group_count")
    has_comparisons = bool(comparable_count)
    has_bill_amounts = amount_complete or bool(summary.get("bill_line_count"))
    recorded_total = summary.get("source_signed_total_minor") if has_bill_amounts else None
    view = {
        "bill_line_count": summary.get("bill_line_count"),
        "comparable_line_count": summary.get("comparable_line_count"),
        "group_count": group_count,
        "comparable_group_count": comparable_count,
        "bill_total_minor": recorded_total if amount_complete else None,
        "parsed_bill_total_minor": recorded_total,
        "comparable_billed_minor": summary.get("comparable_billed_minor") if has_bill_amounts else None,
        "noncomparable_billed_minor": summary.get("unresolved_billed_minor") if has_bill_amounts else None,
        "excluded_billed_minor": summary.get("out_of_scope_billed_minor") if has_bill_amounts else None,
        "excluded_line_count": summary.get("out_of_scope_line_count"),
        "pending_evidence_group_count": len(pending) if group_count is not None else None,
        "pending_evidence_billed_minor": sum(r["billed_minor"] for r in pending)
        if group_count is not None and has_bill_amounts else None,
        "pending_evidence_comparable_group_count": len(pending_comparable) if group_count is not None else None,
        "pending_evidence_comparable_billed_minor": sum(r["billed_minor"] for r in pending_comparable)
        if group_count is not None and has_bill_amounts else None,
        "positive_difference_minor": summary.get("positive_difference_minor") if has_comparisons else None,
        "negative_difference_minor": summary.get("negative_difference_minor") if has_comparisons else None,
        "net_difference_minor": summary.get("net_difference_minor") if has_comparisons else None,
        "amount_coverage_ratio": numerator / denominator if denominator and numerator is not None else None,
        "amount_complete": amount_complete,
    }
    view.update({key.removesuffix("_minor") + "_yuan": format_yuan(value)
                 for key, value in view.items() if key.endswith("_minor")})
    return view


def group_actions(issues: list[str]) -> list[str]:
    return list(dict.fromkeys(ISSUE_GUIDANCE[code][1] for code in issues if code in ISSUE_GUIDANCE))


def _priority_key(item: dict, priority: str) -> tuple:
    delta = item["delta_minor"]
    known_difference = delta not in (0, None)
    billed = abs(item["billed_minor"])
    if priority == "evidence":
        evidence_priority = {"CONFLICT": 0, "MISSING": 1}.get(item["evidence_status"], 2)
        return (evidence_priority, item["comparison_status"] == "COMPARABLE",
                -billed, -abs(delta or 0), item["group_id"])
    return (not known_difference, -abs(delta or 0), -billed, item["group_id"])


def priority_groups(groups: list[dict], results: list[dict], *, priority: str = "amount") -> list[dict]:
    """Amount uses absolute raw differences. Evidence starts with conflicts and missing proof."""
    if priority not in ("amount", "evidence"):
        raise ValueError("priority must be amount or evidence")
    by_group = {g["group_id"]: g for g in groups}
    items = []
    for result in results:
        codes = json.loads(result["issues"])
        if (not codes and result["delta_minor"] in (0, None)
                and result["comparison_status"] == "COMPARABLE"
                and result["evidence_status"] not in EVIDENCE_PENDING):
            continue
        group = by_group[result["group_id"]]
        reasons = [ISSUE_GUIDANCE.get(code, (code,))[0] for code in codes]
        actions = group_actions(codes)
        items.append({
            **{k: result[k] for k in ("group_id", "billed_minor", "expected_minor", "delta_minor",
                                      "comparison_status", "evidence_status")},
            "trip_id": group["trip_id"],
            "charge_code": group["charge_code"],
            "line_ids": json.loads(group["line_ids"]),
            "issue_codes": codes,
            "reason": "；".join(reasons) or EVIDENCE_NOTES.get(result["evidence_status"], "核算情况待确认"),
            "next_step": " ".join(actions) or "查看对应账单行和规则凭证，核实后记录复核决定。",
            "billed_yuan": format_yuan(result["billed_minor"]),
            "expected_yuan": format_yuan(result["expected_minor"]),
            "delta_yuan": format_yuan(result["delta_minor"], signed=True),
        })
    return sorted(items, key=lambda item: _priority_key(item, priority))


def attach_locations(items: list[dict], sources: RunSourceRows, *, carrier_view: bool = False) -> None:
    for item in items:
        locations = []
        for line_id in item["line_ids"]:
            locator = sources.lines.get(line_id, {}).get("locator") or {}
            entry = {"line_id": line_id, "locator": location_text(locator or None, carrier_view)}
            if locator and not carrier_view:
                entry.update(row_number=locator["row"], original_columns=locator.get("columns", {}))
            locations.append(entry)
        item["bill_locations"] = locations


def load_run_overview(db, run, *, priority: str = "amount", offset: int = 0,
                      limit: int | None = 3) -> dict:
    raw_summary = run["summary"]
    summary = json.loads(raw_summary) if isinstance(raw_summary, str) else raw_summary or {}
    groups = [dict(row) for row in db.conn.execute(
        "SELECT group_id, trip_id, charge_code, line_ids FROM charge_groups WHERE run_id=?",
        (run["run_id"],),
    )]
    results = [dict(row) for row in db.conn.execute(
        "SELECT group_id, billed_minor, expected_minor, delta_minor, comparison_status, evidence_status, issues"
        " FROM results WHERE run_id=?", (run["run_id"],),
    )]
    all_items = priority_groups(groups, results, priority=priority)
    stop = offset + limit if limit is not None else None
    items = all_items[offset:stop]
    if items:
        sources = RunSourceRows(db.conn, run["case_id"], json.loads(run["source_ids"]))
        attach_locations(items, sources)
    return {
        **build_overview(summary, results, amount_complete=bool(run["amount_complete"] and raw_summary)),
        "run_id": run["run_id"],
        "priority": priority,
        "priority_group_count": len(all_items),
        "next_offset": stop if stop is not None and stop < len(all_items) else None,
        "priorities": items,
    }
