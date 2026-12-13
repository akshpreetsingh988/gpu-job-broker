# Plan: Shared GPU Job Broker

Status: built. This was the plan written before coding; where the build changed it, the plan was updated, and the README describes the result. Not built: Docker, interruptible nodes, team-demand node sizing (see README, "What I cut").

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
- **Stricter option (next step):** never reuse a node across teams, so each team gets fresh nodes. This would be one setting, and the replay could show what it costs. We don't build a "wipe" step: the provider is fake, so there would be nothing real to wipe or verify.

### 4.2 Placement and node size

1. Put the job on a node owned by the same team that has enough free GPUs. Prefer the fullest node (best fit), so other nodes can empty out and be reaped.
2. Otherwise reuse an empty, ready node that fits.
3. Otherwise launch the cheapest node type that fits: 1 GPU → gpu-s; 2 or 4 → gpu-m; 8 → gpu-l.
4. Nodes that are still booting count as capacity, so we don't launch twice for the same job.
5. At the 10-node cap, the job waits.
6. **Skipping ahead (backfill):** a job further back may start before the job at the front only if it fits on a node that is already up. This avoids leaving paid GPUs idle.
7. **No starvation:** once the front job has waited longer than a configurable limit (default 30 minutes), skipping ahead stops. Nodes then empty out, get reaped, and free a slot for the front job. The trace has 53 jobs that need 8 GPUs, and without this rule a steady flow of small jobs could keep them waiting.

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

- A node is terminated after N minutes in a row with no jobs. N is configurable, default 10. The timer starts when the last job leaves the node and resets when a new job arrives.
- **Why 10 minutes.** Shutting a node down and launching a new one later costs about 4–8 minutes of billed boot time, possibly the 10-minute minimum charge, and 4–8 minutes of waiting for the user. That is roughly 6–10 minutes of the node's price. The standard rule for this kind of choice ("ski rental") is to wait about as long as a restart would cost; this never pays more than twice the best possible choice. Idle cost and restart cost both scale with the node's price, so the same N fits every node type.
- **Billing minimum.** The provider charges at least 10 minutes per node, however short its life, and the cost model applies that on its own. The reaper also skips nodes younger than 10 minutes, because that time is paid for already. At the default N this never triggers (a node is at least 14 minutes old before it can be idle for 10); it matters only if N is set lower.
- **Evidence.** The replay runs with N = 0, 5, 10 and 20 and reports total cost and p90 wait for each.

### 4.7 Cost attribution (requirement 6)

**There is one real cost: the node bill.** A node's bill is its hourly price × billable hours, and billable hours are the longer of its actual life and 10 minutes. Everything below is a way of splitting that bill, not an extra cost added on top.

- **Usage share:** GPUs requested × hours run × per-GPU price of that node.
- **Idle share:** the rest of the node's bill, meaning boot time, unused GPUs, idle time before reaping, and any top-up to the 10-minute minimum. A node belongs to one team while it serves that team (section 4.1), so that team gets this share. This answers Finance's "who is accountable?"
- **Overhead:** launches that never became ready go to a `platform-overhead` line, because no team caused them.
- **Time windows:** the report shows usage and idle shares per team for any window. Each period of billed time counts only for the part that falls inside the window. The top-up to the 10-minute minimum is added when the node terminates.
- **Check:** a test asserts that all teams' shares plus overhead add up exactly to the provider's total bill. Nothing is counted twice or left out.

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
| Identical rows, to the second | 13 groups | Submit once (A29). They match in every field, including `actual_minutes`, which two separate jobs would not. The replay also reports results without deduplication |
| `gpus = 3` | 1 | Reject and report (A6) |
| `gpus = 16` | 1 | Reject and report: no node has 16 GPUs (A6) |
| Very long runs (2783 and 2880 min, estimate 240) | 2 | Keep. Jobs may run for days, and the scheduler only sees the estimate |
| Failed and cancelled rows | 49 | End them at `actual_minutes` with that status, as the brief says |

The replay prints every row it changed or rejected.

## 7. Retrieval track (about 45 minutes)

**Approach: BM25 keyword search, written by hand (about 40 lines), plus cleaning and query expansion.** It runs offline with no model download and no API key, and every part can be explained in the interview.

