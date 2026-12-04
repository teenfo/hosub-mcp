"""OpenAI 호환 입구 — `GET /v1/models`, `POST /v1/chat/completions`.

코딩 도구·채팅 앱의 "Custom model API(OpenAI Chat Completions)" 설정으로 게이트웨이를
그대로 붙일 수 있게 한다. 새 실행 경로가 아니라 **번역 계층**이다:
인증·역할 권한·레이트리밋·대기열·메모리 예산·모델 가드는 기존 잡 경로를 그대로 탄다.

- model 필드 = **역할 이름**(예: ext_general). 역할의 실제 모델 이름(qwen4:35b-a3b)을
  보내도 그 모델을 쓰는 허용 역할로 바꿔 준다.
- 대화·도구 정의는 Ollama 형식으로 바꿔 잡의 chat_json 에 싣는다 → 스케줄러가 /api/chat.
- 스트리밍은 **한 번에 나오는 스트림**이다: 잡이 끝날 때까지 SSE 주석으로 연결을
  유지하다가 답 전체를 한 조각으로 보낸다(모델 가드가 완성된 답을 고친 뒤라서).
- 오류는 OpenAI 모양({"error": {"message", "type", "code"}})으로 낸다 — 클라이언트
  SDK 가 그 모양을 파싱한다.
"""

from __future__ import annotations

import json
import time
import uuid

# 클라이언트가 바꿀 수 있는 생성 옵션(OpenAI 이름 → Ollama 이름).
# num_ctx 처럼 메모리·재적재에 걸리는 값은 받지 않는다(모델 가드가 고정).
_CLIENT_OPTIONS = {
    "temperature": "temperature",
    "top_p": "top_p",
    "seed": "seed",
    "max_tokens": "num_predict",
    "max_completion_tokens": "num_predict",
    "presence_penalty": "presence_penalty",
    "frequency_penalty": "frequency_penalty",
}


class CompatError(Exception):
    def __init__(self, status: int, message: str, *, type_: str = "invalid_request_error",
                 code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type_
        self.code = code

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.type, "code": self.code}}


def error_body(message: str, *, type_: str, code: str | None = None) -> dict:
    return {"error": {"message": message, "type": type_, "code": code}}


def allowed_generate_roles(roles, svc) -> list:
    return [r for r in roles.roles if r.kind == "generate" and svc.may_use(r.name)
            and not r.name.startswith("_")]


def list_models(roles, svc) -> dict:
    """역할 이름이 곧 모델 ID 다. 실제 모델은 owned_by 옆에 참고로만 둔다."""
    return {"object": "list", "data": [
        {"id": r.name, "object": "model", "created": 0, "owned_by": "hosub",
         "backend_model": r.model}
        for r in allowed_generate_roles(roles, svc)
    ]}


def resolve_role(model_field, roles, svc):
    name = str(model_field or "").strip()
    if not name:
        raise CompatError(400, "model 이 필요합니다(역할 이름, GET /v1/models 참고).",
                          code="model_required")
    allowed = allowed_generate_roles(roles, svc)
    for r in allowed:
        if r.name == name:
            return r
    # 실제 모델 이름을 보낸 경우 — 그 모델을 쓰는 허용 역할로
    for r in allowed:
        if r.model == name:
            return r
    if roles.role(name) is not None:
        raise CompatError(403, f"이 토큰으로는 '{name}' 을 쓸 수 없습니다.",
                          type_="permission_error", code="forbidden")
    raise CompatError(404, f"모델 '{name}' 이 없습니다. GET /v1/models 로 확인하세요.",
                      code="model_not_found")


def _text_and_images(content) -> tuple[str, list[str]]:
    """OpenAI content(문자열 또는 parts 배열) → (텍스트, base64 이미지들)."""
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise CompatError(400, "message.content 형식이 잘못됐습니다.", code="invalid_content")
    texts, images = [], []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("text", "input_text"):
            texts.append(str(part.get("text") or ""))
        elif kind in ("image_url", "input_image"):
            url = part.get("image_url")
            url = url.get("url") if isinstance(url, dict) else url
            if isinstance(url, str) and url.startswith("data:") and "," in url:
                images.append(url.split(",", 1)[1])
            else:
                # 원격 이미지 URL 은 받지 않는다 — 게이트웨이가 외부로 내려받는 경로가 생긴다
                raise CompatError(400, "이미지는 data: URL(base64)로만 보낼 수 있습니다.",
                                  code="image_url_not_supported")
    return "\n".join(t for t in texts if t), images


def _arguments_dict(args) -> dict:
    if isinstance(args, dict):
        return args
    if isinstance(args, str) and args.strip():
        try:
            v = json.loads(args)
            return v if isinstance(v, dict) else {"value": v}
        except ValueError:
            return {"raw": args}
    return {}


