import asyncio
import json
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import Provider
from fulcrum.providers.types import ErrorKind, GenerationResult, ProviderError, TokenUsage
from fulcrum.workspaces.migration import migrate

from test_workspace_isolation import PASSWORD, login, workspace
from test_workspace_keys import _auth, _issue


CHAT = {
    "model": "some-existing-openai-model",
    "messages": [
        {"role": "developer", "content": "Use plain text."},
        {"role": "user", "content": "I am asking about France."},
        {"role": "assistant", "content": "What would you like to know?"},
        {"role": "user", "content": [{"type": "text", "text": "What is its capital?"}]},
    ],
    "max_completion_tokens": 40,
}


@pytest.fixture
def connected(tmp_path):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'compat.db'}", generation_max_retries=0)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        client.app.state.access_store.create_user("owner", PASSWORD)
        login(client, "owner").raise_for_status()
        home = f"/workspaces/{workspace(client, 'Compatibility')}"
        other = f"/workspaces/{workspace(client, 'Other')}"
        auth = _auth(_issue(client, home, ["generate", "models:read"])["secret"])
        yield client, home, other, auth


def _events(data):
    return [json.loads(line[6:]) if line != "data: [DONE]" else "[DONE]"
            for line in data.splitlines() if line.startswith("data: ")]


def test_models_auth_and_standard_error_shape(connected):
    client, home, other, auth = connected
    path = home + "/v1/chat/completions"
    missing = client.post(path, json=CHAT)
    assert missing.status_code == 401 and missing.json()["error"]["type"] == "authentication_error"
    scoped = client.post(other + "/v1/chat/completions", headers=auth, json=CHAT)
    assert scoped.status_code == 401 and "error" in scoped.json()
    model_list = client.get(home + "/v1/models", headers=auth).raise_for_status().json()
    assert model_list["object"] == "list"
    assert {entry["id"] for entry in model_list["data"]} == {"fulcrum-auto", "mock:fast", "mock:reasoning"}
    assert client.get(home + "/v1/models/mock:fast", headers=auth).json()["id"] == "mock:fast"
    assert client.get(home + "/v1/models/unknown", headers=auth).status_code == 404
    read = _auth(_issue(client, home, ["models:read"])["secret"])
    invalid_scope = client.post(path, headers=read, json=CHAT)
    assert invalid_scope.status_code == 403 and invalid_scope.json()["error"]["type"] == "permission_error"
    malformed = client.post(path, headers=auth, json={**CHAT, "tools": []})
    assert malformed.status_code == 400 and malformed.json()["error"]["param"] == "tools"


def test_chat_nonstream_and_stream_share_model_usage_and_history(connected):
    client, home, _, auth = connected
    path = home + "/v1/chat/completions"
    body = {**CHAT, "model": "mock-reasoning", "temperature": 0, "top_p": 0.75}
    plain = client.post(path, headers=auth, json=body).raise_for_status()
    completed = plain.json()
    assert completed["object"] == "chat.completion"
    assert completed["model"] == "mock:reasoning"
    assert completed["id"] == "chatcmpl-" + UUID(plain.headers["X-Request-ID"]).hex
    assert completed["choices"][0]["message"]["content"] == "Mock response for What is its capital?"
    assert completed["usage"]["prompt_tokens"] > 15

    streamed = client.post(path, headers=auth, json={**body, "stream": True, "stream_options": {"include_usage": True}})
    assert streamed.is_success and streamed.headers["content-type"].startswith("text/event-stream")
    events = _events(streamed.text)
    assert events[-1] == "[DONE]"
    assert all(event["id"] == events[0]["id"] and event["model"] == "mock:reasoning" for event in events[:-1])
    assert events[0]["choices"][0]["delta"]["role"] == "assistant"
    assert events[-3]["choices"][0]["finish_reason"] == "stop"
    assert events[-2]["choices"] == [] and events[-2]["usage"] == completed["usage"]
    assert "".join(event["choices"][0]["delta"].get("content", "") for event in events[:-2]) == completed["choices"][0]["message"]["content"]
    history = client.get(home + "/routing/requests/" + streamed.headers["X-Request-ID"]).raise_for_status()
    assert history.json()["status"] == "completed" and "What is its capital" not in history.text
    assert len(history.json()["attempts"]) == 1


