"""OpenAI 호환 입구(/v1/models, /v1/chat/completions).

계기(2026-12-04): 외부 개발자가 코딩 도구의 "Custom model API — OpenAI Chat Completions"
설정으로 게이트웨이를 붙이려다 `could not reach …/v1/models` 로 실패했다.
여기서는 그 도구들이 실제로 보내는 모양(스트리밍, 도구 호출, parts 배열 content)과
기존 계약(역할 권한·모델 가드·고정 옵션)이 함께 지켜지는지를 본다.
"""

from __future__ import annotations

import copy
import json

import pytest
from starlette.testclient import TestClient

from app import guards
from app.config import RoleConfig
from app.main import build_app
from app.scheduler import Scheduler
from tests.conftest import ROLES_RAW, TOKEN_ALPHA, TOKEN_BETA, FakeOllama

H_ALPHA = {"Authorization": f"Bearer {TOKEN_ALPHA}"}
H_BETA = {"Authorization": f"Bearer {TOKEN_BETA}"}   # fast 만 허용


def _make(store, services, roles=None, fake=None):
    fake = fake or FakeOllama()
    roles = roles or RoleConfig.from_dict(copy.deepcopy(ROLES_RAW))
    sched = Scheduler(store, roles, fake, poll_interval=0.01)
    app = build_app(roles=roles, services=services, store=store, client=fake, scheduler=sched)
    return app, fake


@pytest.fixture
def env(store, services):
    app, fake = _make(store, services)
    with TestClient(app) as c:
        yield c, fake


def _chat(c, headers=H_BETA, **body):
    body.setdefault("model", "fast")
    body.setdefault("messages", [{"role": "user", "content": "안녕"}])
    return c.post("/v1/chat/completions", headers=headers, json=body)


# --- 모델 목록 ---------------------------------------------------------------

def test_models_lists_only_allowed_generate_roles(env):
    c, _ = env
    d = c.get("/v1/models", headers=H_BETA).json()
    assert d["object"] == "list"
    assert [m["id"] for m in d["data"]] == ["fast"]
    assert d["data"][0]["backend_model"] == "small"
    ids = {m["id"] for m in c.get("/v1/models", headers=H_ALPHA).json()["data"]}
    assert "vec" not in ids            # 임베딩 역할은 대화 모델이 아니다
    assert not any(i.startswith("_") for i in ids)


def test_bad_token_gets_openai_shaped_401(env):
    c, _ = env
    r = c.get("/v1/models", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "authentication_error"
    # ⚠️ 회귀: 원래 오류의 Content-Length 를 복사해 본문 길이와 어긋났다(HTTP/2 스트림 리셋)
    assert int(r.headers["content-length"]) == len(r.content)
    assert r.headers["www-authenticate"] == "Bearer"
    r = c.post("/v1/chat/completions", json={"model": "fast", "messages": []})
    assert r.status_code == 401 and int(r.headers["content-length"]) == len(r.content)


# --- 대화 생성 ---------------------------------------------------------------

def test_non_stream_completion(env):
    c, fake = env
    r = _chat(c, messages=[{"role": "user", "content": [{"type": "text", "text": "질문"}]}],
              temperature=0.9, max_tokens=50)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["object"] == "chat.completion" and d["model"] == "fast"
    msg = d["choices"][0]["message"]
    assert msg["role"] == "assistant" and "질문" in msg["content"]
    assert d["choices"][0]["finish_reason"] == "stop"
    assert d["usage"] == {"prompt_tokens": 7, "completion_tokens": 10, "total_tokens": 17}
    call = fake.chat_calls[-1]
    # 역할 기본 system 이 앞에 붙고, parts 배열은 텍스트로 합쳐진다
    assert call["messages"][0] == {"role": "system", "content": "기본 지시"}
    assert call["messages"][1] == {"role": "user", "content": "질문"}
    assert call["options"]["temperature"] == 0.9 and call["options"]["num_predict"] == 50


def test_caller_system_replaces_role_default(env):
    c, fake = env
    _chat(c, messages=[{"role": "system", "content": "내 지시"},
                       {"role": "user", "content": "hi"}])
    assert fake.chat_calls[-1]["messages"][0] == {"role": "system", "content": "내 지시"}


def test_backend_model_name_maps_to_allowed_role(env):
    c, _ = env
    assert _chat(c, model="small").status_code == 200


@pytest.mark.parametrize("model,status", [("heavy", 403), ("nope", 404), ("", 400)])
def test_role_errors_are_openai_shaped(env, model, status):
    c, _ = env
    r = _chat(c, model=model)
    assert r.status_code == status
    assert set(r.json()["error"]) == {"message", "type", "code"}


def test_remote_image_url_refused_data_url_passed(env):
    c, fake = env
    r = _chat(c, messages=[{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}])
    assert r.status_code == 400
    r = _chat(c, messages=[{"role": "user", "content": [
        {"type": "text", "text": "이건?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}]}])
    assert r.status_code == 200
    assert fake.chat_calls[-1]["messages"][-1]["images"] == ["QUJD"]


def test_tool_calls_round_trip(env):
    c, fake = env
    fake.chat_replies.append({"content": "", "tool_calls": [
        {"function": {"name": "read_file", "arguments": {"path": "a.py"}}}]})
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}}}}}]
    d = _chat(c, tools=tools).json()
    ch = d["choices"][0]
    assert ch["finish_reason"] == "tool_calls"
    call = ch["message"]["tool_calls"][0]
    assert call["type"] == "function" and call["id"].startswith("call_")
    assert json.loads(call["function"]["arguments"]) == {"path": "a.py"}
    assert fake.chat_calls[-1]["tools"] == tools

    # 다음 턴: 도구 결과를 돌려보낸다 — Ollama 형식으로 바뀌어야 한다
    _chat(c, tools=tools, messages=[
        {"role": "user", "content": "a.py 읽어"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "read_file", "arguments": "{\"path\": \"a.py\"}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"}])
    sent = fake.chat_calls[-1]["messages"]
    assert sent[2]["tool_calls"][0]["function"]["arguments"] == {"path": "a.py"}
    assert sent[3] == {"role": "tool", "content": "print(1)", "tool_name": "read_file"}


