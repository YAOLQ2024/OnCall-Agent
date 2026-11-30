import { createHash } from "node:crypto";
import { once } from "node:events";
import { existsSync, readFileSync } from "node:fs";
import { mkdir, readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath, pathToFileURL } from "node:url";

// Use the same pinned installation as short-lived RPC. Imports below the public
// entry point adapt the matching CLI JSON events and extension shutdown behavior.
const sdkPath = process.argv[2];
const sdkImport = pathToFileURL(sdkPath).href;
const sdkDist = path.dirname(sdkPath);
const require = createRequire(sdkImport);
const {
  createAgentSession, createMcpExtension, DefaultResourceLoader,
  ModelRuntime, SessionManager, SettingsManager,
} = await import(sdkImport);
const aiPath = require.resolve.paths("@earendil-works/pi-ai")
  .map((modules) => path.join(modules, "@earendil-works/pi-ai/dist/index.js"))
  .find(existsSync);
const { InMemoryCredentialStore, InMemoryModelsStore } = await import(pathToFileURL(aiPath).href);
const { toJsonEvent } = await import(pathToFileURL(path.join(sdkDist, "modes/json-event.js")).href);
const { emitSessionShutdownEvent } = await import(
  pathToFileURL(path.join(sdkDist, "core/extensions/runner.js")).href
);
const { createJiti } = require("jiti");
const jiti = createJiti(import.meta.url, {
  alias: { "@earendil-works/pi-coding-agent": sdkPath, typebox: require.resolve("typebox") },
});
const extension = fileURLToPath(new URL("../.pi/extensions/oncall-harness.ts", import.meta.url));
const { bindOncallHarness } = await jiti.import(extension);

const slots = Number(process.argv[3]);
const runs = new Map();
const runtimes = new Map();
let closing = false;
let stdoutDrain;

function send(runId, event) {
  process.stdout.write(JSON.stringify({ ...event, run_id: runId }) + "\n");
}

async function getModelRuntime(params) {
  const modelsPath = path.join(params.agent_dir, "models.json");
  const models = await readFile(modelsPath);
  const key = createHash("sha256").update(models).update("\0")
    .update(params.provider).update("\0").update(params.api_key).digest("hex");
  let runtime = runtimes.get(key);
  if (!runtime) {
    runtime = (async () => {
      const result = await ModelRuntime.create({
        modelsPath,
        credentials: new InMemoryCredentialStore(),
        modelsStore: new InMemoryModelsStore(),
        allowModelNetwork: false,
        refreshOnCreate: false,
      });
      if (params.api_key) await result.setRuntimeApiKey(params.provider, params.api_key);
      return result;
    })();
    runtimes.set(key, runtime);
    if (runtimes.size > 8) runtimes.delete(runtimes.keys().next().value);
    runtime.catch(() => {
      if (runtimes.get(key) === runtime) runtimes.delete(key);
    });
  }
  return runtime;
}

function loadMcp(params) {
  const source = params.mcp_config;
  const config = JSON.parse(readFileSync(source, "utf8"));
  const servers = Object.entries(config.mcpServers).map(([name, entry]) => {
    if (entry.type !== "streamable-http" || entry.command) {
      throw new Error("Pi Worker requires managed HTTP MCP servers");
    }
    return { name, config: entry, source, scope: "project" };
  });
  return { servers, autoEnableCodemode: false, errors: [], projectConfig: source };
}

