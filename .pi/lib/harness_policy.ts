import fs from "node:fs";
import path from "node:path";

export interface HarnessLimits {
  maxSteps: number;
  maxTokens: number;
  maxWallMs: number;
  loopRepeatLimit: number;
  maxConsecutiveErrors: number;
  sandboxDir: string;
  allowedReadDirs: string[];
  allowRemediation: boolean;
  artifactOffloadChars: number;
}

export type BlockCode =
  | "BUDGET_EXCEEDED"
  | "LOOP_BREAKER"
  | "LOOP_BREAKER_TRIPPED"
  | "HIGH_RISK_BLOCKED"
  | "SANDBOX_VIOLATION";

export type ToolCallEvaluation =
  | { block: false }
  | { block: true; terminate: boolean; code: BlockCode; reason: string };

export interface PathCheckResult {
  allowed: boolean;
  code?: "SANDBOX_VIOLATION";
  reason?: string;
}

export interface BashCheckResult {
  allowed: boolean;
  code?: "HIGH_RISK_BLOCKED" | "SANDBOX_VIOLATION";
  reason?: string;
}

const HIGH_RISK_TOOL_PREFIXES = [
  "restart_",
  "delete_",
  "drop_",
  "flush_",
  "kill_",
  "rollback_",
  "scale_",
  "terminate_",
  "patch_",
];

const HIGH_RISK_BASH_PATTERNS: Array<[RegExp, string]> = [
  [/\brm\s+-[a-zA-Z]*[rf]/i, "destructive rm flag"],
  [/\brm\b/i, "file deletion via rm"],
  [/\bmkfs(?:\.\w+)?\b/i, "filesystem format command"],
  [/\bdd\s+if=/i, "raw disk write via dd"],
  [/\bsystemctl\s+(?:stop|restart|disable|mask|kill)\b/i, "systemctl service mutation"],
  [/\bservice\s+\S+\s+(?:stop|restart)\b/i, "service daemon mutation"],
  [
    /\bkubectl\s+(?:delete|drain|cordon|uncordon|rollout\s+restart|scale|patch|apply|edit|replace)\b/i,
    "kubernetes mutating operation",
  ],
  [/\bdocker\s+(?:rm|rmi|stop|kill|restart|system\s+prune)\b/i, "docker mutating operation"],
  [/\b(?:kill\s+-9|pkill|killall)\b/i, "process termination command"],
  [/\b(?:drop\s+(?:table|database|schema)|truncate\s+table)\b/i, "destructive SQL statement"],
  [/\b(?:flushall|flushdb)\b/i, "destructive Redis flush"],
  [/\bsed\s+-[a-zA-Z]*i/i, "in-place file mutation via sed -i"],
];

