import csv
import json

from jsonschema import Draft202012Validator

from adapters.mcp_server import McpServer


def test_described_mapping_units_survive_the_mcp_round_trip(svc, tmp_path):
    server = McpServer(service=svc)
    tools = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    schemas = {t["name"]: Draft202012Validator(t["inputSchema"]) for t in tools}

    def call(name, **arguments):
        schemas[name].validate(arguments)
        reply = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})["result"]
        assert not reply["isError"], reply["content"]
        return json.loads(reply["content"][0]["text"])["data"]

    headers = ["行号", "承运商", "运单号", "运输段", "费用类型", "费用事件编号", "金额", "币种", "税口径"]
    path = tmp_path / "华东运费.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerow(["001", "测试物流", "009", "L", "基础运费", "BASE", "12.50", "人民币", "含税"])
    preview = call("freight_preview_asset", upload_handle=str(path), kind="BILL",
                   amount_units={"amount_minor": "yuan"})
    assert preview["precheck"]["conversion_example"]["amount_minor"] == 1250
    case = call("freight_create_case", title="四月对账", carrier_id="测试物流", organization_ref="甲",
                period_from="2026-04-01T00:00:00+08:00", period_to="2026-05-01T00:00:00+08:00")
    descriptors = [{"source_column": source, "target_field": target}
                   for source, target in preview["import_fields"].items()]
    next(d for d in descriptors if d["target_field"] == "amount_minor").update(
        unit="元", data_type="MONEY_YUAN")
    arguments = dict(case_id=case["id"], kind="BILL", header=headers, fields=descriptors)
    mapping = call("freight_prepare_mapping", **arguments)
    assert mapping["amount_units"] == {"amount_minor": "yuan"}
    assert call("freight_prepare_mapping", **arguments)["confirmation_id"] == mapping["confirmation_id"]
    svc.admin_confirm(mapping["confirmation_id"])
    asset = call("freight_register_asset", case_id=case["id"], kind="BILL",
                 upload_handle=str(path), declared_total_minor=1250)
    assert asset["amount_complete"] and asset["parsed_total_minor"] == 1250
    assert "groups" not in call("freight_get_pilot_metrics")
