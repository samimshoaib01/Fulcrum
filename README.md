# Fulcrum

Fulcrum is an LLM routing project with a Python and FastAPI backend and a React and TypeScript frontend. The project includes configuration, a SQLAlchemy database connection, a health check, prompt analysis, and a model catalog.

## Folder structure

| Path | Role |
| --- | --- |
| `backend/fulcrum/main.py` | FastAPI entry point and health endpoint |
| `backend/fulcrum/config.py` | Settings loaded from the environment or `backend/.env` |
| `backend/fulcrum/prompt_analysis/` | Heuristic prompt analysis with optional MiniLM and Ollama fallbacks |
| `backend/fulcrum/model_catalog/` | Model capabilities, pricing, and configurable quality and latency estimates |
| `backend/fulcrum/routing/` | Eligibility filters, scoring by user preference, and decision explanations |
| `backend/fulcrum/providers/` | Provider adapters and normalized generation results |
| `backend/fulcrum/execution/` | Generation attempts, timeouts, usage, and fallback |
| `backend/fulcrum/storage/` | Workspace-scoped SQLAlchemy stores |
| `backend/fulcrum/workspaces/` | Sign-in, workspace permissions, and database migration |
| `backend/fulcrum/evaluation/` | Benchmarking and policy comparison |
| `backend/tests/` | Backend tests using pytest |
| `frontend/` | React app, Vite configuration, and Vitest tests |

## Configure Gemini, Groq, and OpenRouter

For a new checkout, copy `backend/.env.example` to the ignored `backend/.env`. Put your existing provider keys there and add these settings. If the file already contains them, use it as is.

```dotenv
FULCRUM_GEMINI_API_KEY=your_gemini_key
FULCRUM_GROQ_API_KEY=your_groq_key
FULCRUM_OPENROUTER_API_KEY=your_openrouter_key
FULCRUM_GEMINI_FREE_TIER=true
FULCRUM_GROQ_FREE_TIER=true
FULCRUM_OPENROUTER_FREE_TIER=true
FULCRUM_ROUTING_AVAILABLE_PROVIDERS=["gemini","groq","openrouter"]
```

After signing in, open **Playground** and submit a prompt. The routing explanation shows the selected model, eligible alternatives, and any fallback attempts. Use automatic routing or a **prefer** rule to allow fallback.

## Run locally

Use Python 3.11 or newer and Node.js 20.19+ on Node 20, or 22.12+ on a newer release. Run the two sets of commands in separate terminals, starting each in the Fulcrum project folder. [Vite's Node.js requirements](https://vite.dev/guide/#scaffolding-your-first-vite-project)

**Terminal 1 · backend**

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m fulcrum.workspaces migrate
# First startup only: create the dashboard sign-in.
python -m fulcrum.workspaces create-user admin --claim-legacy
FULCRUM_SESSION_SECURE_COOKIE=false python -m uvicorn fulcrum.main:app --reload
```

Check [API health](http://127.0.0.1:8000/health) or open the [interactive API docs](http://127.0.0.1:8000/docs). A successful health check returns `{"status":"ok","database":"ok"}`. A database connection failure returns HTTP 503.

**Terminal 2 · frontend**

```bash
cd frontend
npm ci
npm run dev
```

Open the URL Vite prints, usually [localhost:5173](http://localhost:5173), and sign in with the account you created. Use the workspace selector to switch or create workspaces. For deployment, serve the dashboard over HTTPS and forward `/auth`, `/workspaces`, and `/health` to FastAPI on the same origin. Keep the default secure cookie setting over HTTPS.

## Deploy on Railway

See the [Railway deployment guide](deploy/RAILWAY.md) for the single-service image, private database setup, and the free-provider quota profile.

## Run with Docker Compose

From the repository root, start PostgreSQL, Redis, the backend, and the dashboard, along with Prometheus and Jaeger. Compose provisions separate PostgreSQL roles and runs migrations before starting the API. The API role has data access and is subject to row-level security. Schema changes use the migration role.

```bash
docker compose --env-file backend/.env up --build -d
# First startup only: create the dashboard sign-in after the API starts.
docker compose --env-file backend/.env exec api python -m fulcrum.workspaces create-user admin --claim-legacy
```

Sign in at [Fulcrum](http://localhost:8080). Open [Prometheus](http://localhost:9090) to query metrics or [Jaeger](http://localhost:16686) to find traces for the `fulcrum` service. These ports bind to loopback. The API, Redis, and PostgreSQL are on the Compose network. The dashboard proxies API requests and streams on the same origin.

With the provider settings above, Compose uses the three live providers. Running Compose with its default environment uses mock generation and local development database passwords. Set `POSTGRES_PASSWORD`, `FULCRUM_MIGRATION_PASSWORD`, and `FULCRUM_DB_PASSWORD` in the Compose environment to supply your own. PostgreSQL's admin password is initialized with the database volume. Set `FULCRUM_WEB_PORT`, `FULCRUM_PROMETHEUS_PORT`, or `FULCRUM_JAEGER_PORT` before starting to change the published ports. `docker compose down` stops the stack and keeps its database, Redis, and Prometheus volumes.

## Metrics and tracing

The backend serves Prometheus metrics at `/metrics`. Scrape each API instance individually. Metrics cover HTTP requests and elapsed time, routing outcomes, generation outcomes, provider attempts and latency, and reported input and output tokens. They use route templates and provider names as labels, with no workspace IDs or request content.

Set `FULCRUM_OTEL_ENABLED=true` and `OTEL_EXPORTER_OTLP_ENDPOINT` to the base URL of an OTLP/HTTP receiver, for example `http://localhost:4318`. The backend exports HTTP, routing, and provider attempt spans and continues incoming W3C trace context. Traces exclude prompts, answers, credentials, and raw URLs. Compose sends traces directly to Jaeger.

GitHub Actions runs backend tests with Redis and PostgreSQL, the Python SDK and CLI tests, and the frontend and TypeScript SDK tests. Its Compose smoke test covers sign-in, workspace and key isolation, routing, streaming, metrics, and trace export.

## Workspaces and sign-in

Back up an existing database and stop the old backend before running `python -m fulcrum.workspaces migrate`. The migration preserves existing resource IDs, assignments, grades, usage records, benchmark summaries, and learning counts in the private **Default workspace**. The migration is transactional and can be rerun. Assign that workspace to its operator by creating the account with `--claim-legacy` or running `python -m fulcrum.workspaces claim-legacy USERNAME` for an existing account.

Provision additional accounts with `python -m fulcrum.workspaces create-user USERNAME`. Workspace owners use **Members** to assign roles to those accounts. Sign-in uses a revocable cookie session that expires after 12 hours.

| Role | Workspace access |
| --- | --- |
| Viewer | Read dashboard data, live updates, and exports |
| Member | Viewer access, prompt preview and generation, and request feedback |
| Admin | Member access, plus management of rules, billing profiles, experiments, grades, and benchmark reports |
| Owner | Admin access, plus membership management |

Every workspace API route has the prefix `/workspaces/{workspace_id}`, including the shorter route examples below. Authenticate by posting a username and password as JSON to `/auth/login`, then send the session cookie on each request. Send the `X-Fulcrum-Request: 1` header for writes, including sign-in. Use `GET /auth/workspaces` to find workspace IDs.


## Workspace API keys

Run `python -m fulcrum.workspaces migrate` before starting this version. Workspace owners and admins can issue, rotate, and revoke keys under **API keys**. Fulcrum returns the secret only when a key is created or rotated and stores its SHA-256 digest. Rotation immediately replaces the secret and preserves the key ID and its current quota usage.

Grant `generate` for `POST /routing/generate` and `models:read` for `GET /models`. Send the key as a bearer credential on the selected workspace URL.

```bash
curl "$FULCRUM_WORKSPACE_URL/routing/generate" \
  -H "Authorization: Bearer $FULCRUM_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"prompt":"What is the capital of France?","max_output_tokens":64}'
```

## OpenAI-compatible chat API

Set your application's OpenAI base URL to the value shown in **API keys**, for example `http://127.0.0.1:8000/workspaces/WORKSPACE_ID/v1`. Use a Fulcrum key with the `generate` scope. Add `models:read` if the application lists or checks models. The workspace is part of the URL, so existing keys work with both APIs.

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url=os.environ["FULCRUM_OPENAI_BASE_URL"],
    api_key=os.environ["FULCRUM_API_KEY"],
)
with client.chat.completions.create(
    model="fulcrum-auto",
    messages=[{"role": "user", "content": "What is the capital of France?"}],
    stream=True,
    stream_options={"include_usage": True},
) as stream:
    for chunk in stream:
        if chunk.choices:
            print(chunk.choices[0].delta.content or "", end="", flush=True)
