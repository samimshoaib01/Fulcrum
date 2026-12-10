import json
import logging
from collections.abc import AsyncIterator
from math import ceil
from time import time
from typing import Annotated, Literal, Self

from anyio import create_memory_object_stream, create_task_group
from anyio.streams.memory import MemoryObjectReceiveStream
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from fulcrum.providers.types import ErrorKind, Message, SamplingOptions, TokenUsage, estimate_text_tokens
from fulcrum.routing.api import GenerationBody, GenerationResponse, PreparedGeneration, prepare_generation, run_generation
from fulcrum.workspaces.api import (
    charge_dashboard_request, charge_generation_request, require_generation, require_models_read,
)


logger = logging.getLogger(__name__)
AUTO = "fulcrum-auto"


def _error(status: int, message: str, code: str | None = None, param: str | None = None) -> dict:
    error_type = {
        401: "authentication_error", 403: "permission_error", 429: "rate_limit_error",
    }.get(status, "server_error" if status >= 500 else "invalid_request_error")
    return {"error": {"message": message, "type": error_type, "param": param, "code": code}}


class OpenAIRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                if request.headers.get("Authorization") is None:
                    raise HTTPException(401, "Use a workspace API key.", headers={"WWW-Authenticate": "Bearer"})
                return await handler(request)
            except HTTPException as error:
                return JSONResponse(
                    _error(error.status_code, str(error.detail), None),
                    status_code=error.status_code, headers=error.headers,
                )
            except RequestValidationError as error:
                field = ".".join(str(part) for part in error.errors()[0]["loc"][1:]) or None
                return JSONResponse(_error(400, "Invalid or unsupported request field.", param=field), status_code=400)
            except SQLAlchemyError:
                return JSONResponse(_error(503, "Fulcrum database is unavailable."), status_code=503)
            except Exception:
                logger.error("Unexpected failure on an OpenAI-compatible endpoint.")
                return JSONResponse(_error(500, "Fulcrum could not complete the request."), status_code=500)

        return handle


def require_bearer(request: Request) -> None:
    if request.state.api_key is None:
        raise HTTPException(401, "Use a workspace API key.", headers={"WWW-Authenticate": "Bearer"})


api = APIRouter(prefix="/v1", route_class=OpenAIRoute, tags=["OpenAI compatibility"], dependencies=[Depends(require_bearer)])


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextPart(ChatInput):
    type: Literal["text"]
    text: str


class ChatMessage(ChatInput):
    role: Literal["system", "developer", "user", "assistant"]
    content: str | list[TextPart]

    def as_message(self) -> Message:
        content = self.content if isinstance(self.content, str) else "".join(part.text for part in self.content)
        return Message("system" if self.role == "developer" else self.role, content)


class StreamOptions(ChatInput):
    include_usage: bool | None = False
    include_obfuscation: bool | None = None


class TextFormat(ChatInput):
    type: Literal["text"]


class CompletionRequest(ChatInput):
    model: Annotated[str, Field(min_length=1, max_length=250)]
    messages: Annotated[list[ChatMessage], Field(min_length=1)]
    stream: bool | None = False
    stream_options: StreamOptions | None = None
    max_tokens: Annotated[int, Field(strict=True, gt=0)] | None = None
    max_completion_tokens: Annotated[int, Field(strict=True, gt=0)] | None = None
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(ge=0, le=1)] | None = None
    n: Literal[1] | None = None
    user: str | None = None
    stop: None = None
    logprobs: Literal[False] | None = None
    presence_penalty: Literal[0] | None = None
    frequency_penalty: Literal[0] | None = None
    store: Literal[False] | None = None
    response_format: TextFormat | None = None

    @model_validator(mode="after")
    def validate_chat(self) -> Self:
        if not any(message.role == "user" and message.as_message().content.strip() for message in self.messages):
            raise ValueError("A user message with text is required.")
        if self.stream_options is not None and not self.stream:
            raise ValueError("stream_options requires stream=true.")
        if self.max_tokens is not None and self.max_completion_tokens not in (None, self.max_tokens):
            raise ValueError("Conflicting token limits.")
        return self


