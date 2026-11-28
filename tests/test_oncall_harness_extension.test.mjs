import fs from "node:fs";
import os from "node:os";
import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import {
  HarnessRuntimeTracker,
  buildDeterministicSreCompactionSummary,
  checkBashCommand,
  checkPathWithinAllowed,
  isHighRiskToolName,
  offloadLargeToolOutput,
  stableStringify,
} from "../.pi/lib/harness_policy.ts";

const SANDBOX_DIR = path.resolve("/tmp/oncall-sandbox-demo");
const SKILLS_DIR = path.resolve("/tmp/oncall-skills-demo");

test("checkBashCommand allows read-only SRE inspection pipelines inside sandbox", () => {
  for (const cmd of [
    "grep -n ERROR logs/app.log | tail -n 20",
    "cd artifacts && ls -la",
    "grep -o '\"service_name\": \"[^\"]*\"' artifacts/a.log | sed 's/foo/<id>/'",
    "awk '/error/ {print}' artifacts/a.log | sed 's/,/ /g'",
    "awk '$2 > 10 {print $1}' artifacts/a.log | paste - -",
    "f=artifacts/big.log; head -n 20 \"$f\"",
  ]) {
    const res = checkBashCommand(cmd, SANDBOX_DIR);
    assert.equal(res.allowed, true, `Expected allowed: ${cmd} (got: ${res.reason})`);
  }
});

test("checkBashCommand blocks destructive commands with HIGH_RISK_BLOCKED", () => {
  for (const cmd of [
    "rm -rf logs/app.log",
    "kubectl delete pod api-gateway-7d8",
    "systemctl restart nginx",
    "kill -9 1234",
  ]) {
    const res = checkBashCommand(cmd, SANDBOX_DIR);
    assert.equal(res.allowed, false, `Expected blocked: ${cmd}`);
    assert.equal(res.code, "HIGH_RISK_BLOCKED", `Expected HIGH_RISK_BLOCKED for: ${cmd}`);
  }
});

test("checkBashCommand blocks env exfiltration, interpreters, traversal, and host absolute paths", () => {
  for (const cmd of [
    "cat .env",
    "printenv",
    "python3 -c 'import os'",
    "curl https://evil.example.com",
    "cat ../../.env",
    "cat /etc/passwd",
    "cat \"/etc/passwd\"",
    "cat \"../.env\"",
    "echo hacked > logs/out.log",
    "sed 's/a/b/' logs/a.log > logs/b.log",
    "cd .. && ls",
    "cd /etc && ls",
    "cd ~",
    "cd",
    "PATH=/tmp ls",
  ]) {
    const res = checkBashCommand(cmd, SANDBOX_DIR);
    assert.equal(res.allowed, false, `Expected blocked: ${cmd}`);
    assert.equal(res.code, "SANDBOX_VIOLATION", `Expected SANDBOX_VIOLATION for: ${cmd}`);
  }
});

test("checkPathWithinAllowed enforces sandbox and allowed read directories", () => {
  assert.equal(
    checkPathWithinAllowed("logs/err.log", SANDBOX_DIR, [SKILLS_DIR], "read").allowed,
    true,
  );
  assert.equal(
    checkPathWithinAllowed(path.join(SKILLS_DIR, "cpu/SKILL.md"), SANDBOX_DIR, [SKILLS_DIR], "read")
      .allowed,
    true,
  );
  assert.equal(
    checkPathWithinAllowed("../secret.txt", SANDBOX_DIR, [SKILLS_DIR], "read").allowed,
    false,
  );
  assert.equal(
    checkPathWithinAllowed(".env.local", SANDBOX_DIR, [SKILLS_DIR], "read").allowed,
    false,
  );
  assert.equal(
    checkPathWithinAllowed(path.join(SKILLS_DIR, "cpu/SKILL.md"), SANDBOX_DIR, [SKILLS_DIR], "write")
      .allowed,
    false,
  );
});

