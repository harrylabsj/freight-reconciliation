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
        self.failures = []
        query = (
            "SELECT s.kind, s.asset_id, s.sheet, s.row_number, s.payload, s.parse_status,"
            " s.parse_error, a.original_name, a.selected_sheets, b.amount_minor, b.reversal_of"
            " FROM source_rows s JOIN assets a ON a.id=s.asset_id AND a.case_id=s.case_id"
            " LEFT JOIN bill_lines b ON s.kind='bill' AND b.case_id=s.case_id"
            " AND b.line_id=trim(json_extract(s.payload,'$.line_id')) AND b.asset_id=s.asset_id"
            " WHERE s.case_id=? AND s.asset_id IN (SELECT value FROM json_each(?))"
            " AND s.kind IN ('bill','trips','rates','waiting','receipts','pod')"
        )
        params = [case_id, json.dumps(source_ids)]
        if group is not None:
            query += (
                " AND s.parse_status='OK' AND ((s.kind='bill' AND trim(json_extract(s.payload,"
                "'$.line_id')) IN (SELECT value FROM json_each(?))) OR (s.kind='trips' AND"
                " trim(json_extract(s.payload,'$.trip_id'))=?) OR (s.kind='rates' AND"
                " trim(json_extract(s.payload,'$.rule_id'))=?))"
            )
            params.extend([group["line_ids"], group["trip_id"],
                           rule_ref.rsplit("@", 1)[0] if rule_ref else None])
        # Importing a later trip or draft rule replaces its earlier row. Replay
        # that order only within the run's own source set.
        for s in conn.execute(query + " ORDER BY s.id", params):
            kind = s["kind"]
            if s["parse_status"] == "OK" and kind not in ("bill", "trips", "rates"):
                continue
            raw = json.loads(s["payload"])
            sheet_names = json.loads(s["selected_sheets"])
            loc = {"asset_id": s["asset_id"], "file": s["original_name"], "sheet": s["sheet"],
                   "sheet_index": sheet_names.index(s["sheet"]) + 1, "row": s["row_number"]}
            if s["parse_status"] != "OK":
                self.failures.append((loc, s["parse_error"]))
            elif kind == "bill":
                key = raw["line_id"].strip()
                self.lines[key] = {"line_id": key, "amount_minor": s["amount_minor"],
                                   "reversal_of": s["reversal_of"], "locator": loc,
                                   "weight": weight_reading(raw), "trip_ref": raw.get("trip_ref"),
                                   "charge_code": raw.get("charge_code"), "currency": raw.get("currency"),
                                   "amount_basis": raw.get("amount_basis"),
                                   "occurrence_id": raw.get("occurrence_id")}
            elif kind == "trips":
                key = raw["trip_id"].strip()
                self.trips[key] = {field: raw[field].strip() for field in
                                   ("trip_id", "route_id", "vehicle_class", "departed_at", "execution_status")}
                self.trips[key].update(locator=loc, weight=weight_reading(raw))
            elif kind == "rates":
                version = int((raw.get("version") or "").strip() or "1") or 1
                self.rule_locations[f"{raw['rule_id'].strip()}@{version}"] = loc

    def bill_lines(self, line_ids: list[str], trip: dict | None) -> list[dict]:
        result = []
        for line_id in line_ids:
            row = self.lines.get(line_id)
            if row is not None:
                result.append({**row, "weight_check": compare_weights(row["weight"],
                                                                      (trip or {}).get("weight"))})
        return result
