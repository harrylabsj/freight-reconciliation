"""导出 XLSX 生成器（§19.2）：10 个工作表，值快照、无公式、未知留空。

- 未知数值留空并在状态列解释，不用 0 或 "0" 替代。
- CSV/表格公式注入防护（OWASP）：以 = + - @ 或制表/回车开头的文本前置单引号。
"""
from __future__ import annotations

import io
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import DISPLAY_TZ
from ..reconcile.sources import PRICE_UNITS, RunSourceRows, location_text

SHEET_NAMES = ["总览", "逐行台账", "核算组", "待核差异", "待补证", "待匹配", "规则引用",
               "复核记录", "版本变化", "来源清单"]

_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# Evidence and price comparability are independent axes in the reconciliation contract.
_EVIDENCE_NOTES = {
    "COMPLETE": "履约与费用凭证未标记缺漏，适用费率另行核对",
    "MISSING": "履约或费用凭证有缺项",
    "CONFLICT": "履约或费用凭证存在冲突",
}
_MATERIAL_ACTIONS = {
    "RATE_NOT_FOUND": "补充服务日对应线路、车型、费用项的合同费率表及生效日期，并确认条款。",
    "RATE_AMBIGUOUS": "核对重叠费率条款和适用日期，确认这一笔应使用的版本。",
    "RULE_UNCONFIRMED": "请经办人核对并确认本笔适用的合同费率条款。",
    "BASIS_MISMATCH": "补齐账单与合同中的币种、含税或未税口径，并逐项核对。",
    "MISSING_RECEIPT": "补充该车次和费用事件的有效票据，核对票面金额与事件编号。",
    "WAIT_EVIDENCE_INVALID": "补充等待事件的进出场时间和对应记录，并核对时间顺序。",
    "MISSING_POD": "补充与该车次对应的签收或履约凭证。",
    "POD_CONFLICT": "核对互相矛盾的履约凭证，标明有效凭证及依据。",
    "WEIGHT_CONFLICT": "对照原始称重单复核账单与运单的两组重量及单位，确认哪条记录需更正。",
    "WEIGHT_EVIDENCE_MISSING": "补齐有效的重量数值、计量单位和对应称重记录，再与运单核对。",
    "UNMATCHED": "提供账单行对应的运单或运输执行记录。",
    "AMBIGUOUS": "核对候选运单，人工确认与该账单行对应的车次。",
    "CONFLICT": "复核账单与运输台账的主体、车次及服务段。",
    "REVERSAL_INVALID": "补齐冲销所指向的原账单行并核对金额。",
    "TRIP_NOT_EXECUTED": "核对车次执行状态及实际履约记录。",
    "UNSUPPORTED_FORMULA": "核对合同公式，交由经办人复算超出引擎范围的费用。",
}


def safe_cell(value) -> str | int | None:
    """文本单元格防公式注入；None 保持空（未知），不写 0。"""
    if value is None:
        return None
    if type(value) is int:
        return value
    text = str(value)
    if text.startswith(_INJECTION_PREFIXES):
        return "'" + text
    return text