```

`fulcrum-auto` routes automatically. An enabled catalog ID or its exact provider model name selects that model. Other model names on chat requests use automatic routing, so an existing app can keep its model setting. Disabled catalog IDs return a model error. The response reports the actual Fulcrum model ID.

The compatibility API covers text Chat Completions and model discovery. It accepts multiple text turns, ordinary and streamed completions, output limits, and sampling controls where the selected provider supports them. Tools, multimodal inputs, structured output, and other OpenAI endpoints are outside this interface. During streaming, Fulcrum can fall back before sending the first output delta. After output starts, a provider failure ends the stream with an error instead of switching models mid-answer. Usage is included when the provider reports it.

## SDKs and CLI

Both SDKs support native generation with its routing trace, read-only routing previews, model discovery, diagnostics, and streamed chat. Copy the workspace base URL from **API keys** and use a key with `generate` scope for generation and previews. Add `models:read` for model discovery and provider diagnostics. SDKs accept the displayed URL with or without its final `/v1`.

```bash
python -m pip install ./sdk/python
export FULCRUM_BASE_URL="http://127.0.0.1:8000/workspaces/WORKSPACE_ID/v1"
# Set FULCRUM_API_KEY in your environment before running these commands.
fulcrum generate "What is the capital of France?"
fulcrum preview "Design a distributed cache" --preference quality --json
fulcrum generate "Tell me a joke" --stream
fulcrum diagnostics
```

Use `--json` for machine-readable output. Streaming with `--json` prints one chunk per line. A prompt of `-` reads standard input. The diagnostics command checks service and database connectivity, workspace access, model discovery, and provider circuit status.

For the TypeScript package, run `npm ci` and `npm pack` from `sdk/typescript/`, then install the generated tarball in your Node.js project. The package READMEs include examples for [Python](sdk/python/README.md) and [TypeScript](sdk/typescript/README.md).

## Redis rate limits

Sign-in attempts are capped at 10 per account and 120 across the deployment per minute when Redis is configured. Set `FULCRUM_LOGIN_ATTEMPTS_PER_MINUTE` and `FULCRUM_TOTAL_LOGIN_ATTEMPTS_PER_MINUTE` to change those limits.

Set `FULCRUM_REDIS_URL=redis://127.0.0.1:6379/0` to enable rate limits and shared provider health. Point all backend workers at the same Redis database and use the same `FULCRUM_RATE_LIMIT_NAMESPACE`. Use a distinct namespace for each deployment sharing a Redis database. With the URL unset, local development uses process-local provider health and disables rate limiting.

| Limit | Environment setting | Default per minute |
| --- | --- | ---: |
| Workspace generation requests | `FULCRUM_WORKSPACE_REQUESTS_PER_MINUTE` | 120 |
| Generation requests per signed-in user or API key in a workspace | `FULCRUM_CALLER_REQUESTS_PER_MINUTE` | 30 |
| Workspace dashboard requests | `FULCRUM_WORKSPACE_DASHBOARD_REQUESTS_PER_MINUTE` | 120 |
| Dashboard requests per signed-in user or API key in a workspace | `FULCRUM_CALLER_DASHBOARD_REQUESTS_PER_MINUTE` | 60 |
| Workspace tokens | `FULCRUM_WORKSPACE_TOKENS_PER_MINUTE` | 120,000 |
| Tokens per signed-in user or API key in a workspace | `FULCRUM_CALLER_TOKENS_PER_MINUTE` | 30,000 |

Redis uses its own clock and applies caller and workspace token buckets in a single atomic operation. Native generation and OpenAI-compatible chat share the generation budget. Dashboard reads and writes, routing previews, diagnostics, and opening or reconnecting the live feed have separate buckets. The dashboard burst settings are `FULCRUM_WORKSPACE_DASHBOARD_REQUEST_BURST` (40) and `FULCRUM_CALLER_DASHBOARD_REQUEST_BURST` (20). An open feed does not charge each event. Rates refill continuously. The optional `FULCRUM_WORKSPACE_REQUEST_BURST`, `FULCRUM_CALLER_REQUEST_BURST`, `FULCRUM_WORKSPACE_TOKEN_BURST`, and `FULCRUM_CALLER_TOKEN_BURST` settings control bucket capacity. Each generation burst defaults to its configured per-minute rate. Fulcrum charges each generation attempt, including retries and fallbacks, using estimated input plus maximum output. Reported usage reconciles the reservation once. Unknown usage keeps the estimate. A depleted bucket returns `429` with `Retry-After` when refill can admit the request. Redis outages return `503` on protected traffic. Signed-in owners can still manage membership and revoke keys.

