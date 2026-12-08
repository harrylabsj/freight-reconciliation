"""导出 XLSX 生成器（§19.2）：10 个工作表，值快照、无公式、未知留空。

- 未知数值留空并在状态列解释，不用 0 或 "0" 替代。
- CSV/表格公式注入防护（OWASP）：以 = + - @ 或制表/回车开头的文本前置单引号。
"""
from __future__ import annotations

import io
import json
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .. import DISPLAY_TZ
from ..overview import (EVIDENCE_NOTES, attach_locations, build_overview, format_yuan,
                        group_actions, priority_groups, yuan)
from ..reconcile.sources import PRICE_UNITS, RunSourceRows, location_text

SHEET_NAMES = ["总览", "逐行台账", "核算组", "待核差异", "待补证", "待匹配", "规则引用",
               "复核记录", "版本变化", "来源清单"]

_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

def safe_cell(value) -> str | int | Decimal | None:
    """文本单元格防公式注入；None 保持空（未知），不写 0。"""
    if value is None:
        return None
    if type(value) is int or isinstance(value, Decimal):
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


def _yuan_cell(minor: int | None) -> Decimal | str:
    return yuan(minor) if minor is not None else "未知"


def _bill_locations(item: dict, *, separator: str) -> str:
    return separator.join(loc["locator"] or f'{loc["line_id"]}（原始行号未知）'
                          for loc in item["bill_locations"])


def _original_column(locator: dict | None, field: str) -> str | None:
    return (locator or {}).get("columns", {}).get(field)


def _receipt_locations(group: dict, source_rows: RunSourceRows, carrier_view: bool) -> str | None:
    if group["charge_code"] != "TOLL":
        return None
    receipts = source_rows.receipts.get((group["trip_id"], group["occurrence_id"]), [])
    entries = []
    for receipt in receipts:
        locator = receipt["locator"]
        entry = location_text(locator, carrier_view)
        if not carrier_view and (column := _original_column(locator, "amount_minor")):
            entry += f" · 金额原列 {column}"
        entries.append(entry)
    return "\n".join(entries) or None


def _priorities(groups: list[dict], results: list[dict], source_rows: RunSourceRows,
                carrier_view: bool) -> list[dict]:
    items = priority_groups(groups, results)[:3]
    attach_locations(items, source_rows, carrier_view=carrier_view)
    return items


def _display_rows(view: dict) -> list[list]:
    comparable = view["comparable_line_count"]
    total = view["bill_line_count"]
    rows = [
        ["已核对账单行", f"{comparable} / {total}" if comparable is not None and total is not None else "未知",
         "含义", "采用已确认规则产生可比结果的账单行 / 已解析账单行"],
        ["账单净额(元)", _yuan_cell(view["bill_total_minor"]),
         "已解析账单净额(元)", _yuan_cell(view["parsed_bill_total_minor"])],
        ["可比账单(元)", _yuan_cell(view["comparable_billed_minor"]),
         "不可比账单(元)", _yuan_cell(view["noncomparable_billed_minor"])],
        ["待补证账单(元)", _yuan_cell(view["pending_evidence_billed_minor"]),
         "其中已可比(元)", _yuan_cell(view["pending_evidence_comparable_billed_minor"])],
        ["待补证组数", view["pending_evidence_group_count"], "待补证口径",
         "履约或费用凭证缺漏或冲突的核算组，每组以账单净额计一次，可能与可比或不可比金额重叠。"],
        ["原始正向差额(元)", _yuan_cell(view["positive_difference_minor"]),
         "原始反向差额(元)", _yuan_cell(view["negative_difference_minor"])],
        ["原始净差额(元)", _yuan_cell(view["net_difference_minor"])],
    ]
    return rows


