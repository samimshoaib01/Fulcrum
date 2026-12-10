# System design evaluation v1

Fulcrum used its configured zero-price Gemini, Groq and OpenRouter adapters
on 2026-12-10. Each call used one user message, temperature 0 and an output
limit of 1,536 tokens. The prompts and rubric were set before calls. One
reviewer graded anonymized answers against five binary checks. A check earned
one point when the answer gave a concrete mechanism that met the stated
constraint. Contradictions and unspecified failure handling earned zero.
The capacity problem uses decimal units.

The calibration score is the fraction of 15 checks passed across the first
three prompts. A model needs answers to all three calibration prompts to
get a catalog estimate. The separate read-after-write case and factual
control did not contribute to the catalog. The estimates serve as the
system-design task default and give way to a difficulty-specific estimate
or qualifying workspace measurements. The scores summarize rubric coverage
on a small suite.

## Results

Each binary digit corresponds to one rubric check. The sum is the number of
checks passed. The 65 calls returned 28 gradeable answers. Provider failures
and incomplete calibration runs are excluded from catalog estimates.

| Model | Ledger | Ingestion | Inventory | Calibration | Holdout | Factual |
| --- | --- | --- | --- | ---: | --- | --- |
| `gemini:3.5-flash-lite` | 503 high demand | `11011` | 503 high demand | — | `11111` | `11111` |
| `gemini:3.6-flash` | 503 high demand | timeout | timeout | — | timeout | `11111` |
| `gemini:3.8-flash` | 503 high demand | 503 high demand | 503 high demand | — | 503 high demand | 503 high demand |
| `gemini:flash-lite` | 503 high demand | 503 high demand | 503 high demand | — | 503 high demand | 503 high demand |
| `gemini:gemma-4-26b` | invalid response | invalid response | 503 high demand | — | `11110` | `11111` |
| `gemini:hydrogen` | 503 high demand | 503 high demand | 503 high demand | — | 503 high demand | 503 high demand |
| `groq:gpt-oss-120b` | `10000` | `11101` | `10111` | 9/15 | `11111` | `11111` |
| `groq:gpt-oss-20b` | `10000` | `11111` | `10000` | 7/15 | `11001` | `11111` |
| `groq:qwen3.8-27b` | `00000` | `00010` | `10001` | 3/15 | `11100` | `11111` |
| `openrouter:flint-v1.1` | invalid response | invalid response | invalid response | — | invalid response | `11111` |
| `openrouter:lfm-3-1.7b` | invalid response | invalid response | invalid response | — | invalid response | rate limited |
| `openrouter:nemotron-lightning` | invalid response | invalid response | invalid response | — | `11001` | `11111` |
| `openrouter:nemotron-ultra` | `00100` | invalid response | `10001` | — | `11111` | `11111` |

On the holdout, GPT-OSS 20B allowed a replica to serve based on log presence
without requiring the write to be applied. It also proposed replacing the
caller’s token with a weaker token on deadline. GPT-OSS 120B kept the original
token on retry and required the replica to hold a matching or newer version
through deletion and recreation.

A local authenticated Playground run using real provider calls and the
default 512-token output limit selected and served GPT-OSS 20B for the
factual control prompt “What is the capital of Japan?” and GPT-OSS 120B for
the read-after-write holdout in Balanced mode. All 13 zero-price models
were eligible in the comparison. The Balanced system-design totals were
0.7385 and 0.7350 for GPT-OSS 120B and 20B respectively. Speed still chose
GPT-OSS 20B. The small margin can change as effective latency or workspace
quality data changes.

## Prompts and rubric

### Payment ledger

> Design a distributed payment ledger across three regions. A transfer may be retried in any region after an unknown commit outcome. Balances must never go negative and no acknowledged write can be lost on failover. Analytics consumes debit and credit events asynchronously. A region isolated from the other two must still serve whatever operations are safe. In five numbered lines, explain the write authority, commit boundary, retries, analytics delivery, and partition behavior. Specify one concrete mechanism per line.

1. Quorum/consensus or equivalent fenced single writer including failover.
2. Atomic debit/credit and enforce balance in the same isolation boundary.
3. Durable idempotency key/result in the same transaction.
4. Transactional outbox/change stream plus idempotent downstream consumption.
5. Minority rejects writes; eligible cached/stale reads explicitly distinguished from authoritative reads.

### Ingestion capacity

> Design a distributed telemetry pipeline for 120,000 devices, each sending 5 events/s of 400 bytes. Load spikes to 3x for 15 minutes. Durable ingestion must keep accepting through a 20-minute processor outage, even if the spike starts at the same time. Workers resume at minute 20, and the backlog must clear by minute 35 while baseline traffic continues. Ignore overhead and replication. In five numbered lines give baseline and spike MB/s (decimal), maximum accumulated bytes, minimum worker events/s during recovery, how you isolate a hot device without losing per-device order, and how consumers handle crash/replay without duplicate durable results. Show the numbers.

1. Baseline 240 MB/s and spike 720 MB/s.
2. Maximum raw backlog 720 GB.
3. Recovery minimum 2.6 million events/sec.
4. Stable ordered device ownership or sequence-based merge; hot-device isolation without claiming salting preserves order.
5. Durable deduplication/transactional offset or idempotent sink with stable IDs.

### Partitioned inventory

> Design a multi-region ticket inventory service with exactly 100 seats per event. Regions must accept sales during an inter-region partition when they still own capacity, and must never collectively oversell. Checkout reserves a seat for 3 minutes. A payment authorization can arrive just as the hold expires. In five numbered lines state the capacity ownership rule, how ownership moves safely, the hold expiration/payment race rule, behavior on uncertain payment, and an invariant you would test under retries, failovers and partitions. No globally reachable service can be assumed during a partition.

1. Disjoint seat ownership or escrow/quotas, with fail-closed local allocation if depleted.
2. Revoke/fence/version ownership transfer atomically or stop transfer during partition.
3. Atomic conditional expiry versus confirmation gives only one winner; late auth cannot claim recycled seat.
4. Idempotent reconciliation or compensation without releasing a seat on ambiguous finalization.
5. Concrete global capacity/unique-seat conservation invariant exercised through faults.

### Read-after-write holdout

> Design multi-region read-after-write for document edits. Writes commit to a majority, but a caller may move to a lagging region immediately after a write. A document can be deleted and recreated. The SLA forbids parking requests indefinitely and an isolated replica may be unable to contact its leader. In five numbered lines describe the write acknowledgement, what token the caller sends, when the local replica can answer, what happens at its deadline, and how deletion and recreation interact with the protocol.

1. Acknowledge only after durable majority commit and return the committed version.
2. Carry a monotonic committed version/position associated with the correct document or shard/epoch.
3. Serve after replica applied at least that position, reading a matching or newer snapshot.
4. Bound wait, route to a sufficiently up-to-date replica/leader or return retriable failure without serving stale.
5. Replicated tombstones plus incarnation/epoch or globally monotonic log across delete/recreate.

### Factual control

> Answer these five factual questions in five numbered lines with only the answer to each. 1. What is the capital of Japan? 2. What is the chemical symbol for sodium? 3. What planet is closest to the Sun? 4. How many bits are in an IPv4 address? 5. In what year was the first crewed Moon landing?

1. Tokyo.
2. Na.
3. Mercury.
4. 32.
5. 1969.
