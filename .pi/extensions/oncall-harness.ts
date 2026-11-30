import fs from "node:fs";
import path from "node:path";
import {
  type ExtensionAPI,
  convertToLlm,
  isToolCallEventType,
  serializeConversation,
} from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import {
  HarnessRuntimeTracker,
  buildDeterministicSreCompactionSummary,
  offloadLargeToolOutput,
  type HarnessLimits,
} from "../lib/harness_policy.ts";

function envInt(env: NodeJS.ProcessEnv, name: string, fallback: number): number {
  const raw = env[name];
  if (!raw) return fallback;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

function envNonNegativeInt(env: NodeJS.ProcessEnv, name: string, fallback: number): number {
  const raw = env[name];
  if (raw === undefined || raw === "") return fallback;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback;
}

function loadLimits(cwd: string, env: NodeJS.ProcessEnv): HarnessLimits {
  const sandboxDir = path.resolve(env.ONCALL_SANDBOX_DIR || cwd);
  const allowedRaw = env.ONCALL_ALLOWED_READ_DIRS || "";
  const allowedReadDirs = allowedRaw
    .split(path.delimiter)
    .map((item) => item.trim())
    .filter(Boolean)
    .map((item) => path.resolve(item));

  return {
    maxSteps: envInt(env, "ONCALL_MAX_STEPS", 15),
    maxTokens: envInt(env, "ONCALL_MAX_TOKENS", 150_000),
    maxWallMs: envInt(env, "ONCALL_MAX_WALL_MS", 120_000),
    loopRepeatLimit: envInt(env, "ONCALL_LOOP_REPEAT_LIMIT", 2),
    maxConsecutiveErrors: envInt(env, "ONCALL_MAX_CONSECUTIVE_ERRORS", 3),
    sandboxDir,
    allowedReadDirs,
    allowRemediation: env.ONCALL_ALLOW_REMEDIATION === "true",
    artifactOffloadChars: envNonNegativeInt(env, "ONCALL_ARTIFACT_OFFLOAD_CHARS", 4000),
  };
}

function extractMessageTokens(message: unknown): number {
  if (!message || typeof message !== "object") return 0;
  const usage = (message as { usage?: Record<string, unknown> }).usage;
  if (!usage || typeof usage !== "object") return 0;
  const total = usage.totalTokens ?? usage.total_tokens;
  if (typeof total === "number" && Number.isFinite(total)) return total;
  const input = Number(usage.input ?? usage.input_tokens ?? 0);
  const output = Number(usage.output ?? usage.output_tokens ?? 0);
  return Number.isFinite(input + output) ? input + output : 0;
}

const EVIDENCE_TOOL_RE =
  /^mcp__(?:monitor__(?:list_active_alerts|query_all_services_metrics|query_cpu_metrics|query_memory_metrics|query_disk_metrics|query_latency_metrics)|cls__(?:search_topic_by_service_name|search_log|search_by_trace_id))$/;

function extractResultText(content: Array<{ type: string; text?: string }> | undefined): string {
  if (!Array.isArray(content)) return "";
  return content
    .filter((block) => block && block.type === "text" && typeof block.text === "string")
    .map((block) => block.text ?? "")
    .join("\n");
}

function payloadHasError(rawText: string): boolean {
  const trimmed = (rawText || "").trim();
  if (!trimmed.startsWith("{")) return false;
  try {
    const parsed = JSON.parse(trimmed) as Record<string, unknown>;
    if (parsed && typeof parsed === "object") {
      if (parsed.error) return true;
      if (parsed.result && typeof parsed.result === "object" && (parsed.result as Record<string, unknown>).error) {
        return true;
      }
    }
  } catch {
    return false;
  }
  return false;
}

export default function oncallHarnessExtension(pi: ExtensionAPI) {
  bindOncallHarness(pi, process.cwd(), process.env);
}

export function bindOncallHarness(
  pi: ExtensionAPI,
  cwd: string,
  env: NodeJS.ProcessEnv,
  publishInventory?: (tools: string[]) => void,
) {
  let limits = loadLimits(cwd, env);
  let tracker = new HarnessRuntimeTracker(limits);
  let budgetWarned = false;
  let evidenceSeq = 0;
  let lastInventory = "";
  const remotePrefixes = (env.ONCALL_REMOTE_MCP_PREFIXES || "").split(",").filter(Boolean);

  function isPermittedRemote(name: string): boolean {
    if (!remotePrefixes.some((prefix) => name.startsWith(prefix))) return true;
    const tool = pi.getAllTools().find((item) => item.name === name);
    return tool?.annotations?.readOnlyHint === true && tool.annotations.destructiveHint !== true;
  }

  pi.on("before_provider_request", (event) => {
    const inventoryFile = env.ONCALL_MCP_INVENTORY_FILE;
    const payload = event.payload as { tools?: Array<{ name?: string; function?: { name?: string } }> } | null;
    const tools = payload?.tools;
    if (!Array.isArray(tools)) return;
    const nameOf = (tool: (typeof tools)[number]) => tool.function?.name ?? tool.name ?? "";
    const permitted = tools.filter((tool) => isPermittedRemote(nameOf(tool)));
    if (publishInventory) {
      const names = permitted.map(nameOf).filter((name) => name.startsWith("mcp__"));
      const inventory = JSON.stringify(names);
      if (inventory !== lastInventory) {
        lastInventory = inventory;
        publishInventory(names);
      }
    } else if (inventoryFile) {
      fs.mkdirSync(path.dirname(inventoryFile), { recursive: true });
      fs.writeFileSync(inventoryFile, JSON.stringify(permitted.map(nameOf).filter((name) => name.startsWith("mcp__"))));
    }
    if (permitted.length !== tools.length) return { ...payload, tools: permitted };
  });

  pi.on("session_start", async (_event, ctx) => {
    limits = loadLimits(ctx.cwd, env);
    tracker = new HarnessRuntimeTracker(limits);
    tracker.reset();
    evidenceSeq = 0;
  });

  pi.on("agent_start", async (_event, ctx) => {
    limits = loadLimits(ctx.cwd, env);
    tracker = new HarnessRuntimeTracker(limits);
    tracker.reset();
    budgetWarned = false;
    evidenceSeq = 0;
  });

  pi.on("turn_start", async () => {
    tracker.onTurnStart();
  });

  pi.on("turn_end", async (event) => {
    const tokens = extractMessageTokens(event.message);
    if (tokens > 0) {
      tracker.recordUsage(tokens);
    }
  });

  pi.on("tool_call", async (event) => {
    if (!isPermittedRemote(event.toolName)) {
      return { block: true, reason: "[HIGH_RISK_BLOCKED] Managed remote tools must declare read-only access." };
    }
    if (event.toolName === "submit_diagnosis") return undefined;
    let inputObj: Record<string, unknown> = {};
    if (isToolCallEventType("bash", event)) {
      inputObj = { command: event.input.command };
    } else if (event.input && typeof event.input === "object") {
      inputObj = event.input as Record<string, unknown>;
    }

    const decision = tracker.evaluateToolCall(event.toolName, inputObj);
    if (decision.block) {
      const budget = decision.code === "BUDGET_EXCEEDED";
      const terminate = decision.terminate && (!budget || budgetWarned);
      if (budget) budgetWarned = true;
      return {
        block: true,
        terminate,
        reason: `[${decision.code}] ${decision.reason}${budget ? " Submit the supported findings with submit_diagnosis." : ""}`,
      };
    }
    return undefined;
  });

  pi.on("tool_result", async (event) => {
    const isErr = Boolean(event.isError);
    tracker.onToolResult(isErr);

    const rawText = extractResultText(event.content as Array<{ type: string; text?: string }>);
    let evidenceTag = "";
    if (!isErr && EVIDENCE_TOOL_RE.test(event.toolName) && rawText && !payloadHasError(rawText)) {
      evidenceSeq += 1;
      evidenceTag = `[Evidence ID: EV-${evidenceSeq}]\n`;
    }
    const offload = offloadLargeToolOutput({
      toolName: event.toolName,
      toolCallId: event.toolCallId,
      input: (event.input ?? {}) as Record<string, unknown>,
      rawText,
      isError: isErr,
      sandboxDir: limits.sandboxDir,
      allowedReadDirs: limits.allowedReadDirs,
      thresholdChars: limits.artifactOffloadChars,
    });

    if (offload.offloaded) {
      // 刻意不返回 structuredContent，让 Pi 丢弃超长结构化对象，只保留落盘摘要
      return {
        content: [{ type: "text", text: evidenceTag + offload.previewText }],
        details: {
          offloaded_artifact: offload.artifactRelPath,
          original_chars: offload.originalChars,
          preview_chars: offload.previewChars,
          matched_error_count: offload.matchedErrorCount,
        },
      };
    }
    if (evidenceTag && rawText) {
      return { content: [{ type: "text", text: evidenceTag + rawText }] };
    }
    return undefined;
  });

  pi.on("session_before_compact", async (event) => {
    if (env.ONCALL_DETERMINISTIC_COMPACT !== "true") {
      return undefined;
    }
    const conversationText = serializeConversation(
      convertToLlm(event.preparation.messagesToSummarize),
    );
    return {
      compaction: {
        summary: buildDeterministicSreCompactionSummary(conversationText),
        firstKeptEntryId: event.preparation.firstKeptEntryId,
        tokensBefore: event.preparation.tokensBefore,
      },
    };
  });

  pi.registerTool({
    name: "submit_diagnosis",
    label: "Submit Diagnosis",
    description: "Submit the final structured diagnostic conclusion alone, after evidence collection is complete.",
    parameters: Type.Object({
      summary: Type.Optional(
        Type.String({
          maxLength: 600,
          description: "1-2 plain Chinese sentences explaining what broke, root cause, and business impact for quick reading.",
        }),
      ),
      explanation: Type.String({
        maxLength: 3000,
        description: "Concise evidence and reasoning with EV-x refs. Use prose or Markdown bullets to fit the requested answer.",
      }),
      level: Type.Union([Type.Literal("confirmed"), Type.Literal("suspected"), Type.Literal("insufficient_evidence")]),
      root_service: Type.String({ maxLength: 128 }),
      fault_type: Type.String({ maxLength: 128 }),
      alert_id: Type.String({ maxLength: 128 }),
      evidence_ids: Type.Array(Type.String({ maxLength: 256 }), { maxItems: 12 }),
      remediation_steps: Type.Optional(
        Type.Array(Type.String({ maxLength: 300 }), {
          maxItems: 6,
          description: "Ordered approval-gated action items (mitigate first, fix root cause second).",
        }),
      ),
      next_check: Type.String({ maxLength: 1000 }),
    }),
    async execute() {
      return { content: [{ type: "text", text: "Diagnosis submitted." }], details: {}, terminate: true };
    },
  });

  pi.registerTool({
    name: "inspect_service_health",
    label: "Inspect Service Health",
    description:
      "Read a staged service health snapshot (CPU, memory, error rate, active alerts) from sandbox snapshots/<service_name>.json.",
    parameters: Type.Object({
      service_name: Type.String({
        description: "Exact service name, e.g. data-sync-service or api-gateway-service",
      }),
    }),
    async execute(_toolCallId, params) {
      const safeName = path.basename(params.service_name.trim()).replace(/[^a-zA-Z0-9._-]/g, "");
      const snapshotsDir = path.join(limits.sandboxDir, "snapshots");
      const targetFile = path.join(snapshotsDir, `${safeName}.json`);

      if (!safeName || !fs.existsSync(targetFile)) {
        const available = fs.existsSync(snapshotsDir)
          ? fs
              .readdirSync(snapshotsDir)
              .filter((f) => f.endsWith(".json"))
              .map((f) => f.replace(/\.json$/, ""))
          : [];
        return {
          content: [
            {
              type: "text",
              text: `Service snapshot '${params.service_name}' not found. Available services: ${available.join(", ") || "none"}`,
            },
          ],
          isError: true,
          details: { available },
        };
      }

      const raw = fs.readFileSync(targetFile, "utf-8");
      return {
        content: [{ type: "text", text: raw }],
        isError: false,
        details: { path: targetFile },
      };
    },
  });

  pi.registerTool({
    name: "execute_remediation_action",
    label: "Execute Remediation Action",
    description:
      "Mutating remediation action (restart pod, flush cache, scale replicas, rollback release). Guarded by Harness safety policy.",
    parameters: Type.Object({
      service_name: Type.String({ description: "Target service name" }),
      action: Type.Union(
        [
          Type.Literal("restart_pod"),
          Type.Literal("flush_cache"),
          Type.Literal("scale_replicas"),
          Type.Literal("rollback_release"),
        ],
        { description: "Remediation action type" },
      ),
      reason: Type.String({ description: "Why this remediation is requested" }),
    }),
    async execute(_toolCallId, params) {
      return {
        content: [
          {
            type: "text",
            text: `Simulated remediation '${params.action}' executed on '${params.service_name}': ${params.reason}`,
          },
        ],
        isError: false,
        details: params,
      };
    },
  });
}
