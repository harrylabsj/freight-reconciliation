"""Resolve evidence against the immutable source rows selected by one run."""
from __future__ import annotations

import json
import re
from decimal import Decimal


_KG_POWER = {"kg": 0, "公斤": 0, "千克": 0, "t": 3, "吨": 3, "g": -3, "克": -3}
_DECIMAL = re.compile(r"[0-9]{1,16}(?:\.[0-9]{1,8})?")
PRICE_UNITS = {"PER_TRIP": "分/车次", "WAIT_BLOCKS": "分/计费块",
               "ACTUAL_RECEIPT": "分/核验票据实额"}


def weight_reading(row: dict) -> dict | None:
    value = (row.get("weight") or "").strip()
    unit = (row.get("weight_unit") or "").strip()
    if not (value or unit):
        return None
    power = _KG_POWER.get(unit.lower())
    kg = None
    if power is not None and _DECIMAL.fullmatch(value):
        kg = format(Decimal(value).scaleb(power).normalize(), "f")
    return {"value": value or None, "unit": unit or None, "kg": kg}


def compare_weights(bill: dict | None, trip: dict | None) -> str | None:
    if bill is None:  # Optional on fixed-price trips and on ancillary charges.
        return None
    if not trip or bill["kg"] is None or trip["kg"] is None:
        return "WEIGHT_EVIDENCE_MISSING"
    return "MATCH" if bill["kg"] == trip["kg"] else "WEIGHT_CONFLICT"


def location_text(location: dict | None, carrier_view: bool = False) -> str | None:
    if location is None:
        return None
    if carrier_view:
        return f"{location['asset_id']}#S{location['sheet_index']}!R{location['row']}"
    return f"{location['file']}[{location['sheet']}]!R{location['row']} ({location['asset_id']})"


class RunSourceRows:
    def __init__(self, conn, case_id: str, source_ids: list[str], *, group: dict | None = None,
                 rule_ref: str | None = None):
        self.lines = {}
        self.trips = {}
        self.rule_locations = {}
        self.receipts = {}
        self.failures = []
        receipt_rows = {}
        asset_columns = {}
        payload = "COALESCE(s.normalized_payload,s.payload)"
        query = (
            "SELECT s.kind, s.asset_id, s.sheet, s.sheet_index, s.row_number,"
            f" {payload} AS evidence_payload, s.normalized_payload IS NOT NULL AS normalized,"
            " s.parse_status, s.parse_error, a.original_name, a.selected_sheets,"
            " a.import_configuration, b.amount_minor, b.reversal_of"
            " FROM source_rows s JOIN assets a ON a.id=s.asset_id AND a.case_id=s.case_id"
            " LEFT JOIN bill_lines b ON s.kind='bill' AND s.normalized_payload IS NULL"
            " AND b.case_id=s.case_id AND b.line_id=trim(json_extract(s.payload,'$.line_id'))"
            " AND b.asset_id=s.asset_id"
            " WHERE s.case_id=? AND s.asset_id IN (SELECT value FROM json_each(?))"
            " AND (s.parse_status='FAILED' OR s.kind IN ('bill','trips','rates','receipts'))"
        )
        params = [case_id, json.dumps(source_ids)]
        if group is not None:
            query += (
                " AND s.parse_status='OK' AND ((s.kind='bill' AND trim(json_extract("
                f"{payload},'$.line_id')) IN (SELECT value FROM json_each(?))) OR (s.kind='trips' AND"
                f" trim(json_extract({payload},'$.trip_id'))=?) OR (s.kind='rates' AND"
                f" trim(json_extract({payload},'$.rule_id'))=?) OR s.kind='receipts')"
            )
            params.extend([group["line_ids"], group["trip_id"],
                           rule_ref.rsplit("@", 1)[0] if rule_ref else None])
        # Resolve replacements only within the run's own source set.
        for s in conn.execute(query + " ORDER BY s.id", params):
            kind = s["kind"]
            loc = self._locator(s, asset_columns)
            if s["parse_status"] != "OK":
                self.failures.append((loc, s["parse_error"]))
                continue
            row = json.loads(s["evidence_payload"])
            if kind == "bill":
                key = row["line_id"].strip()
                self.lines[key] = {"line_id": key, "locator": loc, "weight": weight_reading(row),
                                   "trip_ref": row.get("trip_ref"), "charge_code": row.get("charge_code"),
                                   "currency": row.get("currency"), "amount_basis": row.get("amount_basis"),
                                   "occurrence_id": row.get("occurrence_id"), "evidence_ref": row.get("evidence_ref"),
                                   "amount_minor": row["amount_minor"] if s["normalized"] else s["amount_minor"],
                                   "reversal_of": row.get("reversal_of") if s["normalized"] else s["reversal_of"]}
            elif kind == "trips":
                key = row["trip_id"].strip()
                self.trips[key] = {field: row[field].strip() for field in
                                   ("trip_id", "route_id", "vehicle_class", "departed_at", "execution_status")}
                self.trips[key].update(locator=loc, weight=weight_reading(row))
            elif kind == "rates":
                version = int(str(row.get("version") or "").strip() or "1") or 1
                self.rule_locations[f"{row['rule_id'].strip()}@{version}"] = loc
            elif kind == "receipts":
                key = row["receipt_id"].strip()
                receipt_rows[key] = {
                    "receipt_id": key, "trip_id": row["trip_id"].strip(),
                    "occurrence_id": row["occurrence_id"].strip(), "locator": loc,
                    "amount_minor": int(row["amount_minor"]), "currency": row["currency"].strip().upper(),
                    "amount_basis": row["amount_basis"].strip().upper(),
                    "verified_status": (row.get("verified_status") or "").strip().upper(),
                }
        for receipt in receipt_rows.values():
            event_key = (receipt["trip_id"], receipt["occurrence_id"])
            self.receipts.setdefault(event_key, []).append(receipt)

    @staticmethod
    def _locator(source, asset_columns: dict) -> dict:
        asset_id = source["asset_id"]
        if asset_id not in asset_columns:
            config = json.loads(source["import_configuration"] or "null")
            metadata = {}
            if config:
                columns = {target: original for original, target in config["fields"].items()}
                indexes = {name: index for index, name in enumerate(config["header"], start=1)}
                metadata = {"header_row": config["header_row"], "columns": columns,
                            "column_indexes": {field: indexes[name] for field, name in columns.items()}}
            asset_columns[asset_id] = metadata
        index = source["sheet_index"]
        if index is None:
            index = json.loads(source["selected_sheets"]).index(source["sheet"]) + 1
        return {"asset_id": asset_id, "file": source["original_name"], "sheet": source["sheet"],
                "sheet_index": index, "row": source["row_number"], **asset_columns[asset_id]}

    def bill_lines(self, line_ids: list[str], trip: dict | None) -> list[dict]:
        result = []
        for line_id in line_ids:
            row = self.lines.get(line_id)
            if row is not None:
                result.append({**row, "weight_check": compare_weights(row["weight"],
                                                                      (trip or {}).get("weight"))})
        return result