def convert_messages(messages, default_system: str | None) -> list[dict]:
    """OpenAI messages → Ollama /api/chat messages."""
    if not isinstance(messages, list) or not messages:
        raise CompatError(400, "messages 가 비어 있습니다.", code="messages_required")
    out: list[dict] = []
    systems: list[str] = []
    call_names: dict[str, str] = {}   # tool_call_id → 함수 이름
    for m in messages:
        if not isinstance(m, dict):
            raise CompatError(400, "messages 항목은 객체여야 합니다.", code="invalid_message")
        role = m.get("role")
        text, images = _text_and_images(m.get("content"))
        if role in ("system", "developer"):
            systems.append(text)
            continue
        if role == "user":
            msg = {"role": "user", "content": text}
            if images:
                msg["images"] = images
            out.append(msg)
        elif role == "assistant":
            msg = {"role": "assistant", "content": text}
            calls = []
            for c in m.get("tool_calls") or []:
                fn = (c or {}).get("function") or {}
                if c.get("id"):
                    call_names[c["id"]] = fn.get("name") or ""
                calls.append({"function": {"name": fn.get("name") or "",
                                           "arguments": _arguments_dict(fn.get("arguments"))}})
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
        elif role in ("tool", "function"):
            msg = {"role": "tool", "content": text}
            name = m.get("name") or call_names.get(m.get("tool_call_id") or "")
            if name:
                msg["tool_name"] = name
            out.append(msg)
        else:
            raise CompatError(400, f"알 수 없는 role: {role!r}", code="invalid_role")
    system = "\n\n".join(s for s in systems if s) or (default_system or "")
    if system:
        out.insert(0, {"role": "system", "content": system})
    if not any(m["role"] in ("user", "tool") for m in out):
        raise CompatError(400, "user 메시지가 없습니다.", code="messages_required")
    return out


def convert_tools(tools) -> list | None:
    if not tools:
        return None
    if not isinstance(tools, list):
        raise CompatError(400, "tools 는 배열이어야 합니다.", code="invalid_tools")
    out = []
    for t in tools:
        if isinstance(t, dict) and t.get("type") == "function" and isinstance(t.get("function"), dict):
            out.append({"type": "function", "function": t["function"]})
    return out or None


def build_options(role_options: dict, body: dict) -> dict:
    opts = dict(role_options or {})
    for src, dst in _CLIENT_OPTIONS.items():
        v = body.get(src)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            opts[dst] = v
    stop = body.get("stop")
    if isinstance(stop, str):
        opts["stop"] = [stop]
    elif isinstance(stop, list) and all(isinstance(x, str) for x in stop):
        opts["stop"] = stop
    return opts


def prompt_chars(messages: list[dict]) -> int:
    return sum(len(m.get("content") or "") for m in messages)


def summary_prompt(messages: list[dict]) -> str:
    """잡 목록·감사용 한 줄 — 마지막 사용자 발화(없으면 마지막 메시지)."""
    for m in reversed(messages):
        if m.get("role") == "user" and m.get("content"):
            return m["content"]
    return messages[-1].get("content") or "(chat)"


def _openai_tool_calls(raw) -> list[dict]:
    out = []
    for i, c in enumerate(raw or []):
        fn = (c or {}).get("function") or {}
        args = fn.get("arguments")
        out.append({
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "index": i,
            "function": {"name": fn.get("name") or "",
                         "arguments": args if isinstance(args, str)
                         else json.dumps(args or {}, ensure_ascii=False)},
        })
    return out


def _finish_reason(metrics: dict, has_calls: bool) -> str:
    if has_calls:
        return "tool_calls"
    return "length" if metrics.get("done_reason") == "length" else "stop"


def _usage(metrics: dict) -> dict:
    p = int(metrics.get("prompt_eval_count") or 0)
    c = int(metrics.get("eval_count") or 0)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def completion(job: dict, model_label: str) -> dict:
    metrics = job.get("metrics") or {}
    calls = _openai_tool_calls(metrics.get("tool_calls"))
    message: dict = {"role": "assistant", "content": job.get("response") or ""}
    if calls:
        message["tool_calls"] = [{k: v for k, v in c.items() if k != "index"} for c in calls]
        if not message["content"]:
            message["content"] = None
    return {
        "id": f"chatcmpl-{job['id']}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_label,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": _finish_reason(metrics, bool(calls))}],
        "usage": _usage(metrics),
    }


def sse(data: dict | str) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"data: {payload}\n\n".encode()


def stream_chunks(job: dict, model_label: str, *, include_usage: bool) -> list[bytes]:
    """완성된 잡 → 스트림 조각들(내용 한 조각 + 종료 조각 [+ 사용량] + [DONE])."""
    metrics = job.get("metrics") or {}
    cid = f"chatcmpl-{job['id']}"
    created = int(time.time())
    base = {"id": cid, "object": "chat.completion.chunk", "created": created,
            "model": model_label}
    calls = _openai_tool_calls(metrics.get("tool_calls"))
    delta: dict = {}
    if job.get("response"):
        delta["content"] = job["response"]
    if calls:
        delta["tool_calls"] = calls
    out = []
    if delta:
        out.append(sse({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}))
    out.append(sse({**base, "choices": [{"index": 0, "delta": {},
                                         "finish_reason": _finish_reason(metrics, bool(calls))}]}))
    if include_usage:
        out.append(sse({**base, "choices": [], "usage": _usage(metrics)}))
    out.append(sse("[DONE]"))
    return out


def first_chunk(job_id: str, model_label: str) -> bytes:
    return sse({"id": f"chatcmpl-{job_id}", "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model_label,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                             "finish_reason": None}]})
