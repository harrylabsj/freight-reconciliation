// The desktop dependency card launches "command" directly and may drop the plugin root context.
const { existsSync, readFileSync } = require("node:fs");
const { homedir } = require("node:os");
const { isAbsolute, join } = require("node:path");
const { spawn } = require("node:child_process");

const [name, version] = process.argv.slice(1);
const env = process.env;
const home = homedir();
const profile = env.WORKBUDDY_CONFIG_DIR || env.CODEBUDDY_CONFIG_DIR || join(home, ".workbuddy");

function matchesPackage(root) {
  if (!root || !isAbsolute(root)) return false;
  try {
    const manifest = JSON.parse(readFileSync(join(root, ".codebuddy-plugin", "plugin.json"), "utf8"));
    return manifest.name === name && manifest.version === version &&
      existsSync(join(root, "engine", "mcp_main.py"));
  } catch {
    return false;
  }
}

const roots = [env.CODEBUDDY_PLUGIN_ROOT, env.CLAUDE_PLUGIN_ROOT, env.PLUGIN_ROOT];
for (const market of ["my-experts", "experts"]) {
  roots.push(join(profile, "plugins", "cache", market, name, version));
  roots.push(join(profile, "plugins", "marketplaces", market, "plugins", name));
}
const root = roots.find(matchesPackage);
if (!root) {
  console.error("Freight reconciliation: cannot find the installed expert package", version);
  process.exit(1);
}

const windows = process.platform === "win32";
const venv = join(home, ".cache", "freight-reconciliation", "venv",
  windows ? "Scripts" : "bin", windows ? "python.exe" : "python");
const python = env.FREIGHT_PYTHON || (existsSync(venv) ? venv : windows ? "python" : "python3");
const worker = spawn(python, [join(root, "engine", "mcp_main.py")], {
  env: {
    ...env,
    FREIGHT_RECON_ROOT: env.FREIGHT_RECON_ROOT || join(home, ".local", "share", "freight-reconciliation"),
  },
  stdio: "inherit",
  windowsHide: true,
});
worker.on("error", (error) => {
  console.error("Freight reconciliation: could not start Python:", error.message);
  process.exitCode = 1;
});
worker.on("exit", (code) => { process.exitCode = code ?? 1; });
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => worker.kill(signal));
}
