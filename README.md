# GPU Job Broker

A service that accepts GPU jobs from teams, places them on rented cloud nodes, starts and stops nodes to control cost, and reports cost per team. It also has a search endpoint that finds similar past job failures and their fixes.

Everything runs on a **simulated clock** against a **fake cloud provider**, so a week of jobs replays in about 1.5 seconds, and nothing needs a network connection, a model download or an API key.

- **This README** covers the problem, the process followed, the approach, every assumption, and the results.
- [PLAN.md](PLAN.md) is the design written before coding, kept up to date where the build changed it.
- [results/replay_report.md](results/replay_report.md) is the full trace-replay output.

## Contents

1. [The problem](#1-the-problem)
2. [Quick start](#2-quick-start)
3. [How the work was done](#3-how-the-work-was-done)
4. [Approach](#4-approach)
5. [Key decisions](#5-key-decisions)
6. [HTTP API](#6-http-api)
7. [Trace replay and policy comparison](#7-trace-replay-and-policy-comparison)
8. [Retrieval track: failure search](#8-retrieval-track-failure-search)
9. [Web UI (optional)](#9-web-ui-optional)
10. [Tests](#10-tests)
11. [Assumptions (A1–A36)](#11-assumptions-a1a36)
12. [What was cut, and what comes next](#12-what-was-cut-and-what-comes-next)
13. [Use of AI tools](#13-use-of-ai-tools)

## 1. The problem

Several ML teams share a budget for GPUs rented from a cloud provider. Nodes come in three sizes and are billed per second while alive:

| Node type | GPUs | Price per hour |
|---|---|---|
| gpu-s | 1 | 1.00 |
| gpu-m | 4 | 4.50 |
| gpu-l | 8 | 8.50 |

The broker must:

1. **Accept jobs** (team, GPUs, estimated minutes, priority), with a client-supplied idempotency key.
2. **Schedule** them onto nodes, launching new ones when needed, with at most 10 nodes alive. Launches can fail with `CapacityUnavailable`, in bursts; nodes take 4–8 minutes to boot, and a few never become ready.
3. **Reap idle nodes** after N minutes with no jobs.
4. **Track the job lifecycle**: queued, running, succeeded, failed, cancelled.
5. **Be fair** between teams.
6. **Report cost** per team, and say who is accountable for idle time.
7. **Survive a restart** without losing or double-counting anything.
8. **Replay a one-week trace** (`docs/01a_trace.csv`, 494 rows) and compare the chosen policy with one alternative.
9. **Expose an HTTP API.**

Four stakeholders pull in different directions: ML engineers want jobs to start within 10 minutes; Finance says a third of the bill is idle and wants to know who is accountable; Security says teams must never share a machine at the same time; the Platform team does not want to be paged.

The **retrieval track** adds a search over 59 past failure logs (`docs/01b_failure_logs.jsonl`), scored with precision at 3 and 5 on 24 labelled questions (`docs/01c_retrieval_queries.jsonl`).

## 2. Quick start

Python 3.12. With [uv](https://docs.astral.sh/uv/):

```bash
uv sync                                   # create .venv and install pinned dependencies
uv run pytest -q                          # the test suite (a few seconds)
uv run python -m broker.api               # HTTP API on http://127.0.0.1:8000 (docs at /docs)
uv run python -m broker.replay            # replay the trace week; writes results/replay_report.md
uv run python -m retrieval.evaluate       # failure search: precision at 3 and 5
uv run --group frontend streamlit run frontend/app.py   # optional web UI
```

Without uv:

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m pytest -q
```

### Layout

| Path | What it is |
|---|---|
| [broker/models.py](broker/models.py) | Node types and prices, job and node records, settings (`Config`) |
| [broker/clock.py](broker/clock.py) | Simulated clock |
| [broker/provider.py](broker/provider.py) | Fake provider: boot time, bursty capacity failures, never-ready nodes, billing |
| [broker/scheduler.py](broker/scheduler.py) | Queue order: priority, aging, fair share or FIFO |
| [broker/engine.py](broker/engine.py) | The broker: submit, place, launch, back off, reap idle nodes, cancel, reconcile after restart |
| [broker/store.py](broker/store.py) | SQLite persistence and restart |
| [broker/costs.py](broker/costs.py) | Cost report per team |
| [broker/api.py](broker/api.py) | HTTP API (FastAPI) |
| [broker/replay.py](broker/replay.py) | Trace cleaning, replay and policy comparison |
| [retrieval/](retrieval/) | Failure search: cleaning, concepts, BM25 index, evaluation |
| [frontend/](frontend/) | Optional Streamlit UI: sandbox, replay comparison, failure search |
| [tests/](tests/) | pytest suite |
| [docs/](docs/) | The three data files from the brief |

## 3. How the work was done

1. **Read the brief and the data before designing anything.** The trace turned out to be deliberately messy: mixed time-zone offsets, rows out of order, exact duplicates, and two impossible GPU counts (3 and 16). One team (vision) submits 53% of the jobs. The failure logs contain repeated noise lines, fake secrets, three logs with no recorded fix and one log recorded twice with different fixes.
2. **Wrote the plan and the assumptions first** ([PLAN.md](PLAN.md)). Every point where the brief was unclear got a numbered assumption with a reason, so each one can be challenged on its own.
3. **Had the assumptions reviewed independently.** Some suggestions were adopted (409 on a reused key with a different body, a no-starvation rule, the one-bill cost model with an adds-up test, keeping recorded and inferred fixes apart, a configurable no-match threshold). Others were kept as they were, with reasons (A8, A29, A32, A34).
4. **Built in small steps, each with its tests and its own commit:** clock and fake provider; scheduler and engine; SQLite persistence and restart; cost report; HTTP API; failure search; retrieval evaluation; trace replay.
5. **Fixed what the tests found.** For example: when the node limit blocked a job, freeing an empty node did not trigger a new scheduling pass; nodes that ended while the broker was down were given the wrong end time, which broke the bill-adds-up check; the number `401` pulled token questions towards unrelated logs.
6. **Measured instead of guessing.** The replay runs every variant on 5 provider seeds, because one seed made noise look like a real difference. The retrieval evaluation reports ablations (without the cause boost, without concepts), and a second question set checks for overfitting.
7. **Added an optional web UI** so the system can be shown to someone who won't read code.

## 4. Approach

### One simulation engine, three ways to drive it

```
           HTTP API (FastAPI)        Trace replay          Tests
                  \                       |                  /
                   \______________________|_________________/
                                          |
                                     Engine (broker)
                      submit · place · launch · back off · reap · cancel
                           |                 |                |
                     Scheduler          SimClock         FakeProvider
                (priority, aging,    (time moves only   (boot delay, bursty
                 fair share / FIFO)   when told to)      failures, billing)
                           |
                  SQLite (broker.db)      SQLite (provider.db)
```

| Used by | How time moves |
|---|---|
| HTTP API | `POST /clock/advance` |
| Trace replay | Submits each row at its time, then advances to the next row |
| Tests | Call the engine directly; no HTTP, no sleeps |

**No event queue.** The next moment anything can happen is worked out from the current state: the next node boot, job end, idle-reap time or back-off expiry. `advance_to(t)` steps from one such moment to the next, applying changes and scheduling. Because there is no separate queue, there is nothing to rebuild or get out of step after a restart.

**The fake provider is repeatable.** All its randomness is derived from `(seed, what, launch number)`, not from a running generator, so the same seed gives the same result, and a restarted provider answers exactly like one that never stopped.

- Time is cut into 30-minute slots. Each slot has a 5% chance of being an outage for a node type; in an outage 90% of launches of that type fail, otherwise 1%.
- Nodes boot in 4–8 minutes. 3% never become ready and are reported failed 15 minutes after launch.
- Billing is per second from launch, with a 10-minute minimum per node.

### Scheduling, step by step

Each scheduling pass:

1. **Orders the queue**: by effective priority (with aging), then, under fair share, by the team's recent GPU-hours; then by submit time.
2. **Places each job**:
   1. on a ready node already held by the same team with enough free GPUs (the fullest one first, so others can empty out);
   2. otherwise on an empty ready node;
   3. otherwise by launching the cheapest node type that fits. If that type is backing off after failures, it tries the next larger type.
3. **Backfills carefully**: a job further back may start before a blocked job at the front only on capacity that is already up, and only until the front job has waited 30 minutes.
4. **Frees a slot** when the 10-node limit blocks the front job: empty nodes are terminated so a node of the right size can be launched.
5. **Reaps** nodes that have been empty for the idle timeout.

## 5. Key decisions

How much weight each stakeholder's view gets:

- **Security, "never share a machine across teams": a hard rule.** It's about data, so it beats cost. A node runs one team's jobs at a time. An empty node may be reused by another team (A8): the quote says "at the same time".
- **ML engineers, "start within 10 minutes": the main service goal,** but not at any cost. Nodes take 4–8 minutes to boot, so empty nodes are kept warm for a while instead of being stopped at once.
- **Finance, "who is accountable for idle time?": answered by the cost report.** Every part of the bill goes to a team or to platform overhead.
- **Platform team, "don't page us": shapes the failure handling.** Provider failures never reach callers. The broker backs off, tries a larger node type, and requeues jobs whose node never became ready. The behaviour is simple and repeatable, with no preemption.

| Topic | Decision | Why |
|---|---|---|
| Placement (req. 2) | Same team's node with room, else an empty node, else launch the cheapest node type that fits | Uses paid capacity first |
| Provider failures | Exponential back-off per node type (1 → 15 min), fall back to a larger type, requeue never-ready jobs in their original place | Bursty failures pass without anyone being paged |
| Priority | Affects queue order only and never stops a running job. A waiting job moves up one level per 60 minutes (aging) | Stopping a running job throws away paid work; aging prevents starvation |
| Fairness (req. 5) | **Fair share:** within a priority, the team with the fewest recent GPU-hours goes first (24-hour half-life). Running jobs count their estimate from the moment they start | One team submits over half the jobs; fair share stops it crowding out small teams |
| Big jobs | Small jobs may skip a blocked big job only on nodes already up, and only for 30 minutes | Avoids idle paid GPUs without starving 8-GPU jobs |
| Idle reaper (req. 3) | Stop a node after 10 minutes empty (configurable) | About what a restart costs: boot time, the minimum charge and the user's wait. The replay tests 0, 5, 10 and 20 |
| Cost (req. 6) | The provider's bill is the only cost. Each job pays for its own GPUs; unused or empty node time goes to the team holding the node; never-ready nodes go to platform overhead. A test checks the shares add up exactly to the bill | Accountability for idle time, with nothing counted twice |
| Restart (req. 7) | Broker and provider save to separate SQLite files (WAL mode). On start, the broker loads its state and reconciles with the provider: it stops nodes it didn't know about and marks nodes that ended while it was down | A crash between "provider launched" and "broker saved" is handled. A test restarts mid-run at 3 points and gets exactly the same result as a run that never stopped |
| Idempotency (req. 1) | Key per team. Same key and same body returns the same job; a different body returns 409. The database also enforces uniqueness | Silently returning the old job would hide a client bug |
| Invalid jobs | GPUs must be 1, 2, 4 or 8. 16 can never run; 3 breaks the contract and is rejected with a clear error, not rounded up | A clear error lets the client fix it at once |
| Retrieval | Hand-written BM25 with learned noise removal, concept expansion and cause groups; no embeddings or LLM | Runs offline in seconds, every step can be explained, and it reaches the ceiling on this data |

### Why the idle timeout is 10 minutes

Stopping a node and launching a new one later costs 4–8 minutes of billed boot time, possibly the 10-minute minimum charge, and 4–8 minutes of waiting for the user: roughly 6–10 minutes of the node's price. The standard rule for this kind of choice ("ski rental") is to wait about as long as a restart would cost, which never pays more than twice the best possible choice. Idle cost and restart cost both scale with the node's price, so the same N fits every node type. The replay then checks this against N = 0, 5 and 20.

### Cost model

There is **one real cost: the node bill**, its hourly price × the longer of its life and 10 minutes. The report only splits that bill:

- **Usage share:** GPUs requested × hours run × the per-GPU price of that node.
- **Idle share:** the rest of the node's bill (boot time, unused GPUs, empty time before reaping, any top-up to the minimum), charged to the team that held the node.
- **Platform overhead:** launches that never became ready, and nodes found unknown after a restart.
- **Time windows** `(start, end]` count only the part of each billed period inside the window; the minimum-charge top-up is counted when the node terminates.

## 6. HTTP API

Interactive docs at `/docs` once the server runs. Times are ISO 8601 in UTC. **The clock only moves when you call `POST /clock/advance`.**

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness check |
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

Settings come from environment variables: `BROKER_DB`, `PROVIDER_DB` (default `data/*.db`), `BROKER_POLICY` (`fair` or `fifo`), `BROKER_IDLE_MINUTES`, `BROKER_START` (the starting simulated time) and `FAILURE_LOGS`. Each request runs under a lock, and state is saved before the response is sent.

## 7. Trace replay and policy comparison

`uv run python -m broker.replay` (options: `--seeds`, `--trace`, `--out`). Each variant runs on 5 provider seeds, because launch failures are random. In the tables, waits are in minutes, brackets show the range across seeds, and "started ≤ 10 min" is the share of jobs that started within 10 minutes of submission. Percentiles are nearest-rank.

**Data cleaning.** 494 rows in, 479 jobs replayed:

| Problem | Count | What the replay does |
|---|---|---|
| Times with +01:00 or -07:00 offsets | 15 | Converted to UTC (A28) |
| Rows out of time order | 23 | Sorted after converting |
| Rows identical in every field, including `actual_minutes` | 13 | Submitted once (A29); a variant without deduplication is also reported |
| `gpus = 3` and `gpus = 16` | 2 | Rejected, as the API would (A6) |
| Very long runs (2783 and 2880 min against a 240 estimate) | 2 | Kept: jobs may run for days, and the scheduler only sees the estimate |
| Failed and cancelled rows | 49 | Run for `actual_minutes`, then end with that status (A30) |

**Comparison:**

| Variant | Total cost | Idle share | Wait p50 | Wait p90 | Started ≤ 10 min |
|---|---|---|---|---|---|
| **Fair share (baseline)** | 3,327 (3,267–3,430) | 32% | 6.3 | 110.5 (91–126) | 65% |
| FIFO (the alternative policy) | 3,386 (3,223–3,534) | 33% | 6.3 | 103.5 (91–125) | 65% |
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

1. **Four of the five teams start quickly; vision does not.** The other teams start 88–96% of their jobs within 10 minutes, but vision starts only about 38%, with a median wait of 42–52 minutes. The cause is node sizing, not fairness. Vision's jobs mostly need 1 GPU, and the "cheapest node that fits" rule gives each its own 1-GPU node. Each of those uses one of only **10 node slots**. When the limit is the number of nodes, slots are the scarce resource, not GPUs: ten 1-GPU nodes give 10 GPUs, ten 8-GPU nodes give 80, and bigger nodes cost only 6–13% more per GPU. This is the top next step (section 12).
2. **Fair share does what it should.** It cuts the platform team's p90 from 84 to 19 minutes and speech's from 11 to 9, at the cost of about 11 minutes on vision's p90, the team using the most. Total cost and the overall wait don't change beyond seed noise. **Fair share stays the default.**
3. **The idle timeout trades cost directly against wait.** Stopping nodes at once (N=0) saves 12% of the bill but adds about 22 minutes to p90; N=20 costs 3% more and saves about 12 minutes. Even at N=0, idle is still 22% of the bill, so most idle cost is **boot time and unused GPUs on partly used nodes**, not empty nodes waiting to be stopped. That again points to node sizing. N=10 stays the default until the sizing fix is in; then the trade-off should be measured again.
4. **Aging every 120 instead of 60 minutes makes no measurable difference** here, so 60 stays: it protects better against starvation.
5. **Finance's "a third of the bill is idle" matches the measured 32%,** and the report now shows who holds it. Platform and forecast pay more for idle capacity than for use; that's mostly 2-GPU jobs on 4-GPU nodes plus the empty time after their jobs.
6. **Seed noise is large:** total cost varies by about ±150 between seeds. A single-run comparison of fair share and FIFO would have shown a cost difference that isn't real.

In all 35 runs: at most 10 nodes alive, no node ever shared by two teams, and the team shares always added up exactly to the provider's bill.

## 8. Retrieval track: failure search

`POST /failures/search` accepts a question or a pasted log, and returns the most similar past failures with their fixes. Run `uv run python -m retrieval.evaluate` for the numbers below.

**How it works** (details in [retrieval/index.py](retrieval/index.py)):

1. **Redact secrets** such as `Bearer …` and `…PASSWORD=…` before anything else. Six logs contain fake ones, and they never appear in responses.
2. **Remove noise lines, learned from the data.** Numbers in each line are replaced with a placeholder to get its pattern. A pattern seen with 3 or more different causes (heartbeats, epoch starts, deprecated flags, slow dataloader) says nothing about the cause and is dropped. The rule is evidence, not log level, so a WARN line specific to one cause would be kept.
3. **Tokenize:** lowercase, split on punctuation, `snake_case` and (for longer words) `camelCase`, a light stemmer, and keep short numbers such as `137`.
4. **BM25 over the remaining lines plus the recorded resolution** (k1 = 1.5, b = 0.75), written by hand. The resolution text is plain English, which helps everyday questions.
5. **Concept groups** link everyday words to log words, for example "blew up" and "infinite" to `nan`, `inf` and `diverged`, or "taken back" and "vanished" to `reclaim` and `termination notice`. There are 10 groups of general domain knowledge in [retrieval/concepts.py](retrieval/concepts.py). Ambiguous words such as 401 and "unauthorized", which appear in two causes, deliberately trigger neither.
6. **Cause groups.** Failures with the same resolution are treated as one cause, and each result's score is blended with the best score in its group (boost 0.5). Failures with no recorded fix (F910–F912) are returned with `"resolution": "none recorded"`; a fix suggested from their nearest group is shown separately and marked `"suggestion_type": "inferred"`. F900 and F901, the same log with different fixes, are flagged as conflicting.
7. **No confident match: return nothing.** If the best score is below 6.0, the result is empty, because a confident wrong fix is worse than none. On all 51 questions available, no-answer questions score at most 4.1 and answerable ones at least 11.0.

**Results:**

| Question set | Variant | P@3 | P@5 | No-answer accuracy |
|---|---|---|---|---|
| 24 labelled (brief) | **full** | **1.000** | **1.000** | **1.000** |
| | no cause boost | 0.981 | 0.978 | 1.000 |
| | no concepts | 0.667 | 0.667 | 1.000 |
| 27 extra | **full** | **1.000** | **1.000** | **1.000** |
| | no cause boost | 0.985 | 0.964 | 1.000 |
| | no concepts | 0.652 | 0.645 | 1.000 |

**Caveat.** The concept groups were written after reading the 24 labelled questions, so 1.0 on them proves little about new questions. [retrieval/extra_queries.jsonl](retrieval/extra_queries.jsonl) is a second set written afterwards, with new wording, pasted logs (with noise and a fake secret) and hard no-answer questions such as "how much does a gpu-l node cost per hour". It's a sanity check, not a true held-out set. The main risk on unseen questions is everyday wording that no concept covers. BM25 can still match rare log words there (one extra question matched no concept and still scored 1.0), but recall would drop.

**Why not embeddings or an LLM?** They need large downloads or an API key, which risks the "runs from the repo in under 10 minutes" rule, and they're harder to explain line by line. With 59 short logs, a transparent keyword method reaches the ceiling. An embedding model as a second scorer is the natural next step once the corpus grows.

## 9. Web UI (optional)

A small Streamlit app in [frontend/](frontend/) calls the broker's Python code directly, in one process:

- **Sandbox:** submit jobs, move the simulated clock, and watch nodes boot, fill up and get stopped when idle; see what each team pays, and try the error cases (3 GPUs, a reused key with a different body).
- **Replay:** replay the trace week with two settings side by side and compare cost and waits, overall and per team.
- **Failure search:** type a question or paste a log.

Streamlit is in its own dependency group, so the main install doesn't need it. See [frontend/README.md](frontend/README.md).

## 10. Tests

Everything runs in simulated time, so the whole suite takes seconds. What is covered:

- **Idempotency:** same key and same body gives one job; a different body gives 409.
- **Scheduling:** placement on an existing node with room; launching when none fits; never more than 10 nodes; a big job at the front is not skipped forever; priority, aging, fair share and FIFO ordering.
- **Provider failures:** a burst of `CapacityUnavailable` makes jobs wait without errors, and they run once capacity returns; never-ready nodes requeue their jobs after 15 minutes.
- **Idle reaper:** a node is stopped after N minutes empty, and the timer resets when a job arrives.
- **Lifecycle:** cancel while queued and while running; completing; invalid transitions are refused.
- **Isolation:** two teams never share a node, checked across random runs and the whole replay.
- **Restart:** stopping and restarting at three points gives exactly the same result as an uninterrupted run; nodes that ended or appeared while the broker was down are reconciled.
- **Cost:** a hand-computed example with the 10-minute minimum and idle time; all shares plus overhead equal the provider's bill; windows add up to the whole.
- **API:** the routes, status codes (201, 200, 404, 409, 422) and a service restart that keeps its state.
- **Retrieval:** precision above a threshold, no-answer questions return nothing, and secrets never appear in responses.
- **Replay:** trace cleaning, the rules holding across the whole week, and nearest-rank percentiles.
- **UI** (only with the `frontend` group): every page loads; the sandbox and search work.

## 11. Assumptions (A1–A36)

The brief asks for every assumption where something is unclear. Each states its reason.

### Jobs and the API

- **A1. Idempotency keys** are unique per team, not globally, so two teams can't clash by picking the same key. The same key with the same request returns the original job (HTTP 200). The same key with a different request returns 409 Conflict: silently returning the old job would hide a bug in the client. A hash of the request is stored next to the key to tell the two apart.
- **A2. Requests without a key** always create a new job. The key is the client's protection, and the brief says "client-supplied".
- **A3. Estimates are required** and must be positive. The scheduler sees only the estimate, never the actual duration.
- **A4. A job ends** in one of two ways: a `POST /jobs/{id}/complete` call, or the simulated clock reaching the job's simulated duration. In the API a job may carry an optional `simulated_minutes` for demos; without it, it runs until completed or cancelled. In the replay the duration is `actual_minutes`.
- **A5. A job that runs past its estimate is not killed.** Killing it would waste the work already paid for.
- **A6. Only 1, 2, 4 or 8 GPUs are valid.** Other values are rejected with an error that lists the valid ones, in the API and in the replay. 16 GPUs can never run, because the largest node has 8; accepting it would leave the job queued forever. 3 GPUs breaks the contract in the brief; accepting it silently would hide a client bug. The trace has one row of each, out of 494. Rounding 3 up to 4 would also be defensible and is a one-line change.
- **A7. Cancelling a running job** frees its GPUs at once. The team is charged for the time it ran. A cancelled queued job costs nothing.

### Nodes and the provider

- **A8. Team isolation:** one team per node at a time. An empty node may then serve another team; it is assumed to be wiped between tenants. The brief says "at the same time", so reuse in sequence is allowed.
- **A9. Node type choice:** the cheapest type that fits one job: 1 GPU → gpu-s; 2 or 4 → gpu-m; 8 → gpu-l. Several jobs from one team may share a node when it has free GPUs.
- **A10. Idle timeout:** a node is stopped after 10 minutes in a row with no jobs (configurable). The timer starts when the last job leaves. Ten minutes is about what a restart costs (section 5). The provider's 10-minute minimum charge is a separate billing rule.
- **A11. Booting and pending nodes count** toward the 10-node limit, because the provider bills them from launch.
- **A12. Capacity failures come in bursts.** The fake provider has normal and outage periods per node type, with a fixed random seed so runs repeat exactly. The rates are our own choice and are documented in `ProviderConfig`.
- **A13. Never-ready launches:** 3% of launches fail after 15 minutes and are billed for those 15 minutes. Their jobs go back to the queue at their original place.
- **A14. Terminate always works** and stops billing at once. The brief lists no failure for it.
- **A15. Interruptible nodes are not used.** They are optional in the brief, and losing work conflicts with "start within 10 minutes" and "don't page us".

### Scheduling

- **A16. High priority affects order only.** It never stops a running job: jobs can run for days, and stopping them wastes money already spent.
- **A17. Aging:** a waiting job moves up one priority level for every 60 minutes it waits, so `low` jobs can't wait forever.
- **A18. Fair share:** within the same priority, the team with the fewest recent GPU-hours goes first. Recent use decays with a 24-hour half-life, so a busy day doesn't penalise a team all week.
- **A19. Limited backfilling.** A job may skip ahead of the front job only if it fits on capacity already up, so paid GPUs don't sit idle. Once the front job has waited longer than 30 minutes (configurable), skipping stops until it starts.

### Cost

- **A20. Prices** are per node-hour, billed per second, with a 10-minute minimum per node. This bill is the only real cost; A21 and A22 split it and never add to it.
- **A21. A job's usage share** is its GPUs × hours run × the per-GPU price of its node. GPU-hours are GPUs requested × hours run, as the brief defines.
- **A22. The idle share** is the rest of the node's bill, and it goes to the team that held the node. Isolation makes that team the only possible user of that capacity, so they are accountable. A test checks that all shares add up exactly to the bill.
- **A23. Never-ready launches** go to a `platform-overhead` line, because no team could have avoided them.
- **A24. Cost in a time window** counts only the part of each billed period inside the window. The top-up to the 10-minute minimum is counted when the node terminates.
- **A25. Currency** is unnamed in the brief; amounts are plain numbers.

### Restart

- **A26. Simulated time resumes where it stopped.** The fake provider keeps its own saved state, acting as an outside system, so nodes keep billing while the broker is down.
- **A27. On restart, the broker's records are matched to the provider's.** A node the provider has but the broker doesn't know (launched just before a crash) is terminated, and its cost counts as platform overhead. A node the broker thinks is alive but the provider has ended is marked ended at the provider's end time. Its running jobs are marked failed, because their work is lost and the client must decide whether to resubmit; jobs only waiting for it to boot go back to the queue. The broker saves after each request in one transaction, and the provider saves after each launch and terminate in its own file.

### Trace data

- **A28. Times with an offset** (+01:00, -07:00) are real offsets and are converted to UTC; rows are then sorted by time.
- **A29. Rows identical in every field are duplicate records** and are submitted once, using an idempotency key built from the row. The 13 duplicates also match in `actual_minutes`, which two separate jobs would not, and the brief says the data is deliberately imperfect. The CSV has no job id to check against, so the replay also reports results without deduplication.
- **A30. Failed and cancelled rows** run for `actual_minutes` and then end with that status. They count for cost and wait time.
- **A31. Wait time** is from submission to the start of running, and includes node boot time.

### Retrieval

- **A32. Logs with the same resolution text share a cause.** Each resolution names its cause ("Scratch disk full: …", "Service token expired: …"), and each of the 9 causes has exactly 6 logs. The resolution is part of the failure records, not the answer labels; `expected_ids` is used only for evaluation. The cause boost built on this is kept because the evaluation shows it helps.
- **A33. Logs with an empty resolution** are still returned, because they are real past cases. Their `resolution` is "none recorded"; a suggested fix goes in a separate `suggested_resolution` field marked `suggestion_type: "inferred"`.
- **A34. Line patterns seen with 3 or more different causes are noise.** The rule is evidence, not severity. Secrets are redacted first, so lines that differ only in a token's value count as one pattern. In this data that drops every INFO, DEBUG and WARN pattern except "INFO retrying" (2 causes). The original log is always kept and returned, with secrets removed.
- **A35. Secrets in logs** (`Bearer …`, `…PASSWORD=…`) are redacted before indexing and in every response, even though they are fake.
- **A36. A question with no good match returns an empty list,** not the closest wrong answer. The threshold (6.0) is chosen from the questions with a safety margin, not fitted exactly: only 6 labelled questions have no answer.

## 12. What was cut, and what comes next

In order of value:

1. **Size new nodes for the team's waiting jobs, not for one job.** If a team has several jobs waiting, launch one node big enough for them (up to 8 GPUs) and place them all on it. When only one job is waiting, nothing changes. Expected effect: vision's waits drop sharply, at a small cost per GPU. About 20 lines in `Engine._place`, plus a replay variant to prove it. After that, measure the idle timeout again.
2. **Interruptible nodes for `low` priority only,** at 35% of the price, with their jobs requeued when the node is reclaimed. Not used now (A15), because losing work conflicts with the ML engineers' goal.
3. **Stricter isolation as a setting:** never reuse a node across teams. One flag, and the replay would show its cost.
4. **Docker:** a `Dockerfile` pinned to Python 3.12, with the SQLite files on a volume to show restart safety. Not built, because Docker wasn't available to test the image.
5. **A more efficient fair-share calculation:** it scans all jobs on every scheduling pass. That's fine for a week of jobs but would not scale to months.
6. **Retrieval:** an embedding model as a second scorer, and learning the concept groups from data once more labelled questions exist.

## 13. Use of AI tools

- **Claude (Claude Code, in VS Code):** reading the brief and the data, the plan and assumptions, writing the code and tests, and running the evaluations. Each step was reviewed and committed by hand.
- **ChatGPT:** an independent review of the plan's assumptions. Some suggestions were adopted (409 on key conflict, the no-starvation rule, the one-bill cost model) and some were rejected with reasons; see PLAN.md section 12.