class ControlledProvider:
    capabilities = frozenset()

    def __init__(self):
        self.wait_for_client = None
        self.fail = None
        self.calls = []
        self.closed = False

    async def stream(self, request, emit):
        self.calls.append(request)
        if self.fail == "before" and request.model == "mock-fast":
            raise ProviderError(ErrorKind.INVALID_RESPONSE)
        try:
            await emit("first")
            if self.wait_for_client is not None:
                await self.wait_for_client()
            if self.fail == "after":
                raise ProviderError(ErrorKind.UNAVAILABLE)
            await emit(" second")
            return GenerationResult("first second", "stop", TokenUsage(15, 2, 17))
        finally:
            self.closed = True


@pytest.fixture
def controlled(monkeypatch):
    provider = ControlledProvider()
    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: provider})
    return provider


@pytest.mark.parametrize("disconnect", [False, True])
def test_first_delta_arrives_before_upstream_finishes_and_disconnect_cancels(controlled, tmp_path, disconnect):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'live_stream.db'}")
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        app = client.app
        migrate(app.state.database_engine)
        app.state.access_store.create_user("owner", PASSWORD)
        login(client, "owner").raise_for_status()
        home = f"/workspaces/{workspace(client, 'Streaming')}"
        auth = _auth(_issue(client, home)["secret"])

        async def interact():
            data = json.dumps({**CHAT, "stream": True}).encode()
            path = home + "/v1/chat/completions"
            scope = {
                "type": "http", "http_version": "1.1", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "method": "POST", "path": path, "root_path": "", "query_string": b"",
                "headers": [(b"content-type", b"application/json"), (b"authorization", auth["Authorization"].encode())],
                "scheme": "http", "server": ("localhost", 80), "client": ("127.0.0.1", 1),
            }
            frames = []
            saw_first = asyncio.Event()
            release = asyncio.Event()
            controlled.wait_for_client = release.wait
            received_body = False

            async def receive():
                nonlocal received_body
                if not received_body:
                    received_body = True
                    return {"type": "http.request", "body": data, "more_body": False}
                await saw_first.wait()
                if disconnect:
                    return {"type": "http.disconnect"}
                await asyncio.Future()

            async def send(frame):
                frames.append(frame)
                if b'"content":"first"' in frame.get("body", b""):
                    saw_first.set()
                    if not disconnect:
                        release.set()

            await asyncio.wait_for(app(scope, receive, send), timeout=3)
            assert saw_first.is_set() and controlled.closed
            assert any(b"[DONE]" in frame.get("body", b"") for frame in frames) is not disconnect
            start = next(frame for frame in frames if frame["type"] == "http.response.start")
            return dict(start["headers"])[b"x-request-id"].decode()

        request_id = asyncio.run(interact())
        history = client.get(f"{home}/routing/requests/{request_id}").raise_for_status().json()
        assert history["status"] == ("failed" if disconnect else "completed")
        if disconnect:
            assert history["error"]["kind"] == "client_disconnected"
        request = controlled.calls[0]
        assert [item.role for item in request.messages] == ["system", "user", "assistant", "user"]
        assert request.messages[0].content == "Use plain text."


@pytest.mark.parametrize("failure", ["before", "after"])
def test_fallback_stops_when_first_text_is_sent(controlled, tmp_path, failure):
    controlled.fail = failure
    settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'fallback.db'}", generation_max_retries=0)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        client.app.state.access_store.create_user("owner", PASSWORD)
        login(client, "owner").raise_for_status()
        home = f"/workspaces/{workspace(client, 'Fallback')}"
        auth = _auth(_issue(client, home)["secret"])
        path = home + "/v1/chat/completions"
        if failure == "before":
            pinned = client.post(path, headers=auth, json={**CHAT, "model": "mock:fast", "stream": True})
            assert pinned.status_code == 502 and pinned.json()["error"]["code"] == "invalid_response"
            controlled.calls.clear()
        response = client.post(path, headers=auth, json={
            "model": "fulcrum-auto", "messages": [{"role": "user", "content": "What is the capital of France?"}],
            "stream": True, "max_tokens": 50,
        }).raise_for_status()
        frames = _events(response.text)
        if failure == "before":
            assert frames[-1] == "[DONE]"
            assert [call.model for call in controlled.calls] == ["mock-fast", "mock-reasoning"]
        else:
            assert frames[-1]["error"]["code"] == "unavailable"
            assert len(controlled.calls) == 1