def test_stream_sends_role_content_finish_usage_done(env):
    c, _ = env
    with c.stream("POST", "/v1/chat/completions", headers=H_BETA, json={
            "model": "fast", "stream": True, "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "스트림"}]}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = [ln[6:] for ln in r.iter_lines() if ln.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    chunks = [json.loads(x) for x in lines[:-1]]
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(ch["choices"][0]["delta"].get("content") or ""
                   for ch in chunks if ch["choices"])
    assert "스트림" in text
    assert any(ch["choices"] and ch["choices"][0]["finish_reason"] == "stop" for ch in chunks)
    assert chunks[-1]["usage"]["total_tokens"] == 17


def test_backend_failure_is_502(store, services):
    app, fake = _make(store, services, fake=FakeOllama(fail_times=10, retryable=False))
    with TestClient(app) as c:
        r = _chat(c)
    assert r.status_code == 502 and r.json()["error"]["code"] == "generation_failed"


# --- 모델 가드·고정 옵션 ------------------------------------------------------

def test_guard_suffix_and_fixed_options_apply_to_chat(store, services):
    raw = copy.deepcopy(ROLES_RAW)
    raw["model_guards"] = {"small": {"system_suffix": "[출력 규칙] 한글로만",
                                     "verify_math": True, "options": {"num_ctx": 32768}}}
    roles = RoleConfig.from_dict(raw)
    fake = FakeOllama()
    fake.chat_replies.append({"content": "(46 ÷ 275) × 100 = 10%\n```\nx = 5 - 3 = 9\n```"})
    app, _ = _make(store, services, roles=roles, fake=fake)
    with TestClient(app) as c:
        d = _chat(c, num_ctx=999).json()
    call = fake.chat_calls[-1]
    assert call["messages"][0]["content"].endswith("[출력 규칙] 한글로만")
    assert call["options"]["num_ctx"] == 32768          # 클라이언트가 못 바꾼다
    out = d["choices"][0]["message"]["content"]
    assert "= 17%" in out                               # 글은 고치고
    assert "x = 5 - 3 = 9" in out                       # 코드 블록은 그대로


def test_fixed_options_apply_to_plain_generate_too(store, services):
    raw = copy.deepcopy(ROLES_RAW)
    raw["model_guards"] = {"small": {"options": {"num_ctx": 32768}}}
    app, fake = _make(store, services, roles=RoleConfig.from_dict(raw))
    with TestClient(app) as c:
        c.post("/v1/generate", headers=H_BETA, json={"role": "fast", "prompt": "x", "wait": 5})
    assert fake.options_seen[-1]["num_ctx"] == 32768
    assert fake.options_seen[-1]["temperature"] == 0.3   # 역할 옵션은 유지


def test_fix_math_outside_code_unit():
    out, fixes = guards.fix_math_outside_code("a 300 − 240 = 50\n```py\ny = 300 - 240 = 50\n```")
    assert out.startswith("a 300 − 240 = 60") and "y = 300 - 240 = 50" in out
    assert len(fixes) == 1
