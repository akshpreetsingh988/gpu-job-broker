# Plan: Shared GPU Job Broker

Status: draft for review. Nothing is built yet.

## 1. Goal and what "done" means

Within the 3-hour cap, deliver:

- Requirements 1–4 and 7 working, with tests.
- A simple cost report (requirement 6).
- The retrieval track: an endpoint, an evaluation script, and precision at 3 and 5.
- A one-week trace replay with wait-time percentiles per team, total cost, and a comparison against one alternative policy.
- A small HTTP API, documented in the README.
- A README covering assumptions, what was cut, AI-tool use, and time spent.

Graders must be able to run everything from the repo in under 10 minutes.

## 2. Core idea: one simulation engine

Everything runs on one **event-driven simulator**:

- A `SimClock` holds the current simulated time.
- An event queue holds future events: node ready, launch failed, job finished, idle check.
- `advance(to)` pops events in time order and applies them, then runs the scheduler.

The same engine is used three ways:

| Used by | How time moves |
|---|---|
| HTTP API | `POST /clock/advance` moves time forward |
| Trace replay | Submits each row at its time, then advances to the next row |
| Tests | Call the engine directly; no HTTP, no sleeps |

There are no real sleeps, so a week of replay runs in seconds.

## 3. Components

```
broker/
  clock.py        SimClock
  models.py       Job, Node, enums for status and priority
  provider.py     FakeProvider: launch, terminate, boot delay, bursty failures, billing
  scheduler.py    queue ordering, placement, launching, idle reaper
  engine.py       event loop that ties the clock, provider and scheduler together
  store.py        SQLite persistence (jobs, nodes, billing, clock, idempotency keys)
  costs.py        cost report per team and time window
  api.py          FastAPI routes
  replay.py       loads and cleans the trace, runs it, prints the report
retrieval/
  clean.py        drops noise lines, redacts secrets, tokenizes
  index.py        BM25 index and search
  synonyms.py     everyday words mapped to technical terms
  evaluate.py     precision at 3 and 5, plus a check on questions with no answer
tests/
```

## 4. Key decisions (please review these)

### 4.1 Isolation: one team per node at a time

Security's rule is a hard constraint because it is about data, so it wins over cost.

- A node runs jobs from one team only.
- **Assumption:** once a node is empty, it may be reused by another team. The quote says "at the same time", and we assume the node is wiped between tenants.
- Cost: more idle GPUs. The cost report makes this visible to Finance.

### 4.2 Placement and node size

1. Put the job on a node owned by the same team that has enough free GPUs. Prefer the fullest node (best fit), so other nodes can empty out and be reaped.
2. Otherwise reuse an empty, ready node that fits.
3. Otherwise launch the cheapest node type that fits: 1 GPU → gpu-s; 2 or 4 → gpu-m; 8 → gpu-l.
4. Nodes that are still booting count as capacity, so we don't launch twice for the same job.
5. At the 10-node cap, the job waits.

Later improvement: at the cap, launch a bigger node and pack several of the same team's jobs onto it.

### 4.3 Provider failures (requirement 2 and the Platform team)

- `CapacityUnavailable` comes in bursts. The fake provider uses a two-state model (normal / outage) with a fixed random seed, so runs are repeatable.
- The broker backs off per node type with exponential backoff and a cap. It also tries the next larger type, for example gpu-l when gpu-m is unavailable.
- A launch that never becomes ready is marked failed at 15 minutes, and its jobs go back to the queue.
- Launches that are still pending count toward the 10-node cap.
- The engine never raises a provider error to the caller. Jobs just wait longer, and the failure is logged and counted.

### 4.4 Priority

- `high` > `normal` > `low` in queue order.
- **No preemption** of running jobs. Jobs can run for days, and killing them wastes money and goodwill. This also keeps behaviour simple for the Platform team.
- Aging: a waiting job gains priority over time, so `low` cannot starve forever.

### 4.5 Fairness (requirement 5)

The trace is dominated by one team: vision submits about 53% of jobs.

- **Main policy: fair share.** Within the same priority, pick the next job from the team with the least recent GPU-hours (usage decays with a half-life of about 24 hours). Jobs within a team are first in, first out.
- **Alternative for the comparison: plain priority + FIFO.**
- The replay reports p50, p90 and p99 wait per team for both, plus total cost.

### 4.6 Idle reaper (requirement 3)

- Terminate a node that has had no running jobs for more than N minutes. N is configurable, default 10.
- Do not reap before the node has been alive 10 minutes, because the minimum bill is 10 minutes anyway.
- This is a trade-off: a node takes 4–8 minutes to boot, so keeping it warm helps the "start within 10 minutes" goal. The replay can try several values of N.

