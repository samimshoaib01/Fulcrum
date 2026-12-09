# Fulcrum

Fulcrum is an LLM routing project with a Python and FastAPI backend and a React and TypeScript frontend. The project includes configuration, a SQLAlchemy database connection, a health check, and prompt analysis.

## Folder structure

| Path | Role |
| --- | --- |
| `backend/fulcrum/main.py` | FastAPI entry point and health endpoint |
| `backend/fulcrum/config.py` | Settings loaded from the environment or `backend/.env` |
| `backend/fulcrum/prompt_analysis/` | Heuristic prompt analysis with an optional MiniLM fallback |
| `backend/fulcrum/providers/` | Adapters for model provider APIs |
| `backend/fulcrum/execution/` | Model calls, deadlines, and fallback |
| `backend/fulcrum/storage/` | SQLAlchemy connection setup |
| `backend/fulcrum/evaluation/` | Benchmarking and policy comparison |
| `backend/tests/` | Backend tests using pytest |
| `frontend/` | React app, Vite configuration, and Vitest tests |

## Run locally

Use Python 3.11 or newer and Node.js 20.19+ on Node 20, or 22.12+ on a newer release. Run the two sets of commands in separate terminals, starting each in the Fulcrum project folder. [Vite's Node.js requirements](https://vite.dev/guide/#scaffolding-your-first-vite-project)

**Terminal 1 · backend**

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m uvicorn fulcrum.main:app --reload
```

Check [API health](http://127.0.0.1:8000/health) or open the [interactive API docs](http://127.0.0.1:8000/docs). A successful health check returns `{"status":"ok","database":"ok"}`. A database connection failure returns HTTP 503.

**Terminal 2 · frontend**

```bash
cd frontend
npm ci
npm run dev
```

Open the URL Vite prints, usually [localhost:5173](http://localhost:5173). The development proxy forwards the frontend's `/health` request to FastAPI on port 8000. To serve the production build later, configure the frontend host to forward `/health` to the backend on the same origin.

## Run checks

From `backend/` with the virtual environment active, run `python -m pytest`. From `frontend/` after installing dependencies, run `npm test` and `npm run build`.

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

## Database configuration

The default URL is `sqlite:///./fulcrum.db`. SQLite creates the file in `backend/` when the health endpoint first connects, provided you start the server there. To change the URL, copy `backend/.env.example` to `backend/.env` and edit `FULCRUM_DATABASE_URL`, or set it in your shell. Shell settings take precedence.

To use PostgreSQL later, provision a database, install the optional driver with `python -m pip install -e '.[dev,postgres]'` from `backend/`, and set the URL to the form `postgresql+psycopg://user:password@host:5432/dbname`. The current SQLAlchemy setup only checks the connection. ORM models and migrations can be added once there is data to store. [SQLAlchemy connection URL documentation](https://docs.sqlalchemy.org/en/20/core/engines.html#database-urls)
