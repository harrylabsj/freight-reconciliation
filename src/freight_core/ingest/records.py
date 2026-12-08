"""模板行 → 领域记录的归一化（§5.2/§6.2）。

- 每条归一化记录保留 raw 值、定位（asset_id + 原行号）与解析状态。
- ID 损坏检测：科学计数法、小数点、空关键 ID → ID_DAMAGED / PARSE_FAILED。
- 时间一律要求带时区；金额走严格十进制或整数分。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..domain import CHARGE_BASE
from ..errors import InvalidInput
from ..money import bounded_int, instant, yuan_to_minor

DAMAGED_ID_CHARS = (".", "e", "E")
INTEGER_AMOUNT = re.compile(r"[+-]?[0-9]+")
VALUE_ALIASES = {
    "charge_code": {"基础运费": "BASE", "基本运费": "BASE", "等候费": "WAIT", "等待费": "WAIT",
                    "过路费": "TOLL", "通行费": "TOLL", "路桥费": "TOLL", "高速费": "TOLL"},
    "currency": {"人民币": "CNY", "人民币元": "CNY", "RMB": "CNY", "美元": "USD", "港币": "HKD",
                 "港元": "HKD", "欧元": "EUR", "英镑": "GBP", "日元": "JPY"},
    "amount_basis": {"含税": "GROSS", "未税": "NET", "不含税": "NET",
                     "是": "GROSS", "YES": "GROSS", "TRUE": "GROSS",
                     "否": "NET", "NO": "NET", "FALSE": "NET"},
    "execution_status": {"已执行": "EXECUTED"},
    "formula": {"按车次": "PER_TRIP", "按计费块": "WAIT_BLOCKS", "凭票实报": "ACTUAL_RECEIPT"},
    "verified_status": {"已核验": "VERIFIED", "缺失": "MISSING", "冲突": "CONFLICT"},
}
UNIT_LABELS = {"元": "yuan", "人民币元": "yuan", "yuan": "yuan", "cnyyuan": "yuan",
               "分": "minor", "人民币分": "minor", "fen": "minor", "minor": "minor"}
AmountUnits = str | dict[str, str]


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    v = value.strip()
    return v if v != "" else None


def _require(row: dict, key: str, locator: str) -> str:
    v = _clean(row.get(key))
    if v is None:
        raise InvalidInput(f"missing required field {key} at {locator}", field_path=key)
    return v


def _enum(row: dict, key: str, locator: str, *, required: bool = True) -> str:
    value = _require(row, key, locator) if required else _clean(row.get(key)) or ""
    normalized = value.upper()
    return VALUE_ALIASES[key].get(normalized, normalized)


def _check_id(value: str, field_name: str, locator: str) -> str:
    """ID 保留前导零；科学计数法/浮点形态视为损坏（不可逆信息丢失）。"""
    lowered = value.lower()
    if ("e+" in lowered or "e-" in lowered) and any(c.isdigit() for c in lowered):
        raise InvalidInput(f"ID_DAMAGED scientific notation in {field_name} at {locator}")
    if "." in value:
        raise InvalidInput(f"ID_DAMAGED decimal point in {field_name} at {locator}")
    return value


def amount_minor(value: str, unit: str | None) -> int:
    """Convert explicitly designated yuan or minor units to bounded integer minor units."""
    if not isinstance(value, str):
        raise InvalidInput("amount must be a whole or decimal number written as text")
    raw = value.strip()
    if unit == "yuan":
        return yuan_to_minor(raw)
    if unit != "minor":
        raise InvalidInput("confirm the amount unit as yuan or minor")
    if not INTEGER_AMOUNT.fullmatch(raw):
        raise InvalidInput("minor units require a whole number")
    try:
        return bounded_int(int(raw))
    except ValueError as exc:
        raise InvalidInput("amount is out of range") from exc


def _amount_minor(row: dict, key: str, locator: str, units: AmountUnits, *, signed: bool = False) -> int:
    value = _require(row, key, locator)
    unit = units.get(key) if isinstance(units, dict) else units
    row_unit = _clean(row.get("amount_unit")) if key == "amount_minor" else None
    if row_unit and UNIT_LABELS.get(row_unit.casefold()) != unit:
        raise InvalidInput(f"source amount unit {row_unit!r} conflicts with the approved unit at {locator}",
                           field_path="amount_unit")
    try:
        amount = amount_minor(value, unit)
        if not signed and amount < 0:
            raise InvalidInput("amount cannot be negative")
        return amount
    except InvalidInput as exc:
        raise InvalidInput(f"PARSE_FAILED {key}={value!r} at {locator}: {exc}", field_path=key) from exc


def _opt_int(row: dict, key: str, locator: str) -> int | None:
    v = _clean(row.get(key))
    if v is None:
        return None
    try:
        return bounded_int(int(v))
    except (ValueError, InvalidInput) as exc:
        raise InvalidInput(f"PARSE_FAILED {key}={v!r} at {locator}") from exc


@dataclass
class ParsedRecord:
    kind: str
    row_number: int
    payload: dict = field(default_factory=dict)
    error: str | None = None


def parse_trips_row(row: dict, row_number: int, unit: AmountUnits = "minor") -> dict:
    locator = f"row={row_number}"
    trip_id = _check_id(_require(row, "trip_id", locator), "trip_id", locator)
    departed = _require(row, "departed_at", locator)
    instant(departed)  # 校验带时区
    order_ids = [o for o in (x.strip() for x in (_clean(row.get("order_ids")) or "").replace(";", ",").split(",")) if o]
    return {
        "trip_id": trip_id,
        "carrier_id": _require(row, "carrier_id", locator),
        "route_id": _require(row, "route_id", locator),
        "vehicle_class": _require(row, "vehicle_class", locator),
        "service_leg_id": _require(row, "service_leg_id", locator),
        "departed_at": departed,
        "execution_status": _enum(row, "execution_status", locator),
        "order_ids": order_ids,
        "row_number": row_number,
    }


def parse_bill_row(row: dict, row_number: int, unit: AmountUnits = "minor") -> dict:
    locator = f"row={row_number}"
    line_id = _check_id(_require(row, "line_id", locator), "line_id", locator)
    amount = _amount_minor(row, "amount_minor", locator, unit, signed=True)
    charge_code = _enum(row, "charge_code", locator)
    occurrence = _clean(row.get("occurrence_id"))
    if charge_code == CHARGE_BASE:
        occurrence = occurrence or "BASE"
    if not occurrence:
        raise InvalidInput(f"missing occurrence_id for {charge_code} at {locator}")
    reversal_of = _clean(row.get("reversal_of"))
    if reversal_of is not None:
        _check_id(reversal_of, "reversal_of", locator)
    trip_ref = _clean(row.get("trip_ref"))
    if trip_ref is not None:
        trip_ref = _check_id(trip_ref, "trip_ref", locator)
    return {
        "line_id": line_id,
        "carrier_id": _require(row, "carrier_id", locator),
        "trip_ref": trip_ref,
        "service_leg_id": _clean(row.get("service_leg_id")),
        "charge_code": charge_code,
        "occurrence_id": occurrence,
        "amount_minor": amount,
        "currency": _enum(row, "currency", locator),
        "amount_basis": _enum(row, "amount_basis", locator),
        "reversal_of": reversal_of,
        "row_number": row_number,
    }


def parse_rates_row(row: dict, row_number: int, unit: AmountUnits = "minor") -> dict:
    locator = f"row={row_number}"
    eff_from = _require(row, "effective_from", locator)
    eff_to = _require(row, "effective_to", locator)
    f, t = instant(eff_from), instant(eff_to)
    if t <= f:
        raise InvalidInput(f"empty or reversed rule interval at {locator}")
    rate = _amount_minor(row, "rate_minor", locator, unit)
    cap = (_amount_minor(row, "cap_minor", locator, unit if isinstance(unit, dict) else "minor")
           if _clean(row.get("cap_minor")) is not None else None)
    source_ref = _clean(row.get("source_ref")) or f"row={row_number}"
    return {
        "rule_id": _require(row, "rule_id", locator),
        "version": _opt_int(row, "version", locator) or 1,
        "carrier_id": _require(row, "carrier_id", locator),
        "route_id": _require(row, "route_id", locator),
        "vehicle_class": _require(row, "vehicle_class", locator),
        "charge_code": _enum(row, "charge_code", locator),
        "currency": _enum(row, "currency", locator),
        "amount_basis": _enum(row, "amount_basis", locator),
        "effective_from": eff_from,
        "effective_to": eff_to,
        "formula": _enum(row, "formula", locator),
        "rate_minor": rate,
        "free_seconds": _opt_int(row, "free_seconds", locator) or 0,
        "block_seconds": _opt_int(row, "block_seconds", locator) or 1,
        "cap_minor": cap,
        "source_refs": [source_ref],
        "row_number": row_number,
    }


def parse_waiting_row(row: dict, row_number: int, unit: AmountUnits = "minor") -> dict:
    locator = f"row={row_number}"
    occurrence = _require(row, "occurrence_id", locator)
    trip_id = _check_id(_require(row, "trip_id", locator), "trip_id", locator)
    arrived = _clean(row.get("arrived_at"))
    departed = _clean(row.get("departed_at"))
    verified = _enum(row, "verified_status", locator, required=False) == "VERIFIED"
    if arrived and departed:
        a, d = instant(arrived), instant(departed)
        elapsed = int((d - a).total_seconds())
        inverted = d < a
        verified = verified and not inverted
    elif arrived or departed:
        raise InvalidInput(f"WAIT_EVIDENCE_INVALID partial times at {locator}")
    else:
        # 已归一化形态：直接给整数秒（必须为非负整数）
        raw = _clean(row.get("elapsed_seconds"))
        if raw is None:
            raise InvalidInput(f"WAIT_EVIDENCE_INVALID no time evidence at {locator}")
        try:
            elapsed = bounded_int(int(raw), 0, 31536000)
        except (ValueError, InvalidInput) as exc:
            raise InvalidInput(f"WAIT_EVIDENCE_INVALID bad elapsed at {locator}") from exc
        inverted = False
    return {
        "occurrence_id": occurrence,
        "trip_id": trip_id,
        "elapsed_seconds": elapsed,
        "time_inverted": inverted,
        "time_evidence_verified": verified and elapsed is not None and not inverted,
        "file_ref": _clean(row.get("evidence_ref")),
        "row_number": row_number,
    }


def parse_receipt_row(row: dict, row_number: int, unit: AmountUnits = "minor") -> dict:
    locator = f"row={row_number}"
    receipt_id = _check_id(_require(row, "receipt_id", locator), "receipt_id", locator)
    amount = _amount_minor(row, "amount_minor", locator, unit)
    return {
        "receipt_id": receipt_id,
        "trip_id": _check_id(_require(row, "trip_id", locator), "trip_id", locator),
        "occurrence_id": _require(row, "occurrence_id", locator),
        "amount_minor": amount,
        "currency": _enum(row, "currency", locator),
        "amount_basis": _enum(row, "amount_basis", locator),
        "verified_status": _enum(row, "verified_status", locator),
        "file_ref": _clean(row.get("evidence_ref")),
        "row_number": row_number,
    }


def parse_pod_row(row: dict, row_number: int, unit: AmountUnits = "minor") -> dict:
    locator = f"row={row_number}"
    return {
        "evidence_id": _check_id(_require(row, "evidence_id", locator), "evidence_id", locator),
        "trip_id": _check_id(_require(row, "trip_id", locator), "trip_id", locator),
        "occurrence_id": _clean(row.get("occurrence_id")),
        "evidence_type": (_require(row, "evidence_type", locator)).upper(),
        "file_ref": _clean(row.get("asset_filename")),
        "page_or_row": _clean(row.get("page_or_row")),
        "verified_status": _enum(row, "verified_status", locator, required=False),
        "reviewer_ref": _clean(row.get("reviewer_ref")),
        "row_number": row_number,
    }


ROW_PARSERS = {
    "trips": (parse_trips_row, {}),
    "history_trips": (parse_trips_row, {}),
    "bill": (parse_bill_row, {}),
    "rates": (parse_rates_row, {}),
    "waiting": (parse_waiting_row, {}),
    "receipts": (parse_receipt_row, {}),
    "pod": (parse_pod_row, {}),
}
