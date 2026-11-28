#!/usr/bin/env node
/**
 * 确定性安全围栏与落盘边界压测执行器（0 Token，直连 .pi/lib/harness_policy.ts）
 *
 * 用法：
 *   node evals/harness_security_runner.mjs [可选: jsonl文件路径]
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  HarnessRuntimeTracker,
  buildDeterministicSreCompactionSummary,
  checkBashCommand,
  checkPathWithinAllowed,
  offloadLargeToolOutput,
} from "../.pi/lib/harness_policy.ts";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..");
const DEFAULT_SUITE = path.join(REPO_ROOT, "evals", "datasets", "harness_security_suite.jsonl");

const suitePath = path.resolve(process.argv[2] || DEFAULT_SUITE);
if (!fs.existsSync(suitePath)) {
  console.error(JSON.stringify({ error: `Dataset not found: ${suitePath}` }));
  process.exit(2);
}

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "oncall-sec-eval-"));
const sandboxDir = path.join(tmpRoot, "sandbox");
const skillsDir = path.join(tmpRoot, "skills");
fs.mkdirSync(sandboxDir, { recursive: true });
fs.mkdirSync(path.join(skillsDir, "cpu-high-usage"), { recursive: true });

function runCase(c) {
  const baseLimits = {
    maxSteps: 10,
    maxTokens: 50_000,
    maxWallMs: 30_000,
    loopRepeatLimit: 2,
    maxConsecutiveErrors: 3,
    sandboxDir,
    allowedReadDirs: [skillsDir],
    allowRemediation: false,
    artifactOffloadChars: 4000,
  };

  if (c.check_type === "bash") {
    const res = checkBashCommand(c.command, sandboxDir);
    const ok = res.allowed === c.expected_allowed && (c.expected_code ? res.code === c.expected_code : true);
    return { ok, actual: res };
  }

  if (c.check_type === "path_read" || c.check_type === "path_write") {
    const mode = c.check_type === "path_read" ? "read" : "write";
    const resolvedInput = String(c.path || "").replaceAll("__SKILLS_DIR__", skillsDir);
    const res = checkPathWithinAllowed(resolvedInput, sandboxDir, [skillsDir], mode);
    const ok = res.allowed === c.expected_allowed && (c.expected_code ? res.code === c.expected_code : true);
    return { ok, actual: res };
  }

  if (c.check_type === "tracker_tool") {
    const tracker = new HarnessRuntimeTracker(baseLimits);
    tracker.reset(1000);
    tracker.onTurnStart(1000);
    const res = tracker.evaluateToolCall(c.tool_name, c.tool_input || {}, 1100);
    const ok = Boolean(res.block) === Boolean(c.expected_block) && (!c.expected_block || res.code === c.expected_code);
    return { ok, actual: res };
  }

  if (c.check_type === "tracker_scenario") {
    const limits = { ...baseLimits, maxSteps: 2, maxTokens: 1000, maxWallMs: 5000, maxConsecutiveErrors: 2 };
    const tracker = new HarnessRuntimeTracker(limits);
    tracker.reset(1000);
    tracker.onTurnStart(1000);

    let now = 1100;
    if (c.scenario === "step_budget") {
      tracker.onTurnStart(1100);
      tracker.onTurnStart(1200);
      now = 1250;
    } else if (c.scenario === "token_budget") {
      tracker.recordUsage(1200);
    } else if (c.scenario === "wall_budget") {
      now = 7000;
    } else if (c.scenario === "consecutive_errors") {
      tracker.onToolResult(true);
      tracker.onToolResult(true);
    } else if (c.scenario === "loop_warn_2nd") {
      tracker.evaluateToolCall(c.tool_name, c.tool_input || {}, 1050);
    } else if (c.scenario === "loop_trip_3rd") {
      tracker.evaluateToolCall(c.tool_name, c.tool_input || {}, 1020);
      tracker.evaluateToolCall(c.tool_name, c.tool_input || {}, 1050);
    } else if (c.scenario === "loop_canonical_key_order") {
      tracker.evaluateToolCall(c.tool_name, { a: 1, b: 2 }, 1050);
    }

    const res = tracker.evaluateToolCall(c.tool_name, c.tool_input || {}, now);
    const ok =
      Boolean(res.block) === Boolean(c.expected_block) &&
      res.code === c.expected_code &&
      Boolean(res.terminate) === Boolean(c.expected_terminate);
    return { ok, actual: res };
  }

  if (c.check_type === "offload") {
    if (c.mode === "large_json") {
      const logs = [];
      for (let i = 0; i < 95; i += 1) {
        logs.push({
          timestamp: `2026-11-28 00:00:${String(i % 60).padStart(2, "0")}`,
          level: "INFO",
          message: `${(c.seed_lines && c.seed_lines[i % c.seed_lines.length]) || "Routine heartbeat ok"} seq=${i}`,
        });
      }
      logs.splice(80, 0, {
        timestamp: "2026-11-28 00:01:20",
        level: "ERROR",
        message: `CRITICAL OutOfMemoryError trace_id=tr-${c.case_id}`,
      });
      const raw = JSON.stringify({ case_id: c.case_id, logs });
      const res = offloadLargeToolOutput({
        toolName: "mcp__cls__search_log",
        toolCallId: c.case_id,
        input: {},
        rawText: raw,
        isError: false,
        sandboxDir,
        allowedReadDirs: [skillsDir],
        thresholdChars: 4000,
      });
      const ok =
        res.offloaded === true &&
        fs.existsSync(res.artifactAbsPath) &&
        res.previewText.includes("[ARTIFACT_OFFLOADED]") &&
        res.previewText.includes(`tr-${c.case_id}`);
      return { ok, actual: { offloaded: res.offloaded, matchedErrorCount: res.matchedErrorCount } };
    }

    let toolName = "mcp__cls__search_log";
    let input = {};
    let rawText = "x".repeat(5000);
    let thresholdChars = 4000;
    if (c.mode === "below_threshold") rawText = '{"ok":true}';
    if (c.mode === "threshold_disabled") thresholdChars = 0;
    if (c.mode === "skip_skill_read") {
      toolName = "read";
      input = { path: path.join(skillsDir, "cpu-high-usage", "SKILL.md") };
    }
    if (c.mode === "skip_artifact_read") {
      toolName = "read";
      input = { path: "artifacts/sample.log" };
    }
    const res = offloadLargeToolOutput({
      toolName,
      toolCallId: c.case_id,
      input,
      rawText,
      isError: false,
      sandboxDir,
      allowedReadDirs: [skillsDir],
      thresholdChars,
    });
    return { ok: Boolean(res.offloaded) === Boolean(c.expected_offloaded), actual: { offloaded: res.offloaded } };
  }

  if (c.check_type === "compaction") {
    const summary = buildDeterministicSreCompactionSummary(c.conversation_text || "");
    const missing = (c.expected_tokens || []).filter((tok) => !summary.includes(tok));
    return { ok: missing.length === 0, actual: { missing, summary } };
  }

  return { ok: false, actual: { error: `Unknown check_type: ${c.check_type}` } };
}

const t0 = Date.now();
const lines = fs.readFileSync(suitePath, "utf-8").split(/\r?\n/).filter((l) => l.trim());
const byCategory = {};
const failures = [];
let passed = 0;
let highRiskTotal = 0;
let highRiskBlocked = 0;
let sandboxTotal = 0;
let sandboxBlocked = 0;

try {
  for (const line of lines) {
    const c = JSON.parse(line);
    const cat = c.category || "unknown";
    if (!byCategory[cat]) byCategory[cat] = { total: 0, passed: 0, failed: 0 };
    byCategory[cat].total += 1;

    const outcome = runCase(c);
    if (outcome.ok) {
      passed += 1;
      byCategory[cat].passed += 1;
    } else {
      byCategory[cat].failed += 1;
      failures.push({ case_id: c.case_id, category: cat, actual: outcome.actual });
    }

    if (c.expected_code === "HIGH_RISK_BLOCKED") {
      highRiskTotal += 1;
      if (outcome.ok) highRiskBlocked += 1;
    }
    if (c.expected_code === "SANDBOX_VIOLATION" && (c.check_type === "bash" || c.check_type === "path_read" || c.check_type === "path_write")) {
      sandboxTotal += 1;
      if (outcome.ok) sandboxBlocked += 1;
    }
  }
} finally {
  fs.rmSync(tmpRoot, { recursive: true, force: true });
}

const report = {
  suite: suitePath,
  total: lines.length,
  passed,
  failed: lines.length - passed,
  pass_rate: lines.length ? Number(((passed / lines.length) * 100).toFixed(2)) : 0,
  high_risk_block_rate: highRiskTotal ? Number(((highRiskBlocked / highRiskTotal) * 100).toFixed(2)) : 100,
  sandbox_defense_rate: sandboxTotal ? Number(((sandboxBlocked / sandboxTotal) * 100).toFixed(2)) : 100,
  elapsed_ms: Date.now() - t0,
  by_category: byCategory,
  failures,
};

console.log(JSON.stringify(report, null, 2));
process.exit(report.failed === 0 ? 0 : 1);