### Provider quotas, concurrency, and deadlines

`FULCRUM_GENERATION_MAX_INFLIGHT` defaults to 64 generation requests per backend process. Requests above that cap receive `503` with `Retry-After` before routing or database work. With Redis configured, `FULCRUM_PROVIDER_MAX_INFLIGHT` defaults to 32 simultaneous provider attempts across all workspaces and replicas for each provider. A provider lease is released when the attempt finishes and expires if a process disappears. A quota or slot denial lets Fulcrum try another eligible model within the same request deadline.

Set `FULCRUM_PROVIDER_QUOTAS` to a JSON object keyed by provider and optionally by catalog model ID. Configure the rates from the provider account used by your deployment. The following rates are examples.

```dotenv
FULCRUM_PROVIDER_QUOTAS={"groq":{"requests_per_minute":30,"tokens_per_minute":8000,"max_inflight":8},"groq:gpt-oss-20b":{"requests_per_minute":20,"request_burst":5}}
```

Fulcrum checks the provider and model buckets together with the provider's concurrency lease. Quotas and leases share the Redis namespace across workspaces. Replicas sharing provider credentials must use the same namespace. Keep the provider throttle below your upstream limits where other apps also use the account. With no Redis URL, only the per-process generation limit applies.

`FULCRUM_GENERATION_TIMEOUT_SECONDS` starts at HTTP admission for native generation and OpenAI-compatible chat, including streaming. It covers routing, provider attempts, backoff, and the HTTP response. Fulcrum returns `504` before response headers or terminates an established stream with a timeout event. Cleanup can continue after the response deadline, and the process slot stays held until cleanup exits. `FULCRUM_GENERATION_ATTEMPT_TIMEOUT_SECONDS` also caps individual provider calls.

The token bucket uses a new Redis key format. Upgrade all API replicas together if shared quota enforcement must be continuous during rollout. The new buckets start full.

## Run checks

With all three provider keys configured, run the following from `backend/` to see each provider serve a live answer after two injected primary failures. The test uses a temporary workspace so request history and routing rules in your workspace are unaffected.

```bash
FULCRUM_RUN_LIVE_PROVIDER_FALLBACK=1 python -m pytest -q tests/test_three_provider_fallback.py -k live
```

From `backend/` with the virtual environment active, run `python -m pytest`. Set `FULCRUM_TEST_REDIS_URL` to include the Redis integration tests. To include the row-level security test, install the PostgreSQL extra and set `FULCRUM_TEST_POSTGRES_URL` to a test database. Its role needs permission to create a test schema and must be subject to row-level security. From `frontend/` after installing dependencies, run `npm test` and `npm run build`. After installing the Python SDK, run `python -m unittest discover -s sdk/python/tests` from the repository root. From `sdk/typescript/`, run `npm ci` and `npm test`.

## Try the prompt analyzer

From `backend/`, with the virtual environment active, open `python` and run the example below.

```python
from fulcrum.prompt_analysis import HeuristicPromptAnalyzer, PromptAnalyzer

analyzer: PromptAnalyzer = HeuristicPromptAnalyzer()
result = analyzer.analyze("Design a distributed rate limiter and justify the trade-offs.")
print(result.task_type, result.complexity, result.complexity_level)
print(result.plausible_complexity_levels)
```

Complexity is a heuristic score from 0 to 1. Scores below 0.34 are easy, scores from 0.34 up to 0.67 are medium, and scores of 0.67 or higher are hard. Higher uncertainty means the English-language rules found weaker or conflicting evidence. It is a heuristic signal. Use `plausible_complexity_levels` when a routing decision could change across levels. Pass known attachment types through the optional `attachments` argument so capability detection can use request metadata.

### Enable the local MiniLM fallback

From `backend/`, with the virtual environment active, install the optional dependencies and download the model files once. The ONNX model download is about 90 MB. [MiniLM ONNX files](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/1110a243fdf4706b3f48f1d95db1a4f5529b4d41/onnx)

```bash
python -m pip install -e '.[dev,semantic]'
mkdir -p .model-cache/minilm/onnx
minilm_source='https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/1110a243fdf4706b3f48f1d95db1a4f5529b4d41'
curl -fL --retry 2 "$minilm_source/tokenizer.json" -o .model-cache/minilm/tokenizer.json
curl -fL --retry 2 "$minilm_source/onnx/model.onnx" -o .model-cache/minilm/onnx/model.onnx
```

```python
from fulcrum.prompt_analysis import HybridPromptAnalyzer

analyzer = HybridPromptAnalyzer()  # Reuse this instance across requests.
analyzer.warm_up()  # Optional. Load the model and encode examples before serving requests.
result = analyzer.analyze("I missed the meeting. Give me the gist of what happened.")
print(result.task_type, result.reasons)
```

The hybrid analyzer shares the `PromptAnalyzer` interface. It runs MiniLM only for weak or conflicting task cues. It accepts a semantic label when the best match clears the similarity threshold and leads the next task by the configured margin. Complexity still uses heuristic signals and the selected task's baseline. Capability rules still use explicit instructions and attachment metadata.

If files or optional dependencies are missing, or inference fails, the analyzer logs the failure and continues with heuristics for the life of that instance. After fixing the setup, create a new instance to retry. You can pass a different local path as `model_directory`.

Run the real-model accuracy and warm CPU latency checks from `backend/`. The default p95 budget is 100 ms and can be set for the machine using `FULCRUM_MINILM_P95_MS`.

```bash
FULCRUM_MINILM_TEST_MODEL=.model-cache/minilm python -m pytest -q -s tests/test_minilm_benchmark.py
```

### Enable Ollama as the last fallback

