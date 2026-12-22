"""共享的离线模型与语义提取样本。"""

import json

import pytest


@pytest.fixture
def room_tools():
    """独立的只读工具，用于测试多轮调用、缓存、参数校验和流式回复。"""
    from app.tool_registry import Tool, ToolRegistry
    from pydantic import BaseModel, ConfigDict, Field

    class RoomQuery(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        building: int = Field(ge=1)
        room: int = Field(ge=1)

    def capacity(args):
        return {"seats": args.room * 10}

    tools = ToolRegistry()
    tools.register(
        Tool(
            "room_capacity",
            "查询虚构教室座位数",
            RoomQuery,
            capacity,
            trace_details=True,
            reusable=True,
        )
    )
    return tools


@pytest.fixture
def semantic_json():
    def build(*facts):
        return json.dumps(
            {
                "candidates": [
                    {
                        "subject": "self",
                        "certainty": "confirmed",
                        "duration": "long_term",
                        "should_save": True,
                        "evidence": quote,
                        "values": values,
                    }
                    for quote, values in facts
                ]
            },
            ensure_ascii=False,
        )

    return build


@pytest.fixture
def decision_json(semantic_json):
    """模拟提议新增或替换的模型，默认用对应的整句作更正引文。"""

    def build(*facts, decisions=None):
        payload = json.loads(semantic_json(*facts))
        evidence = {key: quote for quote, values in facts for key in values}
        if decisions is None:
            decisions = {key: {"missing": "ADD", "different": "UPDATE"} for key in evidence}
        payload["decisions"] = {}
        for key, plan in decisions.items():
            decision = dict(plan)
            if decision["different"] == "UPDATE":
                decision.setdefault("change_evidence", evidence[key])
            payload["decisions"][key] = decision
        return json.dumps(payload, ensure_ascii=False)

    return build


@pytest.fixture
def api(monkeypatch, tmp_path):
    """真实的聊天客户端，所有 HTTP 请求都由内存中的脚本应答。"""
    import sys
    from types import SimpleNamespace

    import app.llm
    import httpx2 as httpx
    import openai
    from app.core.budget import ContextBudget
    from app.llm import retry
    from pydantic import SecretStr

    monkeypatch.setitem(ContextBudget.model_config, "env_file", None)
    requests, responses, waits = [], [], []

    def respond(request):
        requests.append(json.loads(request.content))
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(
            200,
            json={
                "id": "test",
                "created": 1,
                "model": "test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls" if "tool_calls" in response else "stop",
                        "message": {"role": "assistant", **response},
                    }
                ],
            },
        )

    settings = SimpleNamespace(
        llm_api_key=SecretStr("fake-key"), llm_base_url="https://unit.invalid", llm_model="test"
    )
    monkeypatch.setitem(sys.modules, "app.core.config", SimpleNamespace(settings=settings))
    monkeypatch.setenv("CAMPUS_DB_PATH", str(tmp_path / "test.db"))
    # 仅监视聊天的退避逻辑，Instructor 内部也会使用标准库 time。
    monkeypatch.setattr(retry, "time", SimpleNamespace(sleep=waits.append))
    sdk = openai.OpenAI

    def offline_sdk(**options):
        return sdk(http_client=httpx.Client(transport=httpx.MockTransport(respond)), **options)

    monkeypatch.setattr(openai, "OpenAI", offline_sdk)
    # 即使其他测试已导入过客户端，也只使用本次测试的内存传输。
    monkeypatch.delitem(sys.modules, "app.llm.client", raising=False)
    monkeypatch.delattr(app.llm, "client", raising=False)
    from app.llm import client

    try:
        yield SimpleNamespace(
            client=client,
            requests=requests,
            responses=responses,
            waits=waits,
            generate=client.generate_reply,
            extract=client.request_extraction,
        )
    finally:
        client.client.close()
        del sys.modules["app.llm.client"]
        del app.llm.client
