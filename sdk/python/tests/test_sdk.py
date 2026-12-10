import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import httpx2

from fulcrum_sdk import Fulcrum, FulcrumError
from fulcrum_sdk.cli import main


BASE = "https://example.test/proxy/workspaces/00000000-0000-0000-0000-000000000001/v1/"
SCOPED = "/proxy/workspaces/00000000-0000-0000-0000-000000000001"
MESSAGES = [{"role": "user", "content": "Hello"}]
CHUNK = {
    "id": "chatcmpl-test", "object": "chat.completion.chunk", "model": "mock:fast", "created": 0,
    "choices": [{"index": 0, "delta": {"content": "Café"}, "finish_reason": None}],
}
GENERATION = {"request_id": "req-test", "execution": {"status": "completed", "result": {"text": "Test answer"}}}
PREVIEW = {"analysis": {"task_type": "factual", "complexity_level": "easy"},
           "decision": {"status": "selected", "reasons": [],
                        "candidates": [{"model_id": "mock:fast", "status": "selected", "reasons": []}]}}


class ChunkedBytes(httpx2.SyncByteStream):
    def __init__(self, data):
        self.data = data
        self.closed = False

    def __iter__(self):
        encoded = self.data.encode("utf-8")
        for index in range(0, len(encoded), 3):
            yield encoded[index:index + 3]

    def close(self):
        self.closed = True


class SDKTests(unittest.TestCase):
    def client(self, handler):
        return Fulcrum(BASE, "test-key", transport=httpx2.MockTransport(handler))

    def test_paths_headers_payload_and_diagnostics(self):
        calls = []

        def handle(request):
            calls.append(request.url.path)
            if request.url.path == "/proxy/health":
                self.assertNotIn("authorization", request.headers)
                return httpx2.Response(200, json={"status": "ok", "database": "ok"})
            self.assertEqual(request.headers["authorization"], "Bearer test-key")
            if request.url.path.endswith("/generate"):
                self.assertEqual(json.loads(request.content), {"prompt": "Hello", "billing_profile_id": "profile"})
                return httpx2.Response(200, json=GENERATION)
            if request.url.path.endswith("/preview"):
                self.assertEqual(json.loads(request.content), {"prompt": "Hello", "preference": "cost"})
                return httpx2.Response(200, json=PREVIEW)
            if request.url.path.endswith("/v1/models"):
                return httpx2.Response(200, json={"data": [{"id": "mock:fast"}]})
            if request.url.path.endswith("/v1/chat/completions"):
                self.assertEqual(json.loads(request.content), {"model": "fulcrum-auto", "messages": MESSAGES, "stream": False})
                return httpx2.Response(200, json={"object": "chat.completion"})
            self.assertTrue(request.url.path.endswith("/routing/provider-health"))
            return httpx2.Response(429, json={"detail": "Slow down"}, headers={"Retry-After": "12"})

        with self.client(handle) as client:
            self.assertEqual(client.generate("Hello", billing_profile_id="profile"), GENERATION)
            self.assertEqual(client.preview("Hello", preference="cost"), PREVIEW)
            self.assertEqual(client.chat(MESSAGES)["object"], "chat.completion")
            self.assertEqual(client.diagnostics(), [
                {"name": "health", "ok": True, "data": {"status": "ok", "database": "ok"}},
                {"name": "models", "ok": True, "data": [{"id": "mock:fast"}]},
                {"name": "providers", "ok": False, "error": "Slow down", "status_code": 429},
            ])
        self.assertEqual(calls[:3], [SCOPED + "/routing/generate", SCOPED + "/routing/preview",
                                     SCOPED + "/v1/chat/completions"])

    def test_generation_failure_preserves_trace_and_does_not_retry(self):
        calls = []

        def handle(request):
            calls.append(request)
            return httpx2.Response(429, json={
                "request_id": "req-pos", "execution": {"error": {"message": "Token limit reached."}},
            }, headers={"retry-after": "4"})

        with self.client(handle) as client, self.assertRaises(FulcrumError) as caught:
            client.generate("Hello")
        self.assertEqual(str(caught.exception), "Token limit reached.")
        self.assertEqual((caught.exception.status_code, caught.exception.request_id, caught.exception.retry_after),
                         (429, "req-pos", "4"))
        self.assertEqual(caught.exception.body["request_id"], "req-pos")
        self.assertEqual(len(calls), 1)

    def test_redirect_does_not_forward_credentials(self):
        def handle(request):
            self.assertEqual(request.url.host, "example.test")
            return httpx2.Response(302, headers={"location": "https://another.example/api"})

        with self.client(handle) as client, self.assertRaises(FulcrumError) as caught:
            client.models()
        self.assertEqual(caught.exception.status_code, 302)

    def test_stream_handles_utf8_fragments_usage_error_and_cleanup(self):
        line = json.dumps(CHUNK, ensure_ascii=False)
        usage = {**CHUNK, "choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}}
        for suffix, error in [
            (f"data: {json.dumps(usage)}\r\n\r\ndata: [DONE]\r\n\r\n", None),
            ('data: {"error":{"message":"Failed upstream"}}\n\n', "Failed upstream"),
            ("", "Fulcrum closed the stream before completion."),
        ]:
            with self.subTest(error=error):
                body = ChunkedBytes(":heartbeat\r\n\r\ndata: " + line + "\r\n\r\n" + suffix)

                def handle(request):
                    self.assertEqual(request.headers["accept"], "text/event-stream")
                    self.assertTrue(json.loads(request.content)["stream_options"]["include_usage"])
                    return httpx2.Response(
                        200, headers={"Content-Type": "text/event-stream", "x-request-id": "request-stream"},
                        stream=body,
                    )

                with self.client(handle) as client, client.stream_chat(MESSAGES, model="mock:fast") as chunks:
                    if error:
                        self.assertEqual(next(chunks), CHUNK)
                        with self.assertRaises(FulcrumError) as caught:
                            next(chunks)
                        self.assertEqual(str(caught.exception), error)
                        self.assertEqual(caught.exception.request_id, "request-stream")
                    else:
                        self.assertEqual(list(chunks), [CHUNK, usage])
                self.assertTrue(body.closed)

    def test_leaving_stream_context_early_closes_connection(self):
        body = ChunkedBytes("data: " + json.dumps(CHUNK) + "\n\n")
        with self.client(lambda _: httpx2.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=body,
        )) as client:
            with client.stream_chat(MESSAGES) as chunks:
                self.assertEqual(next(chunks), CHUNK)
            self.assertTrue(body.closed)

    def test_invalid_or_credential_bearing_base_urls_are_rejected(self):
        for url in ("localhost:8000", "http://example.test/v1", BASE + "?secret=test", BASE.replace("//", "//user@", 1)):
            with self.subTest(url=url), self.assertRaises(ValueError):
                Fulcrum(url, "test-key")


