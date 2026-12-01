"""Exercise the generated MCP config as both a plugin and a desktop dependency."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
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
    ]
    completed = subprocess.run(
        [config["command"], *config["args"]], cwd=tmp_path, env=env,
        input="".join(json.dumps(r) + "\n" for r in requests),
        capture_output=True, text=True, timeout=15,
    )
    assert completed.returncode == 0, completed.stderr
    init, tools = map(json.loads, completed.stdout.splitlines())
    assert init["id"] == 1 and "serverInfo" in init["result"]
    assert tools["id"] == 2 and len(tools["result"]["tools"]) == 14
    assert (tmp_path / "ledger" / "freight.db").exists()


def test_expert_description_is_a_quoted_scalar(package):
    text = (package / "agents/freight-reconciliation.md").read_text()
    description = next(line.removeprefix("description: ") for line in text.splitlines()
                       if line.startswith("description: "))
    assert json.loads(description).startswith("Payer-side freight reconciliation expert: ")