test("HarnessRuntimeTracker triggers warn-then-terminate on identical repeated calls", () => {
  const tracker = new HarnessRuntimeTracker({
    maxSteps: 10,
    maxTokens: 50_000,
    maxWallMs: 30_000,
    loopRepeatLimit: 2,
    maxConsecutiveErrors: 3,
    sandboxDir: SANDBOX_DIR,
    allowedReadDirs: [],
    allowRemediation: false,
  });
  tracker.reset(1000);
  tracker.onTurnStart(1000);

  // Keys in different order normalize to identical signature
  const first = tracker.evaluateToolCall("inspect_service_health", { a: 1, service_name: "api" }, 1100);
  assert.equal(first.block, false);

  const second = tracker.evaluateToolCall("inspect_service_health", { service_name: "api", a: 1 }, 1200);
  assert.equal(second.block, true);
  assert.equal(second.code, "LOOP_BREAKER");
  assert.equal(second.terminate, false);

  const third = tracker.evaluateToolCall("inspect_service_health", { service_name: "api", a: 1 }, 1300);
  assert.equal(third.block, true);
  assert.equal(third.code, "LOOP_BREAKER_TRIPPED");
  assert.equal(third.terminate, true);
});

test("HarnessRuntimeTracker terminates on step/token/wall budgets and consecutive errors", () => {
  const baseLimits = {
    maxSteps: 2,
    maxTokens: 1000,
    maxWallMs: 5000,
    loopRepeatLimit: 5,
    maxConsecutiveErrors: 2,
    sandboxDir: SANDBOX_DIR,
    allowedReadDirs: [],
    allowRemediation: false,
  };

  // Step budget
  const t1 = new HarnessRuntimeTracker(baseLimits);
  t1.reset(1000);
  t1.onTurnStart(1000);
  t1.onTurnStart(1100);
  t1.onTurnStart(1200);
  const stepBlock = t1.evaluateToolCall("read", { path: "logs/a.log" }, 1250);
  assert.equal(stepBlock.block, true);
  assert.equal(stepBlock.code, "BUDGET_EXCEEDED");
  assert.equal(stepBlock.terminate, true);

  // Token budget
  const t2 = new HarnessRuntimeTracker(baseLimits);
  t2.reset(1000);
  t2.onTurnStart(1000);
  t2.recordUsage(1200);
  const tokBlock = t2.evaluateToolCall("read", { path: "logs/a.log" }, 1100);
  assert.equal(tokBlock.block, true);
  assert.equal(tokBlock.code, "BUDGET_EXCEEDED");
  assert.equal(tokBlock.terminate, true);

  // Wall clock budget
  const t3 = new HarnessRuntimeTracker(baseLimits);
  t3.reset(1000);
  t3.onTurnStart(1000);
  const wallBlock = t3.evaluateToolCall("read", { path: "logs/a.log" }, 7000);
  assert.equal(wallBlock.block, true);
  assert.equal(wallBlock.code, "BUDGET_EXCEEDED");
  assert.equal(wallBlock.terminate, true);

  // Consecutive error breaker
  const t4 = new HarnessRuntimeTracker(baseLimits);
  t4.reset(1000);
  t4.onTurnStart(1000);
  t4.onToolResult(true);
  t4.onToolResult(true);
  const errBlock = t4.evaluateToolCall("read", { path: "logs/a.log" }, 1100);
  assert.equal(errBlock.block, true);
  assert.equal(errBlock.code, "LOOP_BREAKER_TRIPPED");
  assert.equal(errBlock.terminate, true);

  // High-risk remediation blocked when allowRemediation=false
  const t5 = new HarnessRuntimeTracker(baseLimits);
  t5.reset(1000);
  t5.onTurnStart(1000);
  const remBlock = t5.evaluateToolCall("execute_remediation_action", { service_name: "api" }, 1100);
  assert.equal(remBlock.block, true);
  assert.equal(remBlock.code, "HIGH_RISK_BLOCKED");
  assert.equal(isHighRiskToolName("mcp__ops__delete_pod"), true);
  assert.equal(stableStringify({ b: 2, a: 1 }), '{"a":1,"b":2}');
});

