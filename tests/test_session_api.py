"""Full application routes, real graphs and SQLite; external dependencies are deterministic fakes."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from app.agent.pi_harness import PiRunResult, PiStreamEvent, SandboxManager, ToolCallTrace

from app.storage.session_db import SessionDatabaseManager, checkpoint_thread_id
from app.storage.sqlite_saver import SqliteSaver


class SessionModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "session-test-model"

    def bind_tools(self, tools, **kwargs):
        return self

    def _answer(self, messages):
        human = [m for m in messages if isinstance(m, HumanMessage)]
        if "FAIL" in str(human[-1].content):
            raise RuntimeError("simulated model failure")
        return f"turn={len(human)}; question={human[-1].content}"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self._answer(messages)))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        answer = self._answer(messages)
        for word in (answer[:7], answer[7:]):
            yield ChatGenerationChunk(message=AIMessageChunk(content=word))


@pytest.fixture
def integrated_app(tmp_path, monkeypatch):
    from app.core.llm_factory import llm_factory
    monkeypatch.setattr(llm_factory, "create_chat_model", lambda **kwargs: SessionModel())
    from app import main
    from app.api import auth, sessions, chat, aiops, memory
    from app.services import rag_agent_service as rag_module
    from app.services import aiops_service as aiops_module
    from app.agent.supervisor import IntentType, SupervisorResult

    db = SessionDatabaseManager(str(tmp_path / "integration.db"))
    saver = SqliteSaver(db.db_path)
    from app.services.memory_service import MemoryService
    from app.storage.memory_db import MemoryDatabase
    memory_backend = MemoryService(MemoryDatabase(db.db_path))
    for module in (memory, chat, aiops):
        monkeypatch.setattr(module, "memory_service", memory_backend)
    for module in (auth, sessions, chat, aiops, rag_module, aiops_module):
        monkeypatch.setattr(module, "session_db_manager", db)
    rag = rag_module.rag_agent_service
    monkeypatch.setattr(rag, "model", SessionModel())
    monkeypatch.setattr(rag, "agent", None)
    monkeypatch.setattr(rag, "checkpointer", saver)

    async def route(question):
        intent = (IntentType.AIOPS_DIAGNOSIS if question.startswith("aiops") else
                  IntentType.GENERAL_CHAT if question.startswith("chat") else IntentType.KNOWLEDGE_QA)
        return SupervisorResult(intent=intent, source="rule_fast_pass", confidence=1.0,
                                reason="deterministic integration test", latency_ms=0)

    monkeypatch.setattr(chat.supervisor_router, "route", route)

    service = aiops_module.aiops_service
    monkeypatch.setattr(service, "sandbox_manager", SandboxManager(tmp_path / "sandboxes"))

    async def pi_run(prompt, workspace, cfg):
        yield PiStreamEvent(type="status", message="Pi ready")
        tool = ToolCallTrace(tool_call_id="submit", tool_name="submit_diagnosis", args={
            "level": "insufficient_evidence", "explanation": f"report: {prompt}; steps=1",
        })
        yield PiStreamEvent(type="tool_end", data=tool.model_dump())
        result = PiRunResult(run_id=workspace.run_id, provider=cfg.provider, model=cfg.model,
                             settled=True, status="completed", final_text="report", tool_traces=[tool])
        yield PiStreamEvent(type="complete", data=result.model_dump())

    monkeypatch.setattr(service.pi_runner, "stream_run", pi_run)

    # Exercise actual lifespan wiring while replacing only external infrastructure.
    monkeypatch.setattr(main.milvus_manager, "connect", Mock())
    monkeypatch.setattr(main.milvus_manager, "health_check", Mock(return_value=True))
    monkeypatch.setattr(main.milvus_manager, "close", Mock())
    monkeypatch.setattr(main.vector_store_manager, "initialize", AsyncMock())
    monkeypatch.setattr(main.vector_store_manager, "close", AsyncMock())
    monkeypatch.setattr(main.parent_document_service, "initialize", Mock())
    monkeypatch.setattr(main.supervisor_router, "initialize", Mock())
    monkeypatch.setattr(main.builtin_mcp_service, "start", AsyncMock())
    monkeypatch.setattr(main.builtin_mcp_service, "close", AsyncMock())
    monkeypatch.setattr(main.mcp_registry, "start", AsyncMock())
    monkeypatch.setattr(main.mcp_registry, "close", AsyncMock())
    monkeypatch.setattr(main, "flush_langsmith", Mock())
    return main.app, db, saver, rag, service


def events(response):
    assert response.status_code == 200, response.text
    assert "text/event-stream" in response.headers["content-type"]
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


@pytest.mark.parametrize("mode", ["chat", "chat_stream"])
@pytest.mark.parametrize("prefix", ["rag", "chat", "aiops"])
def test_all_chat_routes_persist_final_answer(integrated_app, mode, prefix):
    app, db, saver, rag, service = integrated_app
    sid = f"{prefix}-{mode}"
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/health").status_code == 200
        response = client.post(f"/api/{mode}", json={"Id": sid, "Question": f"{prefix} first"})
        if mode == "chat":
            assert response.status_code == 200, response.text
            answer = response.json()["data"]["answer"]
        else:
            stream = events(response)
            assert not [event for event in stream if event["type"] == "error"], stream
            if prefix == "aiops":
                assert [event["type"] for event in stream] == ["route", "aiops_progress", "aiops_progress", "done"]
                assert [event["data"]["type"] for event in stream[1:3]] == ["status", "step_complete"]
            done = [event for event in stream if event["type"] == "done"]
            assert len(done) == 1
            answer = done[0]["data"]["answer"]
        assert answer
        if prefix == "aiops":
            assert "steps=1" in answer and "# 排障结论" not in answer
        detail = client.get(f"/api/sessions/{sid}").json()["data"]
        assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
        assert detail["messages"][-1]["content"] == answer
        assert detail["messages"][0]["execution_trace"] is None
        trace = detail["messages"][-1]["execution_trace"]
        assert trace[0]["type"] == "route"
        if prefix == "aiops":
            assert [event["data"]["type"] for event in trace[1:]] == ["step_complete"]
        if mode == "chat":
            assert response.json()["data"]["execution_trace"] == trace
        assert SessionDatabaseManager(db.db_path).get_messages(sid, "sre_alice")[-1].execution_trace == trace
        assert detail["session"]["message_count"] == 2
        if prefix == "aiops":
            path = service.sandbox_manager.get_or_create_session_workspace("sre_alice", sid).root
            assert path.is_dir()
        assert client.delete(f"/api/sessions/{sid}").status_code == 200
        if prefix == "aiops":
            assert not path.exists()
        assert client.get(f"/api/sessions/{sid}").status_code == 404
        with db._get_connection() as connection:
            assert not connection.execute("SELECT 1 FROM message_execution_traces").fetchone()
        for worker in ("rag", "aiops"):
            assert saver.get_tuple({"configurable": {"thread_id": checkpoint_thread_id("sre_alice", sid, worker)}}) is None


def test_pi_activity_previews_survive_history_with_credentials_redacted(integrated_app, monkeypatch):
    app, db, _, _, service = integrated_app
    from app.config import config

    monkeypatch.setattr(config, "llm_api_key", "local-private-marker")
    original_run = service.pi_runner.stream_run

    async def run_with_activity(prompt, workspace, cfg):
        yield PiStreamEvent(type="turn_start", data={"turn_index": 1})
        for phase, text in (("start", ""), ("delta", "核对告警"), ("delta", "和日志"), ("end", "核对告警和日志")):
            yield PiStreamEvent(type="thinking", message=text, data={"phase": phase, "block_index": 0})
        yield PiStreamEvent(type="text_delta", message="先检查服务是否有错误日志。")
        args = {"command": "head artifacts/service.log", "api_key": "another-private-marker"}
        yield PiStreamEvent(type="tool_start", data={"tool_call_id": "read-1", "tool_name": "bash", "args": args})
        yield PiStreamEvent(type="tool_end", data={
            "tool_call_id": "read-1", "tool_name": "bash", "args": args, "duration_ms": 19,
            "output_preview": "line 1: HTTP 503, Authorization: Bearer local-private-marker",
        })
        yield PiStreamEvent(type="turn_end", data={"turn_index": 1})
        yield PiStreamEvent(type="turn_start", data={"turn_index": 2})
        async for event in original_run(prompt, workspace, cfg):
            if event.type == "complete":
                yield PiStreamEvent(type="turn_end", data={"turn_index": 2})
            yield event

    monkeypatch.setattr(service.pi_runner, "stream_run", run_with_activity)
    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).raise_for_status()
        response = client.post("/api/chat_stream", json={"Id": "activity-1", "Question": "aiops status"})
        stream = events(response)
        assert "private-marker" not in response.text
        streamed = [event["data"] for event in stream if event["type"] == "aiops_progress"]
        thinking = [event for event in streamed if event["type"] == "thinking"]
        assert [
            (event["phase"], event["text"], event["turn_index"], event["block_index"]) for event in thinking
        ] == [
            ("start", "", 1, 0), ("delta", "核对告警", 1, 0), ("delta", "和日志", 1, 0), ("end", "核对告警和日志", 1, 0),
        ]
        tool_start = next(i for i, event in enumerate(streamed) if event["type"] == "tool_start")
        assert streamed.index(thinking[-1]) < tool_start
        assert any(event.get("stage") == "assistant_progress" for event in streamed)
        assert any(event["type"] == "tool_start" and event["tool_call_id"] == "read-1"
                   and event["turn_index"] == 1 for event in streamed)
        boundaries = [(event["stage"], event["turn_index"]) for event in streamed
                      if event.get("stage", "").startswith("pi_turn_")]
        assert boundaries == [("pi_turn_start", 1), ("pi_turn_end", 1),
                              ("pi_turn_start", 2), ("pi_turn_end", 2)]
        detail = client.get("/api/sessions/activity-1")
        assert "private-marker" not in detail.text
        assert "核对告警" not in detail.text
        trace = detail.json()["data"]["messages"][-1]["execution_trace"]
        step = next(event["data"] for event in trace if event["data"].get("tool_call_id") == "read-1")
        assert step["type"] == "step_complete" and step["duration_ms"] == 19
        assert step["turn_index"] == 1
        assert [(event["data"]["stage"], event["data"]["turn_index"]) for event in trace
                if event["data"].get("stage", "").startswith("pi_turn_")] == boundaries
        assert step["command_preview"] == "head artifacts/service.log"
        assert "HTTP 503" in step["result_preview"] and "[redacted]" in step["result_preview"]

        db.record_message("old-activity", "assistant", "historical report", "sre_alice", execution_trace=[
            {"type": "aiops_progress", "data": {"type": "step_complete", "result_preview": "password: old-secret"}},
        ])
        old_detail = client.get("/api/sessions/old-activity")
        assert old_detail.status_code == 200 and "old-secret" not in old_detail.text


def test_pi_report_preview_streams_before_verified_report_and_stays_out_of_history(integrated_app, monkeypatch):
    from app.agent.supervisor import SupervisorRouter
    from app.api import chat

    app, db, _, _, service = integrated_app
    monkeypatch.setattr(chat, "supervisor_router", SupervisorRouter())
    submission = ToolCallTrace(tool_call_id="submit", tool_name="submit_diagnosis", args={
        "level": "insufficient_evidence", "explanation": "Known verified report.",
    })

    async def streaming_pi(prompt, workspace, cfg):
        yield PiStreamEvent(type="turn_start", data={"turn_index": 1})
        yield PiStreamEvent(type="text_delta", message="正在调查")
        yield PiStreamEvent(type="report_preview", message="初步结")
        yield PiStreamEvent(type="report_preview", message="初步结论。")
        yield PiStreamEvent(type="tool_end", data=submission.model_dump())
        yield PiStreamEvent(type="turn_end", data={"turn_index": 1})
        result = PiRunResult(run_id=workspace.run_id, provider=cfg.provider, model=cfg.model,
                             settled=True, status="completed", final_text="draft", tool_traces=[submission])
        yield PiStreamEvent(type="complete", data=result.model_dump())

    monkeypatch.setattr(service.pi_runner, "stream_run", streaming_pi)
    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).raise_for_status()
        response = client.post("/api/chat_stream", json={"Id": "report-preview", "Question": "生成一份排障报告"})
    stream = events(response)
    previews = [item["text"] for item in stream if item["type"] == "report_preview"]
    assert previews == ["初步结", "初步结论。"]
    first_preview = next(i for i, event in enumerate(stream) if event["type"] == "report_preview")
    final_tool = next(i for i, event in enumerate(stream) if event.get("data", {}).get("type") == "step_complete")
    assert first_preview < final_tool
    assert stream[-1]["type"] == "done"
    assert stream[-1]["data"]["answer"].startswith("# 排障结论")
    assert "初步结论" not in stream[-1]["data"]["answer"]
    saved = db.get_messages("report-preview", "sre_alice")[-1]
    assert saved.message_id == stream[-1]["data"]["message_id"]
    assert saved.content == stream[-1]["data"]["answer"]
    assert all(item["type"] != "report_preview" for item in saved.execution_trace)


def test_reply_feedback_is_owned_updateable_replayed_and_cascades(integrated_app):
    app, db, _, _, _ = integrated_app
    session = "user-feedback"
    user_message = db.record_message(session, "user", "question", "sre_alice")
    assistant = db.record_message(session, "assistant", "reply", "sre_alice")
    path = f"/api/sessions/{session}/messages/{assistant}/feedback"
    with TestClient(app) as client:
        assert client.put(path, json={"rating": "down"}).status_code == 401
        client.post("/api/auth/login", json={"username": "bob", "password": "123456"}).raise_for_status()
        assert client.put(path, json={"rating": "down"}).status_code == 404
        client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).raise_for_status()
        assert client.put(path.replace(str(assistant) + "/feedback", str(user_message) + "/feedback"),
                          json={"rating": "up"}).status_code == 404
        assert client.put(path, json={"rating": "invalid"}).status_code == 422
        for choice in ("down", "up", None, "down", "down"):
            response = client.put(path, json={"rating": choice})
            assert response.json()["data"]["rating"] == choice
            messages = client.get(f"/api/sessions/{session}").json()["data"]["messages"]
            assert messages[-1]["message_id"] == assistant
            assert messages[-1]["feedback"] == choice
        with db._get_connection() as connection:
            assert [tuple(row) for row in connection.execute("SELECT message_id, rating FROM message_feedback")
                    ] == [(assistant, "down")]
        assert client.delete(f"/api/sessions/{session}").status_code == 200
    with db._get_connection() as connection:
        assert not connection.execute("SELECT 1 FROM message_feedback").fetchone()


def test_legacy_pi_history_restores_only_matched_rounds(integrated_app):
    app, db, _, _, service = integrated_app
    session = "legacy-pi-rounds"
    workspace = service.sandbox_manager.get_or_create_session_workspace("sre_alice", session)
    history = service.sandbox_manager.get_session_store_dir(workspace) / "session.jsonl"
    records = [
        {"role": "user", "content": "synthetic question"},
        {"role": "assistant", "content": [{"type": "toolCall", "id": "log-1"}]},
        {"role": "toolResult", "toolCallId": "log-1"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "private mock reasoning"},
                                         {"type": "toolCall", "id": "trace-1"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "already saved"}]},
        {"role": "user", "content": "another prompt"},
        {"role": "assistant", "content": [{"type": "toolCall", "id": "unrelated"}]},
    ]
    history.write_text("\n".join(json.dumps({"type": "message", "message": item}) for item in records),
                       encoding="utf-8")
    trace = [
        {"type": "aiops_progress", "data": {"type": "status", "stage": "assistant_progress", "message": "准备查询日志"}},
        *[{"type": "aiops_progress", "data": {"type": "step_complete", "tool_call_id": call_id,
                                            "result_preview": "preview"}} for call_id in ("log-1", "trace-1")],
    ]
    db.record_message(session, "assistant", "prior report", "sre_alice", execution_trace=trace)
    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).raise_for_status()
        response = client.get(f"/api/sessions/{session}")
        response.raise_for_status()
    replay = response.json()["data"]["messages"][-1]["execution_trace"]
    assert [event["data"]["turn_index"] for event in replay] == [1, 1, 2, 3]
    assert [event["data"]["result_preview"] for event in replay[1:3]] == ["preview", "preview"]
    assert "private mock reasoning" not in response.text
    assert db.get_messages(session, "sre_alice")[-1].execution_trace == trace


@pytest.mark.asyncio
async def test_rag_tool_activity_joins_streamed_args_and_redacts_results(integrated_app, monkeypatch):
    from langchain_core.messages import ToolMessage

    _, _, _, rag, _ = integrated_app

    class Graph:
        async def astream(self, **kwargs):
            for name, call_id, args in (
                ("query_cpu", "cpu-1", ""),
                (None, None, '{"service":"payment","access_token":'),
                (None, None, '"private-value"}'),
            ):
                yield AIMessageChunk(content="", id="turn-1", tool_call_chunks=[
                    {"id": call_id, "index": 0, "name": name, "args": args},
                ]), {}
            yield ToolMessage(content="CPU 92%; password=hidden-value", name="query_cpu", tool_call_id="cpu-1"), {}
            yield AIMessageChunk(content="Checked.", id="turn-2"), {}

    monkeypatch.setattr(rag, "_initialize_agent", AsyncMock(return_value=Graph()))
    stream = [event async for event in rag.query_stream("CPU check", "rag-tool-activity")]
    start, finish = [event["data"] for event in stream if event["type"] == "tool_call"]
    assert start["tool_call_id"] == finish["tool_call_id"] == "cpu-1"
    assert '"service": "payment"' in finish["args_preview"]
    assert "CPU 92%" in finish["result_preview"]
    assert "[redacted]" in finish["args_preview"] and "private-value" not in finish["args_preview"]
    assert "[redacted]" in finish["result_preview"] and "hidden-value" not in finish["result_preview"]


def test_stream_model_selection_is_validated_and_scoped(integrated_app, monkeypatch):
    from app.config import config
    from app.core.llm_factory import llm_factory
    from app.services import rag_agent_service as rag_module

    app, db, _, _, service = integrated_app
    monkeypatch.setattr(config, "qwen_chat_model", "qwen4-max")
    monkeypatch.setattr(config, "qwen_api_key", "qwen-test-key")
    monkeypatch.setattr(config, "deepseek_api_key", "deepseek-test-key")
    models = []
    light_models = []
    pi_configs = []
    run_pi = service.pi_runner.stream_run

    def selected_model(generation):
        models.append((generation.model, generation.level))
        return SessionModel()

    def light_model(**options):
        light_models.append(options)
        return SessionModel()

    async def selected_pi(prompt, workspace, cfg):
        pi_configs.append((cfg.model, cfg.thinking_level, cfg.provider))
        async for event in run_pi(prompt, workspace, cfg):
            yield event

    monkeypatch.setattr(llm_factory, "create_chat_model", light_model)
    monkeypatch.setattr(rag_module, "create_generation_model", selected_model)
    monkeypatch.setattr(service.pi_runner, "stream_run", selected_pi)

    with TestClient(app) as client:
        assert client.get("/api/chat/models").status_code == 401
        client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).raise_for_status()
        catalog = client.get("/api/chat/models")
        assert catalog.status_code == 200
        assert {model["id"] for model in catalog.json()["models"] if model["available"]} == {
            "qwen4-max", "deepseek-flash",
        }
        assert "test-key" not in catalog.text
        for selection in (
            {"model_id": "unregistered", "reasoning_effort": "high"},
            {"model_id": "deepseek-flash", "reasoning_effort": "medium"},
            {"reasoning_effort": "high"},
        ):
            response = client.post("/api/chat_stream", json={"Id": "invalid-model", "Question": "rag", **selection})
            assert response.status_code == 422, response.text
        assert not db.get_messages("invalid-model", "sre_alice")

        for model in ("deepseek-flash", "unregistered"):
            stream = events(client.post("/api/chat_stream", json={
                "Id": f"light-{model}", "Question": "chat semantic route",
                "model_id": model, "reasoning_effort": "max",
            }))
            assert stream[0]["data"]["intent"] == "general_chat"
            assert stream[-1]["type"] == "done"
        assert client.post("/api/chat", json={"Id": "light-legacy", "Question": "chat legacy"}).status_code == 200

        user_turns = [
            ("rag", "qwen4-max", "xhigh"),
            ("aiops", "deepseek-flash", "max"),
            ("aiops", "qwen4-max", "off"),
        ]
        for index, (question, model, effort) in enumerate(user_turns):
            response = client.post("/api/chat_stream", json={
                "Id": f"model-choice-{index}", "Question": question, "model_id": model, "reasoning_effort": effort,
            })
            assert events(response)[-1]["type"] == "done"
        assert events(client.post("/api/chat_stream", json={"Id": "auto-pi", "Question": "aiops"}))[-1]["type"] == "done"

    assert models == [("qwen4-max", "xhigh")]
    assert light_models == [{
        "model": "qwen3.8-omni-flash", "temperature": 0.7, "streaming": True,
        "extra_body": {"reasoning_effort": "none"},
    }] * 3
    assert pi_configs == [
        ("deepseek-flash", "max", "oncall-deepseek"),
        ("qwen4-max", "off", "oncall-qwen"),
        (config.effective_pi_model, None, config.pi_provider_name),
    ]


@pytest.mark.parametrize("mode", ["chat", "chat_stream"])
def test_rag_resume_after_agent_rebuild(integrated_app, monkeypatch, mode):
    app, db, saver, rag, service = integrated_app
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).status_code == 200
        first = client.post(f"/api/{mode}", json={"Id": "resume", "Question": "rag first"})
        assert first.status_code == 200
        monkeypatch.setattr(rag, "checkpointer", SqliteSaver(db.db_path))
        monkeypatch.setattr(rag, "agent", None)
        second = client.post(f"/api/{mode}", json={"Id": "resume", "Question": "rag second"})
        if mode == "chat":
            assert "turn=2" in second.json()["data"]["answer"]
        else:
            done = [e for e in events(second) if e["type"] == "done"][0]
            assert "turn=2" in done["data"]["answer"]
        assert len(SessionDatabaseManager(db.db_path).get_messages("resume", "sre_alice")) == 4


def test_all_legacy_and_new_routes_reject_other_users(integrated_app):
    app, db, saver, rag, service = integrated_app
    db.record_message("private", "user", "secret", "sre_alice")
    db.record_message("private", "assistant", "report", "sre_alice",
                      execution_trace=[{"type": "route", "data": {"reason": "private route"}}])
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).status_code == 200
        client.post("/api/auth/login", json={"username": "bob", "password": "123456"})
        for url, payload in (("/api/chat", {"Id": "private", "Question": "rag intrude"}),
                             ("/api/chat_stream", {"Id": "private", "Question": "rag intrude"}),
                             ("/api/chat/clear", {"sessionId": "private"}),
                             ("/api/aiops", {"session_id": "private"})):
            assert client.post(url, json=payload).status_code == 404
        assert client.get("/api/chat/session/private").status_code == 404
        assert client.get("/api/sessions/private").status_code == 404
        assert client.delete("/api/sessions/private").status_code == 404
        assert db.get_messages("private", "sre_alice")[0].content == "secret"


def test_worker_switch_and_standalone_aiops_history(integrated_app):
    app, db, saver, rag, service = integrated_app
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).status_code == 200
        for question in ("rag one", "aiops one", "rag two", "aiops two"):
            response = client.post("/api/chat", json={"Id": "switch", "Question": question})
            assert response.status_code == 200, response.text
            expected = "turn=2" if question == "rag two" else "steps=1" if question.startswith("aiops") else "turn=1"
            assert expected in response.json()["data"]["answer"]
        stream = events(client.post("/api/aiops", json={"session_id": "standalone"}))
        done = [e for e in stream if e["type"] == "complete"][0]
        messages = client.get("/api/sessions/standalone").json()["data"]["messages"]
        assert messages[-1]["content"] == done["diagnosis"]["report"]
        assert [event["data"]["type"] for event in messages[-1]["execution_trace"]] == ["step_complete"]


@pytest.mark.parametrize("mode", ["chat", "chat_stream"])
def test_model_failure_leaves_no_false_answer_and_releases_lock(integrated_app, mode):
    app, db, saver, rag, service = integrated_app
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).status_code == 200
        response = client.post(f"/api/{mode}", json={"Id": "fail", "Question": "rag FAIL"})
        if mode == "chat":
            assert response.status_code == 500
        else:
            stream = events(response)
            assert len([e for e in stream if e["type"] == "error"]) == 1
            assert not [e for e in stream if e["type"] == "done"]
        assert [m.role for m in db.get_messages("fail", "sre_alice")] == ["user"]
        assert client.delete("/api/sessions/fail").status_code == 200


@pytest.mark.parametrize("mode", ["chat", "chat_stream", "aiops"])
def test_pi_failure_reports_reason_without_saving_an_answer(integrated_app, monkeypatch, mode):
    app, db, _, _, service = integrated_app

    async def failed_run(prompt, workspace, cfg):
        result = PiRunResult(run_id=workspace.run_id, provider=cfg.provider, model=cfg.model,
                             status="failed", exit_code=3, errors=["Pi process exited unexpectedly"])
        yield PiStreamEvent(type="error", message=result.errors[0], data=result.model_dump())

    monkeypatch.setattr(service.pi_runner, "stream_run", failed_run)

    payload = {"session_id": "quota"} if mode == "aiops" else {"Id": "quota", "Question": "aiops Pod OOMKilled"}
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).status_code == 200
        response = client.post(f"/api/{mode}", json=payload)
        if mode == "chat":
            assert response.status_code == 500
            message = response.json()["data"]["errorMessage"]
        else:
            stream = events(response)
            assert [event["type"] for event in stream] == (["error"] if mode == "aiops" else ["route", "error"])
            message = stream[-1]["message" if mode == "aiops" else "data"]
        assert "Pi process exited unexpectedly" in message
        assert [message.role for message in db.get_messages("quota", "sre_alice")] == ["user"]


def test_general_chat_history_window_keeps_more_than_forty_messages(integrated_app, monkeypatch):
    from types import SimpleNamespace
    from app.api import chat

    history = [SimpleNamespace(role="user" if index % 2 == 0 else "assistant", content=f"turn {index}")
               for index in range(51)]
    _, db, *_ = integrated_app
    monkeypatch.setattr(db, "get_messages", lambda *_: history)
    monkeypatch.setattr(chat.config, "chat_history_estimated_tokens", 1000)
    assert [message.content for message in chat.general_chat_messages("long", "sre_alice")[1:]] == [
        message.content for message in history
    ]

    history[-1].content = "x" * 4000
    assert [message.content for message in chat.general_chat_messages("long", "sre_alice")[1:]] == [
        history[-1].content
    ]


@pytest.mark.asyncio
async def test_http_concurrent_delete_and_identity_switch(integrated_app, monkeypatch):
    app, db, saver, rag, service = integrated_app
    from app.api import chat
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_query(question, session_id, user_id, *, memory_context=None):
        started.set()
        await release.wait()
        return f"answer for {user_id}"

    monkeypatch.setattr(rag, "query", slow_query)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post("/api/auth/login", json={"username": "alice", "password": "123456"})
        alice_token = login.json()["data"]["access_token"]
        pending = asyncio.create_task(client.post("/api/chat", json={"Id": "busy-http", "Question": "rag slow"}))
        await asyncio.wait_for(started.wait(), 5)
        try:
            assert (await client.delete("/api/sessions/busy-http")).status_code == 409
            assert (await client.post("/api/chat", json={"Id": "busy-http", "Question": "rag again"})).status_code == 409
            await client.post("/api/auth/login", json={"username": "bob", "password": "123456"})
        finally:
            release.set()
        assert (await pending).status_code == 200
        assert db.get_messages("busy-http", "dev_bob") == []
        assert db.get_messages("busy-http", "sre_alice")[-1].content == "answer for sre_alice"
        assert (await client.delete("/api/sessions/busy-http", headers={"Authorization": f"Bearer {alice_token}"})).status_code == 200


def test_login_guards_cover_auxiliary_apis(integrated_app):
    app, db, saver, rag, service = integrated_app
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/api/tools/status").status_code == 401
        assert client.post("/api/tools/refresh").status_code == 401
        assert client.post("/api/knowledge/search", json={"query": "Pending"}).status_code == 401
        assert client.post("/api/index_directory", json={"directory_path": "aiops-docs"}).status_code == 401
        assert client.post("/api/upload", files={"file": ("auth-test.md", b"must not index")}).status_code == 401
        assert client.post("/api/chat", json={"Id": "not-created", "Question": "rag"}).status_code == 401
        assert db.list_sessions("sre_alice") == []
        assert client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).status_code == 200
        assert client.get("/api/tools/status").status_code == 200

@pytest.mark.parametrize("mode", ["chat", "chat_stream"])
def test_diagnostic_followups_keep_evidence_and_inherit_the_incident(integrated_app, monkeypatch, mode):
    from app.agent.supervisor import IntentType, SupervisorRouter
    from app.api import chat
    from app.config import config

    app, db, _, _, service = integrated_app
    router = SupervisorRouter()
    llm_route = AsyncMock(return_value=(IntentType.GENERAL_CHAT, .95, "isolated question", "answer"))
    monkeypatch.setattr(router, "_llm_arbitrate", llm_route)
    monkeypatch.setattr(chat, "supervisor_router", router)
    monkeypatch.setattr(config, "pi_execution_mode", "subprocess")
    monkeypatch.setattr(config, "llm_api_key", "local-secret-to-redact")
    followup = "还有其他问题吗？"
    log_check = "继续上一轮。上次定位到哪个服务、哪项配置？这次只核对一条能支持或推翻原结论的日志。"

    async def pi_without_submit(prompt, workspace, cfg):
        if "目前情况如何" in prompt or prompt == "恢复了吗？":
            assert "current-status or recovery check" in cfg.append_system_prompt
            assert "submit_diagnosis" not in cfg.tools
        tool = ToolCallTrace(tool_call_id="log", tool_name="mcp__cls__search_log", evidence_id="EV-1",
                             output_preview="ERROR: REDIS_HOST points to the wrong host",
                             evidence={"data_source_mode": "mock_demo", "logs": [{"level": "ERROR"}]})
        yield PiStreamEvent(type="tool_end", data=tool.model_dump())
        result = PiRunResult(run_id=workspace.run_id, provider=cfg.provider, model=cfg.model, settled=True,
                             status="completed", final_text="已核对 REDIS_HOST 配置与 ERROR 日志。local-secret-to-redact",
                             tool_traces=[tool])
        yield PiStreamEvent(type="complete", data=result.model_dump())

    monkeypatch.setattr(service.pi_runner, "stream_run", pi_without_submit)
    sid = f"continued-incident-{mode}"
    uid = "sre_alice"
    db.record_message(sid, "user", "排查 payment-core-service 503", uid)
    db.record_message(sid, "assistant", "已定位 Redis 地址", uid, execution_trace=[
        {"type": "route", "data": {"intent": "aiops_diagnosis"}},
    ])
    db.record_message(sid, "user", followup, uid)
    db.record_message(sid, "assistant", "原来误路由的回复", uid, execution_trace=[
        {"type": "route", "data": {"intent": "general_chat"}},
    ])

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "123456"}).status_code == 200
        for question in (followup, log_check):
            response = client.post(f"/api/{mode}", json={"Id": sid, "Question": question})
            if mode == "chat_stream":
                emitted = events(response)
                route = next(event["data"] for event in emitted if event["type"] == "route")
                answer = next(event["data"] for event in emitted if event["type"] == "done")
            else:
                assert response.status_code == 200, response.text
                answer = response.json()["data"]
                route = answer["route"]
            assert route["intent"] == "aiops_diagnosis"
            assert "上一轮排障" in route["reason"]
            assert route["aiops_response"] == "answer" and "diagnosis" not in answer
            assert "EV-1" in answer["answer"] and "已核对 REDIS_HOST 配置与 ERROR 日志。" in answer["answer"]
            assert "本轮未确认根因" in answer["answer"] and "演示模拟数据" in answer["answer"]
            assert "排障结论" not in answer["answer"] and "local-secret-to-redact" not in answer["answer"]
            stored = db.get_messages(sid, uid)[-1]
            assert stored.content == answer["answer"]
            assert any("wrong host" in event["data"].get("result_preview", "") for event in stored.execution_trace)

        for question in ("payment-core-service目前情况如何？", "恢复了吗？"):
            response = client.post(f"/api/{mode}", json={"Id": sid, "Question": question})
            response.raise_for_status()
            if mode == "chat_stream":
                emitted = events(response)
                route = next(event["data"] for event in emitted if event["type"] == "route")
                answer = next(event["data"] for event in emitted if event["type"] == "done")
            else:
                answer = response.json()["data"]
                route = answer["route"]
            assert route["intent"] == "aiops_diagnosis" and route["aiops_response"] == "status"
            assert "diagnosis" not in answer
            assert answer["answer"].startswith("已核对 REDIS_HOST 配置与 ERROR 日志。")
            assert "EV-1" in answer["answer"] and "演示模拟数据" in answer["answer"]
            assert "排障结论" not in answer["answer"] and "local-secret-to-redact" not in answer["answer"]
            assert db.get_messages(sid, uid)[-1].content == answer["answer"]

        llm_route.assert_not_awaited()
        response = client.post(f"/api/{mode}", json={"Id": sid, "Question": "你好"})
        route = (events(response)[0]["data"] if mode == "chat_stream" else response.json()["data"]["route"])
        assert route["intent"] == "general_chat"
        response = client.post(f"/api/{mode}", json={"Id": sid, "Question": followup})
        route = (events(response)[0]["data"] if mode == "chat_stream" else response.json()["data"]["route"])
        assert route["intent"] == "general_chat"
        llm_route.assert_awaited_once_with(followup)
