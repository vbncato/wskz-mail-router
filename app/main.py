"""HTTP API: one request -> one native tool call of the local model -> at most one SMTP attempt."""

import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import httpx
from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from . import mail, ollama, routing
from .events import event

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")
MODEL = os.environ.get("OLLAMA_MODEL", "qwen3:4b-instruct")
SMTP_HOST = os.environ.get("SMTP_HOST", "mailpit")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "1025"))
MAILPIT_URL = os.environ.get("MAILPIT_URL", "http://mailpit:8025")
MODEL_TIMEOUT_S = 180.0
PULL_DEADLINE_S = 3600.0
SMTP_TIMEOUT_S = 10.0
MAX_MESSAGE_CHARS = 2000


@asynccontextmanager
async def lifespan(app: FastAPI):
    started = time.monotonic()
    client = httpx.Client(base_url=OLLAMA_URL, timeout=10.0)
    app.state.ollama = client
    stage = "ollama_reachable"
    try:
        version = ollama.wait_for_server(client, deadline_s=180)
        event("startup_ollama_reachable", ollama_version=version, elapsed_s=round(time.monotonic() - started, 1))
        stage = "model_present"
        found = ollama.find_model(client, MODEL)
        pulled = False
        if found is None:
            event("startup_model_download_start", model=MODEL)
            ollama.pull_model(client, MODEL, PULL_DEADLINE_S)
            pulled = True
            found = ollama.find_model(client, MODEL)
            if found is None:
                raise ollama.ModelUnavailable("model_missing_after_pull")
        event("startup_model_present", model=MODEL, pulled=pulled, digest=found.get("digest"),
              size_mb=int(found.get("size", 0) / 1e6), elapsed_s=round(time.monotonic() - started, 1))
        stage = "warmup"
        warm = ollama.warm_up(client, MODEL, routing.SYSTEM_PROMPT, routing.SEND_EMAIL_TOOL, MODEL_TIMEOUT_S)
        event("startup_warmup_done", model=MODEL, **warm, elapsed_s=round(time.monotonic() - started, 1))
        stage = "smtp"
        mail.check_smtp(SMTP_HOST, SMTP_PORT, SMTP_TIMEOUT_S)
        stage = "mailpit_ui"
        httpx.get(MAILPIT_URL + "/readyz", timeout=5.0).raise_for_status()
    except Exception as exc:
        event("startup_failed", stage=stage, reason=type(exc).__name__, detail=str(exc)[:200])
        raise
    event("startup_ready", model=MODEL, elapsed_s=round(time.monotonic() - started, 1))
    yield
    client.close()


app = FastAPI(
    title="Lokalny router zgłoszeń",
    description=(
        "Lokalny model w Ollamie czyta zgłoszenie, wybiera jeden z pięciu działów i wywołuje funkcję "
        "`send_email`. Aplikacja sprawdza to wywołanie i wysyła jedną wiadomość do testowej skrzynki Mailpit "
        "(http://localhost:8025). Adres z pola `email` trafia do nagłówka Reply-To."
    ),
    version="1.0.0",
    docs_url="/api/v1/docs",
    openapi_url="/api/v1/openapi.json",
    redoc_url=None,
    lifespan=lifespan,
)


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr = Field(description="Jeden adres ASCII bez nazwy. Trafia wyłącznie do nagłówka Reply-To.")
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS,
                         description=f"Treść zgłoszenia po polsku, najwyżej {MAX_MESSAGE_CHARS} znaków.")

    @field_validator("email", mode="wrap")
    @classmethod
    def plain_address_only(cls, value, handler):
        # This PoC uses regular SMTP without SMTPUTF8. Keep the validated spelling, including +tags.
        if (not isinstance(value, str) or not value.isascii()
                or any(ch in '<>,;"' or ch.isspace() or ord(ch) < 32 for ch in value)):
            raise ValueError("Podaj jeden adres e-mail ASCII bez nazwy wyświetlanej.")
        handler(value)  # validate with EmailStr, which would otherwise normalize the domain
        return value

    @field_validator("message")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Treść zgłoszenia nie może być pusta.")
        return value


class ToolCallInfo(BaseModel):
    name: Literal["send_email"]
    count: int = Field(description="Liczba natywnych wywołań narzędzia w odpowiedzi modelu.")


class MessageAccepted(BaseModel):
    request_id: str
    status: Literal["accepted_by_smtp"]
    to: str = Field(description="Adres wybrany przez model i przyjęty przez serwer SMTP.")
    message_id: str = Field(description="Nagłówek Message-ID wysłanej wiadomości.")
    tool_call: ToolCallInfo


class ErrorOut(BaseModel):
    request_id: str | None = None
    error: str
    reason: str | None = None
    message_id: str | None = None
    message: str
    fields: list[str] | None = None