### 4.7 Cost attribution (requirement 6)

- **Usage cost:** GPUs requested × hours run × per-GPU price of that node.
- **Idle cost:** a node belongs to one team while it serves that team (section 4.1), so that team pays for its unused GPUs, boot time and idle time before reaping. This answers Finance's "who is accountable?"
- **Overhead:** launches that never became ready go to a `platform-overhead` line, because no team caused them.
- The report shows usage and idle cost separately for each team, for any time window. Costs are split by the overlap with the window.

### 4.8 Interruptible nodes

Not used by default. Losing jobs conflicts with ML engineers, and the extra logic is risky in 3 hours. This is in "next steps" as an option for `low` priority jobs only.

### 4.9 Restart safety (requirement 7)

- SQLite, with every state change written in a transaction.
- Saved: jobs, nodes, billing records, simulated time, idempotency keys, and the fake provider's own state, which acts like an external system that keeps billing while we are down.
- On start: load state, rebuild the event queue from it (job end times come from start + duration), then reconcile with the provider. Adopt nodes we know about and terminate any we don't.
- Test: run a scenario, stop halfway, start a new engine on the same database, finish, and compare with an uninterrupted run.

### 4.10 Idempotency (requirement 1)

- Key: `(team, client_key)`, unique in the database. A repeated submit returns the existing job id with HTTP 200 instead of 201.

## 5. HTTP API (requirement 9)

FastAPI generates interactive docs at `/docs`.

| Method | Path | Purpose |
|---|---|---|
| POST | `/jobs` | Submit. Body: team, gpus, estimated_minutes, priority. Header: `Idempotency-Key` |
| GET | `/jobs/{id}` | Job status and times |
| POST | `/jobs/{id}/cancel` | Cancel a queued or running job |
| POST | `/jobs/{id}/complete` | Report the job's end: succeeded or failed |
| GET | `/queue` | Queued jobs in scheduling order |
| GET | `/nodes` | Nodes and their state |
| GET | `/reports/cost?from=&to=` | GPU-hours and cost per team |
| POST | `/clock/advance` | Move simulated time forward |
| POST | `/failures/search` | Retrieval: log or question in, similar failures out |

## 6. Trace data cleaning

| Problem | Count | What we do |
|---|---|---|
| Times with +01:00 or -07:00 offsets | 15 | Convert to UTC |
| Rows out of time order | 15 | Sort after converting |
| Identical rows, to the second | 13 groups | Treat as client retries: submit with the same idempotency key, so they are deduplicated |
| `gpus = 3` | 1 | Reject and report (A6) |
| `gpus = 16` | 1 | Reject and report: no node has 16 GPUs (A6) |
| Very long runs (2783 and 2880 min, estimate 240) | 2 | Keep. Jobs may run for days, and the scheduler only sees the estimate |
| Failed and cancelled rows | 49 | End them at `actual_minutes` with that status, as the brief says |

The replay prints every row it changed or rejected.

## 7. Retrieval track (about 45 minutes)

**Approach: BM25 keyword search, written by hand (about 40 lines), plus cleaning and query expansion.** It runs offline with no model download and no API key, and every part can be explained in the interview.

1. **Clean logs.** Drop `INFO`, `DEBUG` and `WARN` lines such as heartbeats, epoch starts and deprecated flags. They appear in every category and add only noise. Keep the error lines.
2. **Redact secrets.** Strip `Authorization: Bearer …` and `*_PASSWORD=…` before indexing and before returning results. Six logs contain example ones.
3. **Tokenize.** Lowercase, split on punctuation, `snake_case` and `camelCase`, and keep numbers such as `137` and `401`.
4. **Index the log and its resolution text.** The resolution is plain English ("disk full", "token expired"), which helps everyday-language questions.
5. **Expand queries with concept groups,** not per-question rules. For example:
   - memory exhausted / exit code 137 → `oom`, `out of memory`, `oomkilled`
   - blew up / infinite → `nan`, `diverged`
   - communicator / all-reduce / hangs → `nccl`
   - taken back / vanished → `reclaim`, `termination notice`
6. **Boost by cause.** Logs that share a resolution share a cause. After the first ranking, raise every log in the best-matching cause group, so the top 5 is filled with the same cause.
7. **Logs with no resolution (F910–F912).** Return them, and suggest the fix from their nearest cause group, marked "inferred".
8. **Same log, different fixes (F900 / F901).** Return both and flag the conflict.
9. **No-answer detection.** If the best score is below a threshold, or no domain term matched, return an empty list. Six of the 24 questions have no answer, and unseen questions will test this.

