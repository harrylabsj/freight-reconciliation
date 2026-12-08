"""Exercise the generated MCP config as both a plugin and a desktop dependency."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
BUILDER = REPO / "scripts" / "build_host_package.py"


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    spec = importlib.util.spec_from_file_location("build_host_package", BUILDER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.OUT = tmp_path_factory.mktemp("workbuddy-package") / "freight-reconciliation"
    module.build()
    return module.OUT


@pytest.mark.parametrize("layout", ["plugin_root", "desktop_cache", "desktop_registration"])
def test_mcp_starts_without_host_substituting_command(package, tmp_path, layout):
    if shutil.which("node") is None:
        pytest.skip("Node.js is required to launch the WorkBuddy package")
    version = json.loads((package / ".codebuddy-plugin/plugin.json").read_text())["version"]
    profile = tmp_path / "isolated profile"
    relative_roots = {
        "desktop_cache": Path("plugins/cache/my-experts/freight-reconciliation") / version,
        "desktop_registration": Path("plugins/marketplaces/my-experts/plugins/freight-reconciliation"),
    }
    installed = profile / relative_roots.get(layout, Path("standalone expert"))
    shutil.copytree(package, installed)
    config = json.loads((installed / ".mcp.json").read_text())["mcpServers"]["freight-reconciliation"]
    assert config["command"] == "node"
    env = dict(os.environ, WORKBUDDY_CONFIG_DIR=str(profile), FREIGHT_PYTHON=sys.executable,
               FREIGHT_RECON_ROOT=str(tmp_path / "ledger"))
    for key in ("CODEBUDDY_PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT"):
        env.pop(key, None)
    if layout == "plugin_root":
        env["CODEBUDDY_PLUGIN_ROOT"] = str(installed)
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "freight_preview_asset", "arguments": {"demo": True, "kind": "BILL"},
        }},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "freight_preview_asset", "arguments": {"demo": True, "kind": "TRIPS"},
        }},
    ]
    completed = subprocess.run(
        [config["command"], *config["args"]], cwd=tmp_path, env=env,
        input="".join(json.dumps(r) + "\n" for r in requests),
        capture_output=True, text=True, timeout=15,
    )
    assert completed.returncode == 0, completed.stderr
    init, tools, bill, trips = map(json.loads, completed.stdout.splitlines())
    assert init["id"] == 1 and init["result"]["serverInfo"]["version"] == version
    tool_names = {tool["name"] for tool in tools["result"]["tools"]}
    assert tools["id"] == 2 and len(tool_names) == 21
    assert {"freight_preview_asset", "freight_find_cases", "freight_get_overview"} <= tool_names
    demo_data = []
    for response in (bill, trips):
        assert response["result"]["isError"] is False, response
        envelope = json.loads(response["result"]["content"][0]["text"])
        assert envelope["case_id"] is None
        assert envelope["data"]["demo"] is True
        demo_data.append(envelope["data"])
    bill_data, trips_data = demo_data
    assert bill_data["sample_rows"][0]["values"]["金额（元）"] == "12.50"
    precheck = bill_data["precheck"]
    assert precheck["conversion_example"]["raw_value"] == "12.50"
    assert precheck["conversion_example"]["amount_minor"] == 1250
    assert precheck["exact_duplicates"][0]["row_numbers"] == [7, 8]
    assert precheck["suspected_duplicates"][0]["row_numbers"] == [7, 9]
    assert precheck["multi_fee_orders"][0]["trip_ref"] == "0010"
    assert precheck["adjustments"][0]["reversal_of"] == "0002"
    assert precheck["adjustments"][0]["amount_minor"] == -500
    assert precheck["issue_counts"]["MISSING_ORDER_REF"] == 1
    assert precheck["issue_counts"]["INVALID_AMOUNT"] == 1
    assert trips_data["sample_rows"][0]["values"]["订单号"] == "ORDER-SYNTH-1"
    with sqlite3.connect(tmp_path / "ledger" / "freight.db") as db:
        assert db.execute("SELECT count(*) FROM cases").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM assets").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM runs").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pilot_events WHERE demo=0").fetchone() == (0,)


def test_market_card_preserves_identity_and_uses_current_workflows(package):
    manifest = json.loads((package / ".codebuddy-plugin/plugin.json").read_text())
    assert manifest["name"] == manifest["plugin"] == manifest["agentName"] == "freight-reconciliation"
    assert manifest["displayName"]["zh"] == "海纳·物流专家"
    assert manifest["profession"]["zh"] == "物流运费对账专家"
    assert manifest["version"] == "0.5.0"
    assert [prompt["zh"] for prompt in manifest["quickPrompts"]] == [
        "先帮我检查这张运费账单",
        "用账单、台账和费率核算本期差额",
        "继续上期对账，列出还缺的凭证",
    ]
    assert manifest["defaultInitPrompt"] == manifest["quickPrompts"][0]


def test_expert_description_is_a_quoted_scalar(package):
    text = (package / "agents/freight-reconciliation.md").read_text()
    description = next(line.removeprefix("description: ") for line in text.splitlines()
                       if line.startswith("description: "))
    assert json.loads(description).startswith("Payer-side freight reconciliation expert: ")
