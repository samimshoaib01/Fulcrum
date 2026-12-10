import assert from "node:assert/strict";
import test from "node:test";
import { Fulcrum, FulcrumError } from "../dist/index.js";

const base = "https://example.test/proxy/workspaces/00000000-0000-0000-0000-000000000001/v1/";
const scoped = "/proxy/workspaces/00000000-0000-0000-0000-000000000001";
const messages = [{ role: "user", content: "Hello" }];
const chunk = {
  id: "chatcmpl-test", object: "chat.completion.chunk", model: "mock:fast", created: 0,
  choices: [{ index: 0, delta: { content: "Café" }, finish_reason: null }],
};
const frame = (event) => `data: ${JSON.stringify(event)}\r\n\r\n`;
const makeClient = (fetch) => new Fulcrum({ baseUrl: base, apiKey: "test-key", fetch });

test("native requests, chat, and diagnostics use the correct workspace routes and authentication", async () => {
  const calls = [];
  const client = makeClient(async (url, options) => {
    const path = new URL(url).pathname;
    calls.push(path);
    assert.equal(options.credentials, "omit");
    if (path === "/proxy/health") {
      assert.equal(options.headers.get("authorization"), null);
      return Response.json({ status: "ok", database: "ok" });
    }
    assert.equal(options.headers.get("authorization"), "Bearer test-key");
    if (path.endsWith("/generate")) {
      assert.deepEqual(JSON.parse(options.body), { billing_profile_id: "profile", prompt: "Hello" });
      return Response.json({ request_id: "generation" });
    }
    if (path.endsWith("/preview")) {
      assert.deepEqual(JSON.parse(options.body), { preference: "cost", prompt: "Hello" });
      return Response.json({ decision: { status: "selected" } });
    }
    if (path.endsWith("/chat/completions")) {
      assert.deepEqual(JSON.parse(options.body), { model: "fulcrum-auto", messages, stream: false });
      return Response.json({ object: "chat.completion" });
    }
    if (path.endsWith("/v1/models")) return Response.json({ data: [{ id: "mock:fast" }] });
    assert.equal(path, scoped + "/routing/provider-health");
    return Response.json({ detail: "Slow down" }, { status: 429 });
  });
  assert.equal((await client.generate("Hello", { billing_profile_id: "profile" })).request_id, "generation");
  assert.equal((await client.preview("Hello", { preference: "cost" })).decision.status, "selected");
  assert.equal((await client.chat(messages)).object, "chat.completion");
  assert.deepEqual(await client.diagnostics(), [
    { name: "health", ok: true, data: { status: "ok", database: "ok" } },
    { name: "models", ok: true, data: [{ id: "mock:fast" }] },
    { name: "providers", ok: false, error: "Slow down", status_code: 429 },
  ]);
  assert.deepEqual(calls.slice(0, 3), [scoped + "/routing/generate", scoped + "/routing/preview", scoped + "/v1/chat/completions"]);
});

test("errors retain a failed generation trace and retry timing without retrying", async () => {
  let calls = 0;
  const failure = { request_id: "req", execution: { error: { message: "Token limit reached." } } };
  const client = makeClient(async (_, options) => {
    calls++;
    assert.equal(options.redirect, "manual");
    return Response.json(failure, { status: 429, headers: { "retry-after": "7" } });
  });
  await assert.rejects(client.generate("Hello"), (error) => {
    assert.ok(error instanceof FulcrumError);
    assert.equal(error.message, "Token limit reached.");
    assert.equal(error.statusCode, 429);
    assert.equal(error.requestId, "req");
    assert.equal(error.retryAfter, "7");
    assert.deepEqual(error.body, failure);
    return true;
  });
  assert.equal(calls, 1);
});

test("stream parses split UTF-8, split CRLF, and a usage trailer", async () => {
  const usage = { ...chunk, choices: [], usage: { prompt_tokens: 2, completion_tokens: 1, total_tokens: 3 } };
  const bytes = new TextEncoder().encode(":heartbeat\r\n\r\n" + frame(chunk) + frame(usage) + "data: [DONE]\r\n\r\n");
  const client = makeClient(async (_, options) => {
    assert.deepEqual(JSON.parse(options.body), {
      model: "mock:fast", messages, stream: true, stream_options: { include_usage: true },
    });
    const body = new ReadableStream({
      start(controller) {
        for (const value of bytes) controller.enqueue(Uint8Array.of(value));
        controller.close();
      },
    });
    return new Response(body, { headers: { "content-type": "text/event-stream" } });
  });
  const events = [];
  for await (const event of client.streamChat(messages, { model: "mock:fast" })) events.push(event);
  assert.deepEqual(events, [chunk, usage]);
});

test("breaking out of a stream cancels the underlying request body", async () => {
  let cancelled = false;
  const client = makeClient(async () => new Response(new ReadableStream({
    start(controller) { controller.enqueue(new TextEncoder().encode(frame(chunk))); },
    cancel() { cancelled = true; },
  }), { headers: { "content-type": "text/event-stream" } }));
  for await (const event of client.streamChat(messages)) {
    assert.equal(event.choices[0].delta.content, "Café");
    break;
  }
  assert.equal(cancelled, true);
});

test("stream errors and early EOF surface with the request ID", async () => {
  for (const [suffix, expected] of [
    [frame({ error: { message: "Upstream failed" } }), "Upstream failed"],
    ["", "Fulcrum closed the stream before completion."],
  ]) {
    const client = makeClient(async () => new Response(frame(chunk) + suffix, {
      headers: { "content-type": "text/event-stream", "x-request-id": "request" },
    }));
    const stream = client.streamChat(messages);
    assert.deepEqual(await stream.next(), { value: chunk, done: false });
    await assert.rejects(stream.next(), (error) => error instanceof FulcrumError
      && error.requestId === "request" && error.message === expected);
  }
});

test("abort signals are passed through and fake workspace URLs are rejected", async () => {
  const controller = new AbortController();
  controller.abort();
  const client = makeClient(async (_, request) => {
    assert.ok(request.signal.aborted);
    request.signal.throwIfAborted();
  });
  await assert.rejects(client.health({ signal: controller.signal }), FulcrumError);
  for (const url of ["https://example.test/v1", base + "?secret=test", base.replace("//", "//user@")]) {
    assert.throws(() => new Fulcrum({ baseUrl: url, apiKey: "test" }), TypeError);
  }
});