**Evaluation:** `python -m retrieval.evaluate` prints p@3, p@5, and no-answer accuracy. **Overfitting risk:** the synonym groups are written as general concepts, and we also report a held-out split (tune on half the questions, test on the other half) to show the method generalises.

**Cut:** embeddings and LLM re-ranking. Both add large downloads or a key, and risk the 10-minute limit. Listed as next steps.

## 8. Docker: recommendation

**Decided: optional, and built last,** after the service and all tests pass with plain Python 3.12. Plain Python stays the main way to run it.

Why it helps:

- **Python version.** This machine has Python 3.15, which is very new; some libraries (for example pydantic-core under FastAPI) may not have ready-made packages for it yet. An image pinned to `python:3.12-slim` removes that risk for graders.
- **One command to run:** `docker compose up`.
- **Restart-safety demo:** with SQLite on a named volume, `docker compose restart` shows that jobs and costs survive.

Why it should not be the only way:

- Graders may not have Docker, and the brief requires "run it and its tests using only what is in the repository".
- Docker is not installed on this machine, so we can't test the image here unless you install Docker Desktop.

Plan: `Dockerfile` (about 10 lines) and `docker-compose.yml`, added **after** the core works (about 10 minutes). The README shows both `pip` and Docker instructions.

## 9. Order of work and time budget

| Time | Step | Commit |
|---|---|---|
| 0:00–0:15 | Skeleton, models, clock, fake provider + tests | "Add sim clock and fake provider" |
| 0:15–1:05 | Scheduler and engine: submit, place, launch, reap, cancel, lifecycle + tests | several small commits |
| 1:05–1:25 | SQLite store and restart test | "Persist state; restart test" |
| 1:25–1:40 | Cost report | "Add cost report per team" |
| 1:40–2:00 | HTTP API + API tests | "Add HTTP API" |
| 2:00–2:45 | Retrieval: cleaning, BM25, expansion, evaluation | several commits |
| 2:45–3:00 | Trace replay, FIFO comparison, README analysis | "Replay trace and compare policies" |
| extra | Dockerfile, interruptible nodes, packing at the cap | — |

Fair share (4.5) is built into the scheduler from the start, because the comparison only needs a switch between two ordering functions.

## 10. Tests (pytest, all in simulated time)

- Same idempotency key twice → one job.
- Job placed on an existing node with free GPUs; new node launched when none fits.
- Burst of `CapacityUnavailable` → jobs wait, no crash, and they run once capacity returns.
- Node that never becomes ready → jobs re-queued after 15 minutes.
- Never more than 10 nodes alive.
- Idle node reaped after N minutes, not before the 10-minute minimum.
- Cancel while queued and while running; GPUs are freed.
- Two teams never share a node at the same time (checked across the whole replay).
- Restart halfway gives the same result as an uninterrupted run.
- Cost: hand-computed example, including the 10-minute minimum and idle time.
- Retrieval: p@3 and p@5 above a threshold; no-answer questions return nothing; secrets are not in responses.

## 11. Dependencies

`fastapi`, `uvicorn`, `pytest`, `httpx` (for API tests). Everything else uses the standard library: `sqlite3`, `heapq`, `csv`, `json`, `random`.

## 12. Decisions made

1. `gpus = 3` and `gpus = 16`: rejected (assumption A6).
2. Idle timeout N: configurable, default 10 minutes (assumption A10).
3. Docker: optional, built only after the service and tests work.
4. Python 3.12 in a virtual environment.

## 13. Assumptions

The brief asks us to write down every assumption where something is unclear. Each one states the reason.

### Jobs and the API

- **A1. Idempotency key scope.** The key is unique per team, not globally, so two teams can't clash by picking the same key. A repeated key returns the original job even if the body differs. The client made a mistake, and the safe answer is to not create a second job.
- **A2. Requests without a key** always create a new job. The key is the client's protection, and the brief says "client-supplied".
- **A3. Estimates are required** and must be positive. The scheduler sees only the estimate; it never sees the actual duration (as the brief says).
- **A4. A job ends** in one of two ways: a `POST /jobs/{id}/complete` call, or the simulated clock reaching the job's simulated duration. In the API, a job may carry an optional `simulated_minutes` for demos; without it, the job runs until completed or cancelled. In the replay, the duration is `actual_minutes`.
- **A5. A job that runs past its estimate is not killed.** Killing it would waste the work already paid for. Overruns are reported so teams can improve their estimates.
- **A6. Only 1, 2, 4 or 8 GPUs are valid.** Other values are rejected with a clear error, both in the API and in the replay. We don't round 3 up to 4, because that would bill a team for a GPU they didn't ask for. The trace has one row with 3 and one with 16; the replay lists them as rejected.
- **A7. Cancelling a running job** frees its GPUs at once. The team is charged for the time it ran. A cancelled queued job costs nothing.

