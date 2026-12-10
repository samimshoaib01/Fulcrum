# Run Fulcrum on Railway for seven days

The deployment uses one non-root application container for both the dashboard and API. It connects to your existing PostgreSQL and Redis services on Railway's private network. The image uses one Uvicorn worker and omits the local analyzers that require additional model downloads, OpenTelemetry export, and standalone observability services.

## 1. Check the trial budget and existing services

In Railway, open the existing project and select the environment that contains PostgreSQL and Redis. Keep the three services in that environment and use the same region if Railway offers a choice. Confirm that the trial has at least seven days remaining and can make outbound HTTPS requests to Gemini, Groq, and OpenRouter. A Limited Trial can restrict network access.

Check the current credit balance and project usage before deploying. On a dedicated workspace with the full $5 remaining, an example compute alert is $3.50 and a hard limit is $4.50 if your plan exposes the control. The hard limit affects **all** workloads in that workspace. Use the measured usage from the first 24 hours to decide whether you can afford the remaining six. Railway bills actual CPU, memory, storage, and egress. There is no seven-day cost guarantee.

Keep public TCP proxies disabled for Postgres and Redis. If an existing proxy is used by another client, migrate that client to private networking or an SSH tunnel before removing it. Confirm Redis requires authentication, has a persistent volume and AOF or equivalent durable persistence, and uses `noeviction` so it retains active quota keys. Keep all replicas and workspaces on the same Redis database and namespace.

