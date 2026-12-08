"""Read-only source preview and single-bill checks, without a case or ledger."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Callable
import unicodedata

from ..domain import ASSET_KINDS, MAX_DETAIL_ROWS_PER_FILE, MAX_PAGE_LIMIT
from ..errors import InvalidInput
from ..mapping.service import OPTIONAL_FIELDS, REQUIRED_FIELDS, map_row, structure_digest
from ..money import bounded_int
from . import records
from .reader import SheetData, read_any

_MAX_COLUMNS = 40
_MAX_SAMPLE_TEXT = 120
_BILL_FIELDS = {
    "line_id": ("行号", "明细行号", "账单行号", "账单明细编号", "明细编号", "流水号"),
    "carrier_id": ("承运商", "承运商编号", "承运商ID", "物流商"),
    "trip_ref": ("运单号", "运输单号", "车次号", "车次编号", "运单编号", "运单", "trip_id", "waybill_no"),
    "order_ref": ("订单号", "订单编号", "业务单号", "订单", "order_id", "order_no"),
    "service_leg_id": ("运输段", "运输段编号", "服务段", "段号"),
    "charge_code": ("费用类型", "费用代码", "费用项", "费用项目", "费项", "费用名称"),
    "occurrence_id": ("费用事件编号", "事件编号", "事件号", "费用发生编号"),
    "amount_minor": ("金额", "账单金额", "应付金额", "费用金额", "结算金额", "amount"),
    "amount_unit": ("金额单位", "金额计量单位", "货币单位"),
    "currency": ("币种", "货币", "币别", "currency_code"),
    "amount_basis": ("税口径", "金额口径", "含税口径", "含税标志", "含税", "是否含税", "计税口径"),
    "reversal_of": ("冲销原行号", "冲销原单号", "原明细编号", "冲销关联行", "红冲原行号", "原行号"),
    "evidence_ref": ("凭证编号", "凭证号", "凭证", "凭证引用", "证据编号", "附件编号",
                     "路桥票据编号", "票据编号", "签收凭证", "证据链接"),
}
_OTHER_FIELDS = {
    "trip_id": _BILL_FIELDS["trip_ref"],
    "route_id": ("线路", "线路编号"),
    "vehicle_class": ("车型",),
    "departed_at": ("发车时间", "离场时间"),
    "arrived_at": ("入场时间", "到场时间"),
    "execution_status": ("执行状态", "履约状态"),
    "order_ids": _BILL_FIELDS["order_ref"],
    "rate_minor": ("费率", "单价", "rate"),
    "rule_id": ("规则编号", "费率编号"),
    "effective_from": ("生效时间", "生效起始时间"),
    "effective_to": ("失效时间", "生效截止时间"),
    "verified_status": ("核验状态", "凭证状态"),
    "receipt_id": ("票据编号", "路桥票号"),
    "evidence_id": ("证据编号", "凭证编号", "签收单号"),
    "evidence_type": ("证据类型", "凭证类型"),
}
_MONEY_FIELDS = {"amount_minor", "rate_minor", "cap_minor"}
_UNIT_LABELS = {
    "元": "yuan", "人民币元": "yuan", "yuan": "yuan", "cnyyuan": "yuan",
    "分": "minor", "人民币分": "minor", "fen": "minor", "minor": "minor",
}
_CURRENCY_LABELS = {
    "人民币": "CNY", "人民币元": "CNY", "RMB": "CNY", "美元": "USD",
    "港币": "HKD", "港元": "HKD", "欧元": "EUR", "英镑": "GBP", "日元": "JPY",
}
_BASIS_LABELS = {
    "GROSS": "GROSS", "含税": "GROSS", "税含": "GROSS", "含": "GROSS",
    "是": "GROSS", "YES": "GROSS", "TRUE": "GROSS", "TAXINCLUSIVE": "GROSS",
    "NET": "NET", "未税": "NET", "不含税": "NET", "无税": "NET", "净额": "NET",
    "否": "NET", "NO": "NET", "FALSE": "NET", "TAXEXCLUSIVE": "NET",
}
_CHARGE_LABELS = {
    "基础运费": "BASE", "基本运费": "BASE", "运费": "BASE",
    "等候": "WAIT", "等候费": "WAIT", "等待费": "WAIT", "压车费": "WAIT",
    "路桥": "TOLL", "路桥费": "TOLL", "高速费": "TOLL", "通行费": "TOLL", "过路费": "TOLL",
}


def _label(text: str) -> str:
    return re.sub(r"[\s_\-]+", "", unicodedata.normalize("NFKC", text)).casefold()


def _excerpt(value: str | None) -> str | None:
    if value is None or len(value) <= _MAX_SAMPLE_TEXT:
        return value
    return value[:_MAX_SAMPLE_TEXT] + "…"


def _currency(value: str | None) -> str | None:
    if not value:
        return None
    code = unicodedata.normalize("NFKC", value).upper()
    return _CURRENCY_LABELS.get(code, code if re.fullmatch(r"[A-Z]{3}", code) and code != "XXX" else None)


def _basis(value: str | None) -> str | None:
    return _BASIS_LABELS.get(_label(value).upper()) if value else None


def _sample_rows(sheet: SheetData, offset: int, limit: int, column_offset: int) -> list[dict]:
    rows = []
    last_column = min(sheet.column_count, column_offset + _MAX_COLUMNS)
    for row_number, raw in zip(sheet.row_numbers[offset:offset + limit], sheet.rows[offset:offset + limit]):
        original = sheet.source_cells.get(row_number)
        cells = []
        for position in range(column_offset, last_column):
            if original is not None:
                value = original.get(position + 1)
            else:
                value = raw.get(sheet.header[position]) if position < len(sheet.header) else None
            cells.append(_excerpt(value))
        rows.append({
            "sheet": sheet.name, "sheet_index": sheet.sheet_index, "row_number": row_number,
            "values": {name: cell for name, cell in zip(sheet.header[column_offset:last_column], cells)},
            "cells": cells, "hidden": row_number in sheet.hidden_rows,
            "parse_error": sheet.row_errors.get(row_number),
        })
    return rows


def _sheet_summary(sheet: SheetData, offset: int, limit: int, column_offset: int) -> dict:
    columns = sheet.header[column_offset:column_offset + _MAX_COLUMNS]
    next_column = column_offset + _MAX_COLUMNS
    return {
        "name": sheet.name, "sheet_index": sheet.sheet_index, "header_row": sheet.header_row,
        "header": columns, "column_count": sheet.column_count, "column_offset": column_offset,
        "header_column_count": len(sheet.header),
        "next_column_offset": next_column if next_column < sheet.column_count else None,
        "columns_truncated": sheet.column_count > len(columns), "hidden": sheet.hidden,
        "row_count": len(sheet.rows), "sample_rows": _sample_rows(sheet, offset, limit, column_offset),
        "hidden_row_count": len(sheet.hidden_rows), "formula_cell_count": len(sheet.formula_cells),
        "no_cache_formula_cell_count": len(sheet.no_cache_formula_cells),
    }


def _allowed_fields(kind: str) -> dict[str, tuple[str, ...]]:
    if kind == "bill":
        return {**dict.fromkeys(sorted(OPTIONAL_FIELDS["bill"]), ()), **_BILL_FIELDS}
    return {field: _OTHER_FIELDS.get(field, _BILL_FIELDS.get(field, ()))
            for field in (*REQUIRED_FIELDS.get(kind, ()), *sorted(OPTIONAL_FIELDS.get(kind, ())))}


def _match_column(source: str, aliases: dict) -> tuple[str | None, str | None]:
    name = unicodedata.normalize("NFKC", source.strip())
    unit = re.search(r"\s*[(\[]([^()\[\]]+)[)\]]$|(?:[_/\s](yuan|minor|fen)|(元|分))$", name, re.IGNORECASE)
    unit_hint = _UNIT_LABELS.get(_label(next(value for value in unit.groups() if value))) if unit else None
    normalized = _label(name)
    normalized_base = _label(name[:unit.start()]) if unit_hint else normalized
    for target, choices in aliases.items():
        if normalized == _label(target):
            return target, "minor" if target.endswith("_minor") else None
        if any(_label(choice) == normalized for choice in choices):
            return target, None
        if target in _MONEY_FIELDS and unit_hint and any(
            _label(choice) == normalized_base for choice in (target, *choices)
        ):
            return target, unit_hint
    return None, None


def _mapping(sheet: SheetData, kind: str, fields: dict | None,
             column_offset: int) -> tuple[dict, list[dict], str, list[str]]:
    allowed = _allowed_fields(kind)
    # 未分类资料仍然展示原列，但不猜测标准字段。
    matches = {source: _match_column(source, allowed) for source in dict.fromkeys(sheet.header) if source}
    source_counts = Counter(sheet.header)
    target_counts = Counter(target for source, (target, _) in matches.items()
                            if target and source_counts[source] == 1)
    if fields is None:
        selected = {source: target for source, (target, _) in matches.items()
                    if target and source_counts[source] == target_counts[target] == 1}
        mapping_status = "suggested"
    else:
        if not isinstance(fields, dict) or any(
            not isinstance(source, str) or source_counts[source] != 1
            or not isinstance(target, str) or target not in allowed
            for source, target in fields.items()
        ):
            raise InvalidInput("Map unique source columns to known fields.", field_path="fields")
        if len(set(fields.values())) != len(fields):
            raise InvalidInput("Allow only one source column per target field.", field_path="fields")
        selected = dict(fields)
        mapping_status = "provided"

    suggestions = []
    page = set(sheet.header[column_offset:column_offset + _MAX_COLUMNS])
    for source, (target, unit) in matches.items():
        if source not in page or target is None:
            continue
        examples = []
        for row_number, row in zip(sheet.row_numbers[:20], sheet.rows[:20]):
            value = row.get(source)
            if value and len(examples) < 3:
                examples.append({"sheet": sheet.name, "row_number": row_number, "value": _excerpt(value)})
        suggestions.append({"source": source, "target": target, "unit_hint": unit, "examples": examples,
                            "ambiguous": source_counts[source] > 1 or target_counts[target] > 1})
    duplicates = [source for source, count in source_counts.items() if count > 1]
    return selected, suggestions, mapping_status, duplicates


@dataclass
class _BillRow:
    number: int
    fields: dict[str, str | None]
    amount_minor: int | None
    currency: str | None
    basis: str | None
    charge: str | None
    is_adjustment: bool


def _bill_precheck(sheet: SheetData, fields: dict, units: dict, declared_total: int | None,
                   currency: str | None, basis: str | None, declared_currency: str | None,
                   declared_basis: str | None, offset: int, limit: int, header_duplicates: list[str]) -> dict:
    counts: Counter = Counter()
    issues: list[dict] = []
    invalid_rows = set()
    issue_count = 0

    def issue(code: str, message: str, row: int | None = None, **details):
        nonlocal issue_count
        counts[code] += 1
        issue_count += 1
        if offset < issue_count <= offset + limit:
            issues.append({"code": code, "message": message, "sheet": sheet.name,
                           "sheet_index": sheet.sheet_index, "row": row,
                           "row_number": row, **details})

    amount_source = next((source for source, target in fields.items() if target == "amount_minor"), None)
    selected_unit = units.get("amount_minor")
    field_names = set(fields.values())
    if header_duplicates:
        issue("DUPLICATE_COLUMNS", "表头有重名列，需在源表中区分列名。", column_count=len(header_duplicates))
    if amount_source is None:
        issue("AMOUNT_COLUMN_REQUIRED", "请选择金额列。")
    elif selected_unit is None:
        issue("AMOUNT_UNIT_REQUIRED", "请确认金额列按元还是按分填写。")
    if not {"trip_ref", "order_ref"} & field_names:
        issue("ORDER_COLUMN_REQUIRED", "请选择运单号或订单号列，便于定位账单明细。")
    if "charge_code" not in field_names:
        issue("CHARGE_COLUMN_REQUIRED", "请选择费用类型列，便于判断同单多费用和缺证。")

    bill_rows: list[_BillRow] = []
    exact_index = defaultdict(list)
    currencies: Counter = Counter()
    bases: Counter = Counter()
    source_units: Counter = Counter()
    subtotals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    converted_rows = 0
    conversion_example = None
    for row_number, raw in zip(sheet.row_numbers, sheet.rows):
        source_error = sheet.row_errors.get(row_number)
        if source_error:
            invalid_rows.add(row_number)
            issue("INVALID_SOURCE_ROW", "公式没有缓存值，需重新保存源工作簿。", row_number,
                  reason=source_error)
            continue
        values = {target: records._clean(value) for target, value in map_row(raw, fields).items()}
        original = sheet.source_cells.get(row_number)
        signature = tuple(sorted(original.items())) if original is not None else tuple(sorted(raw.items()))
        exact_index[signature].append(row_number)
        if original is not None and len(original) > len(sheet.header):
            invalid_rows.add(row_number)
            issue("INVALID_SOURCE_ROW", "该行数据列数超过表头，请核对分隔符。", row_number)
            continue

        if {"trip_ref", "order_ref"} & field_names and not (values.get("trip_ref") or values.get("order_ref")):
            issue("MISSING_ORDER_REF", "该行缺少运单号或订单号。", row_number)
        for id_field in ("line_id", "trip_ref", "order_ref", "reversal_of"):
            value = values.get(id_field)
            if value:
                try:
                    records._check_id(value, id_field, f"row={row_number}")
                except InvalidInput:
                    invalid_rows.add(row_number)
                    issue("DAMAGED_ID", "编号可能被转换为小数或科学计数法，请核对源表。", row_number,
                          field=id_field)
                    values[id_field] = None

        row_currency = values.get("currency")
        row_basis = values.get("amount_basis")
        actual_currency = _currency(row_currency) if row_currency else currency
        actual_basis = _basis(row_basis) if row_basis else basis
        currencies[actual_currency or "UNKNOWN"] += 1
        bases[actual_basis or "UNKNOWN"] += 1
        if actual_currency is None:
            issue("CURRENCY_UNKNOWN", "该行的币种未明确。", row_number)
        elif currency and actual_currency != currency:
            issue("CURRENCY_CONFLICT", "该行币种与所选账单币种不一致。", row_number)
        if actual_basis is None:
            issue("AMOUNT_BASIS_UNKNOWN", "该行的含税或未税口径未明确。", row_number)
        elif basis and actual_basis != basis:
            issue("AMOUNT_BASIS_CONFLICT", "该行税口径与所选账单口径不一致。", row_number)

        raw_unit = values.get("amount_unit")
        row_unit = _UNIT_LABELS.get(_label(raw_unit)) if raw_unit else selected_unit
        source_units[row_unit or "UNKNOWN"] += 1
        amount = None
        unit_problem = raw_unit and (row_unit is None or (selected_unit and row_unit != selected_unit))
        if unit_problem:
            invalid_rows.add(row_number)
            issue("AMOUNT_UNIT_CONFLICT", "该行金额单位无法识别或与所选单位不一致。", row_number)
        elif amount_source is not None:
            if values.get("amount_minor") is None:
                invalid_rows.add(row_number)
                issue("MISSING_AMOUNT", "该行缺少金额。", row_number)
            elif selected_unit is not None:
                try:
                    amount = records.amount_minor(values["amount_minor"], selected_unit)
                except InvalidInput:
                    invalid_rows.add(row_number)
                    issue("INVALID_AMOUNT", "金额格式或精度不符合所选元/分单位。", row_number)
                else:
                    converted_rows += 1
                    if conversion_example is None:
                        conversion_example = {
                            "sheet": sheet.name, "sheet_index": sheet.sheet_index,
                            "row_number": row_number, "column": amount_source,
                            "raw_value": values["amount_minor"], "unit": selected_unit,
                            "amount_minor": amount,
                        }
                    if actual_currency and actual_basis:
                        subtotal = subtotals[actual_currency, actual_basis]
                        subtotal[0] += amount
                        subtotal[1] += 1

        code = values.get("charge_code")
        charge = _CHARGE_LABELS.get(code, code.upper()) if code else None
        is_adjustment = bool(values.get("reversal_of") or (
            amount < 0 if amount is not None else (values.get("amount_minor") or "").startswith("-")
        ))
        bill_rows.append(_BillRow(row_number, values, amount, actual_currency, actual_basis, charge, is_adjustment))

    if len(currencies.keys() - {"UNKNOWN"}) > 1:
        issue("MIXED_CURRENCIES", "所选表包含多种币种，按币种分别列出金额。")
    if len(bases.keys() - {"UNKNOWN"}) > 1:
        issue("MIXED_AMOUNT_BASES", "所选表包含含税及未税金额，按口径分别列出金额。")

    duplicate_report = _duplicate_report(sheet, exact_index, bill_rows, issue, limit)
    evidence_gaps = []
    evidence_gap_count = 0
    adjustments = []
    adjustment_count = 0
    for row in bill_rows:
        if row.is_adjustment:
            adjustment_count += 1
            if len(adjustments) < limit:
                adjustments.append({"sheet": sheet.name, "row_number": row.number,
                                    "reversal_of": _excerpt(row.fields.get("reversal_of")),
                                    "amount_minor": row.amount_minor})
        if row.charge in {"WAIT", "TOLL"} and not row.is_adjustment and not row.fields.get("evidence_ref"):
            evidence_gap_count += 1
            expected = "等候计时记录" if row.charge == "WAIT" else "路桥票据"
            issue("EVIDENCE_NOT_REFERENCED", f"账单该行未列出{expected}凭证。", row.number,
                  charge_code=row.charge)
            if len(evidence_gaps) < limit:
                evidence_gaps.append({"sheet": sheet.name, "row_number": row.number,
                                      "charge_code": row.charge, "expected_evidence": expected})

    reasons = []
    if not sheet.rows:
        reasons.append("NO_DETAIL_ROWS")
    if converted_rows != len(sheet.rows):
        reasons.append("INCOMPLETE_AMOUNTS")
    if len(subtotals) != 1 or "UNKNOWN" in currencies or "UNKNOWN" in bases:
        reasons.append("NO_SINGLE_CURRENCY_AND_BASIS")
    if counts["CURRENCY_CONFLICT"] or counts["AMOUNT_BASIS_CONFLICT"]:
        reasons.append("SOURCE_BASIS_CONFLICT")
    total = None
    total_currency = total_basis = None
    if not reasons:
        (total_currency, total_basis), (total, _) = next(iter(subtotals.items()))
    declared_matches = total is not None and declared_currency in (None, total_currency) and (
        declared_basis in (None, total_basis)
    )
    difference = total - declared_total if declared_matches and declared_total is not None else None
    if declared_total is not None and total is not None and not declared_matches:
        reasons.append("DECLARED_BASIS_MISMATCH")
        issue("DECLARED_BASIS_MISMATCH", "声明合计的币种或税口径与账单明细合计不一致。")
    if difference:
        issue("SOURCE_TOTAL_MISMATCH", "账单明细合计与声明合计存在差额。", difference_minor=difference)
    return {
        "status": "complete" if amount_source is not None and selected_unit else "needs_configuration",
        "issue_counts": dict(counts), "issues": issues, "issue_count": issue_count,
        "next_issue_offset": offset + limit if offset + limit < issue_count else None,
        "invalid_row_count": len(invalid_rows), "amount_units": dict(source_units),
        "currencies": dict(currencies.most_common(limit)), "currency_count": len(currencies),
        "amount_bases": dict(bases), "conversion_example": conversion_example,
        "total": {"parsed_total_minor": total, "declared_total_minor": declared_total,
                  "difference_minor": difference, "currency": total_currency, "amount_basis": total_basis,
                  "declared_currency": declared_currency, "declared_amount_basis": declared_basis,
                  "comparable": difference is not None, "reason_codes": reasons,
                  "converted_row_count": converted_rows, "group_count": len(subtotals),
                  "groups": [{"currency": key[0], "amount_basis": key[1],
                              "total_minor": value[0], "row_count": value[1]}
                             for key, value in sorted(subtotals.items())[:limit]]},
        "evidence_gaps": evidence_gaps, "evidence_gap_count": evidence_gap_count,
        "adjustments": adjustments, "adjustment_count": adjustment_count, **duplicate_report,
    }


def _duplicate_report(sheet: SheetData, exact_index: dict, bill_rows: list[_BillRow], issue, limit: int) -> dict:
    def group(numbers: list[int], reason: str, **details) -> dict:
        return {"sheet": sheet.name, "sheet_index": sheet.sheet_index, "row_numbers": numbers[:limit],
                "row_count": len(numbers), "reason": reason, **details}

    exact = []
    exact_rows = set()
    exact_count = 0
    for numbers in exact_index.values():
        if len(numbers) < 2:
            continue
        exact_rows.update(numbers[1:])
        exact_count += 1
        if len(exact) < limit:
            exact.append(group(numbers, "IDENTICAL_SOURCE_ROWS"))
        issue("EXACT_DUPLICATE", "这些源表行的内容完全相同。", numbers[0],
              row_numbers=numbers[:limit], row_count=len(numbers))

    line_index = defaultdict(list)
    charge_index = defaultdict(list)
    orders = defaultdict(list)
    for row in bill_rows:
        if row.number in exact_rows:
            continue
        values = row.fields
        if values.get("line_id"):
            line_index[values["line_id"]].append(row.number)
        order = values.get("trip_ref") or values.get("order_ref")
        if order and row.charge and not row.is_adjustment:
            # 没有金额时仍能列出明确的同单多费用。
            order_key = (values.get("carrier_id"), values.get("trip_ref"), values.get("order_ref"))
            orders[order_key].append(row)
            if row.amount_minor is not None and row.currency and row.basis:
                identity = (order_key, values.get("service_leg_id"), row.charge, row.currency, row.basis)
                occurrence = values.get("occurrence_id")
                detail = ("occurrence", occurrence) if occurrence else ("amount_minor", row.amount_minor)
                charge_index[identity, detail].append(row.number)

    suspects = []
    suspect_count = 0
    seen: set[tuple[int, ...]] = set()
    for index, reason in ((line_index, "REPEATED_LINE_ID"), (charge_index, "REPEATED_CHARGE")):
        for numbers in index.values():
            key = tuple(numbers)
            if len(numbers) < 2 or key in seen:
                continue
            seen.add(key)
            suspect_count += 1
            if len(suspects) < limit:
                suspects.append(group(numbers, reason))
            message = ("同一账单明细编号对应多条内容不同的源行。" if reason == "REPEATED_LINE_ID"
                       else "同一运单或订单存在费用明细相近的多行，请核对是否重复。")
            issue("SUSPECTED_DUPLICATE", message, numbers[0],
                  row_numbers=numbers[:limit], row_count=len(numbers), reason=reason)

    multi = []
    multi_count = 0
    for (_, trip, order), rows in orders.items():
        charges = sorted({row.charge for row in rows})
        if len(charges) > 1:
            multi_count += 1
            if len(multi) < limit:
                multi.append(group([row.number for row in rows], "DISTINCT_CHARGES",
                                   trip_ref=_excerpt(trip), order_ref=_excerpt(order), charge_codes=charges[:limit]))
    return {
        "exact_duplicates": exact, "exact_duplicate_count": exact_count,
        "suspected_duplicates": suspects, "suspected_duplicate_count": suspect_count,
        "multi_fee_orders": multi, "multi_fee_order_count": multi_count,
    }


def preview_asset(upload_path: str | Path, *, kind: str = "bill", sheet_name: str | None = None,
                  header_row: int = 1, fields: dict | None = None, amount_units: dict | None = None,
                  declared_total_minor: int | None = None, currency: str | None = None,
                  amount_basis: str | None = None, declared_currency: str | None = None,
                  declared_amount_basis: str | None = None, offset: int = 0, limit: int = 20,
                  column_offset: int = 0, on_selected: Callable[[str], None] | None = None) -> dict:
    """Inspect a local CSV or XLSX. Offsets page source rows and the independent issue list.

    Source-to-standard field suggestions remain tentative when no explicit fields are passed.
    A homogeneous amount sum uses the sheet's signed amounts, including repeated rows and credits.
    """
    if kind not in (*ASSET_KINDS, "other"):
        raise InvalidInput("Unknown asset kind.", field_path="kind")
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= MAX_PAGE_LIMIT:
        raise InvalidInput(f"Use a nonnegative offset and a limit from 1 to {MAX_PAGE_LIMIT}.", field_path="limit")
    if type(column_offset) is not int or column_offset < 0:
        raise InvalidInput("Column offset must be nonnegative.", field_path="column_offset")
    if type(header_row) is not int or not 1 <= header_row <= MAX_DETAIL_ROWS_PER_FILE + 1:
        raise InvalidInput("Header row must be a positive source row number within the file limit.",
                           field_path="header_row")
    units = {} if amount_units is None else amount_units
    if not isinstance(units, dict) or any(field not in _MONEY_FIELDS or unit not in ("yuan", "minor")
                                         for field, unit in units.items()):
        raise InvalidInput("Set each amount unit to yuan or minor.", field_path="amount_units")
    if declared_total_minor is not None:
        bounded_int(declared_total_minor)
    normalized_values = {}
    for field, value, normalize in (
        ("currency", currency, _currency), ("amount_basis", amount_basis, _basis),
        ("declared_currency", declared_currency, _currency),
        ("declared_amount_basis", declared_amount_basis, _basis),
    ):
        normalized_values[field] = normalize(value.strip()) if isinstance(value, str) else None
        if value is not None and normalized_values[field] is None:
            raise InvalidInput("Use a valid currency code or a clear GROSS/NET basis.", field_path=field)

    provisional = sheet_name is None and Path(upload_path).suffix.lower() == ".xlsx" and header_row != 1
    parsed = read_any(upload_path, sheet_name=sheet_name, header_row=1 if provisional else header_row)
    if provisional and len(parsed.sheets) == 1:
        parsed = read_any(upload_path, sheet_name=parsed.sheets[0].name, header_row=header_row)
    requires_selection = len(parsed.sheets) > 1
    if on_selected is not None:
        on_selected(parsed.sha256)
    summaries = [
        _sheet_summary(sheet, 0 if requires_selection else offset,
                       min(limit, 3) if requires_selection else limit, column_offset)
        for sheet in parsed.sheets
    ]
    result = {
        "kind": kind, "original_name": Path(upload_path).name, "container": parsed.container,
        "byte_size": parsed.byte_size, "sha256": parsed.sha256, "source_digest": parsed.sha256,
        "sheets": summaries,
        "requires_sheet_selection": requires_selection, "selected_sheet": None,
        "header": [], "sample_rows": [], "mapping_suggestions": [], "import_fields": {},
        "import_amount_units": {}, "precheck": None,
        "warnings": parsed.warnings[:limit], "warning_count": len(parsed.warnings),
        "offset": offset, "limit": limit,
    }
    if requires_selection:
        return result

    sheet, summary = parsed.sheets[0], summaries[0]
    selected_fields, suggestions, status, duplicates = _mapping(sheet, kind, fields, column_offset)
    supported_fields = set(REQUIRED_FIELDS.get(kind, ())) | OPTIONAL_FIELDS.get(kind, set())
    import_fields = {source: target for source, target in selected_fields.items()
                     if target in supported_fields}
    import_amount_units = {field: unit for field, unit in units.items() if field in import_fields.values()}
    result.update({"selected_sheet": sheet.name, "sheet_index": sheet.sheet_index,
                   "header": summary["header"], "header_row": sheet.header_row,
                   "header_column_count": summary["header_column_count"],
                   "column_offset": column_offset, "next_column_offset": summary["next_column_offset"],
                   "structure_digest": structure_digest(kind, sheet.header),
                   "sample_rows": summary["sample_rows"], "row_count": summary["row_count"],
                   "next_offset": offset + limit if offset + limit < summary["row_count"] else None,
                   "fields": selected_fields, "amount_units": units, "mapping_status": status,
                   "import_fields": import_fields, "import_amount_units": import_amount_units,
                   "mapping_suggestions": suggestions})
    if kind == "bill":
        result["precheck"] = _bill_precheck(
            sheet, selected_fields, units, declared_total_minor, normalized_values["currency"],
            normalized_values["amount_basis"], normalized_values["declared_currency"],
            normalized_values["declared_amount_basis"], offset, limit, duplicates,
        )
    return result