def _fmt_ts(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone(ZoneInfo(DISPLAY_TZ)).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return iso


def _export_summary(summary: dict, carrier_view: bool) -> dict:
    if not carrier_view or not summary.get("out_of_scope_line_count"):
        return summary
    return {
        **summary,
        "bill_line_count": summary["bill_line_count"] - summary["out_of_scope_line_count"],
        "source_signed_total_minor": (summary["comparable_billed_minor"]
                                      + summary["unresolved_billed_minor"]),
        "abs_total_billed_minor": None,
    }


def build_workbook(run: dict, results: list[dict], groups: list[dict],
                   decisions: list[dict], assets: list[dict], rules: list[dict],
                   run_history: list[dict], case: dict, *, draft: bool, carrier_view: bool,
                   source_rows: RunSourceRows) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)

    def add_sheet(name: str, header: list[str], rows: list[list]) -> None:
        ws = wb.create_sheet(title=name)
        ws.append(header)
        for row in rows:
            ws.append([safe_cell(v) for v in row])

    summary = _export_summary(json.loads(run["summary"]), carrier_view)
    coverage = {
        "可比组数": summary.get("comparable_group_count", 0),
        "组数": summary.get("group_count", 0),
        "可比账单行": summary.get("comparable_line_count", 0),
        "账单行": summary.get("bill_line_count", 0),
        "金额覆盖分子(绝对值分)": summary.get("abs_comparable_billed_minor", 0),
        "金额覆盖分母(绝对值分)": summary.get("abs_total_billed_minor", 0),
    }
    cov_pct = (coverage["金额覆盖分子(绝对值分)"] / coverage["金额覆盖分母(绝对值分)"]
               if coverage["金额覆盖分母(绝对值分)"] else None)
    overview = [
        ["案件", case["id"], "账期", f'{case["period_from"]} ~ {case["period_to"]}'],
        ["主体工作区", None if carrier_view else case["workspace_id"], "承运商", case["carrier_id"]],
        ["run", run["run_id"], "状态", run["status"]],
        ["导出用途", "草稿，仅供内部复核" if draft else "已冻结核对材料"],
        ["账单净额(分)", summary.get("source_signed_total_minor"), "金额完整性",
         "完整" if run["amount_complete"] else "不完整：存在解析失败或合计不平"],
        ["可比账单(分)", summary.get("comparable_billed_minor"), "应计(分)",
         summary.get("expected_comparable_minor")],
        ["正向差额(分)", summary.get("positive_difference_minor"), "反向差额(分)",
         summary.get("negative_difference_minor")],
        ["净差额(分)", summary.get("net_difference_minor"), "不可比账单(分)",
         summary.get("unresolved_billed_minor")],
        ["可比行覆盖", f'{coverage["可比账单行"]}/{coverage["账单行"]}', "金额覆盖",
         f"{cov_pct:.2%}" if cov_pct is not None else "未知"],
        ["未解决组数", sum(1 for r in results if r["comparison_status"] != "COMPARABLE"),
         "历史覆盖说明", run["history_coverage_note"]],
        ["上一版run", None if carrier_view else run["supersedes_run_id"], "", ""],
    ]
    if not carrier_view:
        overview.append(["明确排除(分)", summary.get("out_of_scope_billed_minor"), "排除行数",
                         summary.get("out_of_scope_line_count")])
    add_sheet(SHEET_NAMES[0], ["项目", "值", "项目2", "值2"], overview)

    by_result = {r["group_id"]: r for r in results}
    by_rule = {f"{r['rule_id']}@{r['version']}": r for r in rules}
    line_rows, group_rows, diff_rows, ev_rows = [], [], [], []
    included_lines = set()
    for g in groups:
        gid = g["group_id"]
        r = by_result[gid]
        issues = json.loads(r["issues"])
        labels = ", ".join(issues)
        trip = source_rows.trips.get(g["trip_id"]) or {}
        trip_loc = location_text(trip.get("locator"), carrier_view)
        rule = by_rule.get(r["rule_ref"], {})
        rule_loc = location_text(source_rows.rule_locations.get(r["rule_ref"]), carrier_view)
        unit = PRICE_UNITS.get(rule.get("formula"))
        if rule.get("formula") == "WAIT_BLOCKS":
            unit = f"{unit}（{rule['block_seconds']}秒）"
        ids = json.loads(g["line_ids"])
        included_lines.update(ids)
        lines = {b["line_id"]: b for b in source_rows.bill_lines(ids, trip)}
        bill_locs = []
        for line_id in ids:
            line = lines.get(line_id, {})
            locator = location_text(line.get("locator"), carrier_view)
            if locator:
                bill_locs.append(locator)
            bill_weight = line.get("weight") or {}
            trip_weight = trip.get("weight") or {}
            note = "多行共同计价，差额见核算组" if len(ids) > 1 else None
            line_rows.append([line_id, g["trip_id"], g["charge_code"], g["occurrence_id"],
                              g["currency"], g["amount_basis"], line.get("amount_minor"), note,
                              gid, locator, trip_loc, r["rule_ref"], rule_loc, unit,
                              bill_weight.get("value"), bill_weight.get("unit"),
                              trip_weight.get("value"), trip_weight.get("unit"), line.get("weight_check"),
                              r["delta_minor"] if len(ids) == 1 else None])
        bill_ref = "\n".join(bill_locs)
        if len(bill_ref) > 32_767:
            bill_ref = f"全部 {len(ids)} 行定位见逐行台账，按 group_id 筛选。"
        group_rows.append([gid, g["trip_id"], g["charge_code"], g["occurrence_id"],
                           g["match_state"], g["pod_state"], r["billed_minor"], r["expected_minor"],
                           r["delta_minor"], r["comparison_status"], r["evidence_status"],
                           r["rule_ref"], r["result_digest"], unit, bill_ref, trip_loc, rule_loc])
        if r["delta_minor"] not in (None, 0):
            diff_rows.append([gid, r["billed_minor"], r["expected_minor"], r["delta_minor"],
                              labels, r["rule_ref"], r["result_digest"], bill_ref, trip_loc,
                              rule_loc, unit, g["currency"]])
        if r["evidence_status"] != "COMPLETE" or r["comparison_status"] != "COMPARABLE":
            actions = [_MATERIAL_ACTIONS[i] for i in issues if i in _MATERIAL_ACTIONS]
            calculation = ("已按确认规则计算，应计与差额见本行" if r["comparison_status"] == "COMPARABLE"
                           else "暂不可比，应计与差额待定")
            ev_rows.append([gid, r["evidence_status"], labels, bill_ref, trip_loc,
                            r["rule_ref"], rule_loc, unit, r["billed_minor"],
                            r["expected_minor"], r["delta_minor"], _EVIDENCE_NOTES.get(r["evidence_status"]),
                            calculation, " ".join(actions) or "依据本行异常代码核对原始材料。"])
    if not carrier_view:
        for line_id in sorted(source_rows.lines.keys() - included_lines):
            line = source_rows.lines[line_id]
            line_rows.append([line_id, line["trip_ref"], line["charge_code"], line["occurrence_id"],
                              line["currency"], line["amount_basis"], line["amount_minor"], "核算范围外",
                              None, location_text(line["locator"])])
        for loc, error in source_rows.failures:
            ev_rows.append([None, "原始行待补正", error, location_text(loc), *([None] * 7),
                            "原始行解析失败", "此行未进入核算", "按错误提示更正源文件对应行，再导入核对。"])
    add_sheet(SHEET_NAMES[1], ["line_id", "trip_id", "charge_code", "occurrence_id",
                               "currency", "amount_basis", "amount_minor", "说明",
                               "group_id", "账单定位", "运单定位", "rule_ref", "费率行定位", "计价单位",
                               "账单重量", "账单重量单位", "运单重量", "运单重量单位", "重量核验", "单行差额(分)"],
              line_rows)

    add_sheet(SHEET_NAMES[2],
              ["group_id", "trip_id", "charge_code", "occurrence_id", "match_state",
               "pod_state", "billed_minor", "expected_minor", "delta_minor",
               "comparison_status", "evidence_status", "rule_ref", "result_digest",
               "计价单位", "账单定位", "运单定位", "费率行定位"], group_rows)
    add_sheet(SHEET_NAMES[3], ["group_id", "账单净额(分)", "应计(分)", "差额(分)",
                               "异常", "规则", "result_digest", "账单定位", "运单定位",
                               "费率行定位", "计价单位", "币种"], diff_rows)
    add_sheet(SHEET_NAMES[4], ["group_id", "证据状态", "异常", "来源定位", "运单定位",
                               "规则", "费率行定位", "计价单位", "账单净额(分)", "应计(分)", "差额(分)",
                               "证据状态说明", "核算情况", "需补材料或复核动作"], ev_rows)
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment
    evidence_sheet = wb[SHEET_NAMES[4]]
    evidence_sheet["B1"].comment = Comment("此列仅表示引擎对履约与费用凭证的检查结果。"
                                           "合同费率是否适用、金额能否核算，请同时查看核算情况和补证动作。", "WorkBuddy")
    for col, width in (("L", 41), ("M", 37), ("N", 83)):
        evidence_sheet.column_dimensions[col].width = width
        for cell in evidence_sheet[col]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")

    pm_rows = []
    for g in groups:
        if g["match_state"] in ("UNMATCHED", "AMBIGUOUS", "CONFLICT"):
            pm_rows.append([g["group_id"], g["match_state"], g["trip_id"],
                            g["billed_minor"], ";".join(
                                ln for ln in json.loads(g["line_ids"]))])
    add_sheet(SHEET_NAMES[5], ["group_id", "匹配状态", "trip_id", "账单净额(分)", "line_ids"],
              pm_rows)

    add_sheet(SHEET_NAMES[6],
              ["rule_id", "version", "route_id", "vehicle_class", "charge_code", "formula",
               "rate_minor", "effective_from", "effective_to", "confirmation_ref"],
              [[r["rule_id"], r["version"], r["route_id"], r["vehicle_class"],
                r["charge_code"], r["formula"], r["rate_minor"], r["effective_from"],
                r["effective_to"], r.get("confirmation_ref")] for r in rules])

    add_sheet(SHEET_NAMES[7],
              ["decision_id", "group_id", "decision", "reason", "actor_id", "status",
               "confirmed_at", "result_digest"],
              [[d["decision_id"], d["group_id"], d["decision"], d["reason"],
                d["actor_id"], d["status"], _fmt_ts(d["confirmed_at"]),
                d["result_digest"]] for d in decisions])

    ver_rows = []
    for h in run_history:
        ver_rows.append([h["run_id"], h["status"], _fmt_ts(h["created_at"]),
                         h["supersedes_run_id"],
                         json.loads(h["summary"]).get("net_difference_minor")
                         if h["summary"] else None])
    add_sheet(SHEET_NAMES[8], ["run_id", "状态", "时间", "替代run", "净差额(分)"], ver_rows)

    add_sheet(SHEET_NAMES[9],
              ["asset_id", "kind", "original_name", "sha256", "byte_size", "detail_rows",
               "parse_error_rows", "amount_complete", "imported_at"],
              [[a["asset_id"], a["kind"], a["original_name"], a["sha256"],
                a["byte_size"], a["detail_rows"], a["parse_error_rows"],
                "完整" if a["amount_complete"] else "不完整", _fmt_ts(a["imported_at"])]
               for a in assets])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_markdown(run: dict, summary: dict, case: dict, unresolved: int, *,
                   draft: bool, carrier_view: bool) -> str:
    summary = _export_summary(summary, carrier_view)
    cov_den = summary.get("abs_total_billed_minor", 0)
    cov_num = summary.get("abs_comparable_billed_minor", 0)
    cov = f"{cov_num / cov_den:.2%}" if cov_den else "未知"
    excluded = "" if carrier_view else f" / 明确排除 {summary.get('out_of_scope_billed_minor', 0) / 100:.2f}"
    lines = [
        "# 海纳·运费对账 — 核对材料",
        "",
        "草稿，仅供内部复核。" if draft else "已冻结核对材料。",
        "",
        f"- 案件：{case['id']}（{case['period_from']} ~ {case['period_to']}，"
        f"承运商 {case['carrier_id']}）",
        f"- 运行版本：{run['run_id']}（状态 {run['status']}）",
        f"- 账单净额：{summary.get('source_signed_total_minor', 0) / 100:.2f} 元"
        f"（可比 {summary.get('comparable_billed_minor', 0) / 100:.2f} / "
        f"不可比 {summary.get('unresolved_billed_minor', 0) / 100:.2f}{excluded}）",
        f"- 按此运行采用的已确认合同规则计算：正向差额 "
        f"{summary.get('positive_difference_minor', 0) / 100:.2f} 元，反向差额 "
        f"{summary.get('negative_difference_minor', 0) / 100:.2f} 元，净差额 "
        f"{summary.get('net_difference_minor', 0) / 100:.2f} 元。",
        f"- 金额覆盖：{cov}；未解决核算组 {unresolved} 个。",
        f"- 金额完整性：{'完整' if run['amount_complete'] else '不完整——存在解析失败或源合计不平，本材料为草稿'}",
        "",
        "本材料供双方核对使用，请协助核对/补充依据；不构成付款指令，不构成财务审计意见，",
        "也不构成对承运商多收费的认定。待核差异以双方确认为准。",
        "",
        f"生成时间：{_fmt_ts(run['created_at'])}（{DISPLAY_TZ}展示）",
    ]
    return "\n".join(lines) + "\n"
