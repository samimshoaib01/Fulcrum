import json
import math
import os
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Self, Unpack, cast
from urllib.parse import urlsplit, urlunsplit

import httpx2

from .types import (
    ChatChunk, ChatCompletion, ChatMessage, ChatOptions, Diagnostic, DiagnosticName, Generation,
    GenerationOptions, Health, Model, Preview, ProviderHealth, RoutingOptions,
)


class FulcrumError(Exception):
    """A failed request or a stream that could not complete."""

    def __init__(
        self, message: str, *, status_code: int | None = None, body: object = None,
        request_id: str | None = None, retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.request_id = request_id
        self.retry_after = retry_after


_WORKSPACE_PATH = re.compile(
    r"(.*)/workspaces/([0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12})(?:/v1)?"
)


def _urls(value: str) -> tuple[str, str]:
    try:
        parts = urlsplit(value)
        parts.port
        route = _WORKSPACE_PATH.fullmatch(parts.path.rstrip("/"))
        if (parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                and not parts.query and not parts.fragment and route is not None):
            origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
            prefix, workspace = route.groups()
            return f"{origin}{prefix}/workspaces/{workspace}", f"{origin}{prefix}/health"
    except ValueError:
        pass
    raise ValueError("Use a workspace base URL such as https://fulcrum.example/workspaces/WORKSPACE_ID/v1.")


def _message(body: object, default: str) -> str:
    if isinstance(body, dict):
        if body.get("database") == "unavailable":
            return "Fulcrum database is unavailable."
        detail = body.get("detail")
        if isinstance(detail, str):
            return detail
        if isinstance(detail, list) and detail and isinstance(detail[0], dict):
            if isinstance(detail[0].get("msg"), str):
                return detail[0]["msg"]
        execution = body.get("execution")
        error = execution.get("error") if isinstance(execution, dict) else body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
    return default


def _response_error(response: httpx2.Response, body: object) -> FulcrumError:
    request_id = response.headers.get("x-request-id")
    if request_id is None and isinstance(body, dict) and isinstance(body.get("request_id"), str):
        request_id = body["request_id"]
    return FulcrumError(
        _message(body, f"Fulcrum returned HTTP {response.status_code}."),
        status_code=response.status_code, body=body, request_id=request_id,
        retry_after=response.headers.get("retry-after"),
    )


def _parse_response(response: httpx2.Response) -> object:
    try:
        body = response.json()
    except ValueError as error:
        if response.is_success:
            raise FulcrumError("Fulcrum returned invalid JSON.", status_code=response.status_code) from error
        body = None
    if not response.is_success:
        raise _response_error(response, body)
    return body


def _events(lines: Iterator[str]) -> Iterator[str]:
    data: list[str] = []
    for line in lines:
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            yield "\n".join(data)
            data.clear()


class Fulcrum:
    """Synchronous Fulcrum client. Use as a context manager or call close()."""

    def __init__(
        self, base_url: str | None = None, api_key: str | None = None, *,
        timeout: float = 60, transport: httpx2.BaseTransport | None = None,
    ) -> None:
        self.base_url, self._health_url = _urls(base_url if base_url is not None else os.getenv("FULCRUM_BASE_URL", ""))
        key = api_key if api_key is not None else os.getenv("FULCRUM_API_KEY")
        if not key or re.fullmatch(r"[\x21-\x7E]+", key) is None:
            raise ValueError("Set FULCRUM_API_KEY to a workspace API key.")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds.")
        self._headers = {"Authorization": f"Bearer {key}"}
        self._http = httpx2.Client(timeout=timeout, follow_redirects=False, transport=transport)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, body: dict | None = None, *, service: bool = False) -> object:
        try:
            response = self._http.request(
                method, self._health_url if service else self.base_url + path, json=body,
                headers={} if service else self._headers,
            )
        except httpx2.RequestError as error:
            raise FulcrumError("Could not reach Fulcrum.") from error
        return _parse_response(response)

    def generate(self, prompt: str, **options: Unpack[GenerationOptions]) -> Generation:
        return cast(Generation, self._request("POST", "/routing/generate", {"prompt": prompt, **options}))

    def preview(self, prompt: str, **options: Unpack[RoutingOptions]) -> Preview:
        return cast(Preview, self._request("POST", "/routing/preview", {"prompt": prompt, **options}))

    def health(self) -> Health:
        return cast(Health, self._request("GET", "", service=True))

    def models(self) -> list[Model]:
        body = self._request("GET", "/v1/models")
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise FulcrumError("Fulcrum returned an invalid model list.")
        return cast(list[Model], body["data"])

    def provider_health(self) -> list[ProviderHealth]:
        return cast(list[ProviderHealth], self._request("GET", "/routing/provider-health"))

    def diagnostics(self) -> list[Diagnostic]:
        checks: list[tuple[DiagnosticName, Callable[[], Health | list[Model] | list[ProviderHealth]]]] = [
            ("health", self.health), ("models", self.models), ("providers", self.provider_health),
        ]
        results: list[Diagnostic] = []
        for name, check in checks:
            try:
                results.append({"name": name, "ok": True, "data": check()})
            except FulcrumError as error:
                results.append({"name": name, "ok": False, "error": str(error), "status_code": error.status_code})
        return results

    def chat(self, messages: Sequence[ChatMessage], **options: Unpack[ChatOptions]) -> ChatCompletion:
        body = {"model": "fulcrum-auto", **options, "messages": list(messages), "stream": False}
        return cast(ChatCompletion, self._request("POST", "/v1/chat/completions", body))

    def stream_chat(
        self, messages: Sequence[ChatMessage], *, include_usage: bool = True, **options: Unpack[ChatOptions],
    ) -> AbstractContextManager[Iterator[ChatChunk]]:
        body = {"model": "fulcrum-auto", **options, "messages": list(messages), "stream": True,
                "stream_options": {"include_usage": include_usage}}
        return self._stream(body)

    @contextmanager
    def _stream(self, body: dict) -> Iterator[Iterator[ChatChunk]]:
        try:
            with self._http.stream(
                "POST", self.base_url + "/v1/chat/completions", json=body,
                headers={**self._headers, "Accept": "text/event-stream"},
            ) as response:
                if not response.is_success:
                    response.read()
                    _parse_response(response)
                if not response.headers.get("content-type", "").startswith("text/event-stream"):
                    raise FulcrumError("Fulcrum returned an unexpected stream format.", status_code=response.status_code)
                yield self._chunks(response)
        except httpx2.RequestError as error:
            raise FulcrumError("The connection to Fulcrum was interrupted.") from error

    @staticmethod
    def _chunks(response: httpx2.Response) -> Iterator[ChatChunk]:
        request_id = response.headers.get("x-request-id")
        for data in _events(response.iter_lines()):
            if data == "[DONE]":
                return
            try:
                chunk = json.loads(data)
            except ValueError as error:
                raise FulcrumError("Fulcrum returned invalid stream data.", request_id=request_id) from error
            if not isinstance(chunk, dict) or not isinstance(chunk.get("choices"), list) or "error" in chunk:
                raise FulcrumError(_message(chunk, "Fulcrum stream failed."), body=chunk, request_id=request_id)
            yield cast(ChatChunk, chunk)
        raise FulcrumError("Fulcrum closed the stream before completion.", request_id=request_id)
