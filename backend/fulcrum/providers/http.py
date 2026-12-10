from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import TYPE_CHECKING, Any

import httpx2

if TYPE_CHECKING:
    from fulcrum.prompt_analysis.types import Capability

from .types import ErrorKind, GenerationRequest, GenerationResult, ProviderError, TextSink, TokenUsage


def as_object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_items(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def token_usage(
    *,
    input_tokens: object = None,
    output_tokens: object = None,
    total_tokens: object = None,
    cached_input_tokens: object = None,
    cache_write_input_tokens: object = None,
    reasoning_tokens: object = None,
) -> TokenUsage | None:
    input_count, output_count, total = count(input_tokens), count(output_tokens), count(total_tokens)
    cached, cache_write, reasoning = count(cached_input_tokens), count(cache_write_input_tokens), count(reasoning_tokens)
    if total is None and input_count is not None and output_count is not None:
        total = input_count + output_count
    if all(value is None for value in (input_count, output_count, total, cached, cache_write, reasoning)):
        return None
    return TokenUsage(input_count, output_count, total, cached, cache_write, reasoning)


def chat_messages(request: GenerationRequest) -> list[dict[str, str]]:
    return [asdict(message) for message in request.messages]


_BLOCKED = {
    "content_filter", "content_filtered", "refusal", "safety", "recitation", "blocklist",
    "prohibited_content", "spii", "image_safety", "model_armor",
}
_LENGTH = {"length", "max_tokens", "max_output_tokens"}
_STOP = {"stop", "end_turn", "stop_sequence", "completed", "stop_sequences"}


def text_result(
    text: object,
    reason: object,
    usage: TokenUsage | None,
    request_id: str | None,
) -> GenerationResult:
    finish = reason.lower() if isinstance(reason, str) else ""
    if finish in _BLOCKED:
        raise ProviderError(ErrorKind.CONTENT_FILTERED, usage=usage, provider_request_id=request_id)
    if not isinstance(text, str) or not text.strip():
        raise ProviderError(ErrorKind.INVALID_RESPONSE, usage=usage, provider_request_id=request_id)
    if finish in _LENGTH:
        return GenerationResult(text, "length", usage, request_id)
    if finish in _STOP:
        return GenerationResult(text, "stop", usage, request_id)
    return GenerationResult(text, "unknown", usage, request_id)


def _status_error(status: int) -> ErrorKind:
    if status in (401, 403):
        return ErrorKind.AUTHENTICATION
    if status in (404, 410):
        return ErrorKind.MODEL_UNAVAILABLE
    if status in (408, 504):
        return ErrorKind.TIMEOUT
    if status == 429:
        return ErrorKind.RATE_LIMITED
    if status >= 500:
        return ErrorKind.UNAVAILABLE
    return ErrorKind.INVALID_REQUEST


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = (date - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0, seconds) if isfinite(seconds) else None


class StreamText:
    def __init__(self, emit: TextSink) -> None:
        self._emit = emit
        self._parts: list[str] = []

    async def append(self, text: object) -> None:
        if isinstance(text, str) and text:
            self._parts.append(text)
            await self._emit(text)

    def finish(self, reason: object, usage: TokenUsage | None, request_id: str | None) -> GenerationResult:
        return text_result("".join(self._parts), reason, usage, request_id)


async def _payloads(lines: AsyncIterator[str], ndjson: bool) -> AsyncIterator[str]:
    data: list[str] = []
    async for line in lines:
        if ndjson:
            if line.strip():
                yield line
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            yield "\n".join(data)
            data.clear()
    if data:
        yield "\n".join(data)


async def _stream_json(lines: AsyncIterator[str], ndjson: bool) -> AsyncIterator[dict[str, Any]]:
    async for payload in _payloads(lines, ndjson):
        if payload == "[DONE]":
            break
        body = json.loads(payload)
        if not isinstance(body, dict):
            raise ValueError("Invalid upstream stream payload")
        yield body


def _request_id(response: httpx2.Response) -> str | None:
    return response.headers.get("x-request-id") or response.headers.get("request-id")


class HttpProvider:
    capabilities: frozenset[Capability] = frozenset()

    def __init__(self, client: httpx2.AsyncClient, headers: dict[str, str]) -> None:
        self._client = client
        self._headers = headers

    async def _error_kind(self, response: httpx2.Response) -> ErrorKind:
        return _status_error(response.status_code)

    async def _check_status(self, response: httpx2.Response, request_id: str | None) -> None:
        if not response.is_success:
            raise ProviderError(
                await self._error_kind(response), upstream_status=response.status_code,
                provider_request_id=request_id,
                retry_after_seconds=_retry_after(response.headers.get("retry-after")),
            )

    async def _post(
        self, url: str, payload: dict[str, Any], timeout: float
    ) -> tuple[dict[str, Any], str | None]:
        try:
            response = await self._client.post(
                url, json=payload, headers=self._headers, timeout=timeout, follow_redirects=False,
            )
        except httpx2.TimeoutException as error:
            raise ProviderError(ErrorKind.TIMEOUT) from error
        except httpx2.RequestError as error:
            raise ProviderError(ErrorKind.UNAVAILABLE) from error

        request_id = _request_id(response)
        await self._check_status(response, request_id)
        try:
            body = response.json()
        except ValueError as error:
            raise ProviderError(ErrorKind.INVALID_RESPONSE, provider_request_id=request_id) from error
        if not isinstance(body, dict):
            raise ProviderError(ErrorKind.INVALID_RESPONSE, provider_request_id=request_id)
        return body, request_id


    @asynccontextmanager
    async def _events(self, url: str, payload: dict[str, Any], timeout: float, *, ndjson: bool = False):
        request_id = None
        try:
            async with self._client.stream(
                "POST", url, json=payload, headers=self._headers, timeout=timeout, follow_redirects=False,
            ) as response:
                request_id = _request_id(response)
                await self._check_status(response, request_id)
                yield _stream_json(response.aiter_lines(), ndjson), request_id
        except httpx2.TimeoutException as error:
            raise ProviderError(ErrorKind.TIMEOUT, provider_request_id=request_id) from error
        except httpx2.RequestError as error:
            raise ProviderError(ErrorKind.UNAVAILABLE, provider_request_id=request_id) from error
        except ValueError as error:
            raise ProviderError(ErrorKind.INVALID_RESPONSE, provider_request_id=request_id) from error