def build_workbook(run: dict, results: list[dict], groups: list[dict],
                   decisions: list[dict], assets: list[dict], rules: list[dict],
                   run_history: list[dict], case: dict, *, draft: bool, carrier_view: bool,
                   source_rows: RunSourceRows, handoff: dict | None = None,
                   draft_next_step: str | None = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    wb.remove(wb.active)

    def add_sheet(name: str, header: list[str], rows: list[list]) -> None:
        ws = wb.create_sheet(title=name)
        ws.append(header)
        for cell in ws[1]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="17354A")
        ws.freeze_panes = "A2"
        for row_number, row in enumerate(rows, 2):
            ws.append([safe_cell(v) for v in row])
            for column, val in enumerate(row, 1):
                if isinstance(val, Decimal):
                    ws.cell(row_number, column).number_format = '#,##0.00'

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
    view = build_overview(summary, results, amount_complete=bool(run["amount_complete"]))
    overview.extend(_display_rows(view))
    if not carrier_view:
        overview.append(["明确排除(元)", _yuan_cell(view["excluded_billed_minor"])])
        priorities = _priorities(groups, results, source_rows, carrier_view)
        if priorities:
            overview.append(["先处理的核算组", "已知原始差额按绝对值优先；其余按账单净额绝对值排序。"])
            for position, item in enumerate(priorities, 1):
                bill_ref = _bill_locations(item, separator="\n")
                if len(bill_ref) > 32_767:
                    bill_ref = "全部原始行定位见逐行台账，按 group_id 筛选。"
                overview.extend([
                    [f"优先处理 {position}", item["group_id"], "原始差额(元)", _yuan_cell(item["delta_minor"])],
                    ["账单净额(元)", _yuan_cell(item["billed_minor"]), "账单定位", bill_ref],
                    ["原因", item["reason"], "下一步", item["next_step"]],
                ])
            overview.append(["全部差异与待核事项", "见待核差异、待补证、待匹配和逐行台账。"])
    if draft_next_step:
        overview.append(["草稿下一步", draft_next_step])
    if handoff and not draft and not carrier_view:
        overview.extend([
            ["月结交接", handoff["action"], "完整工作簿", handoff["workbook_name"]],
            ["发送给月结专家的话", handoff["prompt"]],
        ])
    add_sheet(SHEET_NAMES[0], ["项目", "值", "项目2", "值2"], overview)
    overview_sheet = wb[SHEET_NAMES[0]]
    for column, width in (("A", 25), ("B", 57), ("C", 25), ("D", 65)):
        overview_sheet.column_dimensions[column].width = width
    for row in overview_sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")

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
            row = [line_id, g["trip_id"], g["charge_code"], g["occurrence_id"],
                              g["currency"], g["amount_basis"], line.get("amount_minor"), note,
                              gid, locator, trip_loc, r["rule_ref"], rule_loc, unit,
                              bill_weight.get("value"), bill_weight.get("unit"),
                              trip_weight.get("value"), trip_weight.get("unit"), line.get("weight_check"),
                              r["delta_minor"] if len(ids) == 1 else None,
                              _yuan_cell(line.get("amount_minor")),
                              _yuan_cell(r["delta_minor"]) if len(ids) == 1 else None]
            if not carrier_view:
                row.extend([_original_column(line.get("locator"), "amount_minor"),
                            _original_column(trip.get("locator"), "weight"),
                            _original_column(source_rows.rule_locations.get(r["rule_ref"]), "rate_minor")])
            line_rows.append(row)
        bill_ref = "\n".join(bill_locs)
        if len(bill_ref) > 32_767:
            bill_ref = f"全部 {len(ids)} 行定位见逐行台账，按 group_id 筛选。"
        receipt_locs = _receipt_locations(g, source_rows, carrier_view)
        group_rows.append([gid, g["trip_id"], g["charge_code"], g["occurrence_id"],
                           g["match_state"], g["pod_state"], r["billed_minor"], r["expected_minor"],
                           r["delta_minor"], r["comparison_status"], r["evidence_status"],
                           r["rule_ref"], r["result_digest"], unit, bill_ref, trip_loc, rule_loc,
                           *[_yuan_cell(r[k]) for k in ("billed_minor", "expected_minor", "delta_minor")],
                           receipt_locs])
        if r["delta_minor"] not in (None, 0):
            diff_rows.append([gid, r["billed_minor"], r["expected_minor"], r["delta_minor"],
                              labels, r["rule_ref"], r["result_digest"], bill_ref, trip_loc,
                              rule_loc, unit, g["currency"],
                              *[_yuan_cell(r[k]) for k in ("billed_minor", "expected_minor", "delta_minor")],
                              receipt_locs])
        if r["evidence_status"] != "COMPLETE" or r["comparison_status"] != "COMPARABLE":
            actions = group_actions(issues)
            calculation = ("已按确认规则计算，应计与差额见本行" if r["comparison_status"] == "COMPARABLE"
                           else "暂不可比，应计与差额待定")
            ev_rows.append([gid, r["evidence_status"], labels, bill_ref, trip_loc,
                            r["rule_ref"], rule_loc, unit, r["billed_minor"],
                            r["expected_minor"], r["delta_minor"], EVIDENCE_NOTES.get(r["evidence_status"]),
                            calculation, " ".join(actions) or "依据本行异常代码核对原始材料。",
                            *[_yuan_cell(r[k]) for k in ("billed_minor", "expected_minor", "delta_minor")],
                            receipt_locs])
    if not carrier_view:
        for line_id in sorted(source_rows.lines.keys() - included_lines):
            line = source_rows.lines[line_id]
            line_rows.append([line_id, line["trip_ref"], line["charge_code"], line["occurrence_id"],
                              line["currency"], line["amount_basis"], line["amount_minor"], "核算范围外",
                              None, location_text(line["locator"]), *([None] * 10),
                              _yuan_cell(line["amount_minor"]) if line["currency"] == "CNY" else None,
                              None, _original_column(line["locator"], "amount_minor")])
        for loc, error in source_rows.failures:
            ev_rows.append([None, "原始行待补正", error, location_text(loc), *([None] * 7),
                            "原始行解析失败", "此行未进入核算", "按错误提示更正源文件对应行，再导入核对。",
                            "未知", "未知", "未知"])
    add_sheet(SHEET_NAMES[1], ["line_id", "trip_id", "charge_code", "occurrence_id",
                               "currency", "amount_basis", "amount_minor", "说明",
                               "group_id", "账单定位", "运单定位", "rule_ref", "费率行定位", "计价单位",
                               "账单重量", "账单重量单位", "运单重量", "运单重量单位", "重量核验", "单行差额(分)",
                               "原账单金额(元)", "单行差额(元)"]
              + ([] if carrier_view else ["账单金额原列", "运单重量原列", "费率金额原列"]),
              line_rows)

    add_sheet(SHEET_NAMES[2],
              ["group_id", "trip_id", "charge_code", "occurrence_id", "match_state",
               "pod_state", "billed_minor", "expected_minor", "delta_minor",
               "comparison_status", "evidence_status", "rule_ref", "result_digest",
               "计价单位", "账单定位", "运单定位", "费率行定位",
               "账单净额(元)", "应计(元)", "差额(元)", "票据定位"], group_rows)
    add_sheet(SHEET_NAMES[3], ["group_id", "账单净额(分)", "应计(分)", "差额(分)",
                               "异常", "规则", "result_digest", "账单定位", "运单定位",
                               "费率行定位", "计价单位", "币种",
                               "账单净额(元)", "应计(元)", "差额(元)", "票据定位"], diff_rows)
    add_sheet(SHEET_NAMES[4], ["group_id", "证据状态", "异常", "来源定位", "运单定位",
                               "规则", "费率行定位", "计价单位", "账单净额(分)", "应计(分)", "差额(分)",
                               "证据状态说明", "核算情况", "需补材料或复核动作",
                               "账单净额(元)", "应计(元)", "差额(元)", "票据定位"], ev_rows)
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
                                json.loads(g["line_ids"])), _yuan_cell(g["billed_minor"])])
    add_sheet(SHEET_NAMES[5], ["group_id", "匹配状态", "trip_id", "账单净额(分)", "line_ids", "账单净额(元)"],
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
        historical_summary = json.loads(h["summary"]) if h["summary"] else {}
        ver_rows.append([h["run_id"], h["status"], _fmt_ts(h["created_at"]),
                         h["supersedes_run_id"], historical_summary.get("net_difference_minor"),
                         _yuan_cell(historical_summary.get("net_difference_minor")
                                    if historical_summary.get("comparable_group_count") else None)])
    add_sheet(SHEET_NAMES[8], ["run_id", "状态", "时间", "替代run", "净差额(分)", "净差额(元)"], ver_rows)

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
                   draft: bool, carrier_view: bool, results: list[dict], groups: list[dict],
                   source_rows: RunSourceRows, draft_next_step: str | None = None) -> str:
    summary = _export_summary(summary, carrier_view)
    view = build_overview(summary, results, amount_complete=bool(run["amount_complete"]))
    ratio = view["amount_coverage_ratio"]
    coverage = f"{ratio:.2%}" if ratio is not None else "未知"
    lines = [
        "# 海纳·运费对账 — 核对材料",
        "",
        "草稿，仅供内部复核。" if draft else "已冻结核对材料。",
        "",
        f"- 案件 {case['id']}，承运商 {case['carrier_id']}，账期 {case['period_from']} ~ {case['period_to']}。",
        f"- 运行版本 {run['run_id']}（{run['status']}）。",
        f"- 已核对 {view['comparable_line_count']} / {view['bill_line_count']} 条已解析账单行，"
        f"覆盖已解析账单绝对金额的 {coverage}，有 {unresolved} 组暂不可比。",
        f"- 账单净额 {format_yuan(view['bill_total_minor'])} 元，"
        f"其中可比账单 {view['comparable_billed_yuan']} 元、不可比账单 {view['noncomparable_billed_yuan']} 元。"
        if view["amount_complete"] else
        f"- 账单净额未知。已解析账单净额 {view['parsed_bill_total_yuan']} 元，"
        f"其中可比账单 {view['comparable_billed_yuan']} 元、不可比账单 {view['noncomparable_billed_yuan']} 元。",
        f"- 待补证账单 {view['pending_evidence_billed_yuan']} 元，"
        f"其中已可比 {view['pending_evidence_comparable_billed_yuan']} 元。"
        "按履约或费用凭证缺漏或冲突的核算组计账单净额，每组一次，金额可与可比或不可比账单重叠。",
        f"- 原始正向差额 {format_yuan(view['positive_difference_minor'], signed=True)} 元，"
        f"反向差额 {view['negative_difference_yuan']} 元，净差额 {view['net_difference_yuan']} 元。",
    ]
    if not carrier_view:
        lines.append(f"- 核算范围外账单 {view['excluded_billed_yuan']} 元。")
    if draft_next_step:
        lines.extend(["", f"**草稿下一步**　{draft_next_step}"])
    if not carrier_view:
        priorities = _priorities(groups, results, source_rows, carrier_view)
        if priorities:
            lines.extend(["", "## 先处理的核算组", "",
                          "先按已知原始差额的绝对值排序，其余按账单净额的绝对值排序。", ""])
            for i, item in enumerate(priorities, 1):
                location = _bill_locations(item, separator="、")
                if len(location) > 2_000:
                    location = "完整行号见逐行台账，按 group_id 筛选。"
                lines.extend([
                    f"{i}. {item['group_id']}（账单 {item['billed_yuan']} 元，差额 {item['delta_yuan']} 元）",
                    f"   - 原账单行　{location}",
                    f"   - 原因　{item['reason']}",
                    f"   - 下一步　{item['next_step']}",
                ])
            lines.extend(["", "全部差异与待核事项见工作簿的待核差异、待补证、待匹配和逐行台账。"])
    lines.extend([
        "",
        "本材料供双方核对使用，请协助核对/补充依据；不构成付款指令，不构成财务审计意见，",
        "也不构成对承运商多收费的认定。待核差异以双方确认为准。",
        "",
        f"生成时间 {_fmt_ts(run['created_at'])}（{DISPLAY_TZ}展示）",
    ])
    return "\n".join(lines) + "\n"