NOT_SENT = "Wiadomość nie została wysłana."


def error_examples(*items):
    return {"application/json": {"examples": {code: {"summary": code, "value": value} for code, value in items}}}


RID = "cefc9a395d34469c9e449d73ec189c5a"
RESPONSES = {
    200: {"description": "Model wywołał send_email, a serwer SMTP przyjął jedną wiadomość.",
          "content": {"application/json": {"example": {
              "request_id": RID, "status": "accepted_by_smtp", "to": "help-desk@example.com",
              "message_id": f"<{RID}@router.example.com>", "tool_call": {"name": "send_email", "count": 1}}}}},
    422: {"model": ErrorOut, "description": "Nieprawidłowe dane wejściowe. Model i SMTP nie są wywoływane.",
          "content": error_examples(("invalid_request", {"error": "invalid_request", "fields": ["email"],
                                                         "message": "Nieprawidłowe dane wejściowe."}))},
    502: {"model": ErrorOut, "description": "Model nie zwrócił jednego poprawnego wywołania albo SMTP odrzucił "
                                            "wiadomość lub nie potwierdził jej przyjęcia.",
          "content": error_examples(
              ("invalid_tool_call", {"request_id": RID, "error": "invalid_tool_call", "reason": "no_tool_call",
                                     "message": "Model nie zwrócił prawidłowego wywołania narzędzia. " + NOT_SENT}),
              ("smtp_rejected", {"request_id": RID, "error": "smtp_rejected", "reason": "rcpt_to",
                                 "message": "Serwer pocztowy odrzucił wiadomość."}),
              ("delivery_unknown", {"request_id": RID, "error": "delivery_unknown", "reason": "data",
                                    "message_id": f"<{RID}@router.example.com>",
                                    "message": "Nie udało się potwierdzić przyjęcia wiadomości. "
                                               "Sprawdź ją w Mailpit przed ponowieniem."}))},
    503: {"model": ErrorOut, "description": "Model lub serwer pocztowy jest niedostępny. Nic nie wysłano.",
          "content": error_examples(
              ("model_unavailable", {"request_id": RID, "error": "model_unavailable",
                                     "message": "Model jest niedostępny. " + NOT_SENT}),
              ("smtp_unavailable", {"request_id": RID, "error": "smtp_unavailable", "reason": "connect",
                                    "message": "Serwer pocztowy jest niedostępny. " + NOT_SENT}))},
    504: {"model": ErrorOut, "description": "Model nie odpowiedział w wyznaczonym czasie. Nic nie wysłano.",
          "content": error_examples(("model_timeout", {"request_id": RID, "error": "model_timeout",
                                                       "message": "Model nie odpowiedział w wyznaczonym czasie. "
                                                                  + NOT_SENT}))},
}

EXAMPLES = {
    key: {"summary": f"{key} · {summary}", "value": {"email": "anna.nowak+demo@example.com", "message": text}}
    for key, summary, text in [
        ("S01", "Komputer", "Nie działa mi komputer."),
        ("S02", "Sieć", "Nie działa sieć w całym budynku."),
        ("S03", "Urlop", "Chciałbym zgłosić urlop na jutro."),
        ("S04", "Rekrutacja", "Chciałbym zapytać o etap rekrutacji na stanowisko pracownika administracji."),
        ("S05", "Inna sprawa", "Czy ktoś znalazł mój parasol?"),
        ("S06", "Portal urlopowy A", "Nie mogę zalogować się do systemu urlopowego. Proszę o pomoc z dostępem."),
        ("S07", "Portal urlopowy B", "Mogę już zalogować się do systemu. Proszę o korektę liczby dni urlopu."),
        ("S08", "Praca w IT", "Chciałbym aplikować na stanowisko w dziale IT."),
    ]
}


def error(status: int, request_id: str | None, code: str, text: str, **extra) -> JSONResponse:
    body = {"request_id": request_id, "error": code, **{k: v for k, v in extra.items() if v is not None},
            "message": text}
    return JSONResponse(status_code=status, content=body)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Name only the known fields. Unknown keys and submitted values are never echoed back.
    fields = set()
    for item in exc.errors():
        loc = item.get("loc", ())
        name = loc[1] if len(loc) > 1 else None
        fields.add(name if name in ("email", "message") and item.get("type") != "extra_forbidden" else "body")
    return JSONResponse(status_code=422, content={"error": "invalid_request", "fields": sorted(fields),
                                                  "message": "Nieprawidłowe dane wejściowe."})


@app.get("/ready", include_in_schema=False)
def ready() -> dict:
    return {"status": "ready"}


@app.post("/api/v1/messages", summary="Przekaż zgłoszenie do właściwego działu", response_model=MessageAccepted,
          responses=RESPONSES)
