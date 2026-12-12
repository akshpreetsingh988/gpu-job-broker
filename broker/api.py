"""HTTP API (requirement 9). Interactive docs are served at /docs.

Run it:   uv run python -m broker.api        (or: uvicorn broker.api:create_default_app --factory)

Times are ISO 8601 in UTC, such as "2025-03-03T09:00:00Z". A time without an
offset is read as UTC. The clock is simulated: it moves only when you call
POST /clock/advance, so nothing happens on its own between requests.

Requests run one at a time under a lock, and state is saved to SQLite after
every request that changes something, before the response is sent.
"""

from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .costs import cost_report
from .engine import Engine
from .errors import BrokerError, IdempotencyConflict, InvalidJob, InvalidTransition, JobNotFound
from .models import Config, Job, JobStatus, Node
from .store import BrokerStore, open_engine
from retrieval.index import FailureIndex

DEFAULT_START = "2025-03-03T00:00:00Z"  # start of the trace week


# ----------------------------------------------------------------- time

def iso(t: int | None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def parse_time(value: str) -> int:
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise InvalidJob(f"not an ISO 8601 time: {value!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


# ----------------------------------------------------------- request bodies

class SubmitJob(BaseModel):
    team: str = Field(examples=["vision"])
    gpus: int = Field(description="1, 2, 4 or 8", examples=[2])
    estimated_minutes: int = Field(gt=0, examples=[60])
    priority: str = Field("normal", description="low, normal or high")
    simulated_minutes: int | None = Field(
        None, gt=0,
        description="Simulation only: the clock ends the job after this many minutes of running. "
                    "If left out, the job runs until POST /jobs/{id}/complete or cancel.")
    simulated_outcome: str = Field("succeeded", description="Simulation only: succeeded, failed or cancelled")


class CompleteJob(BaseModel):
    outcome: str = Field("succeeded", description="succeeded or failed")


class SearchFailures(BaseModel):
    query: str = Field(description="A failed job's log, or a question in plain words",
                       examples=["my training job died, GPU memory exhausted"])
    k: int = Field(5, ge=1, le=20, description="How many results at most")


class AdvanceClock(BaseModel):
    minutes: float | None = Field(None, gt=0, description="Move forward this many minutes")
    to: str | None = Field(None, description="Or move to this time (ISO 8601)")


# ------------------------------------------------------------ responses

def job_json(engine: Engine, job: Job) -> dict[str, Any]:
    start = job.started_at if job.started_at is not None else (job.ended_at or engine.now)
    return {
        "id": job.id,
        "team": job.team,
        "gpus": job.gpus,
        "estimated_minutes": job.estimated_minutes,
        "priority": job.priority.name.lower(),
        "status": job.status.value,
        "idempotency_key": job.client_key,
        "node_id": job.node_id,
        "submitted_at": iso(job.submitted_at),
        "started_at": iso(job.started_at),
        "ended_at": iso(job.ended_at),
        "wait_seconds": start - job.submitted_at,
        "simulated_minutes": job.sim_minutes,
    }


def node_json(engine: Engine, node: Node) -> dict[str, Any]:
    return {
        "id": node.id,
        "type": node.type,
        "gpus": node.gpus,
        "free_gpus": engine.free_gpus(node),
        "state": node.state.value,
        "team": node.team,
        "job_ids": [j.id for j in engine.jobs_on(node)],
        "launched_at": iso(node.launched_at),
        "ready_at": iso(node.ready_at),
        "ended_at": iso(node.ended_at),
        "idle_since": iso(node.idle_since),
        "cost_so_far": round(engine.provider.node_cost(node.id), 4),
    }


ERROR_STATUS = {InvalidJob: 422, IdempotencyConflict: 409, JobNotFound: 404, InvalidTransition: 409}


# ------------------------------------------------------------------ app

def create_app(engine: Engine, store: BrokerStore | None = None,
               failure_index: FailureIndex | None = None) -> FastAPI:
    lock = threading.RLock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if store is not None:
            store.close()

    app = FastAPI(
        title="GPU Job Broker",
        description="Places GPU jobs on rented nodes, controls cost, reports cost per team. "
                    "The clock is simulated: use POST /clock/advance to move time.",
        lifespan=lifespan,
    )
    app.state.engine = engine

    def read(fn):
        with lock:
            return fn()

    def change(fn):
        """Run a change, then save before answering, so an answered request is never lost."""
        with lock:
            result = fn()
            if store is not None:
                store.save(engine)
            return result

    @app.exception_handler(BrokerError)
    async def broker_error(request: Request, exc: BrokerError) -> JSONResponse:
        status = next((s for cls, s in ERROR_STATUS.items() if isinstance(exc, cls)), 400)
        detail = exc.args[0] if exc.args else type(exc).__name__
        return JSONResponse({"error": type(exc).__name__, "detail": detail}, status_code=status)

    @app.get("/health")
    def health():
        return {"status": "ok", "now": iso(engine.now)}

    # --- jobs ---

    @app.post("/jobs", status_code=201)
    def submit_job(body: SubmitJob, response: Response,
                   idempotency_key: str | None = Header(None, description="Same key and body again returns the same job")):
        """Submit a job. 201 if created; 200 with the existing job if the key was used
        before with the same body; 409 if it was used with a different body."""
        def do():
            job, created = engine.submit(
                body.team, body.gpus, body.estimated_minutes, body.priority,
                client_key=idempotency_key, sim_minutes=body.simulated_minutes,
                sim_outcome=body.simulated_outcome)
            response.status_code = 201 if created else 200
            return job_json(engine, job)
        return change(do)

    @app.get("/jobs")
    def list_jobs(status: str | None = Query(None), team: str | None = Query(None)):
        def do():
            jobs = [j for j in engine.jobs.values()
                    if (status is None or j.status.value == status) and (team is None or j.team == team)]
            return [job_json(engine, j) for j in jobs]
        return read(do)

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str):
        return read(lambda: job_json(engine, engine.get(job_id)))

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str):
        """Cancel a queued or running job. 409 if it has already ended."""
        return change(lambda: job_json(engine, engine.cancel(job_id)))

    @app.post("/jobs/{job_id}/complete")
    def complete_job(job_id: str, body: CompleteJob | None = None):
        """Report that a running job ended: succeeded or failed."""
        outcome = body.outcome if body else "succeeded"
        try:
            outcome = JobStatus(outcome)
        except ValueError:
            raise InvalidTransition(f"outcome must be succeeded or failed, got {outcome!r}") from None
        return change(lambda: job_json(engine, engine.complete(job_id, outcome)))

    # --- queue, nodes, cost ---

    @app.get("/queue")
    def queue():
        """Waiting jobs in the order the scheduler would consider them now. Jobs that
        already hold GPUs on a booting node are included, marked with their node_id."""
        return read(lambda: [dict(job_json(engine, j), position=i + 1) for i, j in enumerate(engine.queue())])

    @app.get("/nodes")
    def nodes(include_ended: bool = Query(False)):
        def do():
            found = engine.nodes.values() if include_ended else engine.alive_nodes()
            return [node_json(engine, n) for n in found]
        return read(do)

    @app.get("/reports/cost")
    def report(start: str | None = Query(None, description="ISO 8601; default: the beginning"),
               end: str | None = Query(None, description="ISO 8601; default: now")):
        """GPU-hours and cost per team in the window (start, end]. Usage and idle shares
        add up to the provider's bill; platform overhead is listed separately."""
        def do():
            lo = parse_time(start) if start else -1
            hi = parse_time(end) if end else engine.now
            data = cost_report(engine, lo, hi).to_dict()
            data["window"] = {"start": iso(max(lo, 0)) if start else None, "end": iso(min(hi, engine.now))}
            return data
        return read(do)

    # --- simulated clock ---

    @app.get("/clock")
    def clock():
        return {"now": iso(engine.now)}

    @app.post("/clock/advance")
    def advance(body: AdvanceClock):
        """Move simulated time forward, by `minutes` or `to` a time. Everything due on the
        way happens: nodes boot, jobs end, idle nodes are stopped."""
        def do():
            if (body.minutes is None) == (body.to is None):
                raise InvalidJob("give exactly one of minutes or to")
            target = engine.now + round(body.minutes * 60) if body.minutes else parse_time(body.to)
            if target < engine.now:
                raise InvalidTransition(f"cannot move the clock back to {iso(target)}")
            engine.advance_to(target)
            return {"now": iso(engine.now)}
        return change(do)

    # --- failure search (role track) ---

    if failure_index is not None:
        @app.post("/failures/search")
        def search_failures(body: SearchFailures):
            """Given a failed job's log or a question, return the most similar past failures
            and their fixes. Returns an empty list when nothing is a confident match.
            Secrets in logs are redacted. A fix suggested from similar failures (where none
            was recorded) is marked `suggestion_type: inferred`."""
            found = failure_index.search(body.query, k=body.k)
            return {
                "results": found.results,
                "matched_concepts": found.matched_concepts,
                "confident_match": found.answered,
            }

    return app


def create_default_app() -> FastAPI:
    """App with state in SQLite files. Settings come from environment variables."""
    engine, store = open_engine(
        os.environ.get("BROKER_DB", "data/broker.db"),
        os.environ.get("PROVIDER_DB", "data/provider.db"),
        Config(policy=os.environ.get("BROKER_POLICY", "fair"),
               idle_timeout_minutes=int(os.environ.get("BROKER_IDLE_MINUTES", "10"))),
        start_time=parse_time(os.environ.get("BROKER_START", DEFAULT_START)),
    )
    index = FailureIndex.from_jsonl(os.environ.get("FAILURE_LOGS", "docs/01b_failure_logs.jsonl"))
    return create_app(engine, store, index)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("broker.api:create_default_app", factory=True,
                host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")))
