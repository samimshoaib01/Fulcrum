from time import monotonic
import json

from anyio import CancelScope, CapacityLimiter, WouldBlock, create_task_group, current_time, move_on_after, sleep_until
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class GenerationAdmission:
    """Bound requests until their HTTP response and cleanup finish."""

    def __init__(self, max_inflight: int, timeout: float) -> None:
        self._slots = CapacityLimiter(max_inflight)
        self._timeout = timeout

    async def run(self, app: ASGIApp, scope: Scope, receive: Receive, send: Send, *, compatible: bool) -> None:
        def error(status: int, code: str, message: str) -> dict:
            if compatible:
                return {"error": {"message": message, "type": "server_error", "code": code, "param": None}}
            return {"detail": message}

        try:
            self._slots.acquire_nowait()
        except WouldBlock:
            await JSONResponse(error(503, "overloaded", "Fulcrum is at capacity."),
                               status_code=503, headers={"Retry-After": "1", "Cache-Control": "no-store"})(scope, receive, send)
            return

        deadline = monotonic() + self._timeout
        scope.setdefault("state", {})["generation_deadline"] = deadline
        response_started = streaming = response_complete = expired = False
        request = CancelScope()

        async def forward(message: Message) -> None:
            nonlocal response_started, streaming, response_complete
            if expired:
                return
            if message["type"] == "http.response.start":
                response_started = True
                streaming = any(key.lower() == b"content-type" and value.startswith(b"text/event-stream")
                                for key, value in message.get("headers", []))
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete = True

        async def expire() -> None:
            nonlocal expired
            await sleep_until(current_time() + max(0, deadline - monotonic()))
            if response_complete:
                return
            expired = True
            request.cancel()
            payload = error(504, "timeout", "Fulcrum's request deadline expired.")
            # Keep the timer independent of any shielded database or lease cleanup.
            with move_on_after(0.1):
                if not response_started:
                    await JSONResponse(payload, status_code=504)(scope, receive, send)
                else:
                    body = ("data: " + json.dumps(payload) + "\n\n").encode() if streaming else b""
                    await send({"type": "http.response.body", "body": body, "more_body": False})

        try:
            async with create_task_group() as group:
                group.start_soon(expire)
                try:
                    with request:
                        await app(scope, receive, forward)
                finally:
                    if not expired:
                        group.cancel_scope.cancel()
                    else:
                        cleanup = scope["state"].get("finalize_generation_timeout")
                        if cleanup is not None:
                            with CancelScope(shield=True):
                                await cleanup()
        finally:
            self._slots.release()


class GenerationAdmissionMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST":
            parts = scope["path"].strip("/").split("/")
            endpoint = parts[2:]
            if parts[0] == "workspaces" and endpoint in (["routing", "generate"], ["v1", "chat", "completions"]):
                admission = scope["app"].state.generation_admission
                await admission.run(self.app, scope, receive, send, compatible=endpoint[0] == "v1")
                return
        await self.app(scope, receive, send)