async function openSession(params, publishInventory) {
  const cwd = params.cwd;
  const runtime = await getModelRuntime(params);
  const model = runtime.getModel(params.provider, params.model);
  if (!model) throw new Error("Configured Pi model is unavailable");
  const settingsManager = SettingsManager.inMemory(
    SettingsManager.create(cwd, params.agent_dir).getGlobalSettings(),
  );
  settingsManager.setProjectTrusted(true);
  const factories = [(pi) => bindOncallHarness(pi, cwd, params.harness_env, publishInventory)];
  if (params.mcp_config) {
    const mcp = loadMcp(params);
    factories.unshift(createMcpExtension({
      loadConfig: () => mcp,
      logPath: path.join(params.agent_dir, "mcp.log"),
    }));
  }
  const resourceLoader = new DefaultResourceLoader({
    cwd,
    agentDir: params.agent_dir,
    settingsManager,
    noExtensions: true,
    noSkills: true,
    noContextFiles: true,
    noPromptTemplates: true,
    noThemes: true,
    additionalSkillPaths: params.skills,
    systemPrompt: params.system_prompt ?? undefined,
    appendSystemPrompt: params.append_system_prompt ? [params.append_system_prompt] : [],
    extensionFactories: factories,
  });
  await resourceLoader.reload();
  let sessionManager = SessionManager.inMemory(cwd);
  if (params.session_id) {
    await mkdir(params.session_dir, { recursive: true });
    const file = SessionManager.findById(cwd, params.session_id, params.session_dir);
    sessionManager = file
      ? SessionManager.open(file, params.session_dir)
      : SessionManager.create(cwd, params.session_dir, { id: params.session_id });
  }
  const result = await createAgentSession({
    cwd,
    agentDir: params.agent_dir,
    modelRuntime: runtime,
    model,
    thinkingLevel: params.thinking_level ?? undefined,
    sessionManager,
    settingsManager,
    resourceLoader,
    tools: params.tools,
  });
  return result.session;
}

async function run(runId, state, params, prompt) {
  let unsubscribe;
  let removeBackpressure;
  let settled;
  let exitCode = 1;
  try {
    state.session = await openSession(params, (tools) => send(runId, { type: "mcp_inventory", tools }));
    if (!state.cancelled) {
      unsubscribe = state.session.subscribe((event) => {
        // Send terminal settlement only after prompt, session persistence and
        // extension teardown. The Python scheduler then safely reuses the slot.
        if (event.type === "agent_settled") settled = event;
        else send(runId, toJsonEvent(event));
      });
      removeBackpressure = state.session.agent.subscribe(async () => {
        if (process.stdout.writableNeedDrain) {
          stdoutDrain ??= once(process.stdout, "drain").finally(() => { stdoutDrain = undefined; });
          await stdoutDrain;
        }
      });
      await state.session.bindExtensions({ mode: "rpc" });
      if (!state.cancelled) await state.session.prompt(prompt.message, { source: "rpc" });
    }
    exitCode = 0;
  } catch {
    send(runId, { type: "response", id: prompt.id, success: false, error: "Pi Worker run failed" });
  } finally {
    unsubscribe?.();
    removeBackpressure?.();
    if (state.session) {
      try {
        await emitSessionShutdownEvent(state.session.extensionRunner, { type: "session_shutdown", reason: "quit" });
      } finally {
        state.session.dispose();
      }
    }
    if (settled) send(runId, { ...toJsonEvent(settled), aborted: state.cancelled || settled.aborted });
    runs.delete(runId);
    send(runId, { type: "_worker_end", code: exitCode });
  }
}

function abort(state) {
  state.cancelled = true;
  if (!state.session) return;
  state.session.clearQueue();
  void state.session.abort().catch(() => {});
}

const input = createInterface({ input: process.stdin, crlfDelay: Infinity, terminal: false });
input.on("line", (line) => {
  const { run_id: runId, type, params, prompt } = JSON.parse(line);
  if (type === "abort") {
    const state = runs.get(runId);
    if (state) abort(state);
  } else if (type === "run" && !closing && runs.size < slots && !runs.has(runId)) {
    const state = { cancelled: false };
    runs.set(runId, state);
    state.done = run(runId, state, params, prompt).catch(() => {
      runs.delete(runId);
      send(runId, { type: "_worker_end", code: 1 });
    });
  } else {
    send(runId, { type: "_worker_end", code: 1 });
  }
});
input.on("close", async () => {
  closing = true;
  for (const state of runs.values()) abort(state);
  await Promise.allSettled([...runs.values()].map((state) => state.done));
  process.exitCode = 0;
});
send(null, { type: "_worker_ready" });