1. **Clean logs by evidence, not by severity.** Redact secrets first, then replace numbers in each line with a placeholder to get its pattern. Drop patterns seen with **3 or more different causes**, because they say nothing about the cause. In this data that drops the heartbeat, epoch, config, scheduler, deprecated-flag and slow-dataloader lines (seen with all 9 causes) and the redacted secret lines (seen with 3). "INFO retrying" (2 causes) is kept. The first idea, "most causes", would have kept the secret lines, and "bearer" would then have pulled token questions towards unrelated logs. The original log is still stored and returned, redacted.
2. **Redact secrets.** Strip `Authorization: Bearer …` and `*_PASSWORD=…` before indexing and before returning results. Six logs contain example ones.
3. **Tokenize.** Lowercase, split on punctuation, `snake_case` and `camelCase`, and keep numbers such as `137` and `401`.
4. **Index the log and its resolution text.** The resolution is plain English ("disk full", "token expired"), which helps everyday-language questions.
5. **Expand queries with concept groups,** not per-question rules. For example:
   - memory exhausted / exit code 137 → `oom`, `out of memory`, `oomkilled`
   - blew up / infinite → `nan`, `diverged`
   - communicator / all-reduce / hangs → `nccl`
   - taken back / vanished → `reclaim`, `termination notice`
6. **Boost by cause, as a measured option.** Logs with the same resolution text are treated as one cause group (A32). After the first ranking, logs in the best-matching group get a boost. The boost is a setting, and the evaluation reports scores with and without it; it stays only if it helps. Logs with no resolution (F910–F912) are expected answers for Q05, so they must rank well on their own log text, not through a group.
7. **Logs with no resolution (F910–F912).** Return them with `resolution: "none recorded"`. A fix suggested from similar logs goes in a separate `suggested_resolution` field with `suggestion_type: "inferred"`. It is never shown as the fix that solved that failure.
8. **Same log, different fixes (F900 / F901).** Return both and flag the conflict.
9. **No-answer detection.** If the best score is below a threshold, or no domain term matched, return an empty list. The threshold is a setting, chosen from the labelled questions with a safety margin, not fitted exactly. Only 6 of the 24 questions have no answer, and unseen questions will test this.

**Evaluation:** `python -m retrieval.evaluate` prints p@3, p@5, and no-answer accuracy, for the full method, without the cause boost, and without concepts. **Overfitting risk:** the concept groups were written while looking at all 24 labelled questions, so a half-and-half split of those 24 would prove nothing. Instead, [retrieval/extra_queries.jsonl](retrieval/extra_queries.jsonl) holds 27 questions written afterwards, with new wording, pasted logs (with noise and a fake secret) and hard no-answer questions. It is a sanity check, not a true held-out set, and the README says so.

**Result:** P@3 = P@5 = 1.0 and no-answer accuracy 1.0 on both sets. Without the cause boost: 0.98 / 0.98. Without concepts: 0.67 / 0.67, because many real questions then score below the no-answer threshold. The threshold is 6.0: on the 51 questions, no-answer questions score at most 4.07 and answerable ones at least 11.0.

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
| 2:45–3:00 | Trace replay, FIFO comparison, idle timeout N = 0/5/10/20, README analysis | "Replay trace and compare policies" |
| extra | Dockerfile, interruptible nodes, packing at the cap, stricter isolation setting (no reuse across teams) | — |

Fair share (4.5) is built into the scheduler from the start, because the comparison only needs a switch between two ordering functions.

## 10. Tests (pytest, all in simulated time)

- Same idempotency key and same request twice → one job. Same key, different request → 409 Conflict.
- A big job at the front is not skipped forever by a stream of small jobs.
- Job placed on an existing node with free GPUs; new node launched when none fits.
- Burst of `CapacityUnavailable` → jobs wait, no crash, and they run once capacity returns.
- Node that never becomes ready → jobs re-queued after 15 minutes.
- Never more than 10 nodes alive.
- Idle node reaped after N minutes in a row with no jobs; the timer resets when a job arrives.
- Cancel while queued and while running; GPUs are freed.
- Two teams never share a node at the same time (checked across the whole replay).
- Restart halfway gives the same result as an uninterrupted run.
- Cost: hand-computed example, including the 10-minute minimum and idle time.
- Cost: all teams' shares plus overhead equal the provider's total bill, checked across the whole replay.
- Retrieval: p@3 and p@5 above a threshold; no-answer questions return nothing; secrets are not in responses.

