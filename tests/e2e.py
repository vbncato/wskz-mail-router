"""Shared end-to-end checks against the running stack: real POST, then the new message in Mailpit.
Standard library only, so it runs inside the API container (`docker compose exec api ...`)."""

import email
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from email import policy

API = os.environ.get("E2E_API_URL", "http://127.0.0.1:8000")
MAILPIT = os.environ.get("MAILPIT_URL", "http://mailpit:8025")
CODES = {"human-resources@example.com": "human-resources", "help-desk@example.com": "help-desk",
         "it@example.com": "it", "kadry@example.com": "kadry", "other@example.com": "other"}  # from the task text


def fresh_sender() -> str:
    """A new plus-address per attempt: an older message can never match it."""
    return f"demo+{uuid.uuid4().hex[:12]}@example.com"


def post_message(sender: str, text: str, timeout: float = 300) -> dict:
    body = json.dumps({"email": sender, "message": text}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(API + "/api/v1/messages", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, TimeoutError) as exc:
        return {"http_status": None, "error": "client_" + type(exc).__name__,
                "api_ms": round((time.monotonic() - started) * 1000)}
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {"error": "client_not_json"}
    if not isinstance(payload, dict):
        payload = {"error": "client_not_object"}
    return {**payload, "http_status": status, "api_ms": round((time.monotonic() - started) * 1000),
            "_started": started}


def valid_success(result: dict) -> bool:
    """Check the HTTP contract. Evidence of a native call comes separately from the adapter log."""
    rid, call = result.get("request_id"), result.get("tool_call")
    return (result.get("http_status") == 200 and result.get("status") == "accepted_by_smtp"
            and isinstance(rid, str) and bool(rid) and isinstance(result.get("to"), str) and result["to"] in CODES
            and result.get("message_id") == f"<{rid}@router.example.com>"
            and isinstance(call, dict) and call.get("name") == "send_email"
            and type(call.get("count")) is int and call["count"] == 1)


def _get(path: str, raw: bool = False):
    with urllib.request.urlopen(MAILPIT + path, timeout=10) as response:
        data = response.read()
    return data if raw else json.loads(data)


def find_messages(message_id: str, sender: str, deadline_s: float = 15.0):
    """Bounded poll (never re-POST). Returns (matches by Message-ID, matches by Reply-To, poll ms, observation timestamp)."""
    wanted = message_id.strip("<>")
    started = time.monotonic()
    while True:
        by_id, by_reply_to, offset = [], [], 0
        while True:
            page = _get(f"/api/v1/messages?start={offset}&limit=200")
            items = page.get("messages", [])
            for item in items:
                if item.get("MessageID", "").strip("<>") == wanted:
                    by_id.append(item)
                if any(a.get("Address") == sender for a in item.get("ReplyTo") or []):
                    by_reply_to.append(item)
            offset += len(items)
            if not items or offset >= page.get("messages_count", page.get("total", 0)):
                break
        observed = time.monotonic()
        if by_id or observed - started > deadline_s:
            return by_id, by_reply_to, round((observed - started) * 1000), observed
        time.sleep(0.3)


def verify_mail(result: dict, sender: str, text: str) -> dict:
    """Independent check of the new message: To, single Reply-To, body, IDs, no extra recipients, no duplicate."""
    by_id, by_reply_to, poll_ms, observed = find_messages(result["message_id"], sender)
    checks = {"found": len(by_id) == 1, "single_copy": len(by_id) == 1 and len(by_reply_to) == 1,
              "poll_ms": poll_ms,
              "mail_ms": round((observed - result["_started"]) * 1000) if len(by_id) == 1 else None}
    if len(by_id) != 1:
        return checks
    raw = _get(f"/api/v1/message/{by_id[0]['ID']}/raw", raw=True)
    detail = _get(f"/api/v1/message/{by_id[0]['ID']}")
    msg = email.message_from_bytes(raw, policy=policy.default)
    content = msg.get_content().replace("\r\n", "\n")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    checks.update({
        "mailpit_id": by_id[0]["ID"],
        "to": msg.get_all("To") == [result["to"]] and [a["Address"] for a in detail.get("To", [])] == [result["to"]],
        "reply_to": msg.get_all("Reply-To") == [sender]
                    and [a["Address"] for a in detail.get("ReplyTo", [])] == [sender],
        "no_cc_bcc": msg.get("Cc") is None and msg.get("Bcc") is None and not detail.get("Cc")
                     and not detail.get("Bcc"),
        "body": content in (text, text + "\n"),
        "ids": msg.get_all("Message-ID") == [result["message_id"]]
               and msg.get_all("X-Request-ID") == [result["request_id"]],
    })
    checks["ok"] = all(checks[k] for k in ("found", "single_copy", "to", "reply_to", "no_cc_bcc", "body", "ids"))
    return checks
