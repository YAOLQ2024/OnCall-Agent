"""隔离沙盒工作区管理：独立目录、路径越界防护、MCP 配置渲染与多轮会话持久化。"""

from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Sequence


def _safe_slug(value: str, fallback: str = "default") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", (value or "").strip()).strip("_")
    return cleaned[:48] or fallback


def _legacy_pi_session_id(session_id: str) -> str:
    """规范化为符合 Pi `--session-id` 规则的标识符（字母数字首尾，仅含 [a-zA-Z0-9._-]）。"""
    cleaned = re.sub(r"[^a-zA-Z0-9._-]", "_", (session_id or "").strip())
    cleaned = cleaned.strip("._-")[:48] or "default"
    return f"s-{cleaned}-0"


def _storage_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def sanitize_pi_session_id(session_id: str) -> str:
    return f"s-{_storage_key(session_id)}"


def _expand_mcp_template(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _expand_mcp_template(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_mcp_template(item, replacements) for item in value]
    if isinstance(value, str):
        return re.sub(r"\$\{(PYTHON_BIN|REPO_ROOT)\}", lambda match: replacements[match[1]], value)
    return value


class SandboxWorkspace:
    """单次排障或持久会话的隔离文件工作区。"""

    def __init__(self, root: Path, run_id: str):
        self.root = root.resolve()
        self.run_id = run_id
        self.logs_dir = self.root / "logs"
        self.snapshots_dir = self.root / "snapshots"
        self.artifacts_dir = self.root / "artifacts"
        for d in (self.root, self.logs_dir, self.snapshots_dir, self.artifacts_dir):
            d.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, rel_path: str) -> Path:
        """解析沙盒内相对路径，禁止任何形式的目录穿越。"""
        if not rel_path or Path(rel_path).is_absolute():
            raise ValueError(f"Sandbox path must be relative: {rel_path!r}")
        target = (self.root / rel_path).resolve()
        if target != self.root and self.root not in target.parents:
            raise ValueError(f"Path traversal escapes sandbox: {rel_path!r}")
        return target

    def stage_text(self, rel_path: str, content: str) -> Path:
        target = self.resolve_path(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def stage_json(self, rel_path: str, payload: Any) -> Path:
        return self.stage_text(rel_path, json.dumps(payload, ensure_ascii=False, indent=2))

    def stage_mcp_config(
        self,
        template_path: Path,
        *,
        python_bin: str,
        repo_root: Path,
        eval_fixture_dir: Path | None = None,
        remote_servers: dict[str, dict[str, Any]] | None = None,
        builtin_http_servers: dict[str, dict[str, Any]] | None = None,
        require_live_data: bool = False,
    ) -> Path:
        """将项目 .pi/mcp.json 模板渲染并挂载到当前沙盒 .pi/mcp.json。"""
        parsed = _expand_mcp_template(
            json.loads(template_path.read_text(encoding="utf-8")),
            {"PYTHON_BIN": python_bin, "REPO_ROOT": str(repo_root.resolve())},
        )
        servers = parsed.setdefault("mcpServers", {})
        if eval_fixture_dir is None:
            for name, endpoint in (builtin_http_servers or {}).items():
                if name in {"cls", "monitor"} and isinstance(servers.get(name), dict):
                    servers[name] = {"description": servers[name].get("description", ""), **endpoint}
        if remote_servers:
            servers.update({name: entry for name, entry in remote_servers.items() if name not in servers})
        if isinstance(parsed.get("mcpServers"), dict):
            resolved_fixture = str(eval_fixture_dir.resolve()) if eval_fixture_dir is not None else None
            for server_cfg in parsed["mcpServers"].values():
                if not isinstance(server_cfg, dict):
                    continue
                if resolved_fixture is not None:
                    srv_env = dict(server_cfg.get("env") or {})
                    srv_env["ONCALL_EVAL_FIXTURE_DIR"] = resolved_fixture
                    server_cfg["env"] = srv_env
                elif require_live_data and server_cfg.get("command"):
                    srv_env = dict(server_cfg.get("env") or {})
                    srv_env["ONCALL_REQUIRE_LIVE_DATA"] = "true"
                    server_cfg["env"] = srv_env
        return self.stage_json(".pi/mcp.json", parsed)

    def stage_agent_dir(
        self,
        source_agent_dir: Path,
        *,
        provider: str,
        model_id: str,
        api_base: str,
        api_key_env_var: str = "LLM_API_KEY",
        thinking_format: str | None = None,
    ) -> Path:
        """在沙盒内动态渲染 .pi/agent/（settings.json + models.json），支持任意 OpenAI 兼容端点与模型名而无需改源码。"""
        target_dir = self.resolve_path(".pi/agent")
        target_dir.mkdir(parents=True, exist_ok=True)

        settings_src = source_agent_dir / "settings.json"
        if settings_src.exists():
            shutil.copyfile(settings_src, target_dir / "settings.json")

        models_data: dict[str, Any] = {
            "$schema": "https://pi.dev/schemas/models.schema.json",
            "providers": {},
        }
        models_src = source_agent_dir / "models.json"
        if models_src.exists():
            try:
                loaded = json.loads(models_src.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    models_data = loaded
            except Exception:
                pass

        providers = models_data.setdefault("providers", {})
        if not isinstance(providers, dict):
            providers = {}
            models_data["providers"] = providers

        # 若为通用 openai-compat，或目标模型尚未在静态 models.json 中声明，则按 .env 的 baseUrl 动态注入
        if provider == "openai-compat" or provider not in providers:
            entry = dict(providers.get(provider) or {})
            entry["baseUrl"] = api_base.rstrip("/")
            entry["api"] = "openai-completions"
            entry["apiKey"] = f"${api_key_env_var}"
            entry["authHeader"] = True
            entry.setdefault(
                "compat",
                {
                    "supportsDeveloperRole": False,
                    "supportsStore": False,
                    "supportsUsageInStreaming": True,
                },
            )
            existing_models = list(entry.get("models") or [])
            if not any(isinstance(m, dict) and m.get("id") == model_id for m in existing_models):
                existing_models.append(
                    {
                        "id": model_id,
                        "name": f"{model_id} (OpenAI-Compatible)",
                        "reasoning": "reasoner" in model_id.lower() or "r1" in model_id.lower(),
                        "input": ["text"],
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                        "contextWindow": 131072,
                        "maxTokens": 8192,
                    }
                )
            entry["models"] = existing_models
            providers[provider] = entry
        else:
            entry = dict(providers[provider])
            existing_models = list(entry.get("models") or [])
            if not any(isinstance(m, dict) and m.get("id") == model_id for m in existing_models):
                existing_models.append(
                    {
                        "id": model_id,
                        "name": f"{model_id} (Dynamic)",
                        "reasoning": "reasoner" in model_id.lower() or "r1" in model_id.lower(),
                        "input": ["text"],
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                        "contextWindow": 131072,
                        "maxTokens": 8192,
                    }
                )
                entry["models"] = existing_models
                providers[provider] = entry

        if thinking_format is not None:
            model = next(model for model in providers[provider]["models"] if model.get("id") == model_id)
            model["reasoning"] = True
            model["compat"] = {
                **model.get("compat", {}),
                "thinkingFormat": thinking_format,
                "supportsReasoningEffort": True,
                "requiresReasoningContentOnAssistantMessages": thinking_format == "deepseek",
            }
            model["thinkingLevelMap"] = {"max": "max"} if thinking_format == "deepseek" else {"xhigh": "xhigh"}
            model["maxTokens"] = 32768

        (target_dir / "models.json").write_text(
            json.dumps(models_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return target_dir

    def build_sanitized_env(
        self,
        *,
        agent_dir: Path,
        llm_api_key: str = "",
        qwen_api_key: str = "",
        deepseek_api_key: str = "",
        max_steps: int,
        max_tokens: int,
        max_wall_seconds: float,
        loop_repeat_limit: int = 2,
        max_consecutive_errors: int = 3,
        allow_remediation: bool = False,
        artifact_offload_chars: int = 4000,
        allowed_read_dirs: Sequence[Path] = (),
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """构造最小权限环境变量，隔离宿主机无关密钥（Tavily/LangSmith/JWT等）。"""
        env: dict[str, str] = {}
        for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT"):
            val = os.environ.get(key)
            if val:
                env[key] = val

        env["PI_CODING_AGENT_DIR"] = str(agent_dir.resolve())
        env["PI_OFFLINE"] = "1"
        env["PI_SKIP_VERSION_CHECK"] = "1"
        env["PI_TELEMETRY"] = "0"
        if llm_api_key:
            env["LLM_API_KEY"] = llm_api_key
        if qwen_api_key:
            env["QWEN_API_KEY"] = qwen_api_key
        if deepseek_api_key:
            env["DEEPSEEK_API_KEY"] = deepseek_api_key

        env["ONCALL_SANDBOX_DIR"] = str(self.root)
        env["ONCALL_MAX_STEPS"] = str(max_steps)
        env["ONCALL_MAX_TOKENS"] = str(max_tokens)
        env["ONCALL_MAX_WALL_MS"] = str(int(max_wall_seconds * 1000))
        env["ONCALL_LOOP_REPEAT_LIMIT"] = str(loop_repeat_limit)
        env["ONCALL_MAX_CONSECUTIVE_ERRORS"] = str(max_consecutive_errors)
        env["ONCALL_ALLOW_REMEDIATION"] = "true" if allow_remediation else "false"
        env["ONCALL_ARTIFACT_OFFLOAD_CHARS"] = str(max(0, int(artifact_offload_chars)))
        if allowed_read_dirs:
            env["ONCALL_ALLOWED_READ_DIRS"] = os.pathsep.join(
                str(Path(d).resolve()) for d in allowed_read_dirs
            )
        if extra_env:
            env.update(extra_env)
        return env

    def cleanup(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)


class SandboxManager:
    """沙盒工作区生命周期工厂。"""

    def __init__(self, base_dir: Path | str):
        self.base_dir = Path(base_dir).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def create(self, user_id: str = "default", session_id: str = "default") -> SandboxWorkspace:
        """创建一次性临时隔离沙盒（适用于评测或无状态诊断）。"""
        run_id = uuid.uuid4().hex[:12]
        folder_name = f"{_safe_slug(user_id)}_{_safe_slug(session_id)}_{run_id}"
        return SandboxWorkspace(self.base_dir / folder_name, run_id=run_id)

    def _session_root(self, user_id: str, session_id: str) -> Path:
        return self.base_dir / "sessions-v2" / _storage_key(user_id) / _storage_key(session_id)

    def _legacy_paths(self, user_id: str, session_id: str) -> tuple[Path, Path, str]:
        return (
            self.base_dir / "sessions" / f"{_safe_slug(user_id)}__{_safe_slug(session_id)}",
            self.base_dir / "pi_sessions" / _safe_slug(user_id),
            _legacy_pi_session_id(session_id),
        )

    def _check_path(self, path: Path) -> None:
        resolved = path.resolve()
        if not resolved.is_relative_to(self.base_dir) or resolved != path:
            raise ValueError("Pi session path must stay inside the configured storage")

    def _legacy_files(
        self, user_id: str, session_id: str, owners: Sequence[tuple[str, str]]
    ) -> tuple[Path, list[Path]] | None:
        root, store, old_id = self._legacy_paths(user_id, session_id)
        if not root.is_dir() or (user_id, session_id) not in owners:
            return None
        self._check_path(root)
        ambiguous = root / ".ambiguous-session-owner"
        self._check_path(ambiguous)
        if ambiguous.exists():
            return None
        for owner in owners:
            if owner == (user_id, session_id):
                continue
            other_root, _, _ = self._legacy_paths(*owner)
            if root == other_root:
                ambiguous.touch(exist_ok=True)
                return None
        self._check_path(store)
        files = []
        for file in store.glob("*.jsonl"):
            self._check_path(file)
            with file.open(encoding="utf-8") as stream:
                try:
                    header = json.loads(stream.readline(65536))
                except (ValueError, UnicodeError):
                    continue
            if (isinstance(header, dict) and header.get("type") == "session"
                    and header.get("id") == old_id and isinstance(header.get("cwd"), str)
                    and Path(header["cwd"]) == root):
                files.append(file)
        return root, files

    def get_or_create_session_workspace(
        self, user_id: str, session_id: str, owners: Sequence[tuple[str, str]] = ()
    ) -> SandboxWorkspace:
        root = self._session_root(user_id, session_id)
        self._check_path(root)
        if not root.exists():
            old = self._legacy_files(user_id, session_id, owners)
            if old is not None:
                old_root, old_files = old
                root.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=root.parent) as staging:
                    staged = Path(staging) / "session"
                    history = staged / ".pi" / "history"
                    history.mkdir(parents=True)
                    for subdir in ("artifacts", "logs", "snapshots"):
                        source = old_root / subdir
                        if source.is_dir():
                            self._check_path(source)
                            shutil.copytree(
                                source, staged / subdir,
                                ignore=lambda directory, names: [
                                    name for name in names
                                    if (Path(directory) / name).resolve() != Path(directory) / name
                                ],
                            )
                    for index, file in enumerate(old_files):
                        with file.open(encoding="utf-8") as source:
                            header = json.loads(source.readline())
                            header.update(id=sanitize_pi_session_id(session_id), cwd=str(root))
                            with (history / f"{index}.jsonl").open("w", encoding="utf-8") as dest:
                                dest.write(json.dumps(header, ensure_ascii=False) + "\n")
                                shutil.copyfileobj(source, dest)
                    staged.rename(root)
        return SandboxWorkspace(root, run_id=uuid.uuid4().hex[:12])

    def get_session_store_dir(self, workspace: SandboxWorkspace) -> Path:
        store = workspace.resolve_path(".pi/history")
        store.mkdir(parents=True, exist_ok=True)
        return store

    def session_history_files(self, user_id: str, session_id: str) -> list[Path]:
        store = self._session_root(user_id, session_id) / ".pi" / "history"
        self._check_path(store)
        return sorted(path for path in store.glob("*.jsonl") if not path.is_symlink() and path.is_file())

    def delete_session(self, user_id: str, session_id: str, owners: Sequence[tuple[str, str]]) -> None:
        root = self._session_root(user_id, session_id)
        self._check_path(root)
        if root.exists():
            shutil.rmtree(root)
        old = self._legacy_files(user_id, session_id, owners)
        if old is not None:
            old_root, old_files = old
            for file in old_files:
                file.unlink(missing_ok=True)
            shutil.rmtree(old_root)