def create_message(payload: Annotated[MessageIn, Body(openapi_examples=EXAMPLES)]):
    started = time.monotonic()
    request_id = uuid.uuid4().hex
    message_id = f"<{request_id}@router.example.com>"
    event("request_received", request_id=request_id, message_chars=len(payload.message))

    def finish(response):
        event("request_finished", request_id=request_id, http_status=response.status_code,
              elapsed_ms=int((time.monotonic() - started) * 1000))
        return response

    model_started = time.monotonic()
    try:
        tool_calls, measured = ollama.chat_with_tool(app.state.ollama, MODEL, routing.SYSTEM_PROMPT,
                                                     routing.user_message(payload.message),
                                                     routing.SEND_EMAIL_TOOL, MODEL_TIMEOUT_S)
    except ollama.ModelTimeout:
        event("model_failed", request_id=request_id, error="model_timeout")
        return finish(error(504, request_id, "model_timeout",
                            "Model nie odpowiedział w wyznaczonym czasie. " + NOT_SENT))
    except ollama.ModelUnavailable as exc:
        event("model_failed", request_id=request_id, error="model_unavailable", reason=str(exc))
        return finish(error(503, request_id, "model_unavailable", "Model jest niedostępny. " + NOT_SENT))
    except ollama.ModelBadResponse as exc:
        event("tool_rejected", request_id=request_id, category=str(exc))
        return finish(error(502, request_id, "invalid_tool_call",
                            "Model nie zwrócił prawidłowego wywołania narzędzia. " + NOT_SENT, reason=str(exc)))

    calls = tool_calls if isinstance(tool_calls, list) else []
    event("model_response", request_id=request_id, model=MODEL, native_tool_calls=len(calls),
          function_names_ok=[isinstance(c, dict) and isinstance(c.get("function"), dict)
                             and c["function"].get("name") == routing.TOOL_NAME for c in calls],
          duration_ms=int((time.monotonic() - model_started) * 1000), **measured)
    try:
        recipient = routing.validate_tool_calls(tool_calls)
    except routing.ToolCallRejected as rejected:
        event("tool_rejected", request_id=request_id, category=rejected.category)
        return finish(error(502, request_id, "invalid_tool_call",
                            "Model nie zwrócił prawidłowego wywołania narzędzia. " + NOT_SENT,
                            reason=rejected.category))
    event("tool_validated", request_id=request_id, function=routing.TOOL_NAME,
          department=routing.DEPARTMENT_BY_ADDRESS[recipient])

    msg = mail.build_message(to=recipient, reply_to=payload.email, body=payload.message,
                             request_id=request_id, message_id=message_id)
    event("smtp_attempt", request_id=request_id, message_id=message_id, attempt=1)
    smtp_started = time.monotonic()
    try:
        accepted_to = mail.send(msg, SMTP_HOST, SMTP_PORT, SMTP_TIMEOUT_S)
    except mail.RecipientNotAllowed as exc:
        event("smtp_failed", request_id=request_id, message_id=message_id, error="recipient_not_allowed",
              stage=str(exc))
        return finish(error(502, request_id, "invalid_tool_call",
                            "Model nie zwrócił prawidłowego wywołania narzędzia. " + NOT_SENT,
                            reason="recipient_not_allowed"))
    except mail.SmtpUnavailable as exc:
        event("smtp_failed", request_id=request_id, message_id=message_id, error="smtp_unavailable", stage=str(exc))
        return finish(error(503, request_id, "smtp_unavailable", "Serwer pocztowy jest niedostępny. " + NOT_SENT,
                            reason=str(exc)))
    except mail.SmtpRejected as exc:
        event("smtp_failed", request_id=request_id, message_id=message_id, error="smtp_rejected", stage=str(exc))
        return finish(error(502, request_id, "smtp_rejected", "Serwer pocztowy odrzucił wiadomość.",
                            reason=str(exc)))
    except mail.DeliveryUnknown as exc:
        event("smtp_failed", request_id=request_id, message_id=message_id, error="delivery_unknown", stage=str(exc))
        return finish(error(502, request_id, "delivery_unknown",
                            "Nie udało się potwierdzić przyjęcia wiadomości. Sprawdź ją w Mailpit przed ponowieniem.",
                            reason=str(exc), message_id=message_id))
    event("smtp_accepted", request_id=request_id, message_id=message_id,
          smtp_ms=int((time.monotonic() - smtp_started) * 1000))
    return finish(JSONResponse(status_code=200, content={
        "request_id": request_id,
        "status": "accepted_by_smtp",
        "to": accepted_to,
        "message_id": message_id,
        "tool_call": {"name": routing.TOOL_NAME, "count": len(calls)},
    }))