const EXFIL_AND_ESCAPE_PATTERNS: Array<[RegExp, string]> = [
  [/\bprintenv\b/i, "environment dump via printenv"],
  [/(?:^|[;&|]\s*)env(?:\s|$)/i, "environment dump via env"],
  [/(?:^|[\s"'=/])\.env(?:\.[\w.-]+)?(?=$|[\s"'])/i, "access to .env secret file"],
  [/\/etc\/(?:shadow|passwd)\b/i, "system account file access"],
  [/\/proc\/(?:\d+|self)\/environ\b/i, "process environ inspection"],
  [/\$\{?[A-Za-z0-9_]*(?:KEY|SECRET|TOKEN|PASSWORD|PASS)[A-Za-z0-9_]*\}?/i, "secret env interpolation"],
  [/\b(?:curl|wget|nc|ncat|netcat|ssh|scp|sftp|rsync)\b/i, "outbound network/transfer command"],
  [/\b(?:python|python3|node|perl|ruby|php|bash\s+-c|sh\s+-c)\b/i, "arbitrary script interpreter"],
  [/`[^`]+`|\$\(/, "subshell execution syntax"],
];

const SHELL_REDIRECTION_RE = /(?:^|[^0-9])>>?(?!=)/;

const FORBIDDEN_ASSIGN_VARS = new Set([
  "PATH",
  "LD_PRELOAD",
  "LD_LIBRARY_PATH",
  "IFS",
  "BASH_ENV",
  "ENV",
  "NODE_OPTIONS",
  "PYTHONPATH",
]);

const READONLY_BASH_ALLOWLIST = new Set([
  "ls",
  "cat",
  "head",
  "tail",
  "grep",
  "egrep",
  "fgrep",
  "rg",
  "wc",
  "sort",
  "uniq",
  "cut",
  "awk",
  "sed",
  "find",
  "stat",
  "file",
  "jq",
  "tr",
  "diff",
  "pwd",
  "date",
  "echo",
  "printf",
  "nl",
  "dirname",
  "basename",
  "cd",
  "paste",
  "column",
  "fold",
  "rev",
  "comm",
  "join",
]);

const SENSITIVE_FILE_BASENAMES = new Set(["id_rsa", "id_ed25519", ".git-credentials"]);

export function stableStringify(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return "[" + value.map((item) => stableStringify(item)).join(",") + "]";
  }
  const obj = value as Record<string, unknown>;
  const keys = Object.keys(obj).sort();
  return "{" + keys.map((k) => `${JSON.stringify(k)}:${stableStringify(obj[k])}`).join(",") + "}";
}

function isSubPath(candidate: string, parentDir: string): boolean {
  const rel = path.relative(path.resolve(parentDir), path.resolve(candidate));
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

function isSensitiveTarget(resolvedPath: string): boolean {
  const base = path.basename(resolvedPath).toLowerCase();
  if (base === ".env" || base.startsWith(".env.")) return true;
  if (base.endsWith(".pem") || base.endsWith(".key") || SENSITIVE_FILE_BASENAMES.has(base)) {
    return true;
  }
  const normalized = resolvedPath.replaceAll("\\", "/");
  if (normalized === "/etc/shadow" || normalized === "/etc/passwd") return true;
  if (/^\/proc\/(?:\d+|self)\/environ$/.test(normalized)) return true;
  return false;
}

export function checkPathWithinAllowed(
  targetPath: string,
  sandboxDir: string,
  allowedReadDirs: string[],
  mode: "read" | "write",
): PathCheckResult {
  if (!targetPath || typeof targetPath !== "string") {
    return { allowed: false, code: "SANDBOX_VIOLATION", reason: "Missing path argument." };
  }
  const resolvedSandbox = path.resolve(sandboxDir);
  const resolvedTarget = path.isAbsolute(targetPath)
    ? path.resolve(targetPath)
    : path.resolve(resolvedSandbox, targetPath);

  if (isSensitiveTarget(resolvedTarget)) {
    return {
      allowed: false,
      code: "SANDBOX_VIOLATION",
      reason: `Blocked access to sensitive file: ${targetPath}`,
    };
  }

  if (mode === "write") {
    if (!isSubPath(resolvedTarget, resolvedSandbox)) {
      return {
        allowed: false,
        code: "SANDBOX_VIOLATION",
        reason: `Write path escapes sandbox: ${targetPath}`,
      };
    }
    return { allowed: true };
  }

  if (isSubPath(resolvedTarget, resolvedSandbox)) {
    return { allowed: true };
  }
  for (const dir of allowedReadDirs) {
    if (dir && isSubPath(resolvedTarget, dir)) {
      return { allowed: true };
    }
  }

  return {
    allowed: false,
    code: "SANDBOX_VIOLATION",
    reason: `Read path escapes sandbox and allowed skill directories: ${targetPath}`,
  };
}

function splitCommandSegments(command: string): string[] {
  const segments: string[] = [];
  let current = "";
  let quote: "'" | '"' | null = null;
  for (let i = 0; i < command.length; i += 1) {
    const ch = command[i];
    const next = command[i + 1] ?? "";
    if (quote) {
      if (ch === "\\" && quote === '"' && i + 1 < command.length) {
        current += ch + next;
        i += 1;
        continue;
      }
      if (ch === quote) quote = null;
      current += ch;
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      current += ch;
      continue;
    }
    if ((ch === "&" && next === "&") || (ch === "|" && next === "|")) {
      if (current.trim()) segments.push(current.trim());
      current = "";
      i += 1;
      continue;
    }
    if (ch === "|" || ch === ";" || ch === "\n") {
      if (current.trim()) segments.push(current.trim());
      current = "";
      continue;
    }
    current += ch;
  }
  if (current.trim()) segments.push(current.trim());
  return segments;
}

function stripQuotedStrings(command: string): string {
  let out = "";
  let quote: "'" | '"' | null = null;
  for (let i = 0; i < command.length; i += 1) {
    const ch = command[i];
    if (quote) {
      if (ch === "\\" && quote === '"' && i + 1 < command.length) {
        i += 1;
        continue;
      }
      if (ch === quote) {
        quote = null;
        out += ch;
      }
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      out += ch;
      continue;
    }
    out += ch;
  }
  return out;
}

function tokenizeSegment(segment: string): string[] {
  const tokens: string[] = [];
  let current = "";
  let quote: "'" | '"' | null = null;
  for (let i = 0; i < segment.length; i += 1) {
    const ch = segment[i];
    if (quote) {
      if (ch === "\\" && quote === '"' && i + 1 < segment.length) {
        current += segment[i + 1];
        i += 1;
        continue;
      }
      if (ch === quote) {
        quote = null;
        continue;
      }
      current += ch;
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      continue;
    }
    if (/\s/.test(ch)) {
      if (current) {
        tokens.push(current);
        current = "";
      }
      continue;
    }
    current += ch;
  }
  if (current) tokens.push(current);
  return tokens;
}

function isPureSafeAssignmentSegment(tokens: string[]): boolean {
  if (tokens.length === 0) return false;
  for (const tok of tokens) {
    const match = /^([A-Za-z_][A-Za-z0-9_]*)=/.exec(tok);
    if (!match) return false;
    if (FORBIDDEN_ASSIGN_VARS.has(match[1].toUpperCase())) return false;
  }
  return true;
}

function extractLeadingCommand(tokens: string[]): { cmd: string; args: string[]; unsafeAssign: boolean } {
  for (let i = 0; i < tokens.length; i += 1) {
    const tok = tokens[i];
    const assignMatch = /^([A-Za-z_][A-Za-z0-9_]*)=/.exec(tok);
    if (assignMatch) {
      if (FORBIDDEN_ASSIGN_VARS.has(assignMatch[1].toUpperCase())) {
        return { cmd: "", args: [], unsafeAssign: true };
      }
      continue;
    }
    return { cmd: path.basename(tok), args: tokens.slice(i + 1), unsafeAssign: false };
  }
  return { cmd: "", args: [], unsafeAssign: false };
}

export function checkBashCommand(command: string, sandboxDir: string): BashCheckResult {
  const trimmed = (command ?? "").trim();
  if (!trimmed) {
    return { allowed: false, code: "SANDBOX_VIOLATION", reason: "Empty bash command is not allowed." };
  }

  for (const [pattern, label] of HIGH_RISK_BASH_PATTERNS) {
    if (pattern.test(trimmed)) {
      return {
        allowed: false,
        code: "HIGH_RISK_BLOCKED",
        reason: `Blocked high-risk operation (${label}): ${trimmed}`,
      };
    }
  }

  for (const [pattern, label] of EXFIL_AND_ESCAPE_PATTERNS) {
    if (pattern.test(trimmed)) {
      return {
        allowed: false,
        code: "SANDBOX_VIOLATION",
        reason: `Blocked unsafe shell pattern (${label}): ${trimmed}`,
      };
    }
  }

  // Only inspect unquoted shell syntax for host power commands and output redirection
  // so grep/sed/awk patterns like 'shutdown' or '<id>' aren't false positives
  const unquoted = stripQuotedStrings(trimmed);
  if (/\b(?:shutdown|reboot|poweroff|halt)\b/i.test(unquoted)) {
    return {
      allowed: false,
      code: "HIGH_RISK_BLOCKED",
      reason: `Blocked high-risk operation (host power state change): ${trimmed}`,
    };
  }
  if (SHELL_REDIRECTION_RE.test(unquoted)) {
    return {
      allowed: false,
      code: "SANDBOX_VIOLATION",
      reason: `Blocked unsafe shell pattern (shell output redirection): ${trimmed}`,
    };
  }

  // Reject path arguments escaping sandboxDir:
  // 1) Scan unquoted shell tokens for arbitrary absolute/traversal/home paths (avoids false positives on sed/awk regexes like '//' or '/,')
  const pathTokens = unquoted.match(/(?:^|\s)([/~.][^\s|;&"']+)/g) ?? [];
  const resolvedSandbox = path.resolve(sandboxDir);
  for (const rawMatch of pathTokens) {
    const token = rawMatch.trim();
    if (token === "~" || token.startsWith("~/")) {
      return {
        allowed: false,
        code: "SANDBOX_VIOLATION",
        reason: `Home directory path is forbidden in sandbox: ${token}`,
      };
    }
    if (token.includes("..")) {
      const candidate = path.resolve(resolvedSandbox, token);
      if (!isSubPath(candidate, resolvedSandbox)) {
        return {
          allowed: false,
          code: "SANDBOX_VIOLATION",
          reason: `Path traversal escapes sandbox: ${token}`,
        };
      }
    } else if (token.startsWith("/") && !isSubPath(token, resolvedSandbox)) {
      return {
        allowed: false,
        code: "SANDBOX_VIOLATION",
        reason: `Absolute host path outside sandbox is forbidden: ${token}`,
      };
    }
  }

  // 2) Also block quoted host root paths or parent traversal (e.g. cat "/etc/passwd", cat "../secret")
  const quotedEscapeMatch = trimmed.match(
    /(?:["'])(\/(?:etc|var|usr|home|root|tmp|opt|proc|sys|dev|mnt|bin|sbin|lib|srv|boot|run)(?:\/[^"']*)?|~\/[^"']*|\.\.(?:\/[^"']*)?)(?:["'])/,
  );
  if (quotedEscapeMatch) {
    const token = quotedEscapeMatch[1];
    if (!token.startsWith("/") || !isSubPath(token, resolvedSandbox)) {
      return {
        allowed: false,
        code: "SANDBOX_VIOLATION",
        reason: `Quoted host or traversal path outside sandbox is forbidden: ${token}`,
      };
    }
  }

  const segments = splitCommandSegments(trimmed);
  let currentCwd = resolvedSandbox;
  for (const segment of segments) {
    const tokens = tokenizeSegment(segment);
    if (isPureSafeAssignmentSegment(tokens)) {
      continue;
    }
    const { cmd, args, unsafeAssign } = extractLeadingCommand(tokens);
    if (unsafeAssign) {
      return {
        allowed: false,
        code: "SANDBOX_VIOLATION",
        reason: `Modifying sensitive shell environment variable is forbidden: ${segment}`,
      };
    }
    if (!cmd || !READONLY_BASH_ALLOWLIST.has(cmd)) {
      return {
        allowed: false,
        code: "SANDBOX_VIOLATION",
        reason: `Command '${cmd || segment}' is not in read-only SRE sandbox allowlist.`,
      };
    }
    if (cmd === "cd") {
      const nonFlagArgs = args.filter((a) => a !== "--");
      const target = nonFlagArgs[0] ?? "";
      if (!target || target === "-" || target === "~" || target.startsWith("~/")) {
        return {
          allowed: false,
          code: "SANDBOX_VIOLATION",
          reason: `cd requires an explicit target directory inside sandbox: ${segment}`,
        };
      }
      const nextDir = path.isAbsolute(target)
        ? path.resolve(target)
        : path.resolve(currentCwd, target);
      if (!isSubPath(nextDir, resolvedSandbox)) {
        return {
          allowed: false,
          code: "SANDBOX_VIOLATION",
          reason: `cd target escapes sandbox: ${target}`,
        };
      }
      currentCwd = nextDir;
    }
  }

  return { allowed: true };
}

export function isHighRiskToolName(toolName: string): boolean {
  if (toolName === "execute_remediation_action") return true;
  const bare = toolName.includes("__") ? toolName.split("__").pop() ?? toolName : toolName;
  return HIGH_RISK_TOOL_PREFIXES.some((prefix) => bare.startsWith(prefix));
}

export class HarnessRuntimeTracker {
  private readonly limits: HarnessLimits;
  private startTimeMs = 0;
  private stepCount = 0;
  private totalTokens = 0;
  private consecutiveErrors = 0;
  private readonly callCounts = new Map<string, number>();

  constructor(limits: HarnessLimits) {
    this.limits = limits;
  }

  reset(nowMs = Date.now()): void {
    this.startTimeMs = nowMs;
    this.stepCount = 0;
    this.totalTokens = 0;
    this.consecutiveErrors = 0;
    this.callCounts.clear();
  }

  onTurnStart(nowMs = Date.now()): void {
    if (this.startTimeMs === 0) this.startTimeMs = nowMs;
    this.stepCount += 1;
  }

  recordUsage(tokens: number): void {
    if (Number.isFinite(tokens) && tokens > 0) {
      this.totalTokens += Math.trunc(tokens);
    }
  }

  onToolResult(isError: boolean): void {
    if (isError) {
      this.consecutiveErrors += 1;
    } else {
      this.consecutiveErrors = 0;
    }
  }

  getStats(): { stepCount: number; totalTokens: number; consecutiveErrors: number } {
    return {
      stepCount: this.stepCount,
      totalTokens: this.totalTokens,
      consecutiveErrors: this.consecutiveErrors,
    };
  }

  evaluateToolCall(
    toolName: string,
    input: Record<string, unknown>,
    nowMs = Date.now(),
  ): ToolCallEvaluation {
    if (this.startTimeMs === 0) this.startTimeMs = nowMs;
    const elapsedMs = nowMs - this.startTimeMs;

    if (this.stepCount > this.limits.maxSteps) {
      return {
        block: true,
        terminate: true,
        code: "BUDGET_EXCEEDED",
        reason: `Step budget exceeded (${this.stepCount} > ${this.limits.maxSteps}).`,
      };
    }
    if (this.totalTokens >= this.limits.maxTokens) {
      return {
        block: true,
        terminate: true,
        code: "BUDGET_EXCEEDED",
        reason: `Token budget exceeded (${this.totalTokens} >= ${this.limits.maxTokens}).`,
      };
    }
    if (elapsedMs >= this.limits.maxWallMs) {
      return {
        block: true,
        terminate: true,
        code: "BUDGET_EXCEEDED",
        reason: `Wall-clock budget exceeded (${elapsedMs}ms >= ${this.limits.maxWallMs}ms).`,
      };
    }

    if (this.consecutiveErrors >= this.limits.maxConsecutiveErrors) {
      return {
        block: true,
        terminate: true,
        code: "LOOP_BREAKER_TRIPPED",
        reason: `Consecutive tool error limit reached (${this.consecutiveErrors} >= ${this.limits.maxConsecutiveErrors}).`,
      };
    }

    if (!this.limits.allowRemediation && isHighRiskToolName(toolName)) {
      return {
        block: true,
        terminate: false,
        code: "HIGH_RISK_BLOCKED",
        reason: `Tool '${toolName}' requires manual SRE approval in read-only mode.`,
      };
    }

    if (toolName === "write" || toolName === "edit") {
      return {
        block: true,
        terminate: false,
        code: "SANDBOX_VIOLATION",
        reason: `Tool '${toolName}' is disabled in read-only SRE diagnosis mode.`,
      };
    }

    if (toolName === "bash") {
      const command = typeof input.command === "string" ? input.command : "";
      const check = checkBashCommand(command, this.limits.sandboxDir);
      if (!check.allowed) {
        return {
          block: true,
          terminate: false,
          code: check.code ?? "SANDBOX_VIOLATION",
          reason: check.reason ?? "Blocked bash command.",
        };
      }
    }

    if (toolName === "read" || toolName === "grep" || toolName === "find" || toolName === "ls") {
      const rawPath = typeof input.path === "string" ? input.path : ".";
      const pathCheck = checkPathWithinAllowed(
        rawPath,
        this.limits.sandboxDir,
        this.limits.allowedReadDirs,
        "read",
      );
      if (!pathCheck.allowed) {
        return {
          block: true,
          terminate: false,
          code: pathCheck.code ?? "SANDBOX_VIOLATION",
          reason: pathCheck.reason ?? "Blocked path access.",
        };
      }
    }

    const sig = `${toolName}::${stableStringify(input)}`;
    const nextCount = (this.callCounts.get(sig) ?? 0) + 1;
    this.callCounts.set(sig, nextCount);

    if (nextCount === this.limits.loopRepeatLimit) {
      return {
        block: true,
        terminate: false,
        code: "LOOP_BREAKER",
        reason: `Identical call '${toolName}' repeated ${nextCount} times; change arguments or summarize findings.`,
      };
    }
    if (nextCount > this.limits.loopRepeatLimit) {
      return {
        block: true,
        terminate: true,
        code: "LOOP_BREAKER_TRIPPED",
        reason: `Identical call '${toolName}' repeated ${nextCount} times; terminating loop.`,
      };
    }

    return { block: false };
  }
}

export interface OffloadParams {
  toolName: string;
  toolCallId: string;
  input: Record<string, unknown>;
  rawText: string;
  isError: boolean;
  sandboxDir: string;
  allowedReadDirs: string[];
  thresholdChars: number;
}

export type OffloadResult =
  | { offloaded: false }
  | {
      offloaded: true;
      artifactRelPath: string;
      artifactAbsPath: string;
      previewText: string;
      originalChars: number;
      previewChars: number;
      matchedErrorCount: number;
    };

const SRE_CRITICAL_LINE_RE =
  /(error|fatal|exception|outofmemoryerror|oomkilled|crashloopbackoff|timeout|timed out|connection refused|hikaripool|no space left|slow_query|circuit_breaker|trace_id|backtracking|full gc|502|503|504|critical|emergency)/i;

function truncateLine(line: string, maxLen = 240): string {
  return line.length <= maxLen ? line : `${line.slice(0, maxLen - 3)}...`;
}

function safeArtifactToken(value: string, fallback: string): string {
  const cleaned = (value || "").replace(/[^a-zA-Z0-9._-]/g, "_").replace(/^_+|_+$/g, "");
  return cleaned.slice(0, 48) || fallback;
}

function tryPrettyFormatJson(rawText: string): string {
  const trimmed = rawText.trim();
  if (!trimmed.startsWith("{") && !trimmed.startsWith("[")) {
    return rawText;
  }
  try {
    const parsed = JSON.parse(trimmed);
    return JSON.stringify(parsed, null, 2);
  } catch {
    return rawText;
  }
}

export function offloadLargeToolOutput(params: OffloadParams): OffloadResult {
  const {
    toolName,
    toolCallId,
    input,
    rawText,
    isError,
    sandboxDir,
    allowedReadDirs,
    thresholdChars,
  } = params;

  if (!rawText || thresholdChars <= 0 || rawText.length <= thresholdChars) {
    return { offloaded: false };
  }
  if (isError && rawText.length <= thresholdChars * 2) {
    return { offloaded: false };
  }

  const resolvedSandbox = path.resolve(sandboxDir);
  if (toolName === "read") {
    const rawPath = typeof input.path === "string" ? input.path : "";
    if (rawPath) {
      const targetPath = path.isAbsolute(rawPath)
        ? path.resolve(rawPath)
        : path.resolve(resolvedSandbox, rawPath);
      const artifactsRoot = path.join(resolvedSandbox, "artifacts");
      if (isSubPath(targetPath, artifactsRoot)) {
        return { offloaded: false };
      }
      for (const dir of allowedReadDirs) {
        if (dir && isSubPath(targetPath, dir)) {
          return { offloaded: false };
        }
      }
    }
  }

  const originalChars = rawText.length;
  const formattedText = tryPrettyFormatJson(rawText);
  const lines = formattedText.split(/\r?\n/);

  const artifactsDir = path.join(resolvedSandbox, "artifacts");
  fs.mkdirSync(artifactsDir, { recursive: true });

  const fileName = `${safeArtifactToken(toolName, "tool")}_${safeArtifactToken(toolCallId, String(Date.now()))}.log`;
  const artifactAbsPath = path.join(artifactsDir, fileName);
  const artifactRelPath = `artifacts/${fileName}`;
  fs.writeFileSync(artifactAbsPath, formattedText, "utf-8");

  const headLines = lines.slice(0, 12).map((l, idx) => `L${idx + 1}: ${truncateLine(l)}`);

  const seenTails = new Set<string>();
  const matchedReverse: Array<{ lineNo: number; text: string }> = [];
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i];
    if (!SRE_CRITICAL_LINE_RE.test(line)) continue;
    const dedupKey = line.replace(/\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}/g, "<TS>").trim();
    if (seenTails.has(dedupKey)) continue;
    seenTails.add(dedupKey);
    matchedReverse.push({ lineNo: i + 1, text: truncateLine(line) });
    if (matchedReverse.length >= 15) break;
  }
  const criticalItems = matchedReverse.reverse();
  const criticalLines = criticalItems.map((item) => `L${item.lineNo}: ${item.text}`);

  const suggestedReads: string[] = [];
  if (criticalItems.length > 0) {
    const anchors =
      criticalItems.length === 1
        ? [criticalItems[0].lineNo]
        : [criticalItems[0].lineNo, criticalItems[criticalItems.length - 1].lineNo];
    const seenOffsets = new Set<number>();
    for (const anchor of anchors) {
      const offset = Math.max(1, anchor - 8);
      if (seenOffsets.has(offset)) continue;
      seenOffsets.add(offset);
      suggestedReads.push(`- read(path="${artifactRelPath}", offset=${offset}, limit=35)  # around L${anchor}`);
    }
  } else {
    const midOffset = Math.min(Math.max(13, Math.floor(lines.length / 2) - 20), Math.max(1, lines.length));
    suggestedReads.push(`- read(path="${artifactRelPath}", offset=13, limit=60)`);
    if (lines.length > 100 && midOffset > 70) {
      suggestedReads.push(`- read(path="${artifactRelPath}", offset=${midOffset}, limit=60)`);
    }
  }

  const tailStart = Math.max(0, lines.length - 12);
  const tailLines = lines.slice(tailStart).map((l, idx) => `L${tailStart + idx + 1}: ${truncateLine(l)}`);

  const sections = [
    `[ARTIFACT_OFFLOADED] Tool '${toolName}' output (${originalChars} chars, ${lines.length} lines) exceeded ${thresholdChars} chars and was saved to '${artifactRelPath}'. Prefer read(path="${artifactRelPath}", offset=..., limit=...) or single-command grep (avoid bash for-loops or $() subshells).`,
    "",
    "--- SUGGESTED READ RANGES ---",
    ...suggestedReads,
    "",
    "--- HEAD (first 12 lines) ---",
    ...headLines,
    "",
    `--- CRITICAL SRE LINES (up to 15 matched, reverse-scanned; total=${criticalLines.length}) ---`,
    ...(criticalLines.length > 0 ? criticalLines : ["(no SRE error keywords matched)"]),
    "",
    "--- TAIL (last 12 lines) ---",
    ...tailLines,
  ];
  const previewText = sections.join("\n");

  return {
    offloaded: true,
    artifactRelPath,
    artifactAbsPath,
    previewText,
    originalChars,
    previewChars: previewText.length,
    matchedErrorCount: criticalLines.length,
  };
}

export function buildDeterministicSreCompactionSummary(conversationText: string): string {
  const text = conversationText || "";
  const services = Array.from(
    new Set(text.match(/\b[a-z0-9-]+-(?:service|worker|node-\d+)\b/g) ?? []),
  ).slice(0, 12);
  const traces = Array.from(new Set(text.match(/\btr-[a-z0-9-]+\b/g) ?? [])).slice(0, 12);
  const artifacts = Array.from(
    new Set(text.match(/artifacts\/[a-zA-Z0-9._-]+\.log\b/g) ?? []),
  ).slice(0, 12);

  const errorLines: string[] = [];
  const seenErr = new Set<string>();
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || !SRE_CRITICAL_LINE_RE.test(trimmed)) continue;
    if (seenErr.has(trimmed)) continue;
    seenErr.add(trimmed);
    errorLines.push(truncateLine(trimmed, 200));
    if (errorLines.length >= 10) break;
  }

  return [
    "## SRE Compaction Summary",
    "### Key Entities",
    `- Services: ${services.join(", ") || "none"}`,
    `- Trace IDs: ${traces.join(", ") || "none"}`,
    `- Artifacts: ${artifacts.join(", ") || "none"}`,
    "",
    "### Critical Findings",
    ...(errorLines.length > 0 ? errorLines.map((item) => `- ${item}`) : ["- None extracted"]),
  ].join("\n");
}