### Nodes and the provider

- **A8. Team isolation:** one team per node at a time. An empty node may then serve another team; we assume it is wiped between tenants. The brief says "at the same time", so reuse in sequence is allowed.
- **A9. Node type choice:** the cheapest type that fits one job. 1 GPU → gpu-s; 2 or 4 → gpu-m; 8 → gpu-l. Several jobs from one team may share a node when it has free GPUs.
- **A10. Idle timeout** default 10 minutes, configurable. A node is never reaped before 10 minutes after launch, since that time is billed anyway.
- **A11. Booting and pending nodes count** toward the 10-node limit, because the provider bills them from launch.
- **A12. Capacity failures come in bursts.** The fake provider switches between a normal state and an outage state, per node type, with a fixed random seed so runs repeat exactly. The rates are our own choice and are documented in the config.
- **A13. Never-ready launches:** 3% of launches fail after 15 minutes and are billed for those 15 minutes. Their jobs go back to the queue at their original place.
- **A14. Terminate always works** and stops billing at once. The brief lists no failure for it.
- **A15. Interruptible nodes are not used.** They are optional in the brief, and losing work conflicts with "start within 10 minutes" and "don't page us". Noted as a next step for `low` priority jobs.

### Scheduling

- **A16. High priority affects order only.** It never stops a running job. Jobs can run for days, and stopping them wastes money that has already been spent.
- **A17. Aging:** a waiting job moves up one priority level for every 60 minutes it waits, so `low` jobs can't wait forever.
- **A18. Fair share:** within the same priority, the team with the fewest recent GPU-hours goes first. Recent use decays with a 24-hour half-life, so a busy day doesn't penalise a team all week.
- **A19. No backfilling past the head of the queue,** except that a job may skip ahead when the job in front can't be placed and the skipping job fits on a node that is already up. This avoids leaving paid GPUs idle without delaying the job in front.

### Cost

- **A20. Prices** are per node-hour, billed per second, with a 10-minute minimum per node.
- **A21. A job's usage cost** is its GPUs × hours run × the per-GPU price of its node. GPU-hours are GPUs requested × hours run, as the brief defines.
- **A22. Idle cost** (boot time, unused GPUs, idle time before reaping) goes to the team that held the node. Isolation makes that team the only possible user of that capacity, so they are accountable.
- **A23. Never-ready launches** go to a `platform-overhead` line, because no team could have avoided them.
- **A24. Cost in a time window** counts only the part of each billing period inside the window. The 10-minute minimum is charged at the node's end time.
- **A25. Currency** is unnamed in the brief; amounts are shown as plain numbers.

### Restart

- **A26. Simulated time resumes where it stopped.** The fake provider keeps its own saved state, acting as an outside system, so nodes keep billing while the broker is down (as the brief says).
- **A27. On restart, unknown provider nodes are terminated,** and nodes we track but the provider doesn't know are marked gone, with their jobs re-queued.

### Trace data

- **A28. Times with an offset** (+01:00, -07:00) are real offsets and are converted to UTC. Rows are then sorted by time.
- **A29. Rows identical to the second** in every field are client retries and are submitted once, using an idempotency key built from the row.
- **A30. Failed and cancelled rows** run for `actual_minutes` and then end with that status. They count for cost and wait time, as the brief says.
- **A31. Wait time** is from submit to start of running, and includes node boot time.

### Retrieval

- **A32. Logs with the same resolution share a cause.** The expected answers in the question file follow this pattern.
- **A33. Logs with an empty resolution** are still returned, because they are real past cases. Their fix is marked "none recorded", with a suggestion from similar logs marked "inferred".
- **A34. INFO, DEBUG and WARN lines are noise** for finding the cause. They appear in logs of every cause. Error lines carry the signal.
- **A35. Secrets in logs** (`Bearer …`, `…PASSWORD=…`) are redacted before indexing and in every response, even though these are fake.
- **A36. A question with no good match returns an empty list,** not the closest wrong answer. A confident wrong fix is worse than none.

Record your start time before writing code. The submission asks for start, finish, hours worked and the AI tools used.