## 11. Dependencies

`fastapi`, `uvicorn`, `pytest`, `httpx` (for API tests). Everything else uses the standard library: `sqlite3`, `heapq`, `csv`, `json`, `random`.

## 12. Decisions made

1. `gpus = 3` and `gpus = 16`: rejected (assumption A6).
2. Idle timeout N: configurable, default 10 minutes (assumption A10).
3. Docker: optional, built only after the service and tests work.
4. Python 3.12 in a virtual environment, managed with `uv`.
5. After an outside review: adopted 409 for a reused key with a different request, a no-starvation rule, the one-bill cost model with a bill-adds-up test, separate recorded and inferred fixes, and a configurable no-match threshold. Kept, with reasons, A8 (reuse after empty), A29 (deduplicate rows), A32 (cause groups, now measured) and A34 (now decided by evidence rather than severity).

## 13. Assumptions

The brief asks us to write down every assumption where something is unclear. Each one states the reason.

### Jobs and the API

- **A1. Idempotency keys.** A key is unique per team, not globally, so two teams can't clash by picking the same key. The same key with the same request returns the original job (HTTP 200). The same key with a different request returns 409 Conflict. Silently returning the old job would hide a bug in the client. We store a hash of the request next to the key to tell the two apart.
- **A2. Requests without a key** always create a new job. The key is the client's protection, and the brief says "client-supplied".
- **A3. Estimates are required** and must be positive. The scheduler sees only the estimate; it never sees the actual duration (as the brief says).
- **A4. A job ends** in one of two ways: a `POST /jobs/{id}/complete` call, or the simulated clock reaching the job's simulated duration. In the API, a job may carry an optional `simulated_minutes` for demos; without it, the job runs until completed or cancelled. In the replay, the duration is `actual_minutes`.
- **A5. A job that runs past its estimate is not killed.** Killing it would waste the work already paid for. Overruns are reported so teams can improve their estimates.
- **A6. Only 1, 2, 4 or 8 GPUs are valid.** Other values are rejected with an error that lists the valid ones, both in the API and in the replay.
  - 16 GPUs can never run, because the largest node has 8. Accepting it would leave the job queued forever.
  - 3 GPUs breaks the contract in the brief. Accepting it silently would hide a client bug; a clear error lets the team fix it and resubmit at once.
  - The replay behaves like the API, so the analysis shows how the real service would act.
  - The trace has one row with 3 and one with 16, out of 494. The replay lists both as rejected. Rounding 3 up to 4 would also be defensible; it is a one-line change.
- **A7. Cancelling a running job** frees its GPUs at once. The team is charged for the time it ran. A cancelled queued job costs nothing.

### Nodes and the provider