def _available(request: Request) -> dict[str, str]:
    state = request.app.state
    return {
        model_id: model.provider_model
        for model_id, model in state.model_catalog.enabled_models().items()
        if model.provider in state.provider_capabilities
    }


def _model(model_id: str) -> dict:
    return {"id": model_id, "object": "model", "created": 0, "owned_by": "fulcrum"}


@api.get("/models", dependencies=[Depends(require_models_read), Depends(charge_dashboard_request)])
def list_models(request: Request) -> dict:
    return {"object": "list", "data": [_model(model_id) for model_id in (AUTO, *sorted(_available(request)))]}


@api.get("/models/{model_id:path}", dependencies=[Depends(require_models_read), Depends(charge_dashboard_request)])
def get_model(model_id: str, request: Request) -> Response:
    available = _available(request)
    if model_id in (AUTO, "auto") or model_id in available or model_id in available.values():
        return JSONResponse(_model(model_id), headers={"Cache-Control": "no-store"})
    return JSONResponse(_error(404, "Model was not found.", "model_not_found", "model"), status_code=404)


def _usage(usage: TokenUsage | None) -> dict | None:
    if usage is None or usage.input_tokens is None or usage.output_tokens is None:
        return None
    return {
        "prompt_tokens": usage.input_tokens, "completion_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens if usage.total_tokens is not None else usage.input_tokens + usage.output_tokens,
    }


def _failed(result: GenerationResponse) -> tuple[int, dict, dict[str, str]]:
    execution = result.execution
    error = execution.error
    if error is None:
        return 400, _error(400, "No configured model can serve this chat.", execution.status, "model"), {}
    status = {
        ErrorKind.CIRCUIT_OPEN: 503, ErrorKind.TIMEOUT: 504, ErrorKind.PROFILE_BUDGET_EXHAUSTED: 429,
        ErrorKind.BILLING_UNAVAILABLE: 503, ErrorKind.TOKEN_LIMIT_EXCEEDED: 429,
        ErrorKind.RATE_LIMITER_UNAVAILABLE: 503, ErrorKind.RATE_LIMITED: 429,
        ErrorKind.PROVIDER_HEALTH_UNAVAILABLE: 503,
        ErrorKind.PROVIDER_QUOTA_EXCEEDED: 429, ErrorKind.PROVIDER_CAPACITY_EXCEEDED: 503,
        ErrorKind.PROVIDER_LIMITER_UNAVAILABLE: 503,
        ErrorKind.INVALID_REQUEST: 400, ErrorKind.CONTENT_FILTERED: 400,
    }.get(error.kind, 502)
    headers = {}
    if error.retry_after_seconds is not None and status in (429, 503):
        headers["Retry-After"] = str(ceil(error.retry_after_seconds))
    return status, _error(status, error.message, error.kind.value), headers


def _completion_id(prepared: PreparedGeneration) -> str:
    return f"chatcmpl-{prepared.request_id.hex}"


def _finish_reason(reason: str) -> str:
    return "length" if reason == "length" else "stop"


