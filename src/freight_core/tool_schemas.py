"""Runtime additions to the archived v0.1 MCP contract."""
from __future__ import annotations

from .domain import MAX_PAGE_LIMIT

def upgrade_schemas(tools: dict) -> dict:
    text = {"type": "string", "minLength": 1}
    integer = {"type": "integer"}
    offset = {"type": "integer", "minimum": 0}
    limit = {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_LIMIT}
    header = {"type": "array", "items": {"type": "string"}, "minItems": 1}
    kinds = {"type": "string", "enum": ["TRIPS", "BILL", "RATES", "POD", "ACCESSORIAL",
                                        "RECEIPTS", "HISTORY"]}
    units = {"type": "object", "additionalProperties": {"enum": ["yuan", "minor"]},
             "description": "Key by standard money field, e.g. amount_minor: yuan."}
    mapping = tools["freight_prepare_mapping"]["inputSchema"]
    descriptors = mapping["properties"]["fields"]
    descriptors["items"]["required"] = ["source_column", "target_field"]
    fields = {"oneOf": [{"type": "object", "additionalProperties": text}, descriptors],
              "description": "Map original column labels to standard fields, or supply descriptors."}
    profile = {"fields": fields, "amount_units": units}
    sheet = {"sheet_name": text, "header_row": {"type": "integer", "minimum": 1}}
    base = {"case_id": text, "kind": kinds}
    page = {"offset": offset, "limit": limit}
    mapping["properties"].update(profile, header=header)
    registration = tools["freight_register_asset"]["inputSchema"]
    registration["properties"].update(sheet, expected_revision=integer, scope_note=text)
    registration["required"] = ["case_id", "kind", "upload_handle"]
    export = tools["freight_prepare_export"]["inputSchema"]
    export["properties"].update(case_id=text,
        mode={"enum": ["DRAFT", "REQUEST_FREEZE"]}, projection={"enum": [
            "internal", "carrier", "INTERNAL_FULL", "CARRIER_REDACTED"]})
    export["required"] = ["run_id", "purpose"]
    run = tools["freight_start_run"]["inputSchema"]
    run["required"] = ["case_id"]
    run["properties"]["supersedes_run_id"] = text
    match = tools["freight_prepare_match"]["inputSchema"]
    match["properties"]["bill_line_id"] = text
    match["required"] = ["case_id", "bill_line_id", "trip_id"]
    review = tools["freight_prepare_review"]["inputSchema"]
    review["properties"]["case_id"] = text
    review["required"] = ["case_id", "run_id", "group_id", "decision", "reason"]

    def add(name: str, properties: dict, required: tuple = (), **constraints) -> None:
        tools[name] = {"name": name, "inputSchema": {
            "type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False, **constraints}}

    add("freight_preview_asset", {**base, **sheet, **profile, **page, "upload_handle": text,
        "demo": {"type": "boolean"}, "column_offset": offset, "currency": text,
        "amount_basis": {"enum": ["GROSS", "NET"]},
        "declared_total_minor": integer, "declared_currency": text,
        "declared_amount_basis": {"enum": ["GROSS", "NET"]}},
        oneOf=[{"required": ["upload_handle"], "properties": {"demo": {"const": False}}},
               {"required": ["demo"], "properties": {"demo": {"const": True}},
                "not": {"anyOf": [{"required": ["upload_handle"]}, {"required": ["case_id"]}]}}])
    add("freight_find_cases", {**page, "title": text, "carrier_id": text, "organization_ref": text,
                               "period": {"type": "string", "pattern": r"^[0-9]{4}-(0[1-9]|1[0-2])$"}},
        anyOf=[{"required": ["title"]}, {"required": ["carrier_id"]}])
    add("freight_find_reusable_mappings", base, ("case_id", "kind"))
    add("freight_prepare_mapping_reuse", {**base, **profile, "header": header,
        "source_case_id": text, "source_mapping_version_id": text, "expected_revision": integer},
        ("case_id", "kind", "source_case_id", "header"))
    add("freight_check_contract_coverage", {"case_id": text, "source_case_id": text},
        ("case_id", "source_case_id"))
    add("freight_get_overview", {**page, "run_id": text, "priority": {"enum": ["amount", "evidence"]}},
        ("run_id",))
    add("freight_get_pilot_metrics", {})
    return tools