- **A8. Team isolation:** one team per node at a time. An empty node may then serve another team; we assume it is wiped between tenants. The brief says "at the same time", so reuse in sequence is allowed.
- **A9. Node type choice:** the cheapest type that fits one job. 1 GPU → gpu-s; 2 or 4 → gpu-m; 8 → gpu-l. Several jobs from one team may share a node when it has free GPUs.
- **A10. Idle timeout.** A node is reaped after 10 minutes in a row with no jobs (configurable). The timer starts when the last job leaves the node. Ten minutes is about what a restart costs (boot billing, the minimum charge and the user's wait); section 4.6 explains this, and the replay tests N = 0, 5, 10 and 20. The provider's 10-minute minimum charge is a separate billing rule and is applied whatever the node's life.
- **A11. Booting and pending nodes count** toward the 10-node limit, because the provider bills them from launch.
- **A12. Capacity failures come in bursts.** The fake provider switches between a normal state and an outage state, per node type, with a fixed random seed so runs repeat exactly. The rates are our own choice and are documented in the config.
- **A13. Never-ready launches:** 3% of launches fail after 15 minutes and are billed for those 15 minutes. Their jobs go back to the queue at their original place.
- **A14. Terminate always works** and stops billing at once. The brief lists no failure for it.
- **A15. Interruptible nodes are not used.** They are optional in the brief, and losing work conflicts with "start within 10 minutes" and "don't page us". Noted as a next step for `low` priority jobs.

### Scheduling

- **A16. High priority affects order only.** It never stops a running job. Jobs can run for days, and stopping them wastes money that has already been spent.
- **A17. Aging:** a waiting job moves up one priority level for every 60 minutes it waits, so `low` jobs can't wait forever.
- **A18. Fair share:** within the same priority, the team with the fewest recent GPU-hours goes first. Recent use decays with a 24-hour half-life, so a busy day doesn't penalise a team all week.
- **A19. Limited backfilling.** A job may skip ahead of the front job only if it fits on a node that is already up, so paid GPUs don't sit idle. Once the front job has waited longer than a limit (default 30 minutes, configurable), skipping stops until it starts. Without this, a stream of small jobs could keep a big job waiting forever.

### Cost

- **A20. Prices** are per node-hour, billed per second, with a 10-minute minimum per node. A node's bill is its price × the longer of its actual life and 10 minutes. This bill is the only real cost; A21 and A22 split it and never add to it.
- **A21. A job's usage share** is its GPUs × hours run × the per-GPU price of its node. GPU-hours are GPUs requested × hours run, as the brief defines.
- **A22. The idle share** is the rest of the node's bill: boot time, unused GPUs, idle time before reaping, and any top-up to the minimum. It goes to the team that held the node. Isolation makes that team the only possible user of that capacity, so they are accountable. A test checks that all shares add up exactly to the total bill.
- **A23. Never-ready launches** go to a `platform-overhead` line, because no team could have avoided them.
- **A24. Cost in a time window** counts only the part of each billed period that falls inside the window. The top-up to the 10-minute minimum is added when the node terminates, so it falls in the window that contains the termination.
- **A25. Currency** is unnamed in the brief; amounts are shown as plain numbers.

### Restart

- **A26. Simulated time resumes where it stopped.** The fake provider keeps its own saved state, acting as an outside system, so nodes keep billing while the broker is down (as the brief says).
- **A27. On restart, the broker's records are matched to the provider's.** A node the provider has but we don't know (launched just before a crash) is terminated so it stops billing; its cost counts as platform overhead. A node we think is alive but the provider has ended is marked ended. Its running jobs are marked failed, because their work is lost and the client must decide whether to resubmit. Jobs that were only waiting for it to boot go back to the queue, as they lost nothing. The broker saves after each request in one transaction, and the provider saves after each launch and terminate in its own file, as a real provider would.

### Trace data

- **A28. Times with an offset** (+01:00, -07:00) are real offsets and are converted to UTC. Rows are then sorted by time.
- **A29. Rows identical in every field are duplicate records** and are submitted once, using an idempotency key built from the row. The evidence: the 13 duplicate groups also match in `actual_minutes`, which two separate jobs would not, and the brief says the data is deliberately imperfect. The CSV has no job id to check against, so the replay also reports results without deduplication.
- **A30. Failed and cancelled rows** run for `actual_minutes` and then end with that status. They count for cost and wait time, as the brief says.
- **A31. Wait time** is from submit to start of running, and includes node boot time.

### Retrieval

- **A32. Logs with the same resolution text share a cause.** In this data each resolution names its cause ("Scratch disk full: …", "Service token expired: …"), and each of the 9 causes has exactly 6 logs. The resolution is part of the failure records, not the answer labels; `expected_ids` is used only for evaluation. The cause boost built on this is a setting, kept only if the evaluation shows it helps.
- **A33. Logs with an empty resolution** are still returned, because they are real past cases. Their `resolution` is "none recorded". A fix suggested from similar logs goes in a separate `suggested_resolution` field marked `suggestion_type: "inferred"`, and is never presented as what fixed that failure.
- **A34. Line patterns seen with 3 or more different causes are noise.** The rule is based on evidence, not severity. Secrets are redacted first, so lines that differ only in a token's value count as one pattern. In this data that drops every INFO, DEBUG and WARN pattern except "INFO retrying" (seen with 2 causes). A WARN line that pointed to one cause would be kept. The original log is always kept and returned, with secrets removed.
- **A35. Secrets in logs** (`Bearer …`, `…PASSWORD=…`) are redacted before indexing and in every response, even though these are fake.
- **A36. A question with no good match returns an empty list,** not the closest wrong answer. A confident wrong fix is worse than none. The threshold is a setting, chosen from the labelled questions with a safety margin. Only 6 questions have no answer, so fitting the threshold exactly to them would overfit.

Record your start time before writing code. The submission asks for start, finish, hours worked and the AI tools used.