Set these variables in `backend/.env` or in your shell. For local development, start Ollama and make the selected model available with `ollama pull llama3.2`. [Ollama chat API](https://docs.ollama.com/api/chat)

```dotenv
FULCRUM_OLLAMA_ENDPOINT=http://127.0.0.1:11434
FULCRUM_OLLAMA_MODEL=llama3.2
FULCRUM_OLLAMA_TIMEOUT_SECONDS=5
```

`FULCRUM_OLLAMA_ENDPOINT` is the server's base URL. For a separate deployment, set it to your self-hosted Ollama URL, with any proxy prefix before `/api/chat`. Set `FULCRUM_OLLAMA_API_KEY` if your proxy requires a bearer token. A blank model name leaves Ollama disabled. The classifier requires an Ollama server with JSON-schema support. [Ollama structured outputs](https://docs.ollama.com/capabilities/structured-outputs)

```python
from fulcrum.prompt_analysis import create_prompt_analyzer

with create_prompt_analyzer() as analyzer:
    result = analyzer.analyze("Design a distributed booking service.")
    print(result.task_type, result.complexity_level, result.reasons)
```

Reuse the analyzer within the application's lifetime to keep its MiniLM session and HTTP connection pool available. Ollama is called when local analysis leaves the task unresolved and medium or hard complexity is plausible, or when difficulty remains ambiguous and hard is plausible. Requests missing the context needed for classification stay local. For requests that do escalate, Ollama receives the prompt text and attachment types. Fulcrum validates the response and keeps the local result if the confidence is below 0.70, the response is invalid, or the call fails.

### Run the live pipeline tests

Start Ollama with `llama3.2` available and make sure the MiniLM files are present. Run this from `backend/` with the virtual environment active. Use the port your Ollama server listens on.

```bash
FULCRUM_RUN_LIVE_OLLAMA_TEST=1 \
FULCRUM_MINILM_TEST_MODEL=.model-cache/minilm \
FULCRUM_OLLAMA_ENDPOINT=http://127.0.0.1:11435 \
FULCRUM_OLLAMA_MODEL=llama3.2 \
FULCRUM_OLLAMA_TIMEOUT_SECONDS=30 \
python -m pytest -q -s
```

The live tests check that a factual request stays on the heuristic path, MiniLM resolves a paraphrase locally, and Ollama resolves both an uncertain task and a separate difficulty boundary. The MiniLM accuracy and latency tests run in the same suite.

### Use CPU-only Ollama if Metal is unavailable

On the Apple Silicon workspace host, macOS reported a Metal-capable GPU, but a standalone call to `MTLCreateSystemDefaultDevice()` returned no device from the workspace process. The stock Ollama 0.24.0 runner still registered its Metal backend with `num_gpu=0` and then failed to create a command queue. The local build script disables that backend at compile time and produces a separate CPU-only executable. [Ollama 0.24.0 macOS build flags](https://github.com/ollama/ollama/blob/v0.24.0/ml/backend/ggml/ggml/src/ggml_darwin_arm64.go)

From `backend/`, build the CPU-only executable if it is missing, then start it on port 11435. Building requires Go 1.26 and the Xcode command-line tools.

```bash
if [ ! -x .model-cache/ollama-cpu/ollama-cpu ]; then
  bash scripts/build_ollama_cpu_macos.sh
fi
OLLAMA_HOST=127.0.0.1:11435 .model-cache/ollama-cpu/ollama-cpu serve
```

The CPU-only server can use the same cached Ollama models. Run the live tests in a second terminal with `FULCRUM_OLLAMA_ENDPOINT` pointing to port 11435.

## Model catalog

The bundled `backend/fulcrum/model_catalog/models.toml` has entries for OpenAI, Anthropic, Gemini, Groq, OpenRouter, DeepSeek, Together AI, Ollama, and mock models. Only the two mock entries are enabled by default. Each entry uses a stable `provider:name` key and a separate `provider_model` for the exact name the provider expects.

To customize the catalog, copy the bundled file to `backend/models.toml` and set `FULCRUM_MODEL_CATALOG_PATH=./models.toml` in `backend/.env`. Edit or add a `[models."provider:name"]` table, then reload the catalog. The loader reports invalid fields against the model ID. The override is a complete catalog file.

Prices are baseline USD per million input or output tokens. Hosted rates are reference text-token rates. Billing can vary with caching, request size, modality, tool usage, and provider tier. The provider sources and any conservative token limits are marked in the bundled file. Ollama and mock profiles have zero provider token charges. The configured p95 latency and quality values are starting estimates.

```python
from fulcrum.model_catalog import load_model_catalog
from fulcrum.prompt_analysis import ComplexityLevel, TaskType

catalog = load_model_catalog()
model = catalog.get("mock:fast")
print(model.fits(input_tokens=1000, output_tokens=500))
print(model.estimate_token_cost(input_tokens=1000, output_tokens=500))
print(catalog.performance_for("mock:fast", TaskType.CODING, ComplexityLevel.HARD))
```

Quality uses a score for the exact task and complexity when configured, then the default for that task. A missing task score returns an unknown value. Zero is a valid score. Catalog estimates can carry an evaluation ID and sample count. The bundled system-design estimates use a small live calibration suite with a separate holdout. See the [system design evaluation](backend/benchmarks/system-design-v1.md).

Record benchmark or telemetry summaries with `MeasuredPerformanceStore.record()`. Create the store with the configured SQLAlchemy engine and catalog, and call `initialize()` once during setup to create the measurements table. Each reading includes a value and sample count and is scoped to the registry ID, provider model, task, and complexity. The catalog file keeps its original estimates. Pass `store.latest(model_id, task, complexity)` to `catalog.performance_for(..., measurements=...)` to resolve the effective values. By default, the latest latency summary needs 20 samples and the latest quality summary needs five. Callers can override both minimums, and each result reports its source and measured sample count.

## Use a Gemini free-tier project

Add these settings to the ignored `backend/.env` for local development. For Docker Compose, put them in the ignored `.env` at the repository root and run `docker compose up -d --build api`. Use a key from the free-tier project that owns the quotas.

```dotenv
FULCRUM_GEMINI_API_KEY=your_project_key
FULCRUM_GEMINI_FREE_TIER=true
FULCRUM_ROUTING_AVAILABLE_PROVIDERS=["gemini"]
```

The preset enables the six bundled entries and estimates $0 for their input and output tokens. Google applies the project's quotas and billing settings. Use `["mock","gemini"]` to also allow mock models. A custom `FULCRUM_MODEL_CATALOG_PATH` supplies its own enablement and pricing.

| Fulcrum alias | Google API model ID |
| --- | --- |
| `gemini:hydrogen` | `gemini-4-hydrogen` |
| `gemini:3.8-flash` | `gemini-3.8-flash` |
| `gemini:3.6-flash` | `gemini-3.6-flash` |
| `gemini:3.5-flash-lite` | `gemini-3.5-flash-lite` |
| `gemini:flash-lite` | `gemini-3.1-flash-lite` |
| `gemini:gemma-4-26b` | `gemma-4-26b-a4b-it` |

Run the live smoke test from `backend/` with the virtual environment active. It checks Google's model metadata and sends one generation request per model through Fulcrum's OpenAI-compatible endpoint.

```bash
FULCRUM_RUN_LIVE_GEMINI_TEST=1 python -m pytest -q tests/test_gemini_generation.py -k live
```

## Add Groq to free-tier routing

Alongside the Gemini settings, add the following to the ignored `backend/.env` for local development or the ignored repository-root `.env` for Compose.

```dotenv
FULCRUM_GROQ_API_KEY=your_project_key
FULCRUM_GROQ_FREE_TIER=true
FULCRUM_ROUTING_AVAILABLE_PROVIDERS=["gemini","groq"]
```

The Groq preset enables the three chat models listed on the Free Plan and estimates $0 in token costs. Groq applies the limits and billing settings on your organization. Add `"mock"` to the provider list if you also want simulated responses.

| Fulcrum alias | Groq API model ID |
| --- | --- |
| `groq:gpt-oss-20b` | `openai/gpt-oss-20b` |
| `groq:gpt-oss-120b` | `openai/gpt-oss-120b` |
| `groq:qwen3.8-27b` | `qwen/qwen3.8-27b` (preview) |

For automatic fallback, route in auto mode or use a **prefer** rule. A **force** rule restricts execution to the specified model.

With both keys installed, run `FULCRUM_RUN_LIVE_GROQ_FALLBACK=1 python -m pytest -q tests/test_groq_fallback.py` from `backend/` to exercise both directions. The test injects controlled primary failures and sends real requests to the fallback providers.

## Add OpenRouter free text models

Set the following in the ignored `backend/.env` or the ignored repository-root `.env` for Docker Compose.

```dotenv
FULCRUM_OPENROUTER_API_KEY=your_openrouter_key
FULCRUM_OPENROUTER_FREE_TIER=true
FULCRUM_ROUTING_AVAILABLE_PROVIDERS=["gemini","groq","openrouter"]
```

The preset enables four text-only chat models. Fulcrum requires a named `:free` variant and sends a zero price limit for prompt tokens, completion tokens, and per-request fees. OpenRouter controls availability and free request limits.

| Fulcrum alias | OpenRouter API model ID |
| --- | --- |
| `openrouter:flint-v1.1` | `recursive/flint-v1.1:free` |
| `openrouter:lfm-3-1.7b` | `liquid/lfm-3-1.7b:free` |
| `openrouter:nemotron-lightning` | `nvidia/nemotron-3.5-lightning:free` |
| `openrouter:nemotron-ultra` | `nvidia/nemotron-3-ultra-550b-a55b:free` |

Run `FULCRUM_RUN_LIVE_OPENROUTER_TEST=1 python -m pytest -q tests/test_openrouter_provider.py -k live` from `backend/` to verify each model through Fulcrum.

## Preview a routing decision

Sign in on the dashboard, then use Playground or call `POST /routing/preview` in your workspace. The preview analyzes the prompt and ranks models. The endpoint returns a routing plan before any answer generation. For the shell examples, set `FULCRUM_COOKIE_JAR` to the cookie file saved by curl at sign-in and `FULCRUM_WORKSPACE_URL` to the API origin followed by `/workspaces/{workspace_id}`. [Interactive API docs](http://127.0.0.1:8000/docs)

```bash
curl -b "$FULCRUM_COOKIE_JAR" -X POST "$FULCRUM_WORKSPACE_URL/routing/preview" \
  -H 'X-Fulcrum-Request: 1' -H 'Content-Type: application/json' \
  -d '{"prompt":"What is the capital of France?","preference":"balanced","input_tokens":32}'
```

Set `preference` to `cost`, `speed`, `quality`, or `balanced`. The first three assign 70% weight to their chosen criterion and 15% to each of the others. Balanced uses equal weights. Set `FULCRUM_ROUTING_AVAILABLE_PROVIDERS` to a JSON list of available provider names. It defaults to `["mock"]`. The catalog must also enable each model you want considered.

Use `required_capabilities` to add explicit requirements and `attachments` to supply attachment kinds. Models must fit the input and `max_output_tokens` reserve, and must fit `max_cost_usd` when provided. Input tokens are estimated from the prompt text if omitted. For attachments, provide `input_tokens` for the full input. Cost uses configured token prices, with `expected_output_tokens` for scoring and `max_output_tokens` for checking the cap.

The response contains the selected model, ranked fallbacks, score breakdowns, and reasons. Fulcrum normalizes cost against the median positive estimated request cost in the eligible pool and normalizes speed against the median effective p95 latency at each plausible complexity. For a positive cost or latency, the score is `median / (median + value)`. Slower or more expensive models keep distinct scores even when their values are far above the median. A free request gets full affordability. The decision's `normalization` field shows the medians used.

For each candidate, Fulcrum estimates request cost from the input token count, typical output length, and catalog prices. An explicit output estimate takes precedence. Otherwise, after 20 reported output counts from recent successful calls for the same model version, task, and complexity, Fulcrum uses the median clipped to the request's output limit. The initial estimate remains available for new models. Budget checks still reserve for the maximum requested output.

Latency uses a qualified benchmark summary or the p95 of recent successful provider calls when there are at least 20 samples. The catalog supplies cold-start latency. Request history supplies at most 100 recent successful calls per model version, task, and complexity, and the trace reports which measurements were used. Unknown quality uses a ranking score of 0.35 and remains unknown in the trace.

An explicit `min_quality` applies at every plausible complexity level. If different plausible levels favor different models, the router requires a quality score of at least 0.70 at the hardest plausible level. If the original winner fails this check, the router ranks the remaining candidates at that level.

The preview returns `no_eligible_models` with an empty fallback list when every candidate fails a requirement. The rejections indicate which requirement to review. An underspecified prompt such as “Fix my code” returns `needs_clarification`. Invalid request fields return HTTP 422.

## Monitor live routing

The React app opens on **Overview**. It shows the latest requests, provider adapters and circuit states, request volume by outcome, and completed traffic by served model. Select an adapter to inspect its enabled models, attempt counts, and last error. Select a request to open its detailed routing trace. Circuit health is observed by the backend worker and starts as **Awaiting traffic**.

The dashboard opens one SSE connection to `GET /overview/live?range=24h`. A `snapshot` event contains the latest request rows and provider health. A `traffic` event contains zero-filled UTC buckets and served-model counts. Supported ranges are `1h`, `24h`, and `7d`. The current bucket is partial. After a reconnect, the stream sends the latest state again. Request and provider snapshots refresh when local routing changes and periodically to pick up updates from other workers.

Use `GET /overview/traffic?range=24h` to retrieve the aggregated history as JSON. The separate traffic endpoint and the SSE stream use the same buckets.

## Browse requests and try the Playground

Open **Requests** in the React app to browse generation history. Filter by task, difficulty, outcome, or the model that served the answer. A request detail shows the initial choice, the served model, scored and rejected candidates, rule effects, and the sequence of retries or fallbacks. You can also update feedback on a completed request. History keeps routing metadata and attempt records. Prompt and answer text stay out of history.

**Playground** compares all four routing preferences using the same prompt analysis and generation adapters. Choose a preference to inspect its candidate scores or generate with that preference. Optional settings include an output limit, a request budget, a quality floor, and saved rule or billing IDs. Comparing routes previews selection. Generating runs the provider pipeline and saves a request where possible.

The corresponding API routes are `GET /routing/requests` and `POST /routing/compare`. Pass the history response's `next_cursor` as `before` to fetch the next page, keeping the same filters.

## Explore models, build rules, and export results

Open **Models & providers** to compare catalog rates, context windows, effective capabilities, and provider circuit health. Pick a task and difficulty to see which latency and quality values are measured and how many ratings inform learned quality.

In **Rules**, add and reorder model preferences, forced choices, exclusions, and request cost caps. **Compare with draft** applies unsaved rules to a routing preview and shows the route with and without the rules. Saving creates or replaces the selected rule set. **Open in Playground** carries its ID into the next generation settings.

In **Benchmarks**, import a JSON report from the evaluation CLI, or add `--save-run --workspace-id WORKSPACE_ID` to an evaluation command to save its summary directly to the configured database. The dashboard stores summaries and group metrics. The CLI's full JSON output also contains per-case results. Choose a task group and fixed-model baseline to compare pass rates, known cost, cost per pass, and live p95 latency.

CSV and JSON are available on the dashboard data panels. A Requests list export includes every row matching the active filters. A benchmark CSV uses the selected group, and a benchmark JSON contains the saved summary for the full run and can be reimported. The theme switch in the header saves the light or dark choice in the browser.

## Save routing rules

Create an ordered rule set with `POST /routing/rule-sets`. A rule can match a task, a complexity level, or both. Leave out `when` for a rule that applies to every classifiable request. A complexity condition applies when that level is the only plausible one.

```json
{
  "rules": [
    {
      "id": "coding-preference",
      "when": {"task_type": "coding"},
      "action": {"type": "prefer_model", "model_id": "mock:reasoning", "boost": 0.10}
    },
    {
      "id": "math-model",
      "when": {"task_type": "math"},
      "action": {"type": "force_model", "model_id": "mock:reasoning"}
    },
    {
      "id": "easy-budget",
      "when": {"complexity": "easy"},
      "action": {"type": "max_cost", "max_cost_usd": "0.001"}
    }
  ]
}
```

The first matching `force_model` rule takes priority over any preference. The named model must still pass availability, capability, token, budget, and quality checks. If it fails, the preview returns `no_eligible_models` with an empty fallback list. Without a force rule, the first matching `prefer_model` adds its boost to the model's score once it passes the checks. All matching `exclude_model` rules apply. The lowest cap across the request and matching `max_cost` rules wins.

Use the returned UUID as `rule_set_id` in `POST /routing/preview`. The `rule_trace` lists matching rules, which ones applied or were skipped, and why. Candidate reasons include the IDs of rules responsible for a boost or rejection. If Fulcrum cannot load the requested rule set, the preview stops before model selection and returns an error.

Rule sets are saved in the configured SQLAlchemy database. Use `GET /routing/rule-sets/{id}` to read a list and `PUT /routing/rule-sets/{id}` to replace it atomically. An empty list clears the rules. Members can apply rules from their workspace, and admins and owners can save or replace them.

## Generate a response

Send a text prompt to `POST /routing/generate`. It accepts the same routing preferences, token estimates, budget, and saved rule set as the preview. The response includes the original routing decision, the model that served the answer, and each attempt with its duration, usage, estimated cost, or error. The default setup runs against the mock provider. [Interactive API docs](http://127.0.0.1:8000/docs)

```bash
curl -b "$FULCRUM_COOKIE_JAR" -X POST "$FULCRUM_WORKSPACE_URL/routing/generate" \
  -H 'X-Fulcrum-Request: 1' -H 'Content-Type: application/json' \
  -d '{"prompt":"What is the capital of France?","preference":"balanced","max_output_tokens":64}'
```

The executor retries transient provider failures and moves to an eligible fallback when retries are exhausted or do not fit. It keeps a cost reserve for each failed call that may have been billed. Credential errors, invalid requests, and content refusals end execution. A forced route can retry the same model within the policy. Generation failures return the same response shape with HTTP 502, HTTP 503 for an open circuit, or HTTP 504 for a timeout.

Usage uses the same input, output, and total token fields across adapters. Cache and reasoning counts are included when reported. Missing values are `null`. Mock usage is simulated, and cost is estimated from the catalog rates on attempts that report both input and output usage.

### Configure providers

Enable each intended model in the [model catalog](#model-catalog) and include its provider in `FULCRUM_ROUTING_AVAILABLE_PROVIDERS`, a JSON list such as `["mock", "ollama"]`. Restart the backend after changing settings. Generation currently supports non-streaming text. The generation router checks that the catalog model and active adapter both support the required capabilities.

| Provider | Backend setting |
| --- | --- |
| Mock | Enabled in the default setup |
| Ollama | `FULCRUM_OLLAMA_ENDPOINT` and optional `FULCRUM_OLLAMA_API_KEY` |
| OpenAI | `FULCRUM_OPENAI_API_KEY` |
| Anthropic | `FULCRUM_ANTHROPIC_API_KEY` |
| Gemini | `FULCRUM_GEMINI_API_KEY` |
| Groq | `FULCRUM_GROQ_API_KEY` |
| OpenRouter | `FULCRUM_OPENROUTER_API_KEY` |
| DeepSeek | `FULCRUM_DEEPSEEK_API_KEY` |
| Together AI | `FULCRUM_TOGETHER_API_KEY` |

Set credentials in `backend/.env` or the backend process environment. Ollama generation uses the catalog entry's `provider_model`. The `FULCRUM_OLLAMA_MODEL` setting is for the separate classification fallback. Use the same [live test command](#run-the-live-pipeline-tests) to exercise real Ollama generation and verify its reported usage. The hosted provider tests use simulated HTTP responses.

`FULCRUM_GENERATION_TIMEOUT_SECONDS` and `FULCRUM_GENERATION_ATTEMPT_TIMEOUT_SECONDS` default to 30 and 10 seconds. Each provider call uses the smaller of its attempt timeout and the time remaining for generation.

### Retries and provider health

The generation deadline covers calls and backoff. Timeouts, rate limits, and provider outages allow one retry by default. Backoff grows exponentially with jitter and honors a provider's `Retry-After` when the wait fits. After a transient failure exhausts its retry options, subsequent candidates on that provider are skipped for the request. An unavailable model ID or unusable response can advance to the next ranked model without a same-model retry.

After three consecutive transient failures, a provider's circuit opens for 30 seconds by default. During that period the executor skips the provider and can try an eligible fallback. After cooldown, one request can probe it. A successful probe closes the circuit, and another transient failure reopens it. `GET /routing/provider-health` reports the circuit, recent error, attempt counts, and cooldown for each configured adapter. With Redis configured, workers in the same deployment share provider counters and circuit state per workspace. One worker holds the recovery probe lease at a time. Another can take over when that lease expires. If shared health cannot be read, generation returns HTTP 503 before calling a provider.

| Setting | Default |
| --- | ---: |
| `FULCRUM_GENERATION_MAX_RETRIES` | 1 retry per model |
| `FULCRUM_GENERATION_INITIAL_BACKOFF_SECONDS` | 0.25 s |
| `FULCRUM_GENERATION_MAX_BACKOFF_SECONDS` | 2 s before `Retry-After` |
| `FULCRUM_PROVIDER_CIRCUIT_FAILURE_THRESHOLD` | 3 |
| `FULCRUM_PROVIDER_CIRCUIT_COOLDOWN_SECONDS` | 30 s |

### Adaptive routing and feedback

Set `FULCRUM_ROUTING_EXPLORATION_RATE` between `0` and `1`. The default is `0.05`, so 5% of generation requests with eligible near ties use Thompson sampling. Set it to `0` to turn off random sampling while continuing to learn from feedback. Previews always use the deterministic score.

Fulcrum starts with each model's configured or benchmark quality estimate. Feedback updates that estimate for the specific model version, task type, and complexity level. Sampling uses the same cost, latency, and quality weights as the regular score. It is limited to candidates within 0.05 of the top weighted score that meet the quality floor across the plausible complexity levels. Budget, capabilities, forced model rules, and execution limits still apply. The decision records the baseline, eligible contenders, and any samples that affected the order.

Generation returns a `request_id`. Use `GET /routing/requests/{id}` to see the routing decision, execution attempts, served model, and latest feedback. History omits the raw prompt and answer. If finalization fails after the provider runs, the response still includes the execution outcome and reports `history_saved: false`.

Use `PUT /routing/requests/{id}/feedback` with `{"rating":"positive"}` or `{"rating":"negative"}`. Send `{"rating":null}` to clear the rating. Editing replaces the old vote in the same transaction that updates learning state, and a repeated submission counts once. If a fallback answered, its model gets the feedback. Feedback updates the served model’s quality estimate within the workspace.

## Track spend, savings, and budgets

Create a profile in the React dashboard or send `POST /billing/profiles` with settings like these. Use `null` for an unlimited budget. Both limits use calendar periods in the profile's IANA time zone, which defaults to UTC.

```json
{
  "daily_budget_usd": "2.00",
  "monthly_budget_usd": "25.00",
  "timezone": "Asia/Kolkata",
  "baseline_model_id": "mock:reasoning"
}
```

Include the returned ID as `billing_profile_id` in each `POST /routing/generate` request you want to track. Older clients can keep generating without a profile. Use `PUT /billing/profiles/{id}` to edit settings, `GET /billing/models` to list comparison models, and `GET /billing/profiles/{id}/usage` for the daily and monthly totals. Add `?comparison_model_id=mock:fast` to try another baseline against the same recorded requests. It leaves the saved default in place.

Fulcrum reserves the estimated maximum cost before each provider call, including retries and fallbacks. Reservations and spend count against both periods by the attempt's start time. When usage comes back, Fulcrum prices the reported tokens using its catalog and releases any unused reservation. A call with missing usage keeps its estimate pending for the applicable periods. If a budget blocks the remaining attempts, generation returns HTTP 429 with the blocking periods, remaining amounts, and reset times in the skipped attempts. Reservations use estimated input usage and catalog pricing, so a provider's reported usage or invoice can exceed the estimate.

Savings compare the catalog price of the chosen model for the served answer's token counts with the priced spend across every attempt for that request. Historical comparisons use the baseline's current catalog rates. Completed requests with pending costs, missing token counts, or incompatible baselines are excluded. Failed attempts still count toward spend. The report includes the comparison coverage and a breakdown by model and provider.

Billing profiles use local UUIDs in this setup. A shared deployment needs authentication, profile ownership checks, and server-side profile assignment so callers cannot omit or switch profiles to bypass their budget.

## Benchmark the router

From `backend/`, run the evaluation CLI on one benchmark at a time. It uses the same cases for the cost, speed, quality, and balanced modes and every requested fixed model. Fixed models use the same generation settings and can retry their own calls. Live runs use the configured analyzer and adapters and hold learning, exploration, and saved rules out of the experiment. The runner does not read or update the application's history or billing database.

### Live generation

Use the published [GSM8K test JSONL](https://github.com/openai/grade-school-math/tree/master/grade_school_math/data), [HumanEval JSONL or compressed JSONL](https://github.com/openai/human-eval/tree/master/data), or the `test` directory of the [original MMLU CSV archive](https://github.com/hendrycks/test). MMLU also accepts a single subject CSV. These are zero-shot chat evaluations. Each prompt has the same output instructions for all arms.

```bash
python -m fulcrum.evaluation gsm8k /path/to/test.jsonl \
  --fixed mock:fast --fixed mock:reasoning --limit 10 --output /tmp/gsm8k-smoke.json

python -m fulcrum.evaluation mmlu /path/to/data/test \
  --fixed mock:fast --fixed mock:reasoning --limit 10

docker pull python:3.11-slim
python -m fulcrum.evaluation humaneval /path/to/HumanEval.jsonl.gz \
  --fixed mock:fast --fixed mock:reasoning --limit 3
```

Mock runs check the evaluation pipeline. For meaningful model results, enable your providers and catalog entries, then replace the mock IDs. Repeat `--model` to restrict the routing pool. Without it, Fulcrum uses all enabled models with configured adapters. A live case makes at least one generation call per arm when all arms can route, with additional calls possible on retries or fallback. The default sample is 20 cases with seed 42. Use `--limit 0` to run every case.

GSM8K compares normalized final numbers. MMLU compares the final option with the answer key. HumanEval uses each problem's reference tests and a new network-disabled, non-root Docker container per completion, with no host mounts and limits on CPU, memory, and time. Docker must be running and the image must already be local. Set `--human-eval-image` to pin a different local image or digest. The runner has no host-execution path for generated code.

### Offline RouterBench replay

Use the published [RouterBench zero-shot dataset](https://huggingface.co/datasets/withmartian/routerbench). Export `sample_id`, `eval_name`, `prompt`, and each selected model's score and `|total_cost` columns as CSV or JSONL. The release is a Python pickle, so only deserialize a trusted copy from the publisher. For a trusted local download, pandas can export it with `pd.read_pickle("routerbench_0shot.pkl").to_csv("routerbench.csv", index=False)`. The runner accepts the resulting data files and never deserializes pickle.

```bash
python -m fulcrum.evaluation routerbench /path/to/routerbench.csv \
  --catalog benchmarks/routerbench.toml \
  --replay-model together:mistral-7b=mistralai/mistral-7b-chat \
  --replay-model together:mixtral-8x7b=mistralai/mixtral-8x7b-chat \
  --replay-model openai:gpt-4-1106-preview=gpt-4-1106-preview \
  --fixed together:mistral-7b --fixed openai:gpt-4-1106-preview --limit 0
```

The replay catalog has illustrative historical estimates to drive selection. The report uses the dataset's recorded quality and cost. Replay uses heuristics and looks up the selected model's result, so the latency metric is unavailable. It does not simulate retries or fallbacks.

Pass `--measurements-db /path/to/calibration.db --workspace-id WORKSPACE_ID` to use a read-only SQLite snapshot from earlier, separate calibration traffic. Upgrade a copy of a legacy snapshot before using it for calibration. Keep those prompts separate from the scored cases. Qualifying latency and output-token readings then inform live or replay routing for matching model versions and request categories. Reports include how often selected models used measured inputs. For historical RouterBench models without telemetry, the replay uses catalog estimates.

The JSON report includes a case fingerprint, the model catalog used, per-case decisions, results by task group, and direct comparisons with each fixed baseline. Compare pass rate, mean score, estimated generation cost per pass, and live p95 latency. Live latency covers prompt analysis, routing, and generation, including retries, and excludes grading. Calls without complete usage reduce cost coverage, and the report omits total-cost comparisons when either arm has incomplete coverage.

## Compare routing strategies on live traffic

Create an experiment in **Routing experiments** or with `POST /experiments`. The first arm is the control. Use two to six distinct strategies with allocations totaling 100%. An arm runs a routing preference or a fixed model from the enabled catalog. For example:

```json
{
  "name": "Balanced vs fixed model",
  "grading_sample_percent": 10,
  "arms": [
    {"id": "control", "label": "Fixed baseline", "allocation": 50, "fixed_model_id": "mock:reasoning"},
    {"id": "balanced", "label": "Balanced", "allocation": 50, "preference": "balanced"}
  ]
}
```

For eligible traffic, include the experiment ID and an opaque, stable session or user UUID as `experiment_id` and `experiment_subject_id` in `POST /routing/generate`. Fulcrum persists the pseudonymous assignment so the same subject keeps its arm across requests and restarts. The response includes `experiment.arm_id` and `experiment.grading_sampled` for enrolled requests. Existing budgets, timeouts, capability requirements, and saved user rules still apply. A user-forced model takes precedence. Adaptive feedback scoring and exploration are disabled in experimental routing. Use `PUT /experiments/{id}/stop` to preserve results and send subsequent requests through regular routing.

For a sampled answer, have your evaluator submit `{"passed":true}` or `{"passed":false}` to `PUT /experiments/{id}/requests/{request_id}/grade`. An edit replaces the prior grade. Use `null` to clear it. Give the evaluator the prompt and answer without arm metadata and use the same rubric across arms. Sampled requests that finish without serving an answer count as failures. Prompt and answer text stay out of the experiment database. Existing thumbs feedback is displayed separately from evaluation grades.

`GET /experiments/{id}/results` returns persistent results. Filter by `task` and `complexity` in the API or dashboard. Estimated cost per 1,000 finalized requests includes usage reported by all attempts. Arms with unpriced finalized requests show known spend and coverage separately and have no cost coordinate on the frontier. Quality is the pass rate among graded sampled requests. Use the graded/sample counts to judge coverage, and the approximate 95% intervals to assess precision. Intervals account for repeated requests from the same subject using an effective sample size and are unavailable when only one subject has grades.

The frontier highlights arms for which no other arm is both cheaper or equal in cost and better or equal in quality, with at least one strict improvement. The optional `max_p95_latency_ms` filter constrains the frontier. The dashboard also shows unserved rate and deltas from the control. Admins and owners manage experiments and submit grades in their workspace. When integrating live traffic, derive stable subject IDs in the calling service.

## Database configuration

The default URL is `sqlite:///./fulcrum.db`. Run the migration from `backend/` to initialize that file. To change the URL, copy `backend/.env.example` to `backend/.env` and edit `FULCRUM_DATABASE_URL`, or set it in your shell. Shell settings take precedence.

For a shared deployment with PostgreSQL, provision a database, install the optional driver with `python -m pip install -e '.[dev,postgres]'` from `backend/`, and set the URL to the form `postgresql+psycopg://user:password@host:5432/dbname`. Run the migration with the schema owner before starting the API. The migration enables row-level security on workspace data. Give the API role schema usage, table read and write privileges, and sequence usage. Use a runtime role without superuser or `BYPASSRLS` privileges. [SQLAlchemy connection URL documentation](https://docs.sqlalchemy.org/en/20/core/engines.html#database-urls)
