import type {
  ChatChunk, ChatCompletion, ChatMessage, ChatOptions, Diagnostic, Generation,
  GenerationOptions, Health, Model, Preview, ProviderHealth, RoutingOptions,
} from "./types.js";

export type * from "./types.js";

export interface ClientOptions {
  baseUrl: string;
  apiKey: string;
  timeoutMs?: number;
  fetch?: typeof globalThis.fetch;
}

export interface RequestOptions {
  signal?: AbortSignal;
}

interface ErrorDetails {
  statusCode?: number | null;
  body?: unknown;
  requestId?: string | null;
  retryAfter?: string | null;
  cause?: unknown;
}

export class FulcrumError extends Error {
  readonly statusCode: number | null;
  readonly body: unknown;
  readonly requestId: string | null;
  readonly retryAfter: string | null;

  constructor(message: string, details: ErrorDetails = {}) {
    super(message, { cause: details.cause });
    this.name = "FulcrumError";
    this.statusCode = details.statusCode ?? null;
    this.body = details.body;
    this.requestId = details.requestId ?? null;
    this.retryAfter = details.retryAfter ?? null;
  }
}

function urls(value: string): [string, string] {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new TypeError("Use a workspace base URL such as https://fulcrum.example/workspaces/WORKSPACE_ID/v1.");
  }
  const match = /^(.*)\/workspaces\/([\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})(?:\/v1)?\/*$/i.exec(url.pathname);
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password || url.search || url.hash || !match) {
    throw new TypeError("Use a workspace base URL such as https://fulcrum.example/workspaces/WORKSPACE_ID/v1.");
  }
  return [`${url.origin}${match[1]}/workspaces/${match[2]}`, `${url.origin}${match[1]}/health`];
}

function object(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function errorMessage(body: unknown, fallback: string): string {
  const record = object(body);
  if (record.database === "unavailable") return "Fulcrum database is unavailable.";
  if (typeof record.detail === "string") return record.detail;
  if (Array.isArray(record.detail)) {
    const issue = object(record.detail[0]).msg;
    if (typeof issue === "string") return issue;
  }
  const providerMessage = object(object(record.execution).error ?? record.error).message;
  return typeof providerMessage === "string" ? providerMessage : fallback;
}

async function responseBody(response: Response): Promise<unknown> {
  let body: unknown;
  try {
    body = await response.json();
  } catch (cause) {
    if (response.ok) {
      throw new FulcrumError("Fulcrum returned an unreadable JSON response.", { statusCode: response.status, cause });
    }
  }
  if (!response.ok) {
    const id = object(body).request_id;
    throw new FulcrumError(errorMessage(body, `Fulcrum returned HTTP ${response.status}.`), {
      statusCode: response.status, body, retryAfter: response.headers.get("retry-after"),
      requestId: response.headers.get("x-request-id") ?? (typeof id === "string" ? id : null),
    });
  }
  return body;
}

async function* eventData(body: ReadableStream<Uint8Array>): AsyncGenerator<string> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let pending = "";
  let fields: string[] = [];
  try {
    while (true) {
      const { value, done } = await reader.read();
      pending += decoder.decode(value, { stream: !done });
      let end = pending.search(/[\r\n]/);
      while (end !== -1 && (done || pending[end] !== "\r" || end + 1 < pending.length)) {
        const line = pending.slice(0, end);
        const pair = pending[end] === "\r" && pending[end + 1] === "\n";
        pending = pending.slice(end + (pair ? 2 : 1));
        if (line.startsWith("data:")) fields.push(line.slice(line[5] === " " ? 6 : 5));
        else if (!line && fields.length) {
          const data = fields.join("\n");
          fields = [];
          yield data;
        }
        end = pending.search(/[\r\n]/);
      }
      if (done) return;
    }
  } finally {
    try {
      await reader.cancel();
    } catch {
      // The stream may already have closed or failed.
    } finally {
      reader.releaseLock();
    }
  }
}

export class Fulcrum {
  readonly baseUrl: string;
  readonly #healthUrl: string;
  readonly #key: string;
  readonly #timeout: number;
  readonly #fetch: typeof globalThis.fetch;

  constructor(options: ClientOptions) {
    [this.baseUrl, this.#healthUrl] = urls(options.baseUrl);
    if (!/^[\x21-\x7E]+$/.test(options.apiKey)) throw new TypeError("Provide a workspace API key.");
    this.#key = options.apiKey;
    this.#timeout = options.timeoutMs ?? 60_000;
    if (!Number.isSafeInteger(this.#timeout) || this.#timeout < 1 || this.#timeout > 4_294_967_295) {
      throw new RangeError("timeoutMs must be a positive integer no greater than 4294967295.");
    }
    this.#fetch = options.fetch ?? globalThis.fetch.bind(globalThis);
  }

  async #request(url: string, options: RequestOptions, body?: object, service = false, stream = false): Promise<Response> {
    const timeout = AbortSignal.timeout(this.#timeout);
    const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;
    const headers = new Headers({ Accept: stream ? "text/event-stream" : "application/json" });
    if (!service) headers.set("Authorization", `Bearer ${this.#key}`);
    if (body) headers.set("Content-Type", "application/json");
    try {
      return await this.#fetch(url, {
        redirect: "manual", credentials: "omit", headers, signal, method: body ? "POST" : "GET",
        body: body && JSON.stringify(body),
      });
    } catch (cause) {
      throw new FulcrumError("Could not reach Fulcrum.", { cause });
    }
  }

  async #json<T>(path: string, options: RequestOptions, body?: object, service = false): Promise<T> {
    const response = await this.#request(service ? this.#healthUrl : this.baseUrl + path, options, body, service);
    return await responseBody(response) as T;
  }

  generate(prompt: string, generation: GenerationOptions = {}, options: RequestOptions = {}): Promise<Generation> {
    return this.#json("/routing/generate", options, { ...generation, prompt });
  }

  preview(prompt: string, routing: RoutingOptions = {}, options: RequestOptions = {}): Promise<Preview> {
    return this.#json("/routing/preview", options, { ...routing, prompt });
  }

  health(options: RequestOptions = {}): Promise<Health> {
    return this.#json("", options, undefined, true);
  }

  async models(options: RequestOptions = {}): Promise<Model[]> {
    const result = await this.#json<{ data?: Model[] } | null>("/v1/models", options);
    if (!Array.isArray(result?.data)) throw new FulcrumError("Fulcrum returned an invalid model list.");
    return result.data;
  }

  providerHealth(options: RequestOptions = {}): Promise<ProviderHealth[]> {
    return this.#json("/routing/provider-health", options);
  }

  async diagnostics(options: RequestOptions = {}): Promise<Diagnostic[]> {
    const checks = [
      ["health", () => this.health(options)],
      ["models", () => this.models(options)],
      ["providers", () => this.providerHealth(options)],
    ] as const;
    const results: Diagnostic[] = [];
    for (const [name, check] of checks) {
      try {
        // Each check is paired with its own response type above.
        results.push({ name, ok: true, data: await check() } as Diagnostic);
      } catch (error) {
        if (!(error instanceof FulcrumError)) throw error;
        results.push({ name, ok: false, error: error.message, status_code: error.statusCode });
      }
    }
    return results;
  }

  chat(messages: readonly ChatMessage[], chat: ChatOptions = {}, options: RequestOptions = {}): Promise<ChatCompletion> {
    return this.#json("/v1/chat/completions", options, { model: "fulcrum-auto", ...chat, messages, stream: false });
  }

  async *streamChat(
    messages: readonly ChatMessage[], chat: ChatOptions & { includeUsage?: boolean } = {}, options: RequestOptions = {},
  ): AsyncGenerator<ChatChunk> {
    const { includeUsage = true, ...chatOptions } = chat;
    const response = await this.#request(this.baseUrl + "/v1/chat/completions", options, {
      model: "fulcrum-auto", ...chatOptions, messages, stream: true, stream_options: { include_usage: includeUsage },
    }, false, true);
    if (!response.ok) await responseBody(response);
    const requestId = response.headers.get("x-request-id");
    if (!response.body || !response.headers.get("content-type")?.startsWith("text/event-stream")) {
      await response.body?.cancel();
      throw new FulcrumError("Fulcrum returned an unexpected stream format.", { statusCode: response.status, requestId });
    }
    try {
      for await (const data of eventData(response.body)) {
        if (data === "[DONE]") return;
        let chunk: unknown;
        try {
          chunk = JSON.parse(data);
        } catch (cause) {
          throw new FulcrumError("Fulcrum returned invalid stream data.", { requestId, cause });
        }
        if (!Array.isArray(object(chunk).choices) || "error" in object(chunk)) {
          throw new FulcrumError(errorMessage(chunk, "Fulcrum stream failed."), { body: chunk, requestId });
        }
        yield chunk as ChatChunk;
      }
    } catch (cause) {
      if (cause instanceof FulcrumError) throw cause;
      throw new FulcrumError("The connection to Fulcrum was interrupted.", { requestId, cause });
    }
    throw new FulcrumError("Fulcrum closed the stream before completion.", { requestId });
  }
}
