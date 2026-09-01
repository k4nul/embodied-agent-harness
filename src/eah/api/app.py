"""FastAPI application exposing only versioned, policy-enforced operations."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import (
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from eah.application import PROJECT_ROOT, ApplicationContext, build_context
from eah.config import Settings, load_settings
from eah.domain import CommandSource
from eah.runtime.service import CommandResponse, CommandServiceError
from eah.voice import AudioInput, TranscriptionProviderError, VoiceInputError

from .models import ConfirmationRequest, ProblemDetails, TextCommandRequest


class RequestBodyLimitMiddleware:
    """Reject declared and streamed request bodies beyond a fixed byte limit."""

    def __init__(self, app: ASGIApp, *, maximum_bytes: int) -> None:
        self.app = app
        self.maximum_bytes = maximum_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                await _send_problem(
                    send, 400, "INVALID_CONTENT_LENGTH", "Content-Length가 잘못되었습니다."
                )
                return
            if declared > self.maximum_bytes:
                await _send_problem(
                    send, 413, "REQUEST_TOO_LARGE", "요청 본문 크기 제한을 초과했습니다."
                )
                return
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.maximum_bytes:
                    raise _BodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _BodyTooLarge:
            await _send_problem(
                send, 413, "REQUEST_TOO_LARGE", "요청 본문 크기 제한을 초과했습니다."
            )


class _BodyTooLarge(Exception):
    pass


async def _send_problem(send: Send, status: int, error_code: str, detail: str) -> None:
    body = json.dumps(
        {
            "type": f"about:blank#{error_code.lower()}",
            "title": "Request rejected",
            "status": status,
            "detail": detail,
            "error_code": error_code,
            "request_id": str(uuid4()),
            "action_id": None,
            "rule_ids": [],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/problem+json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def create_app(
    settings: Settings | None = None,
    *,
    context: ApplicationContext | None = None,
) -> FastAPI:
    """Create an app; tests may inject a fully composed context."""

    configured = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime = context or await build_context(configured)
        app.state.context = runtime
        try:
            yield
        finally:
            await runtime.close()

    app = FastAPI(
        title="Embodied Agent Harness",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    maximum_body = max(1_048_576, configured.audio_max_bytes + 1_048_576)
    app.add_middleware(RequestBodyLimitMiddleware, maximum_bytes=maximum_body)

    @app.middleware("http")
    async def bearer_auth(request: Request, call_next: Any) -> Any:
        if configured.is_public_bind:
            expected = configured.api_token
            authorization = request.headers.get("authorization", "")
            scheme, _, supplied = authorization.partition(" ")
            if (
                expected is None
                or scheme.casefold() != "bearer"
                or not secrets.compare_digest(supplied, expected.get_secret_value())
            ):
                return _problem_response(
                    request,
                    status=401,
                    error_code="AUTHENTICATION_REQUIRED",
                    detail="유효한 Bearer 인증이 필요합니다.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
        return await call_next(request)

    @app.exception_handler(CommandServiceError)
    async def command_error(request: Request, error: CommandServiceError) -> JSONResponse:
        return _problem_response(
            request,
            status=error.status_code,
            error_code=error.error_code,
            detail=error.detail,
        )

    @app.exception_handler(VoiceInputError)
    async def voice_input_error(request: Request, error: VoiceInputError) -> JSONResponse:
        status = 413 if error.error_code in {"AUDIO_TOO_LARGE", "AUDIO_TOO_LONG"} else 400
        return _problem_response(
            request, status=status, error_code=error.error_code, detail=error.detail
        )

    @app.exception_handler(TranscriptionProviderError)
    async def transcription_error(
        request: Request, error: TranscriptionProviderError
    ) -> JSONResponse:
        return _problem_response(
            request, status=503, error_code=error.error_code, detail=error.detail
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        safe_errors = [
            {"location": list(item["loc"]), "message": item["msg"], "type": item["type"]}
            for item in error.errors()
        ]
        return _problem_response(
            request,
            status=422,
            error_code="REQUEST_VALIDATION_FAILED",
            detail="요청 형식이 유효하지 않습니다.",
            errors=safe_errors,
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> JSONResponse:
        return _problem_response(
            request,
            status=error.status_code,
            error_code="HTTP_ERROR",
            detail=str(error.detail),
        )

    @app.get("/health", tags=["operations"])
    async def health() -> dict[str, str]:
        return {"status": "healthy"}

    @app.get("/ready", tags=["operations"])
    async def ready(request: Request, response: Response) -> dict[str, object]:
        result = await _context(request).readiness()
        if result["status"] != "ready":
            response.status_code = 503
        return result

    @app.get("/api/v1/capabilities")
    async def list_capabilities(request: Request) -> dict[str, object]:
        items = []
        for capability in _context(request).registry.capabilities:
            items.append(
                {
                    "id": capability.capability_id,
                    "display_name": capability.metadata.display_name,
                    "description": capability.spec.description,
                    "risk_level": capability.spec.risk_level.value,
                    "confirmation_policy": capability.spec.policy.confirmation.value,
                    "tool": capability.tool_definition().model_dump(mode="json"),
                }
            )
        return {"items": items}

    @app.get("/api/v1/capabilities/{capability_id}")
    async def get_capability(capability_id: str, request: Request) -> dict[str, object]:
        try:
            capability = _context(request).registry.get(capability_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return capability.model_dump(mode="json", by_alias=True)

    @app.get("/api/v1/devices")
    async def list_devices(request: Request) -> dict[str, object]:
        return {
            "items": [
                {
                    "device_id": device.device_id,
                    "display_name": device.metadata.display_name,
                    "adapter_type": device.spec.adapter.type.value,
                    "enabled": device.spec.enabled,
                }
                for device in _context(request).registry.devices
            ]
        }

    @app.get("/api/v1/devices/{device_id}/state")
    async def device_state(device_id: str, request: Request) -> dict[str, object]:
        try:
            snapshot = await _context(request).supervisor.snapshot(device_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return snapshot.model_dump(mode="json")

    @app.post("/api/v1/commands/text", response_model=CommandResponse)
    async def text_command(
        body: TextCommandRequest,
        request: Request,
        idempotency_header: Annotated[
            str | None, Header(alias="Idempotency-Key", max_length=255)
        ] = None,
    ) -> CommandResponse:
        key = _idempotency_key(body.idempotency_key, idempotency_header)
        return await _context(request).command_service.text_command(
            device_id=body.device_id,
            text=body.text,
            idempotency_key=key,
            session_id=body.session_id,
            locale=body.locale,
        )

    @app.post("/api/v1/commands/voice", response_model=CommandResponse)
    async def voice_command(
        request: Request,
        audio: Annotated[UploadFile, File()],
        device_id: Annotated[str, Form(min_length=1, max_length=128)] = "sim-01",
        locale: Annotated[str, Form(min_length=2, max_length=35)] = "ko-KR",
        session_id: Annotated[UUID | None, Form()] = None,
        idempotency_key: Annotated[str | None, Form(min_length=1, max_length=255)] = None,
        duration_seconds: Annotated[
            float | None,
            Form(ge=0, le=60, allow_inf_nan=False),
        ] = None,
        idempotency_header: Annotated[
            str | None, Header(alias="Idempotency-Key", max_length=255)
        ] = None,
    ) -> CommandResponse:
        runtime = _context(request)
        key = _idempotency_key(idempotency_key, idempotency_header)
        content_type = audio.content_type or "application/octet-stream"
        try:
            content = await audio.read(runtime.settings.audio_max_bytes + 1)
        finally:
            await audio.close()
        audio_input = AudioInput(
            content=content,
            mime_type=content_type,
            duration_seconds=duration_seconds,
        )
        transcript_result = await runtime.transcription.transcribe(audio_input, locale)
        await runtime.event_bus.publish(
            "voice.transcribed",
            {"transcript": transcript_result.text},
            device_id=device_id,
        )
        return await runtime.command_service.text_command(
            device_id=device_id,
            text=transcript_result.text,
            idempotency_key=key,
            session_id=session_id,
            locale=locale,
            source=CommandSource.VOICE,
            transcript=transcript_result.text,
        )

    @app.get("/api/v1/actions/{action_id}", response_model=CommandResponse)
    async def get_action(action_id: UUID, request: Request) -> CommandResponse:
        return await _context(request).command_service.action_response(action_id)

    @app.post("/api/v1/actions/{action_id}/confirm", response_model=CommandResponse)
    async def confirm_action(
        action_id: UUID, body: ConfirmationRequest, request: Request
    ) -> CommandResponse:
        return await _context(request).command_service.confirm_action(action_id, body.token)

    @app.post("/api/v1/actions/{action_id}/cancel", response_model=CommandResponse)
    async def cancel_action(action_id: UUID, request: Request) -> CommandResponse:
        return await _context(request).command_service.cancel_action(action_id)

    @app.post("/api/v1/devices/{device_id}/stop", response_model=CommandResponse)
    async def stop_device(device_id: str, request: Request) -> CommandResponse:
        return await _context(request).command_service.direct_safety_command(
            device_id=device_id, emergency=False
        )

    @app.post("/api/v1/devices/{device_id}/emergency-stop", response_model=CommandResponse)
    async def emergency_stop_device(device_id: str, request: Request) -> CommandResponse:
        return await _context(request).command_service.direct_safety_command(
            device_id=device_id, emergency=True
        )

    @app.get("/api/v1/audit/events")
    async def audit_events(
        request: Request,
        action_id: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=1_000)] = 100,
    ) -> dict[str, object]:
        events = await _context(request).audit.list_events(action_id=action_id, limit=limit)
        return {"items": [event.model_dump(mode="json") for event in events]}

    @app.get("/api/v1/audit/export")
    async def audit_export(request: Request, action_id: UUID | None = None) -> PlainTextResponse:
        content = await _context(request).audit.export_jsonl(action_id=action_id)
        return PlainTextResponse(
            content,
            media_type="application/x-ndjson",
            headers={"Content-Disposition": "attachment; filename=eah-audit.jsonl"},
        )

    @app.get("/api/v1/events")
    async def events(request: Request) -> StreamingResponse:
        async def stream() -> AsyncIterator[str]:
            async with _context(request).event_bus.subscribe() as queue:
                yield ": connected\n\n"
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield ": heartbeat\n\n"
                        continue
                    encoded = json.dumps(
                        event.model_dump(mode="json"),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    yield f"data: {encoded}\n\n"

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    web_root = PROJECT_ROOT / "web"
    app.mount("/static", StaticFiles(directory=web_root), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(web_root / "index.html")

    return app


def _context(request: Request) -> ApplicationContext:
    runtime = request.app.state.context
    if not isinstance(runtime, ApplicationContext):
        raise RuntimeError("application context is not initialized")
    return runtime


def _idempotency_key(body_value: str | None, header_value: str | None) -> str:
    if body_value is not None and header_value is not None and body_value != header_value:
        raise CommandServiceError(
            "IDEMPOTENCY_KEY_MISMATCH",
            "본문과 Idempotency-Key header 값이 다릅니다.",
        )
    return body_value or header_value or str(uuid4())


def _problem_response(
    request: Request,
    *,
    status: int,
    error_code: str,
    detail: str,
    headers: dict[str, str] | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> JSONResponse:
    request_id = _request_id(request)
    problem = ProblemDetails(
        type=f"about:blank#{error_code.lower()}",
        title=_problem_title(status),
        status=status,
        detail=detail,
        error_code=error_code,
        request_id=request_id,
        errors=errors,
    )
    return JSONResponse(
        problem.model_dump(mode="json", exclude_none=True),
        status_code=status,
        media_type="application/problem+json",
        headers=headers,
    )


def _request_id(request: Request) -> UUID:
    value = request.headers.get("x-request-id")
    if value is not None:
        try:
            return UUID(value)
        except ValueError:
            pass
    return uuid4()


def _problem_title(status: int) -> str:
    return {
        400: "Bad Request",
        401: "Unauthorized",
        404: "Not Found",
        409: "Conflict",
        413: "Content Too Large",
        422: "Unprocessable Content",
        503: "Service Unavailable",
    }.get(status, "Request Failed")
