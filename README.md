# Fulcrum

Fulcrum is an LLM routing project with a Python and FastAPI backend and a React and TypeScript frontend. The project includes configuration, a SQLAlchemy database connection, and a health check.

## Folder structure

| Path | Role |
| --- | --- |
| `backend/fulcrum/main.py` | FastAPI entry point and health endpoint |
| `backend/fulcrum/config.py` | Settings loaded from the environment or `backend/.env` |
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

## Database configuration

The default URL is `sqlite:///./fulcrum.db`. SQLite creates the file in `backend/` when the health endpoint first connects, provided you start the server there. To change the URL, copy `backend/.env.example` to `backend/.env` and edit `FULCRUM_DATABASE_URL`, or set it in your shell. Shell settings take precedence.

To use PostgreSQL later, provision a database, install the optional driver with `python -m pip install -e '.[dev,postgres]'` from `backend/`, and set the URL to the form `postgresql+psycopg://user:password@host:5432/dbname`. The current SQLAlchemy setup only checks the connection. ORM models and migrations can be added once there is data to store. [SQLAlchemy connection URL documentation](https://docs.sqlalchemy.org/en/20/core/engines.html#database-urls)