[Railway trial terms](https://docs.railway.com/pricing/free-plan) · [Metered pricing](https://docs.railway.com/pricing/plans#resource-usage-pricing) · [Usage limits](https://docs.railway.com/pricing/cost-control)

## 2. Create the dedicated database and dashboard owner

On your Mac, install the Railway CLI if needed, sign in, and link this checkout to the existing project and environment. Replace `Postgres` if your service uses a different name.

```bash
brew install railway
railway login
railway link
railway connect Postgres --ssh --tunnel-only --port 15432
```

Keep the tunnel open. Railway prints connection details in your terminal. Keep that output private. In a second terminal from the Fulcrum repository, run the bootstrap. Change `--pg-db` and `--pg-user` if the existing database service uses different values. The current local checkout already has a Python environment. In a new checkout, create one and install with `backend/.venv/bin/python -m pip install -e './backend[postgres]'`.

```bash
backend/.venv/bin/python deploy/railway-bootstrap.py --port 15432 --pg-db railway --pg-user postgres
```

Enter the current PostgreSQL administrator password, a new random runtime password of at least 20 characters, and a separate dashboard password of at least 16 characters. The bootstrap creates the `fulcrum` database in your existing Postgres service, migrates it, creates the dashboard owner, and disables login for the migration role after use. Save the runtime and dashboard passwords in your password manager. Close the tunnel after the bootstrap succeeds. Keep `psql` on your PATH.

## 3. Deploy the application service

In the linked Railway project choose **New → Empty Service**, name it `Fulcrum`, and add the service's variables before attaching its GitHub source. Use the exact PostgreSQL and Redis service names from your project in the references. Paste credentials directly into Railway and seal the runtime password and provider keys when available.

| Variable | Value |
| --- | --- |
| `RAILWAY_DOCKERFILE_PATH` | `Dockerfile.railway` |
| `FULCRUM_DATABASE_URL` | `postgresql+psycopg://fulcrum@${{Postgres.PGHOST}}:${{Postgres.PGPORT}}/fulcrum?sslmode=require` |
| `FULCRUM_DATABASE_PASSWORD` | Runtime password chosen in step 2 |
| `FULCRUM_REDIS_URL` | `${{Redis.REDIS_URL}}` using the private URL |
| `FULCRUM_GEMINI_API_KEY` | Key for the free-tier AI Studio project |
| `FULCRUM_GROQ_API_KEY` | Key for the Groq Free Plan organization |
| `FULCRUM_OPENROUTER_API_KEY` | Key for the free OpenRouter account |

Connect the existing `samimshoaib01/Fulcrum` repository on `main`. Use the repository root. In **Settings → Deploy**, set the health check path to `/health` with a 120-second timeout. Keep the image’s default start command. Select **On Failure** with three retries if the setting is available, then submit the staged changes. The build log should show that Railway selected `Dockerfile.railway`. A green deployment means PostgreSQL and Redis both responded. Keep one replica. If **Replica Limits** is available, start with 0.25 vCPU and 256 MB RAM for **Fulcrum**. Raise memory only if Railway reports a memory limit failure. Leave the existing database service sizing in place unless its metrics show safe room to reduce it.

Generate the Railway public domain for **Fulcrum only**. Visit the HTTPS URL, sign in as `admin`, and make one small request in **Playground**. In **Requests**, verify the result and any fallback attempts. Check the service metrics and workspace trial balance after the first day. Close the dashboard tab when unattended so the live overview feed stops polling.

[Railway SSH database tunnel](https://docs.railway.com/cli/connect) · [Service variables](https://docs.railway.com/variables) · [Public and private domains](https://docs.railway.com/networking/domains/working-with-domains)

## Free-tier quotas in the image

| Scope | Requests/min | Tokens/min | Requests/day |
| --- | ---: | ---: | ---: |
| Gemini 4 Hydrogen | 5 | 250,000 | 20 |
| Gemini 3.8 Flash | 5 | 250,000 | 20 |
| Gemini 3.6 Flash | 5 | 250,000 | 20 |
| Gemini 3.5 Flash-Lite | 15 | 250,000 | 500 |
| Gemini 3.1 Flash-Lite | 15 | 250,000 | 500 |
| Gemma 4 26B | 30 | 16,000 | 14,400 |
| GPT-OSS 20B, GPT-OSS 120B, Qwen 3.8 27B on Groq, each | 30 | 8,000 | 1,000 |
| All OpenRouter free variants together | 20 | Provider-specific | 50 |

Redis checks rolling 60-second and rolling 24-hour request caps before dispatch and counts failed upstream calls, retries, and fallbacks. Local token admission reserves estimated input plus maximum output and reconciles reported usage. It refills conservatively so the configured burst and one minute of refill fit within the TPM limit. Smaller token bursts restrict maximum input plus requested output. The three Groq models, for example, use a 2,000-token reservation cap. Each provider also keeps its own upstream counters, so other apps sharing these keys may use part of your allowance. All paid model entries are disabled in this profile. OpenRouter requests require a named `:free` model and a zero-price cap.

[Gemini account limits](https://aistudio.google.com/docs/rate-limits) · [Groq free-plan limits](https://console.groq.com/docs/rate-limits) · [OpenRouter free limits](https://openrouter.ai/collections/free-models)

## 4. Stop on day seven

Export any benchmark or request data you want from the dashboard. Use the PostgreSQL SSH tunnel and `pg_dump` to back up the dedicated `fulcrum` database if needed. Then remove the active **Fulcrum** deployment from its Deployments tab or run `railway down --service Fulcrum` in the linked project. Stop PostgreSQL and Redis separately only if they are dedicated to this trial run and you have backed up what you need. Running databases and retained volumes can continue to consume credits.

[Remove a Railway deployment](https://docs.railway.com/deployments/deployment-actions) · [Railway CLI down](https://docs.railway.com/cli/down)

## Public live demo

The Railway image enables **Try live demo** on the login page. Each evaluator
owns a separate workspace for two hours, with a sample member for testing
role changes. The workspace starts empty. Existing workspaces and their
request history, benchmarks, and experiments stay private. Signing out
ends the demo and invalidates its workspace API keys. Later demo starts
remove expired workspaces after a grace period.

Demo admission uses Redis across replicas. It allows up to 60 starts, 120
generations, and 20 benchmark uploads per rolling 24 hours, with tighter
short-term bursts. Benchmark uploads are limited to 512 KiB. Normal
workspace and provider limits apply to all demo calls. To stop new demos,
set `FULCRUM_DEMO_ENABLED=false` in the Railway service variables.

Upgrade existing deployments to database revision 4 with the privileged
Fulcrum migration role before starting this image. The migration adds only
the demo workspace lease table and its index. Keep the application's runtime
role restricted.