class CLITests(unittest.TestCase):
    def run_cli(self, handler, *args, stdin=""):
        with patch.dict(os.environ, {"FULCRUM_BASE_URL": BASE, "FULCRUM_API_KEY": "test-key"}):
            with patch("fulcrum_sdk.cli.Fulcrum", lambda base_url, timeout: Fulcrum(
                base_url, timeout=timeout, transport=httpx2.MockTransport(handler),
            )):
                output, errors = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", io.StringIO(stdin)):
                    status = main(list(args))
        return status, output.getvalue(), errors.getvalue()

    def test_generate_preview_and_diagnostics_commands(self):
        status, output, errors = self.run_cli(lambda _: httpx2.Response(200, json=GENERATION), "generate", "Hello")
        self.assertEqual((status, output, errors), (0, "Test answer\n", ""))
        status, output, errors = self.run_cli(lambda request: httpx2.Response(200, json=PREVIEW),
                                              "preview", "-", "--json", stdin="Hello")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output), PREVIEW)
        status, output, errors = self.run_cli(
            lambda request: httpx2.Response(200, json={"status": "ok"}) if request.url.path.endswith("/health")
            else httpx2.Response(403, json={"detail": "Missing scope"}),
            "doctor", "--json",
        )
        self.assertEqual(status, 1)
        self.assertEqual([check["ok"] for check in json.loads(output)], [True, False, False])

    def test_generation_error_has_nonzero_status_and_json_trace(self):
        response = {"request_id": "request", "execution": {"error": {"message": "Timeout"}}}
        status, output, errors = self.run_cli(
            lambda _: httpx2.Response(504, json=response), "generate", "Hello", "--json",
        )
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(output), response)
        self.assertIn("HTTP 504", errors)