def _sse(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


StreamEvent = tuple[str, str] | GenerationResponse | None


class CompletionStream(Response):
    media_type = "text/event-stream"

    def __init__(
        self, prepared: PreparedGeneration, request: Request, messages: tuple[Message, ...],
        sampling: SamplingOptions, include_usage: bool, created: int, headers: dict[str, str],
    ) -> None:
        super().__init__(headers=headers)
        self._prepared = prepared
        self._request = request
        self._messages = messages
        self._sampling = sampling
        self._include_usage = include_usage
        self._created = created
        self._stream_headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        outgoing, incoming = create_memory_object_stream[StreamEvent](1)

        async def produce() -> None:
            async with outgoing:
                async def emit(model: str, text: str) -> None:
                    await outgoing.send((model, text))

                try:
                    result = await run_generation(
                        self._prepared, self._request, self._messages, sampling=self._sampling, on_text=emit,
                    )
                except Exception:
                    logger.error("Streaming generation failed for request %s", self._prepared.request_id)
                    await outgoing.send(None)
                else:
                    await outgoing.send(result)

        async with incoming, create_task_group() as tasks:
            async def watch_disconnect() -> None:
                while (await receive())["type"] != "http.disconnect":
                    pass
                tasks.cancel_scope.cancel()

            tasks.start_soon(produce)
            tasks.start_soon(watch_disconnect)
            try:
                first = await incoming.receive()
                if first is None:
                    await JSONResponse(
                        _error(500, "Generation failed."), status_code=500, headers=self._stream_headers,
                    )(scope, receive, send)
                elif isinstance(first, GenerationResponse) and first.execution.result is None:
                    status, body, headers = _failed(first)
                    await JSONResponse(body, status_code=status, headers={**self._stream_headers, **headers})(scope, receive, send)
                else:
                    response = StreamingResponse(
                        self._frames(first, incoming), media_type=self.media_type,
                        headers={**self._stream_headers, "X-Accel-Buffering": "no"},
                    )
                    await response.stream_response(send)
            except OSError:
                # Some ASGI servers report a closed connection on send.
                pass
            finally:
                tasks.cancel_scope.cancel()

    async def _frames(
        self, first: tuple[str, str] | GenerationResponse, incoming: MemoryObjectReceiveStream[StreamEvent],
    ) -> AsyncIterator[str]:
        model = first[0] if isinstance(first, tuple) else first.execution.served_model_id
        common = {
            "id": _completion_id(self._prepared), "object": "chat.completion.chunk", "created": self._created,
            "model": model,
        }

        def chunk(delta: dict, reason: str | None = None) -> str:
            payload = {**common, "choices": [{"index": 0, "delta": delta, "finish_reason": reason, "logprobs": None}]}
            if self._include_usage:
                payload["usage"] = None
            return _sse(payload)

        yield chunk({"role": "assistant", "content": ""})
        event: StreamEvent = first
        while isinstance(event, tuple):
            yield chunk({"content": event[1]})
            event = await incoming.receive()
        if event is None:
            yield _sse(_error(500, "Generation failed."))
            return
        answer = event.execution.result
        if answer is None:
            _, error, _ = _failed(event)
            yield _sse(error)
            return
        if isinstance(first, GenerationResponse):
            yield chunk({"content": answer.text})
        yield chunk({}, _finish_reason(answer.finish_reason))
        usage = _usage(answer.usage)
        if self._include_usage and usage is not None:
            yield _sse({**common, "choices": [], "usage": usage})
        yield "data: [DONE]\n\n"


@api.post("/chat/completions", dependencies=[Depends(require_generation), Depends(charge_generation_request)])
async def complete(body: CompletionRequest, request: Request) -> Response:
    messages = tuple(item.as_message() for item in body.messages)
    # Classify the user's latest request and count the full conversation for routing and quotas.
    prompt = next(message.content for message in reversed(messages) if message.role == "user" and message.content.strip())
    available = _available(request)
    fixed = None
    if body.model not in (AUTO, "auto"):
        fixed = body.model if body.model in available else next(
            (name for name in sorted(available) if available[name] == body.model), None,
        )
        if fixed is None and body.model in request.app.state.model_catalog.models:
            return JSONResponse(_error(404, "Model is unavailable.", "model_not_found", "model"), status_code=404)

    prepared = await prepare_generation(GenerationBody(
        prompt=prompt, input_tokens=sum(estimate_text_tokens(message.content) for message in messages),
        max_output_tokens=body.max_completion_tokens or body.max_tokens or 512,
    ), request, requested_model_id=fixed, complete_chat=True)
    headers = {"X-Request-ID": str(prepared.request_id), "Cache-Control": "no-store, no-transform"}
    sampling = SamplingOptions(body.temperature, body.top_p)
    created = int(time())
    if body.stream:
        return CompletionStream(prepared, request, messages, sampling,
                                bool(body.stream_options and body.stream_options.include_usage), created, headers)

    result = await run_generation(prepared, request, messages, sampling=sampling)
    answer = result.execution.result
    if answer is None:
        status, error, extra = _failed(result)
        return JSONResponse(error, status_code=status, headers={**headers, **extra})
    data = {
        "id": _completion_id(prepared), "object": "chat.completion", "created": created,
        "model": result.execution.served_model_id,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": answer.text},
                     "finish_reason": _finish_reason(answer.finish_reason), "logprobs": None}],
    }
    usage = _usage(answer.usage)
    if usage is not None:
        data["usage"] = usage
    return JSONResponse(data, headers=headers)
