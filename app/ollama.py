"""Direct client of the local Ollama HTTP API: readiness, model download, warm-up and one chat call with tools."""

import json
import time

import httpx

from .events import event

# Same options for warm-up and requests: a different num_ctx would make Ollama reload the model.
CHAT_OPTIONS = {"temperature": 0, "num_ctx": 4096}
# Observed for every tested tag when a tool call is returned. Anything else (length, missing, unknown)
# means we cannot trust that the decision is complete, so nothing is sent.
NORMAL_DONE_REASONS = frozenset({"stop"})


class ModelUnavailable(Exception):
    """Ollama is unreachable, the tag is missing or Ollama reported an error (503)."""


class ModelTimeout(Exception):
    """No answer within the deadline (504)."""


class ModelBadResponse(Exception):
    """HTTP 200 but not a complete assistant answer (502 invalid_tool_call). Message is a safe category."""


def wait_for_server(client: httpx.Client, deadline_s: float) -> str:
    """Poll GET /api/version until Ollama answers or the deadline passes. Returns the server version."""
    end = time.monotonic() + deadline_s
    while True:
        try:
            response = client.get("/api/version", timeout=3.0)
            if response.status_code == 200:
                return str(response.json().get("version", "unknown"))
        except (httpx.TransportError, ValueError):
            pass
        if time.monotonic() >= end:
            raise ModelUnavailable("ollama_not_reachable")
        time.sleep(1.0)


def find_model(client: httpx.Client, model: str):
    response = client.get("/api/tags", timeout=10.0)
    response.raise_for_status()
    for item in response.json().get("models", []):
        if item.get("name") == model or item.get("model") == model:
            return item
    return None


def pull_model(client: httpx.Client, model: str, deadline_s: float) -> None:
    """POST /api/pull with streaming so the download progress is visible in the API logs."""
    end = time.monotonic() + deadline_s
    timeout = httpx.Timeout(connect=10.0, read=600.0, write=10.0, pool=10.0)
    last_status, last_log = None, 0.0
    with client.stream("POST", "/api/pull", json={"model": model, "stream": True}, timeout=timeout) as response:
        if response.status_code != 200:
            raise ModelUnavailable(f"pull_http_{response.status_code}")
        for line in response.iter_lines():
            if not line:
                continue
            update = json.loads(line)
            if "error" in update:
                raise ModelUnavailable("pull_error: " + str(update["error"])[:200])
            last_status = update.get("status")
            now = time.monotonic()
            if update.get("total") and now - last_log >= 10:
                last_log = now
                event("startup_model_download", model=model,
                      completed_mb=int(update.get("completed", 0) / 1e6), total_mb=int(update["total"] / 1e6))
            if now > end:
                raise ModelTimeout("pull_deadline")
    if last_status != "success":
        raise ModelUnavailable(f"pull_unfinished: {last_status}")


def _ms(value):
    """Ollama durations are nanoseconds. A missing or malformed value stays unknown (None), never 0."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return round(value / 1e6)
    return None


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def metrics(data: dict) -> dict:
    """Counters only. No model text, no reasoning: just lengths and a flag."""
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    content, thinking = message.get("content"), message.get("thinking")
    return {
        "done_reason": data.get("done_reason") if isinstance(data.get("done_reason"), str) else None,
        "load_ms": _ms(data.get("load_duration")),
        "prompt_tokens": _count(data.get("prompt_eval_count")),
        "prompt_ms": _ms(data.get("prompt_eval_duration")),
        "output_tokens": _count(data.get("eval_count")),
        "output_ms": _ms(data.get("eval_duration")),
        "ollama_total_ms": _ms(data.get("total_duration")),
        "content_chars": len(content) if isinstance(content, str) else None,
        "thinking_present": bool(thinking) if thinking is None or isinstance(thinking, str) else None,
    }


def preload(client: httpx.Client, model: str, timeout_s: float) -> dict:
    """Load the weights into memory (chat request without messages). Does not generate anything."""
    response = client.post("/api/chat", json={"model": model, "stream": False, "options": CHAT_OPTIONS},
                           timeout=httpx.Timeout(connect=5.0, read=timeout_s, write=10.0, pool=5.0))
    response.raise_for_status()
    data = response.json()
    if data.get("done") is not True:
        raise ModelBadResponse("preload_not_done")
    return metrics(data)


def warm_up(client: httpx.Client, model: str, system: str, tool: dict, timeout_s: float, think=None) -> dict:
    """Load the weights and evaluate the fixed prefix (system prompt + tool schema) once, so later requests
    reuse it from Ollama's prompt cache. One generated token, no tool executor involved, nothing is sent."""
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": "start"}],
        "tools": [tool],
        "stream": False,
        "options": {**CHAT_OPTIONS, "num_predict": 1},
    }
    if think is not None:
        body["think"] = think
    response = client.post("/api/chat", json=body,
                           timeout=httpx.Timeout(connect=5.0, read=timeout_s, write=10.0, pool=5.0))
    response.raise_for_status()
    data = response.json()
    check_answer(data, warmup=True)
    return metrics(data)


def check_answer(data, *, warmup: bool = False) -> dict:
    """Completeness of a native /api/chat answer. Returns the assistant message."""
    if not isinstance(data, dict):
        raise ModelBadResponse("not_an_object")
    if data.get("error"):
        raise ModelUnavailable("model_error")
    if data.get("done") is not True:
        raise ModelBadResponse("not_done")
    reason = data.get("done_reason")
    # The one-token warm-up can stop on the generation limit. Never execute it.
    if not isinstance(reason, str) or (reason not in NORMAL_DONE_REASONS and not (warmup and reason == "length")):
        raise ModelBadResponse("truncated" if reason == "length" else "unexpected_done_reason")
    message = data.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise ModelBadResponse("malformed_message")
    return message


def chat_with_tool(client: httpx.Client, model: str, system: str, user_text: str, tool: dict,
                   timeout_s: float, think=None):
    """One native /api/chat request with exactly one tool. No retries. Returns (tool_calls, metrics)."""
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_text}],
        "tools": [tool],
        "stream": False,
        "options": CHAT_OPTIONS,
    }
    if think is not None:
        body["think"] = think
    try:
        response = client.post("/api/chat", json=body,
                               timeout=httpx.Timeout(connect=5.0, read=timeout_s, write=10.0, pool=5.0))
    except httpx.TimeoutException as exc:
        raise ModelTimeout(type(exc).__name__) from exc
    except httpx.TransportError as exc:
        raise ModelUnavailable(type(exc).__name__) from exc
    if response.status_code != 200:
        raise ModelUnavailable(f"http_{response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise ModelBadResponse("not_json") from exc
    measured = metrics(data) if isinstance(data, dict) else {}
    message = check_answer(data)
    return message.get("tool_calls"), measured
