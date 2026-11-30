"""配置管理模块

使用 Pydantic Settings 实现类型安全的配置管理
"""

from typing import Dict, Any, Literal, Optional
from pathlib import Path
import json
import os
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_BUILTIN_MCP_PORTS = {"cls": 8003, "monitor": 8004}


class Settings(BaseSettings):
    """应用配置"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 应用配置
    app_name: str = "OnCall Aegnt"
    app_version: str = "1.0.0"
    debug: bool = False
    host: str = "0.0.0.0"
    port: int = 9900

    # LangSmith 追踪配置。启动时导出给 LangChain/LangSmith SDK，不记录密钥。
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr = SecretStr("")
    langsmith_project: str = "OncallAgent"
    langsmith_endpoint: str = "https://api.smith.langchain.com"
    langsmith_workspace_id: str = ""
    langsmith_hide_inputs: bool = False
    langsmith_hide_outputs: bool = False

    # Empty uses a randomly generated key persisted in the local session database.
    oncall_jwt_secret: SecretStr = SecretStr("")
    oncall_session_db_path: str = ""

    # Manual management remains available independently of runtime recall.
    ltm_enabled: bool = False
    ltm_auto_extract_enabled: bool = False
    ltm_extract_model: str = "qwen3.8-flash"
    ltm_extract_timeout_seconds: float = Field(default=15, gt=0, le=120)
    ltm_extract_input_chars: int = Field(default=6_000, ge=500, le=64_000)
    ltm_extract_output_tokens: int = Field(default=1_000, ge=128, le=8_000)
    ltm_worker_concurrency: int = Field(default=1, ge=1, le=4)
    ltm_job_lease_seconds: int = Field(default=60, ge=10, le=600)
    ltm_job_max_attempts: int = Field(default=2, ge=1, le=2)
    ltm_daily_input_token_budget: int = Field(default=0, ge=0)
    ltm_daily_output_token_budget: int = Field(default=0, ge=0)
    ltm_vector_enabled: bool = False
    ltm_paid_calls_enabled: bool = False
    ltm_collection_name: str = Field(default="oncall_long_term_incidents", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    ltm_daily_embedding_item_budget: int = Field(default=0, ge=0)
    ltm_recall_top_k: int = Field(default=3, ge=1, le=10)
    ltm_candidates_per_route: int = Field(default=10, ge=1, le=30)
    ltm_context_estimated_tokens: int = Field(default=32_768, ge=100, le=1_000_000)
    ltm_recall_timeout_seconds: float = Field(default=2, gt=0, le=10)

    # Budgets for the model view of existing conversation and diagnostic evidence.
    chat_history_estimated_tokens: int = Field(default=64_000, ge=1_000, le=1_000_000)
    aiops_replan_step_max_chars: int = Field(default=24_000, ge=1_000, le=256_000)

    # 千问平台 OpenAI 兼容接口配置
    qwen_api_key: str = ""
    qwen_api_base: str = "https://maas.qianwenaiapi.com/compatible-mode/v1"
    qwen_chat_model: str = "qwen3.8-max"
    supervisor_model: str = "qwen3.8-flash"
    qwen_embedding_model: str = "qwen3.7-text-embedding-flash"
    qwen_embedding_dimensions: int = 1024
    qwen_rerank_model: str = "qwen3.7-text-rerank"
    qwen_rerank_url: str = "https://maas.qianwenaiapi.com/api/v1/services/rerank/text-rerank/text-rerank"
    qwen_rerank_timeout: float = Field(default=20, gt=0, le=120)

    # 联网搜索配置 (Tavily Search API)
    tavily_api_key: str = ""
    tavily_api_base: str = "https://api.tavily.com"
    web_search_max_results: int = Field(default=5, ge=1, le=20)
    web_search_timeout: float = Field(default=15.0, gt=0, le=60)
    web_search_include_answer: bool = True

    # Milvus 配置
    milvus_host: str = "localhost"
    milvus_port: int = 19530
    milvus_timeout: int = 10000  # 毫秒

    # RAG 配置
    rag_top_k: int = Field(default=3, gt=0)
    rag_collection_name: str = Field(
        default="oncall_knowledge_children", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"
    )
    rag_storage_path: str = Field(default="data/knowledge", min_length=1)
    rag_parent_chunk_size: int = Field(default=1600, gt=0)
    rag_child_chunk_size: int = Field(default=400, gt=0)
    rag_child_chunk_overlap: int = Field(default=80, ge=0)
    rag_storage_timeout: int = Field(default=120, gt=0)
    rag_query_rewrite_enabled: bool = True
    rag_query_rewrite_timeout: float = Field(default=20, gt=0, le=120)
    rag_history_max_messages: int = Field(default=20, ge=1, le=64)
    rag_history_max_chars: int = Field(default=32_000, ge=100, le=128_000)
    rag_hyde_enabled: bool = False
    rag_hyde_timeout: float = Field(default=20, gt=0, le=120)
    rag_rerank_enabled: bool = False
    rag_rerank_top_n: int = Field(default=3, ge=1, le=20)
    rag_rerank_score_threshold: float | None = Field(default=None, allow_inf_nan=False)

    # 上下文压缩 (Context Compactor) 生产级水位线配置
    compactor_enabled: bool = True
    compactor_hot_turns: int = Field(default=2, ge=1, le=10)
    compactor_tool_char_threshold: int = Field(default=45000, ge=1000)
    compactor_head_lines: int = Field(default=50, ge=5)
    compactor_tail_lines: int = Field(default=100, ge=5)
    compactor_error_context_radius: int = Field(default=3, ge=1, le=10)
    compactor_high_watermark_tokens: int = Field(default=48000, ge=2000)
    compactor_target_watermark_tokens: int = Field(default=18000, ge=1000)
    compactor_model: str = "qwen3.8-flash"
    compactor_timeout: float = Field(default=15.0, gt=0, le=60)

    # 通用 OpenAI 兼容 LLM 网关配置（切换任意厂商/任意模型，只改 .env 这 3 行即可，零代码改动）
    llm_api_base: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-flash"
    llm_judge_model: str = ""

    # 兼容保留：DeepSeek 官方独立配置项（若未填 LLM_API_KEY 可自动回退）
    deepseek_api_key: str = ""
    deepseek_api_base: str = "https://api.deepseek.com/v1"

    # Pi Agent Harness 配置
    pi_harness_enabled: bool = True
    pi_provider_name: str = "openai-compat"
    pi_main_model: str = ""
    pi_fast_model: str = ""
    pi_alt_model: str = "kimi-k3.1-pro"
    pi_omni_fast_model: str = "qwen3.8-omni-flash"
    pi_eval_judge_model: str = ""
    pi_max_steps: int = Field(default=15, ge=1, le=50)
    pi_max_tokens: int = Field(default=150_000, ge=1000, le=500_000)
    pi_max_wall_seconds: float = Field(default=120.0, gt=5, le=600)
    pi_artifact_offload_chars: int = Field(default=4000, ge=500, le=100_000)
    pi_max_concurrency: int = Field(default=4, ge=1, le=32)
    pi_execution_mode: Literal["subprocess", "worker", "elastic"] = "subprocess"
    pi_worker_count: int = Field(default=1, ge=1, le=8)
    pi_worker_slots: int = Field(default=4, ge=1, le=16)
    pi_worker_min_count: int = Field(default=1, ge=1, le=8)
    pi_worker_idle_seconds: float = Field(default=300, gt=0)
    pi_sandboxes_dir: str = "data/sandboxes"
    pi_agent_dir: str = ".pi/agent"
    pi_bin_path: str = ""

    # Automated alert and group-message triage
    webhook_shared_secret: SecretStr = SecretStr("")
    webhook_dedup_window_seconds: int = Field(default=300, ge=5, le=86400)
    webhook_notify_url: str = ""
    webhook_notify_platform: Literal["feishu", "wecom", "dingtalk", "generic"] = "feishu"
    webhook_bot_user_id: str = "oncall_bot"
    oncall_require_live_data: bool = False

    @property
    def effective_pi_model(self) -> str:
        """统一主模型解析优先级：LLM_MODEL -> PI_MAIN_MODEL -> PI_FAST_MODEL -> deepseek-flash。"""
        return (self.llm_model or self.pi_main_model or self.pi_fast_model or "deepseek-flash").strip()

    @property
    def effective_judge_model(self) -> str:
        """统一裁判模型解析优先级：LLM_JUDGE_MODEL -> PI_EVAL_JUDGE_MODEL -> effective_pi_model。"""
        return (self.llm_judge_model or self.pi_eval_judge_model or self.effective_pi_model).strip()

    def get_provider_api_config(self, provider: Optional[str] = None) -> tuple[str, str]:
        """按 provider 返回对应的 OpenAI 兼容 (api_base, api_key)。"""
        target = (provider or self.pi_provider_name or "openai-compat").strip().lower()
        if target in {"openai-compat", "openai", "universal", ""}:
            base = (self.llm_api_base or self.deepseek_api_base or self.qwen_api_base).strip()
            key = (self.llm_api_key or self.deepseek_api_key).strip()
            return base, key
        if target == "oncall-deepseek":
            base = self.deepseek_api_base.strip()
            key = self.deepseek_api_key.strip()
            if not key and urlsplit(base).hostname == urlsplit(self.llm_api_base).hostname == "api.deepseek.com":
                key = self.llm_api_key.strip()
            return base, key
        if target in {"deepseek", "deepseek-official"}:
            return self.deepseek_api_base.strip(), (self.deepseek_api_key or self.llm_api_key).strip()
        return self.qwen_api_base.strip(), self.qwen_api_key.strip()

    @model_validator(mode="after")
    def validate_rag_chunks(self) -> "Settings":
        if not self.rag_child_chunk_size < self.rag_parent_chunk_size:
            raise ValueError("RAG_CHILD_CHUNK_SIZE 必须小于 RAG_PARENT_CHUNK_SIZE")
        if not self.rag_child_chunk_overlap < self.rag_child_chunk_size:
            raise ValueError("RAG_CHILD_CHUNK_OVERLAP 必须小于 RAG_CHILD_CHUNK_SIZE")
        return self

    # MCP 服务配置
    mcp_auto_start: bool = True
    mcp_discovery_timeout: float = Field(default=10, gt=0)
    mcp_tool_timeout: float = Field(default=30, gt=0)
    mcp_refresh_interval: float = Field(default=30, gt=0)
    mcp_cls_transport: str = "streamable-http"
    mcp_cls_url: str = "http://localhost:8003/mcp"
    mcp_monitor_transport: str = "streamable-http"
    mcp_monitor_url: str = "http://localhost:8004/mcp"
    mcp_approved_remote_urls: list[str] = Field(default_factory=list)

    @property
    def mcp_servers_file(self) -> Path:
        """外部 mcp_servers.json 配置文件路径（与 Cline / Claude Desktop 完全兼容）"""
        return Path(__file__).resolve().parents[1] / "mcp_servers.json"

    def read_custom_mcp_config(self) -> Dict[str, Any]:
        """读取外部 mcp_servers.json，返回解析后的字典"""
        if not self.mcp_servers_file.exists():
            return {}
        try:
            with open(self.mcp_servers_file, "r", encoding="utf-8") as f:
                content = json.load(f)
                return content if isinstance(content, dict) else {}
        except Exception:
            return {}

    def write_custom_mcp_config(self, data: Dict[str, Any]) -> None:
        """保存外部 mcp_servers.json 文件"""
        target = self.mcp_servers_file
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.close()
                os.replace(temp, target)
            finally:
                stream.close()
                temp.unlink(missing_ok=True)

    @staticmethod
    def custom_mcp_entries(data: Dict[str, Any]) -> Dict[str, Any]:
        entries = data.get("mcpServers", data)
        if not isinstance(entries, dict):
            raise ValueError("mcpServers 必须是对象")
        return entries

    def approved_remote_mcp_entry(self, name: str, entry: Any) -> dict[str, str]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name.lower() in {"cls", "monitor"}:
            raise ValueError("MCP 服务名无效或由内置服务保留")
        if not isinstance(entry, dict) or entry.keys() - {"transport", "url"}:
            raise ValueError("页面仅接受经批准的 Streamable HTTP 地址")
        url = entry.get("url")
        if entry.get("transport", "streamable-http") != "streamable-http" or not isinstance(url, str):
            raise ValueError("页面仅接受经批准的 Streamable HTTP 地址")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.fragment
            or url not in self.mcp_approved_remote_urls
        ):
            raise ValueError("MCP 地址未获服务端批准")
        return {"transport": "streamable-http", "url": url}

    def pi_remote_mcp_servers(self) -> dict[str, dict[str, Any]]:
        servers = {}
        for name, entry in self.custom_mcp_entries(self.read_custom_mcp_config()).items():
            try:
                normalized = self.approved_remote_mcp_entry(name, entry)
            except ValueError:
                continue
            servers[name] = {
                "type": normalized["transport"], "url": normalized["url"],
                "exposure": "direct", "timeout": self.mcp_tool_timeout,
            }
        return servers

    @property
    def builtin_mcp_connections(self) -> dict[str, dict[str, Any]]:
        root = Path(__file__).resolve().parents[1]
        servers = {
            "cls": {"transport": self.mcp_cls_transport, "url": self.mcp_cls_url},
            "monitor": {"transport": self.mcp_monitor_transport, "url": self.mcp_monitor_url},
        }
        managed = self.managed_builtin_mcp_ports
        for name, connection in servers.items():
            if connection["transport"] == "stdio":
                servers[name] = {
                    "transport": "stdio", "command": sys.executable,
                    "args": ["-u", str(root / "mcp_servers" / f"{name}_server.py"), "--stdio"],
                    "cwd": str(root), "encoding": "utf-8",
                }
            elif name in managed:
                connection["url"] = f"http://127.0.0.1:{managed[name]}/mcp"
        return servers

    @property
    def managed_builtin_mcp_ports(self) -> dict[str, int]:
        if not self.mcp_auto_start:
            return {}
        configured = {
            "cls": (self.mcp_cls_transport, self.mcp_cls_url),
            "monitor": (self.mcp_monitor_transport, self.mcp_monitor_url),
        }
        managed = {}
        for name, (transport, address) in configured.items():
            if transport != "streamable-http":
                continue
            try:
                url = urlsplit(address)
                if (
                    url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
                    and url.port == _BUILTIN_MCP_PORTS[name] and url.path.rstrip("/") == "/mcp"
                    and not (url.username or url.password or url.query or url.fragment)
                ):
                    managed[name] = url.port
            except ValueError:
                # The MCP registry reports invalid addresses without blocking the application.
                continue
        return managed

    def pi_builtin_http_servers(self) -> dict[str, dict[str, Any]]:
        return {
            name: {"type": "streamable-http", "url": conn["url"], "exposure": "direct", "timeout": self.mcp_tool_timeout}
            for name, conn in self.builtin_mcp_connections.items() if conn["transport"] == "streamable-http"
        }

    @property
    def mcp_servers(self) -> Dict[str, Dict[str, Any]]:
        root = Path(__file__).resolve().parents[1]
        # 合并内置和外部 MCP 服务。
        servers = self.builtin_mcp_connections
        # 2. 读取并合并外部 mcp_servers.json
        raw_custom = self.read_custom_mcp_config()
        # 兼容 {"mcpServers": {...}} 格式（与 Cline / Claude Desktop 完全通用）
        custom_servers = raw_custom.get("mcpServers", raw_custom) if isinstance(raw_custom, dict) else {}

        if isinstance(custom_servers, dict):
            for name, conn in custom_servers.items():
                if not isinstance(conn, dict) or name.lower() in servers:
                    continue
                server_entry = dict(conn)
                transport = server_entry.get("transport")
                if not transport:
                    if "command" in server_entry:
                        transport = "stdio"
                    elif "url" in server_entry:
                        transport = "streamable-http"
                    else:
                        transport = "stdio"
                server_entry["transport"] = transport

                if transport == "stdio":
                    cmd = server_entry.get("command")
                    # 如果未显式提供 command，或写的是通用的 python/python3/py，
                    # 自动注入当前运行环境的 sys.executable，确保自带 fastmcp 等项目虚拟环境依赖
                    if not cmd or cmd.lower() in ("python", "python3", "py", "python.exe"):
                        cmd = sys.executable
                    server_entry["command"] = cmd
                    args = server_entry.get("args", [])
                    resolved_args = []
                    for arg in args:
                        # 如果 arg 为相对路径且在项目内存在，自动转为绝对路径
                        arg_path = root / arg
                        if isinstance(arg, str) and not (arg.startswith("-") or arg.startswith("http")) and arg_path.exists():
                            resolved_args.append(str(arg_path))
                        else:
                            resolved_args.append(arg)
                    server_entry["args"] = resolved_args
                    server_entry.setdefault("cwd", str(root))
                    server_entry.setdefault("encoding", "utf-8")

                servers[name] = server_entry

        return servers


# 全局配置实例
config = Settings()
