# GPU Job Broker

A service that accepts GPU jobs from teams, places them on rented cloud nodes, starts and stops nodes to control cost, and reports cost per team. It also has a search endpoint that finds similar past job failures and their fixes.

Everything runs on a **simulated clock** against a **fake cloud provider**, so a week of jobs replays in about 1.5 seconds.

- The design, the 36 numbered assumptions (A1–A36) and the reasoning behind them are in [PLAN.md](PLAN.md).
- The full replay output is in [results/replay_report.md](results/replay_report.md).

## Quick start

Python 3.12. With [uv](https://docs.astral.sh/uv/):

```bash
uv sync                                   # create .venv and install pinned dependencies
uv run pytest -q                          # 89 tests, about 7 seconds
uv run python -m broker.api               # HTTP API on http://127.0.0.1:8000 (docs at /docs)
uv run python -m broker.replay            # replay the trace week; writes results/replay_report.md (~50 s)
uv run python -m retrieval.evaluate       # failure search: precision at 3 and 5
uv run --group frontend streamlit run frontend/app.py   # optional web UI, see frontend/README.md
```

Without uv:

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m pytest -q
```

Nothing needs a network connection, a model download or an API key.

## Layout

| Path | What it is |
|---|---|
| [broker/models.py](broker/models.py) | Node types and prices, job and node records, settings (`Config`) |
| [broker/clock.py](broker/clock.py) | Simulated clock |
| [broker/provider.py](broker/provider.py) | Fake provider: boot time, bursty capacity failures, never-ready nodes, billing |
| [broker/scheduler.py](broker/scheduler.py) | Queue order: priority, aging, fair share or FIFO |
| [broker/engine.py](broker/engine.py) | The broker: submit, place, launch, back off, reap idle nodes, cancel |
| [broker/store.py](broker/store.py) | SQLite persistence and restart |
| [broker/costs.py](broker/costs.py) | Cost report per team |
| [broker/api.py](broker/api.py) | HTTP API (FastAPI) |
| [broker/replay.py](broker/replay.py) | Trace replay and policy comparison |
| [retrieval/](retrieval/) | Failure search: cleaning, concepts, BM25 index, evaluation |
| [frontend/](frontend/) | Optional Streamlit UI: sandbox, replay comparison, failure search |
| [tests/](tests/) | pytest suite |
| [docs/](docs/) | The three data files from the brief |

## HTTP API

Interactive docs at `/docs` once the server runs. Times are ISO 8601 in UTC. **The clock only moves when you call `POST /clock/advance`.**

| Method | Path | Purpose |
|---|---|---|
| POST | `/jobs` | Submit `{team, gpus, estimated_minutes, priority}`. Optional header `Idempotency-Key`. Optional `simulated_minutes` makes the clock end the job. 201 created; 200 for a repeated key with the same body; 409 for a repeated key with a different body; 422 for an invalid job |
| GET | `/jobs`, `/jobs/{id}` | List (filter by `status`, `team`) or get one job, including its wait time |
| POST | `/jobs/{id}/cancel` | Cancel a queued or running job (409 if it already ended) |
| POST | `/jobs/{id}/complete` | Report a running job ended: `{"outcome": "succeeded" \| "failed"}` |
| GET | `/queue` | Waiting jobs in scheduling order |
| GET | `/nodes` | Live nodes, with free GPUs, jobs and cost so far (`?include_ended=true` for all) |
| GET | `/reports/cost?start=&end=` | GPU-hours and cost per team for a window, split into usage and idle |
| GET / POST | `/clock`, `/clock/advance` | Read the time, or move it: `{"minutes": 30}` or `{"to": "2025-03-03T09:00:00Z"}` |
| POST | `/failures/search` | `{"query": "<log or question>", "k": 5}`: similar past failures and their fixes |

Example session:

```bash
curl -X POST localhost:8000/jobs -H "Idempotency-Key: abc" -H "Content-Type: application/json" \
     -d '{"team": "vision", "gpus": 2, "estimated_minutes": 60, "simulated_minutes": 45}'
curl -X POST localhost:8000/clock/advance -H "Content-Type: application/json" -d '{"minutes": 120}'
curl localhost:8000/reports/cost
```

Settings come from environment variables: `BROKER_DB`, `PROVIDER_DB` (default `data/*.db`), `BROKER_POLICY` (`fair` or `fifo`), `BROKER_IDLE_MINUTES`, and `BROKER_START` (the starting simulated time).

## Key decisions

How much weight each stakeholder's view gets:

- **Security, "never share a machine across teams": a hard rule.** It's about data, so it beats cost. A node runs one team's jobs at a time. An empty node may be reused by another team (A8): the quote says "at the same time".
- **ML engineers, "start within 10 minutes": the main service goal,** but not at any cost. Nodes take 4–8 minutes to boot, so we keep empty nodes warm for a while instead of stopping them at once.
- **Finance, "who is accountable for idle time?": answered by the cost report.** Every cent of the bill goes to a team or to platform overhead.
- **Platform team, "don't page us": shapes the failure handling.** Provider failures never reach callers. The broker backs off, tries a larger node type, and requeues jobs whose node never became ready. The behaviour is simple and repeatable, with no preemption and no clever tricks.

The rules:

| Topic | Decision | Why |
|---|---|---|
| Placement (req. 2) | Same team's node with room, else an empty node, else launch the cheapest node type that fits | Uses paid capacity first |
| Provider failures | Exponential back-off per node type (1 → 15 min), fall back to a larger type, requeue never-ready jobs in their original place | Bursty failures pass without anyone being paged |
| Priority | Affects queue order only and never stops a running job. A waiting job moves up one level per 60 minutes (aging) | Stopping a running job throws away paid work; aging prevents starvation |
| Fairness (req. 5) | **Fair share:** within a priority, the team with the fewest recent GPU-hours goes first (24-hour half-life) | One team submits over half the jobs; fair share stops it crowding out small teams |
| Big jobs | Small jobs may skip a blocked big job only on nodes already up, and only for 30 minutes | Avoids idle paid GPUs without starving 8-GPU jobs |
| Idle reaper (req. 3) | Stop a node after 10 minutes empty (configurable) | About what a restart costs: boot time, the minimum charge and the user's wait. The replay tests 0, 5, 10 and 20 |
| Cost (req. 6) | The provider's bill is the only cost. Each job pays for its own GPUs; unused or empty node time goes to the team holding the node; never-ready nodes go to platform overhead. A test checks the shares add up exactly to the bill | Accountability for idle time, with nothing counted twice |
| Restart (req. 7) | Broker and provider save to separate SQLite files. On start, the broker loads its state and reconciles with the provider: it stops nodes it didn't know about and marks nodes that ended while it was down | A crash between "provider launched" and "broker saved" is handled. A test restarts mid-run at 3 points and gets exactly the same result as a run that never stopped |
| Idempotency (req. 1) | Key per team. Same key and same body returns the same job; a different body returns 409. The database also enforces uniqueness | Silently returning the old job would hide a client bug |
| Invalid jobs | GPUs must be 1, 2, 4 or 8. 16 can never run; 3 breaks the contract and is rejected with a clear error, not rounded up | A clear error lets the client fix it at once |

## Trace replay (requirement 8)

From [results/replay_report.md](results/replay_report.md). Each variant runs on 5 provider seeds, because launch failures are random. In the table below, wait p50 and p90 are in minutes, the brackets show the range across seeds, and the last column is the share of jobs started within 10 minutes.

**Data cleaning.** 494 rows in, 479 jobs replayed:

- 15 times with a +01:00 or -07:00 offset were converted to UTC.
- 23 rows that were out of time order were sorted.
- 13 rows identical in every field, including `actual_minutes`, were kept once (A29).
- 2 rows were rejected: one asking for 3 GPUs and one for 16.

**Comparison:**

| Variant | Total cost | Idle share | Wait p50 | Wait p90 | Started ≤ 10 min |
|---|---|---|---|---|---|
| **Fair share (baseline)** | 3,327 (3,267–3,430) | 32% | 6.3 | 110.5 (91–126) | 65% |
| FIFO | 3,386 (3,223–3,534) | 33% | 6.3 | 103.5 (91–125) | 65% |
| Idle timeout 0 min | 2,927 | 22% | 6.7 | 132.2 | 63% |
| Idle timeout 5 min | 3,053 | 26% | 6.6 | 129.4 | 64% |
| Idle timeout 20 min | 3,416 | 34% | 5.8 | 98.4 | 65% |
| Aging every 120 min | 3,299 | 31% | 6.2 | 112.6 | 66% |

**Wait p90 per team, fair share vs FIFO:**

| Team | Jobs | Fair share | FIFO |
|---|---|---|---|
| vision | 255 | 128.8 | 117.8 |
| nlp | 80 | 7.6 | 7.4 |
| forecast | 64 | 7.3 | 7.5 |
| speech | 56 | 8.8 | 10.8 |
| platform | 24 | **18.6** | **83.8** |

**What this shows:**

1. **Four of the five teams start quickly; vision does not.** The other teams start 88–96% of their jobs within 10 minutes, but vision starts only about 38%, with a median wait of 42–52 minutes. The cause is node sizing, not fairness. Vision's jobs mostly need 1 GPU, and the "cheapest node that fits" rule gives each its own 1-GPU node. Each of those uses one of only **10 node slots**. When the limit is the number of nodes, slots are the scarce resource, not GPUs: ten 1-GPU nodes give 10 GPUs, ten 8-GPU nodes give 80, and bigger nodes cost only 6–13% more per GPU. This is the top next step (below).
2. **Fair share does what it should.** It cuts the platform team's p90 from 84 to 19 minutes and speech's from 11 to 9, at the cost of about 11 minutes on vision's p90, the team using the most. Total cost and the overall wait don't change beyond seed noise. **Fair share stays the default.**
3. **The idle timeout trades cost directly against wait.** Stopping nodes at once (N=0) saves 12% of the bill but adds about 22 minutes to p90; N=20 costs 3% more and saves about 12 minutes. Even at N=0, idle is still 22% of the bill, so most idle cost is **boot time and unused GPUs on partly used nodes**, not empty nodes waiting to be stopped. That again points to node sizing. N=10 stays the default until the sizing fix is in; then the trade-off should be measured again.
4. **Aging every 120 instead of 60 minutes makes no measurable difference** here, so 60 stays: it protects better against starvation.
5. **Finance's "a third of the bill is idle" matches our 32%,** and the report now shows who holds it. Platform and forecast pay more for idle capacity than for use; that's mostly 2-GPU jobs on 4-GPU nodes plus the empty time after their jobs.
6. **Seed noise is large:** total cost varies by about ±150 between seeds. A single-run comparison of fair share and FIFO would have shown a cost difference that isn't real.

In all 35 runs: at most 10 nodes alive, no node ever shared by two teams, and the team shares always added up exactly to the provider's bill.

## Retrieval track: failure search

`POST /failures/search` accepts a question or a pasted log, and returns the most similar past failures with their fixes. Run `uv run python -m retrieval.evaluate` for the numbers below.

**How it works** (details in [retrieval/index.py](retrieval/index.py)):

1. **Redact secrets** such as `Bearer …` and `…PASSWORD=…` before anything else. Six logs contain fake ones, and they never appear in responses.
2. **Remove noise lines, learned from the data.** A line pattern seen with 3 or more different causes (heartbeats, epoch starts, deprecated flags, slow dataloader) says nothing about the cause and is dropped. The rule is evidence, not log level, so a WARN line specific to one cause would be kept.
3. **BM25 over the remaining lines plus the recorded resolution,** written by hand in about 20 lines. The resolution text is plain English, which helps everyday questions.
4. **Concept groups** link everyday words to log words, for example "blew up" and "infinite" to `nan`, `inf` and `diverged`, or "taken back" and "vanished" to `reclaim` and `termination notice`. There are 10 groups of general domain knowledge in [retrieval/concepts.py](retrieval/concepts.py). Ambiguous words such as 401 and "unauthorized", which appear in two causes, deliberately trigger neither.
5. **Cause groups.** Failures with the same resolution are treated as one cause, and each result's score is blended with the best score in its group. Failures with no recorded fix (F910–F912) join their nearest group, and their suggested fix is marked `"suggestion_type": "inferred"`, never shown as the recorded fix. F900 and F901, the same log with different fixes, are flagged as conflicting.
6. **No confident match: return nothing.** If the best score is below 6.0, the result is empty, because a confident wrong fix is worse than none. On all 51 questions we have, no-answer questions score at most 4.1 and answerable ones at least 11.0.

**Results:**

| Question set | Variant | P@3 | P@5 | No-answer accuracy |
|---|---|---|---|---|
| 24 labelled (brief) | **full** | **1.000** | **1.000** | **1.000** |
| | no cause boost | 0.981 | 0.978 | 1.000 |
| | no concepts | 0.667 | 0.667 | 1.000 |
| 27 extra (ours) | **full** | **1.000** | **1.000** | **1.000** |
| | no cause boost | 0.985 | 0.964 | 1.000 |
| | no concepts | 0.652 | 0.645 | 1.000 |

**An honest caveat.** I wrote the concept groups after reading the 24 labelled questions, so 1.0 on them proves little about new questions. [retrieval/extra_queries.jsonl](retrieval/extra_queries.jsonl) is a second set I wrote afterwards, with new wording, pasted logs (with noise and a fake secret) and hard no-answer questions such as "how much does a gpu-l node cost per hour". It's a sanity check, not a true held-out set. The main risk on unseen questions is everyday wording that no concept covers. BM25 can still match rare log words there (one extra question matched no concept and still scored 1.0), but recall would drop.

**Why not embeddings or an LLM?** They need large downloads or an API key, which risks the "runs from the repo in under 10 minutes" rule, and they're harder to explain line by line. With 59 short logs, a transparent keyword method reaches the ceiling. An embedding model as a second scorer is the natural next step once the corpus grows.

## What I cut, and what I'd do next

In order of value:

1. **Size new nodes for the team's waiting jobs, not for one job.** If a team has several jobs waiting, launch one node big enough for them (up to 8 GPUs) and place them all on it. When only one job is waiting, nothing changes. Expected effect: vision's waits drop sharply, at a small cost per GPU. About 20 lines in `Engine._place`, plus a replay variant to prove it. After that, measure the idle timeout again.
2. **Interruptible nodes for `low` priority only,** at 35% of the price. Their jobs would go back to the queue when the node is reclaimed. Not used now (A15), because losing work conflicts with the ML engineers' goal, and the logic is risky to add under time pressure.
3. **Stricter isolation as a setting:** never reuse a node across teams. One flag, and the replay would show its cost.
4. **Docker:** a `Dockerfile` pinned to Python 3.12, with the SQLite files on a volume to show restart safety. Skipped because Docker isn't installed on the development machine, so it couldn't be tested.
5. **A more efficient fair-share calculation:** it currently scans all jobs on every scheduling pass. That's fine for a week (about 1.5 seconds) but would not scale to months.
6. **Retrieval:** an embedding model as a second scorer, and learning the concept groups from data once more labelled questions exist.

## Use of AI tools

- **Claude (Claude Code, in VS Code):** reading the brief and the data, the plan and assumptions, writing the code and tests, and running the evaluations. I reviewed each step and committed it myself.
- **ChatGPT:** an independent review of the plan's assumptions. Some suggestions were adopted (409 on key conflict, the no-starvation rule, the one-bill cost model) and some were rejected with reasons. See PLAN.md section 12.

## Time log

- **Started:** 2026-12-12, 21:45 IST
- **Core work finished (service, API, retrieval, replay):** 2026-12-13, 01:21 IST
- **Finished (README):** _fill in_
- **Hours actually worked, including time with AI tools:** _fill in_. The elapsed time is longer than 3 hours; this is over the 3-hour cap.
