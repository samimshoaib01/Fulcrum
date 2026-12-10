# Evaluation reports

[Submission README](../../README.md) · [Engineering guide](../engineering.md#benchmark-the-router)

## RouterBench replay

[Download or import the dashboard report](routerbench.json) in **Benchmarks**. It includes all six strategy summaries and per-group aggregates from 36,497 historical cases. The replay used seed 42, the eligible-median ratio normalization, and the [historical catalog](../../backend/benchmarks/routerbench.toml), with no calibration database. The case fingerprint is `97851a8dd847a5f723f080ce06f594c2dfd71473064f5bb0310acd356d517091`. The three candidate models were Mistral 7B, Mixtral 8×7B, and GPT-4-1106-preview. The selected model's recorded score and estimated cost supply the result for each arm. The report excludes raw prompts and responses.

Quality routing achieved 40.76% at $3.73, between the fixed Mistral and GPT-4 baselines on both axes. The other three routing modes converged on this dataset and catalog. Replay lacks measured latency and provider failures, and the historical estimates cannot establish present-day production costs or quality. [RouterBench dataset](https://huggingface.co/datasets/withmartian/routerbench)

## Mock HTTP load test

[Read the before/after measurements](mock-load-comparison.json) for 10, 50, 100, and 500 simultaneous clients across one and two backend processes. The report contains timings and status counts for each burst, concurrency peaks, and comparisons. It compares `73142c8` with `3989a7b`.

Tests ran on local macOS arm64 with SQLite, Redis 8.12.2, and a 100 ms mock provider delay. Each client made one native authenticated generation request. Two-process scenarios shared the same database and Redis. Each burst used a fresh workspace and key, except that the workspace-cap scenario used five keys in one workspace. Each scenario discarded one warm-up. Raised-quota capacity rows used three measured bursts. Default quota rows used two. The new configuration capped admission at 64 generation requests per process and 32 shared concurrent attempts per provider.

HTTP 200 denotes a served answer. HTTP 429 indicates rate limiting, and HTTP 503 includes overload rejection. Lower successful-response latency under overload can reflect fewer admitted requests. These results describe short local bursts with mocked upstreams. They provide no production capacity or latency guarantee.

## Other verification

- [Live system-design evaluation](../../backend/benchmarks/system-design-v1.md) documents the cold-start quality estimates, its holdout, and incomplete model coverage.
- [GitHub Actions](https://github.com/samimshoaib01/Fulcrum/actions) records application, SDK, PostgreSQL and Redis, streaming, Compose, and Railway image checks.
