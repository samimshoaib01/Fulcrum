"""Verify an isolated Compose stack from its public loopback URL."""

import json
import secrets
import subprocess
import sys
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from uuid import uuid4


def main(base: str) -> None:
    username = "smoke-" + uuid4().hex
    password = secrets.token_urlsafe(32)
    subprocess.run(
        ["docker", "compose", "exec", "-T", "api", "python", "-c", """
import json
import sys
from sqlalchemy import text
from fulcrum.config import Settings
from fulcrum.storage.database import make_engine
from fulcrum.workspaces.store import AccessStore

username, password = json.load(sys.stdin)
engine = make_engine(Settings().database_url)
with engine.connect() as db:
    flags = db.execute(text(
        "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) <> current_user, "
        "NOT has_schema_privilege(current_user, 'public', 'CREATE') "
        "FROM pg_class WHERE oid = 'routing_request_history'::regclass"
    )).one()
    assert all(flags), "The API role must be subject to RLS and unable to create schema objects"
AccessStore(engine).create_user(username, password)
"""],
        input=json.dumps([username, password]), text=True, check=True,
    )
    opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def send(path, *, body=None, key=None, status=200, raw=False):
        headers = {}
        if body is not None:
            headers = {"Content-Type": "application/json", "X-Fulcrum-Request": "1"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = Request(base + path, data=None if body is None else json.dumps(body).encode(), headers=headers)
        try:
            response = opener.open(req, timeout=40)
        except HTTPError as error:
            response = error
        with response:
            assert response.status == status, f"{path}: expected {status}, received {response.status}"
            data = response.read()
            return data.decode() if raw else json.loads(data) if data else None

    send("/auth/login", body={"username": username, "password": password}, status=204)
    workspace = send("/auth/workspaces", body={"name": "Compose smoke"}, status=201)
    other = send("/auth/workspaces", body={"name": "Isolated workspace"}, status=201)
    scope = f"/workspaces/{workspace['id']}"
    key = send(scope + "/api-keys", body={"name": "Smoke", "scopes": ["generate", "models:read"]}, status=201)["secret"]
    prompt = {"prompt": "What is the capital of France?", "max_output_tokens": 32}
    preview = send(scope + "/routing/preview", body=prompt, key=key)
    assert preview["decision"]["selected_model_id"].startswith("mock:")
    profile = send(scope + "/billing/profiles", body={"timezone": "Asia/Kolkata", "daily_budget_usd": "1"}, status=201)
    result = send(scope + "/routing/generate", body={**prompt, "billing_profile_id": profile["id"]}, key=key)
    assert send(scope + f"/billing/profiles/{profile['id']}/usage")["daily"]["attempts"] == 1
    assert result["execution"]["status"] == "completed" and result["history_saved"]
    report = send(scope + "/routing/provider-health", key=key)
    assert report[0]["successful_attempts"] == 1
    assert send(scope + "/routing/requests/" + result["request_id"])["status"] == "completed"
    send(f"/workspaces/{other['id']}/routing/requests/" + result["request_id"], status=404)
    send(f"/workspaces/{other['id']}/v1/models", key=key, status=401)
    stream = send(scope + "/v1/chat/completions", key=key, raw=True, body={
        "model": "mock:fast", "messages": [{"role": "user", "content": prompt["prompt"]}],
        "stream": True, "max_completion_tokens": 32, "stream_options": {"include_usage": True},
    })
    assert "Mock respons" in stream and '"total_tokens":' in stream and stream.endswith("data: [DONE]\n\n")
    print("Compose smoke passed: PostgreSQL runtime privileges, sign-in, isolation, routing, Redis health, and streaming.")


if __name__ == "__main__":
    main(sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8080")