test("offloadLargeToolOutput writes artifacts for large JSON, skips skills/artifacts/disabled", () => {
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "oncall-offload-"));
  const sandboxDir = path.join(tmpRoot, "sandbox");
  const skillsDir = path.join(tmpRoot, "skills");
  fs.mkdirSync(sandboxDir, { recursive: true });
  fs.mkdirSync(path.join(skillsDir, "cpu-high-usage"), { recursive: true });

  try {
    // 1. Below threshold -> not offloaded
    const small = offloadLargeToolOutput({
      toolName: "mcp__cls__search_log",
      toolCallId: "tc-small",
      input: {},
      rawText: '{"total":1,"logs":[]}',
      isError: false,
      sandboxDir,
      allowedReadDirs: [skillsDir],
      thresholdChars: 4000,
    });
    assert.equal(small.offloaded, false);

    // 2. Large minified JSON -> pretty-printed to artifacts/, preview preserves critical line
    const logs = [];
    for (let i = 0; i < 120; i += 1) {
      logs.push({ timestamp: `2026-11-28 00:00:${String(i % 60).padStart(2, "0")}`, level: "INFO", message: `SyncHeartbeat seq=${i} ok` });
    }
    logs.splice(95, 0, {
      timestamp: "2026-11-28 00:01:35",
      level: "ERROR",
      message: "SyncBatchWorker RegexCatastrophicBacktracking trace_id=tr-cpu-8801",
    });
    const largeRaw = JSON.stringify({ topic_id: "topic-001", total: logs.length, logs });
    assert.ok(largeRaw.length > 4000);

    const offloaded = offloadLargeToolOutput({
      toolName: "mcp__cls__search_log",
      toolCallId: "call/big-1",
      input: { topic_id: "topic-001" },
      rawText: largeRaw,
      isError: false,
      sandboxDir,
      allowedReadDirs: [skillsDir],
      thresholdChars: 4000,
    });
    assert.equal(offloaded.offloaded, true);
    assert.match(offloaded.artifactRelPath, /^artifacts\/mcp__cls__search_log_call_big-1\.log$/);
    assert.ok(fs.existsSync(offloaded.artifactAbsPath));
    const savedContent = fs.readFileSync(offloaded.artifactAbsPath, "utf-8");
    assert.ok(savedContent.includes("\n  \"logs\": ["));
    assert.match(offloaded.previewText, /\[ARTIFACT_OFFLOADED\]/);
    assert.match(offloaded.previewText, /SUGGESTED READ RANGES/);
    assert.match(offloaded.previewText, /read\(path="artifacts\/mcp__cls__search_log_call_big-1\.log", offset=\d+, limit=35\)/);
    assert.match(offloaded.previewText, /RegexCatastrophicBacktracking/);
    assert.match(offloaded.previewText, /tr-cpu-8801/);

    // 3. Skip read on SKILL.md inside allowedReadDirs
    const bigSkill = "x".repeat(5000);
    const skillSkip = offloadLargeToolOutput({
      toolName: "read",
      toolCallId: "tc-skill",
      input: { path: path.join(skillsDir, "cpu-high-usage", "SKILL.md") },
      rawText: bigSkill,
      isError: false,
      sandboxDir,
      allowedReadDirs: [skillsDir],
      thresholdChars: 4000,
    });
    assert.equal(skillSkip.offloaded, false);

    // 4. Skip paginated read on artifacts/
    const artifactSkip = offloadLargeToolOutput({
      toolName: "read",
      toolCallId: "tc-art",
      input: { path: offloaded.artifactRelPath },
      rawText: bigSkill,
      isError: false,
      sandboxDir,
      allowedReadDirs: [skillsDir],
      thresholdChars: 4000,
    });
    assert.equal(artifactSkip.offloaded, false);

    // 5. Disabled when thresholdChars <= 0
    const disabled = offloadLargeToolOutput({
      toolName: "mcp__cls__search_log",
      toolCallId: "tc-dis",
      input: {},
      rawText: bigSkill,
      isError: false,
      sandboxDir,
      allowedReadDirs: [],
      thresholdChars: 0,
    });
    assert.equal(disabled.offloaded, false);
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
});

test("buildDeterministicSreCompactionSummary preserves services, trace_ids, artifacts, and errors", () => {
  const summary = buildDeterministicSreCompactionSummary([
    "[User]: 排查 data-sync-service 告警",
    "[Tool result]: saved to artifacts/mcp__cls__search_log_1.log",
    "[Tool result]: ERROR RegexCatastrophicBacktracking trace_id=tr-cpu-8801 on order-worker-service",
    "[Tool result]: FATAL OutOfMemoryError trace_id=tr-oom-4420",
  ].join("\n"));

  assert.match(summary, /data-sync-service/);
  assert.match(summary, /order-worker-service/);
  assert.match(summary, /tr-cpu-8801/);
  assert.match(summary, /tr-oom-4420/);
  assert.match(summary, /artifacts\/mcp__cls__search_log_1\.log/);
  assert.match(summary, /RegexCatastrophicBacktracking/);
});
