# Fulcrum

**An explainable LLM gateway for routing on cost, speed, and quality.**

Fulcrum gives applications one endpoint for multiple model providers. It analyzes each request, ranks the models that can handle it, and returns an explanation of the choice. An interactive dashboard lets teams preview decisions, set routing rules and budgets, and compare strategies with recorded evidence.

[Open the live app](https://fulcrum-production-ac505ff4.up.railway.app/) · [Watch the video walkthrough](https://www.loom.com/share/b5917c80247043f99ecf17dea97f3488) · [Read the engineering guide](docs/engineering.md)

## Try the live demo

1. Open the app and select **Try demo** on the login page. No registration is required. The demo creates an isolated workspace for two hours with owner access.
2. In **Playground**, select **Factual question** or enter a prompt. Use **Compare routes** to see four possible decisions without sending the prompt to a generation provider.
3. Select **Generate response** to run a live request, then open its saved trace. The demo uses free-tier Gemini, Groq, and OpenRouter models under shared quotas. **Watch demo** is also available in the dashboard header.

## Why Fulcrum

A single default model makes every request inherit the same cost and latency trade-off. Integrating additional providers helps with choice and availability, but teams still need to decide which requests merit a stronger model, see how the route was chosen, and measure whether their policy worked.

OpenRouter offers hosted automatic model selection, and LiteLLM offers configurable routing and load balancing. Fulcrum's focus is a self-hostable workflow for inspecting and improving routing decisions in the same workspace. An operator can compare four preferences before making a call, see rejected candidates and score inputs, and then compare those policies with fixed-model baselines. [OpenRouter Auto Router](https://openrouter.ai/docs/guides/routing/routers/auto-router) · [LiteLLM routing](https://docs.litellm.ai/docs/routing)

## What you can do

| Feature | What it shows or controls |
| --- | --- |
| Playground and request traces | Compare preferences, inspect candidate scores and rejections, and see the model that actually served the answer and its attempt timeline. |
| Live overview and model catalog | Follow request traffic and provider health over server-sent events. Inspect model capabilities, context limits, prices, and quality evidence. |
| Workspace controls | Prefer, force, or exclude models, set request cost caps, manage scoped API keys and members, and track spend and savings against a chosen baseline. Daily and monthly budgets apply to requests assigned to a billing profile. |
| Evaluation and experiments | Compare routing policies with fixed models using RouterBench, GSM8K, HumanEval, or MMLU. Run sticky A/B assignments with sampled grading and a cost–quality Pareto frontier. Supported report views offer CSV and JSON export. |

![Fulcrum live overview with request traffic and provider health](docs/images/overview.jpg)

<details>
<summary>See the Playground comparison and a real execution trace</summary>

**Routing comparison** on a hard systems-design prompt. Balanced ranks GPT-OSS 120B first, while Speed ranks GPT-OSS 20B first for this request.

![Playground comparing routing modes for a hard system-design prompt](docs/images/playground.jpg)

**Execution trace** for a factual prompt served by Groq. This request completed on the initial attempt.

![Execution trace with the served model, provider attempt, and scoring inputs](docs/images/routing-trace.jpg)

</details>

## Architecture

```mermaid
flowchart LR
    Client["React dashboard · SDKs · API clients"] --> API["FastAPI · workspace auth"]
    API --> Analyze["Prompt analysis"]
    Analyze --> Route["Eligibility · scoring · policy"]
    Catalog["Model catalog · evidence"] --> Route
    Route --> Execute["Bounded execution · fallback"]
    Execute --> Providers["Provider adapters"]
    Execute -.-> Redis[("Redis · quotas, leases, health")]
    API -.-> Redis
    API --> Store[("SQLAlchemy · SQLite / PostgreSQL")]
    Store -. "measurements and feedback" .-> Route
    Execute --> Store
    API -. "SSE and responses" .-> Client
```

1. **Analyze.** Heuristics identify task, difficulty, required capabilities, and uncertainty. Optional MiniLM embeddings then an Ollama classifier refine uncertain inputs. Difficulty is a 0–1 score grouped into easy, medium, or hard. If plausible levels favor different candidates, the router checks a quality floor at the hardest plausible level.
2. **Filter and rank.** Filter for enabled providers, capabilities, context and output limits, a cost cap, and saved rules. Then score eligible models on affordability, speed, and task-specific quality. Balanced weights them equally. The other presets assign 70% to their priority and 15% each to the others. Positive cost and latency use `median / (median + value)` within the eligible pool. Measured inputs take precedence once enough samples exist. Missing quality uses a labeled 0.35 ranking prior. If no candidate passes the constraints, the trace explains the rejections.
3. **Learn from feedback.** Store ratings by workspace, model version, task, and difficulty. An edited rating replaces the prior one. A Beta posterior updates the quality estimate, with optional Thompson sampling among close, eligible candidates. Previews are deterministic, and the deployed profile has exploration disabled.
4. **Execute with a deadline.** Check quotas and reserve budget before each attempt. Retry transient failures with bounded exponential backoff and jitter when configured, then try eligible fallbacks within the remaining deadline. Circuit breakers suppress unhealthy providers and allow a recovery probe. A forced model must still pass the filters. Streaming can switch providers before the first output delta.

**Admission and reliability.** Redis applies atomic token buckets for each workspace and caller, with separate budgets for generation and dashboard traffic. Provider and model quotas apply across workspaces and replicas, including daily windows where configured. Per-process admission and shared provider leases bound concurrency. Throttled traffic receives a retry hint where applicable, and Redis-backed protections fail closed when their state is unavailable. PostgreSQL adds row-level security to workspace-scoped storage. [Routing and operations reference](docs/engineering.md#redis-rate-limits)

## Measured results

### RouterBench replay

**36,497 historical zero-shot cases**, replayed from the same dataset for all six arms. Costs are the dataset's recorded estimates for the selected model, in USD.

| Strategy | Pass rate | Estimated total cost |
| --- | ---: | ---: |
| Fixed GPT-4-1106-preview | 64.24% | $120.18 |
| Quality routing | 40.76% | $3.73 |
| Fixed Mistral 7B | 21.69% | $1.67 |
| Balanced routing | 21.64% | $1.66 |
| Cost routing | 21.64% | $1.66 |
| Speed routing | 21.64% | $1.66 |

Quality routing passed more cases than the Mistral baseline and fewer than the GPT-4 baseline. Balanced, Cost, and Speed converged on this configuration. Replay looked up stored outcomes and used catalog estimates to route. It had no measured latency, retries, or fallbacks and used older models outside today's live demo pool. [RouterBench report](docs/reports/routerbench.json)

### Mock load test

The before/after test sent simultaneous HTTP bursts to two local backend processes sharing SQLite and Redis, with a mock provider delayed by 100 ms. The table uses the raised-quota capacity scenario. Successful responses and successful-request p95 are medians over three bursts. Attempt peaks are maxima.

| Concurrent requests | HTTP 200 before → after | p95 before → after | Provider attempts in flight before → after |
| ---: | ---: | ---: | ---: |
| 10 | 10 → 10 | 136.5 → 139.0 ms | 10 → 10 |
| 50 | 50 → 36 | 284.2 → 297.5 ms | 47 → 32 |
| 100 | 100 → 62 | 432.2 → 486.5 ms | 88 → 32 |
| 500 | 500 → 72 | 1,707.7 → 751.9 ms | 479 → 32 |

The new limits shed excess requests with HTTP 503 in this scenario. The lower p95 at 500 applies only to the requests that completed. These short local bursts measure admission behavior with mock traffic. Production provider latency and sustainable throughput require separate tests. [Load test report and methodology](docs/reports/README.md)

## Run locally

Use **Python 3.11+** and **Node.js 22.12+**. Clone the repository and run the commands below. The default SQLite database and mock provider run without a provider key or Redis.

```bash
git clone https://github.com/samimshoaib01/Fulcrum.git
cd Fulcrum
```

```bash
# Terminal 1, from the repository root
cd backend
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
cp -n .env.example .env
python -m fulcrum.workspaces migrate
python -m fulcrum.workspaces create-user admin --claim-legacy
FULCRUM_SESSION_SECURE_COOKIE=false python -m uvicorn fulcrum.main:app --reload
```

```bash
# Terminal 2, from the repository root
cd frontend
npm ci
npm run dev
```

Open `http://localhost:5173` and use the administrator account you created. The backend health check is at `http://127.0.0.1:8000/health` and its local API reference is at `/docs`. For live providers, edit the ignored `backend/.env` with your keys and enabled catalog entries. Use Docker Compose for PostgreSQL, Redis, and observability, or follow the Railway instructions for the free-tier deployment. [Configuration and Compose](docs/engineering.md#run-with-docker-compose) · [Railway guide](deploy/RAILWAY.md)

## API, SDKs, and CLI

Under **API keys**, create a key with `generate` and `models:read` scopes. Copy the workspace base URL shown there, including `/v1`, as `FULCRUM_BASE_URL`. Set `FULCRUM_API_KEY` to the key in your terminal environment. Keep the key in server-side code or a secret store.

**OpenAI-compatible Chat Completions**

```bash
curl -fsS "${FULCRUM_BASE_URL%/}/chat/completions" \
  -H "Authorization: Bearer ${FULCRUM_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"fulcrum-auto","messages":[{"role":"user","content":"What is the capital of Japan?"}],"max_tokens":128}'
```

**Python SDK and CLI** · install with `python -m pip install ./sdk/python` from the repository root.

```python
from fulcrum_sdk import Fulcrum

with Fulcrum() as client:
    answer = client.generate("What is the capital of Japan?")
    print(answer["execution"]["result"]["text"])
```

```bash
fulcrum preview "Design a distributed cache" --preference quality --json
fulcrum generate "What is the capital of Japan?"
fulcrum diagnostics
```

**TypeScript SDK** · run `npm ci && npm pack` in `sdk/typescript/` and install the resulting tarball in your Node.js project.

```typescript
import { Fulcrum } from "@fulcrum-router/sdk";

const client = new Fulcrum({
  baseUrl: process.env.FULCRUM_BASE_URL!,
  apiKey: process.env.FULCRUM_API_KEY!,
});

const result = await client.generate("What is the capital of Japan?");
console.log(result.execution.result?.text);
```

[Native API](docs/engineering.md#workspace-api-keys) · [Streaming and compatibility](docs/engineering.md#openai-compatible-chat-api) · [Python SDK and CLI](sdk/python/README.md) · [TypeScript SDK](sdk/typescript/README.md)

## Stack and repository

| Area | Technologies and engineering choices |
| --- | --- |
| Backend | Python, FastAPI, Uvicorn, Pydantic Settings, HTTPX2 and AnyIO. Provider adapters expose one generation contract and normalize errors and usage. |
| Frontend | React, TypeScript, Vite, CSS, and server-sent events. Nginx serves the Compose frontend and proxies API traffic on the same origin. |
| State and security | SQLAlchemy, SQLite for local work, PostgreSQL with psycopg and row-level security for deployment, Redis with Lua for atomic admission and shared state. Role-based access, secure cookie sessions, and hash-stored scoped keys. |
| Model analysis | Rules first, optional all-MiniLM-L6-v2 embeddings with ONNX Runtime, NumPy and Hugging Face Tokenizers, and optional Ollama classification. |
| Providers | OpenAI, Anthropic, Gemini, Groq, OpenRouter, DeepSeek, Together AI, Ollama, and a mock adapter, with TOML catalog configuration. |
| Verification and operations | pytest, Python unittest, Vitest, Docker and Docker Compose, GitHub Actions, Railway, Prometheus metrics, and OpenTelemetry tracing with OTLP/HTTP and Jaeger. |

```text
backend/fulcrum/    Prompt analysis, model catalog, routing, providers, execution,
                    workspace auth, persistence, billing, evaluation, and experiments
backend/tests/      Backend and integration tests
backend/benchmarks/ Replay catalog and live system-design evaluation
frontend/           Dashboard and component tests
sdk/                Python SDK and CLI, TypeScript SDK
deploy/             Railway, Docker, PostgreSQL, and observability setup
docs/               Engineering guide, live captures, and evaluation reports
```

[Engineering guide](docs/engineering.md) · [Reports and limitations](docs/reports/README.md) · [Live system-design evaluation](backend/benchmarks/system-design-v1.md) · [GitHub Actions](https://github.com/samimshoaib01/Fulcrum/actions)

## Author, acknowledgements, and license

**Shoaib Samim** · [GitHub](https://github.com/samimshoaib01) · [Portfolio](https://samimshoaib01.github.io/portfolio/)

Fulcrum started with a question about when a prompt merits a stronger model. Thanks to Martian for RouterBench and to the maintainers of GSM8K, HumanEval, MMLU, and the MiniLM model used in the optional analyzer. [RouterBench](https://huggingface.co/datasets/withmartian/routerbench) · [GSM8K](https://github.com/openai/grade-school-math) · [HumanEval](https://github.com/openai/human-eval) · [MMLU](https://github.com/hendrycks/test) · [MiniLM](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2)

The repository currently has no project license file. Third-party dependencies, models, and datasets are subject to their respective terms.
