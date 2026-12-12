"""The broker engine: accepts jobs, places them on nodes, starts and stops nodes.

How time moves
--------------
There is no separate event queue. Every future event can be worked out from the
current state: a booting node's ready time (from the provider), a running job's
end time, an idle node's reap time, and the end of a launch back-off. `advance_to`
repeatedly jumps the clock to the earliest of these and processes it. Because the
state *is* the event list, nothing extra needs saving for a restart.

One scheduling pass (`schedule`)
--------------------------------
1. Take the waiting jobs that hold no node, and pick them one at a time in queue
   order (scheduler.py). Fair share is updated after each pick.
2. Place each job (PLAN.md 4.2): a node of the same team with room, else an empty
   node, else launch the cheapest node type that fits.
3. The first job that cannot be placed is the "head". If it is blocked by the
   10-node limit, later jobs may still use nodes that are already up (backfill),
   but only until the head has waited `starvation_minutes` (A19).
4. If the head is blocked by the node limit, empty nodes that nobody in the queue
   could use are terminated at once, to free a slot for it.
5. The idle reaper terminates nodes that have been empty for `idle_timeout_minutes`.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable

from .clock import SimClock
from .errors import IdempotencyConflict, InvalidJob, InvalidTransition, JobNotFound
from .models import (
    NODE_TYPES,
    TERMINAL_STATUSES,
    VALID_GPUS,
    Config,
    Job,
    JobStatus,
    Node,
    NodeState,
    Priority,
)
from .provider import CapacityUnavailable, FakeProvider
from .scheduler import order_key, team_usage

# Node types to try for a job, cheapest first. If one is out of capacity,
# a larger one is tried so the job can still start (PLAN.md 4.3).
LAUNCH_ORDER = ["gpu-s", "gpu-m", "gpu-l"]

PLACED, BLOCKED_BY_CAP, BLOCKED_BY_PROVIDER = "placed", "cap", "provider"


class Engine:
    def __init__(self, clock: SimClock, provider: FakeProvider, config: Config | None = None) -> None:
        self.clock = clock
        self.provider = provider
        self.config = config or Config()
        self.jobs: dict[str, Job] = {}
        self.nodes: dict[str, Node] = {}
        self.job_seq = 0
        # Node type -> (time a launch may be retried, consecutive failures).
        self.backoff: dict[str, tuple[int, int]] = {}
        self.stats: Counter[str] = Counter()
        # Optional check run after every step and submit; the replay uses it to verify
        # the node limit and team isolation at every event, not only at the end.
        self.on_step: Callable[[Engine], None] | None = None
        # Indexes, rebuilt from jobs by `rebuild_indexes` after loading.
        self._keys: dict[tuple[str, str], str] = {}
        self._node_jobs: dict[str, set[str]] = {}

    @property
    def now(self) -> int:
        return self.clock.now

    # ------------------------------------------------------------------ API

    def submit(
        self,
        team: str,
        gpus: int,
        estimated_minutes: int,
        priority: Priority | str = Priority.NORMAL,
        client_key: str | None = None,
        sim_minutes: int | None = None,
        sim_outcome: JobStatus | str = JobStatus.SUCCEEDED,
    ) -> tuple[Job, bool]:
        """Add a job. Returns (job, created). created is False for a repeated key (A1)."""
        team = (team or "").strip()
        if not team:
            raise InvalidJob("team is required")
        if gpus not in VALID_GPUS:
            raise InvalidJob(f"gpus must be one of {list(VALID_GPUS)}, got {gpus}")
        if estimated_minutes <= 0:
            raise InvalidJob("estimated_minutes must be positive")
        try:
            priority = priority if isinstance(priority, Priority) else Priority.parse(priority)
            sim_outcome = JobStatus(sim_outcome)
        except ValueError as e:
            raise InvalidJob(str(e)) from None
        if sim_outcome not in TERMINAL_STATUSES:
            raise InvalidJob("sim_outcome must be succeeded, failed or cancelled")
        if sim_minutes is not None and sim_minutes <= 0:
            raise InvalidJob("sim_minutes must be positive")

        request_hash = _hash_request(team, gpus, estimated_minutes, priority)
        if client_key is not None:
            existing_id = self._keys.get((team, client_key))
            if existing_id is not None:
                existing = self.jobs[existing_id]
                if existing.request_hash != request_hash:
                    raise IdempotencyConflict(
                        f"key {client_key!r} was already used by job {existing_id} with a different request"
                    )
                return existing, False

        self.job_seq += 1
        job = Job(
            id=f"j-{self.job_seq:05d}",
            team=team,
            gpus=gpus,
            estimated_minutes=estimated_minutes,
            priority=priority,
            submitted_at=self.now,
            client_key=client_key,
            request_hash=request_hash,
            sim_minutes=sim_minutes,
            sim_outcome=sim_outcome,
        )
        self.jobs[job.id] = job
        if client_key is not None:
            self._keys[(team, client_key)] = job.id
        self.schedule()
        if self.on_step is not None:
            self.on_step(self)
        return job, True

    def get(self, job_id: str) -> Job:
        try:
            return self.jobs[job_id]
        except KeyError:
            raise JobNotFound(job_id) from None

    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.is_terminal:
            raise InvalidTransition(f"job {job_id} is already {job.status}")
        self._finish(job, JobStatus.CANCELLED)
        self.schedule()
        return job

    def complete(self, job_id: str, outcome: JobStatus | str = JobStatus.SUCCEEDED) -> Job:
        """A client reports that its running job ended (A4)."""
        job = self.get(job_id)
        outcome = JobStatus(outcome)
        if outcome not in (JobStatus.SUCCEEDED, JobStatus.FAILED):
            raise InvalidTransition("outcome must be succeeded or failed; use cancel to cancel")
        if job.status is not JobStatus.RUNNING:
            raise InvalidTransition(f"job {job_id} is {job.status}, not running")
        self._finish(job, outcome)
        self.schedule()
        return job

    def queue(self) -> list[Job]:
        """Waiting jobs in the order they would be considered now."""
        usage = team_usage(self.jobs.values(), self.now, self.config)
        waiting = [j for j in self.jobs.values() if j.status is JobStatus.QUEUED]
        return sorted(waiting, key=lambda j: order_key(j, self.now, self.config, usage))

    def alive_nodes(self) -> list[Node]:
        return [n for n in self.nodes.values() if n.is_alive]

    def jobs_on(self, node: Node) -> list[Job]:
        """Jobs running on the node, or holding GPUs on it while it boots."""
        return [self.jobs[jid] for jid in sorted(self._node_jobs.get(node.id, ()))]

    def free_gpus(self, node: Node) -> int:
        return self._free_gpus(node) if node.is_alive else 0

    # ------------------------------------------------------------- time

    def advance_to(self, t: int) -> None:
        """Move simulated time to t, handling every event on the way."""
        if t < self.now:
            raise ValueError(f"cannot go back in time from {self.now} to {t}")
        while True:
            nxt = self.next_event_time()
            if nxt is None or nxt > t:
                break
            self.clock.advance_to(nxt)
            self.step()
        self.clock.advance_to(t)
        self.step()

    def run_until_idle(self, limit: int | None = None) -> None:
        """Advance until nothing more will happen (or until `limit`). Used by the replay."""
        while (nxt := self.next_event_time()) is not None and (limit is None or nxt <= limit):
            self.clock.advance_to(nxt)
            self.step()

    def next_event_time(self) -> int | None:
        now = self.now
        times: list[int] = []
        for node in self.alive_nodes():
            if node.state is NodeState.BOOTING:
                t = self.provider.next_change(node.id)
                if t is not None:
                    times.append(t)
            elif node.team is None and node.idle_since is not None:
                times.append(self._reap_time(node))
        for job in self.jobs.values():
            end = self._sim_end(job)
            if end is not None:
                times.append(end)
        if any(j.status is JobStatus.QUEUED and j.node_id is None for j in self.jobs.values()):
            times.extend(retry_at for retry_at, _ in self.backoff.values())
        future = [t for t in times if t > now]
        return min(future) if future else None

    def step(self) -> None:
        """Handle everything due at the current time, then schedule."""
        self._poll_booting_nodes()
        for job in list(self.jobs.values()):
            end = self._sim_end(job)
            if end is not None and end <= self.now:
                self._finish(job, job.sim_outcome)
        self.schedule()
        if self.on_step is not None:
            self.on_step(self)

    # ------------------------------------------------------- scheduling

    def schedule(self) -> None:
        cfg = self.config
        waiting = [j for j in self.jobs.values() if j.status is JobStatus.QUEUED and j.node_id is None]
        usage = team_usage(self.jobs.values(), self.now, cfg) if waiting else {}
        head: Job | None = None
        head_reason = None

        while waiting:
            job = min(waiting, key=lambda j: order_key(j, self.now, cfg, usage))
            waiting.remove(job)
            if head is not None and head_reason == BLOCKED_BY_CAP and self._starving(head):
                break  # A19: stop skipping ahead; let nodes drain for the head job
            result = self._place(job)
            if result == PLACED:
                usage[job.team] = usage.get(job.team, 0.0) + job.gpus * job.estimated_minutes / 60
            elif head is None:
                head, head_reason = job, result

        if head_reason == BLOCKED_BY_CAP and self._free_slot_for_waiting_job():
            self.schedule()  # a slot is free now; place the waiting jobs again
            return
        self._reap_idle_nodes()

    def _starving(self, job: Job) -> bool:
        return self.now - job.submitted_at >= self.config.starvation_minutes * 60

    def _place(self, job: Job) -> str:
        # 1. A node already up (or booting) with room: same team first, then empty ones (A8).
        candidates = [
            n for n in self.alive_nodes()
            if n.team in (None, job.team) and self._free_gpus(n) >= job.gpus
        ]
        if candidates:
            node = min(candidates, key=lambda n: (
                n.team != job.team,  # same team before empty nodes
                n.state is not NodeState.READY,  # ready before booting
                self._free_gpus(n) - job.gpus,  # best fit
                n.id,
            ))
            self._assign(job, node)
            return PLACED

        # 2. Launch a node, if the 10-node limit allows (A11).
        if len(self.alive_nodes()) >= self.config.max_nodes:
            return BLOCKED_BY_CAP
        for node_type in LAUNCH_ORDER:
            if NODE_TYPES[node_type].gpus < job.gpus or self._backing_off(node_type):
                continue
            try:
                node_id = self.provider.launch_node(node_type)
            except CapacityUnavailable:
                self._record_launch_failure(node_type)
                continue
            self.backoff.pop(node_type, None)
            self.stats["launches"] += 1
            node = Node(id=node_id, type=node_type, launched_at=self.now, launched_for=job.team)
            self.nodes[node_id] = node
            self._node_jobs[node_id] = set()
            self._assign(job, node)
            return PLACED
        return BLOCKED_BY_PROVIDER

    def _assign(self, job: Job, node: Node) -> None:
        job.node_id = node.id
        self._node_jobs[node.id].add(job.id)
        node.team = job.team
        node.idle_since = None
        if node.state is NodeState.READY:
            self._start(job)

    def _start(self, job: Job) -> None:
        job.status = JobStatus.RUNNING
        job.started_at = self.now

    def _finish(self, job: Job, status: JobStatus) -> None:
        """End a job (succeeded, failed or cancelled) and release its GPUs."""
        job.status = status
        job.ended_at = self.now
        if job.node_id is None:
            return  # cancelled while waiting; it never held a node
        node = self.nodes[job.node_id]
        self._node_jobs[node.id].discard(job.id)
        if job.started_at is None:
            job.node_id = None  # cancelled while its node was booting; it never ran there
        if not self._node_jobs[node.id]:
            node.team = None
            node.last_team = job.team
            if node.state is NodeState.READY:
                node.idle_since = self.now

    # ------------------------------------------------- provider failures

    def _backing_off(self, node_type: str) -> bool:
        retry_at, _ = self.backoff.get(node_type, (0, 0))
        return self.now < retry_at

    def _record_launch_failure(self, node_type: str) -> None:
        """Exponential back-off per node type: 1, 2, 4, 8 minutes ... up to 15 (PLAN.md 4.3)."""
        _, failures = self.backoff.get(node_type, (0, 0))
        failures += 1
        delay = min(self.config.backoff_base_seconds * 2 ** (failures - 1), self.config.backoff_max_seconds)
        self.backoff[node_type] = (self.now + delay, failures)
        self.stats["capacity_failures"] += 1

    def _poll_booting_nodes(self) -> None:
        for node in self.alive_nodes():
            if node.state is not NodeState.BOOTING:
                continue
            state = self.provider.describe(node.id)
            if state is NodeState.READY:
                node.state = NodeState.READY
                node.ready_at = self.now
                jobs = [self.jobs[jid] for jid in sorted(self._node_jobs[node.id])]
                for job in jobs:
                    self._start(job)
                if not jobs:
                    node.idle_since = self.now
            elif state is NodeState.FAILED:
                # Never became ready (A13): its jobs go back to the queue, keeping
                # their original submit time and so their place in line.
                node.state = NodeState.FAILED
                node.ended_at = self.provider.ended_at(node.id)  # earlier than now after a restart
                node.team = None
                for jid in self._node_jobs[node.id]:
                    self.jobs[jid].node_id = None
                self._node_jobs[node.id].clear()
                self.stats["never_ready"] += 1

    # ------------------------------------------------------- idle nodes

    def _reap_time(self, node: Node) -> int:
        """Empty for N minutes in a row, and past the 10 minutes already paid for (A10)."""
        return max(
            node.idle_since + self.config.idle_timeout_minutes * 60,
            node.launched_at + self.config.min_billing_seconds,
        )

    def _reap_idle_nodes(self) -> None:
        for node in self.alive_nodes():
            if node.team is None and node.idle_since is not None and self.now >= self._reap_time(node):
                self._terminate(node)
                self.stats["reaped"] += 1

    def _free_slot_for_waiting_job(self) -> bool:
        """A job is blocked by the 10-node limit. Empty nodes were already offered to every
        waiting job in this pass and nobody could use them, so stop them now.
        Returns True if any node was stopped. It cannot loop: the next pass finds no
        empty nodes, because they are all gone."""
        freed = False
        for node in self.alive_nodes():
            if node.team is None:
                self._terminate(node)
                self.stats["freed_for_waiting_job"] += 1
                freed = True
        return freed

    def _terminate(self, node: Node) -> None:
        self.provider.terminate_node(node.id)
        node.state = NodeState.TERMINATED
        node.ended_at = self.now
        node.idle_since = None

    # ---------------------------------------------------------- helpers

    def _free_gpus(self, node: Node) -> int:
        used = sum(self.jobs[jid].gpus for jid in self._node_jobs[node.id])
        return node.gpus - used

    def _sim_end(self, job: Job) -> int | None:
        if job.status is not JobStatus.RUNNING or job.sim_minutes is None:
            return None
        return job.started_at + job.sim_minutes * 60

    def reconcile_with_provider(self) -> None:
        """After a restart, make our records match the provider's (A27).

        - A node the provider has but we don't know (launched just before a crash,
          before we saved) is terminated, so it stops billing. Its cost stays on the
          provider's bill and is reported as platform overhead.
        - A node we think is alive but the provider has ended is marked ended. Its
          running jobs are marked failed, because their work was lost; jobs that were
          only waiting for it to boot go back to the queue.
        Then a normal step handles anything that became due while we were down.
        """
        for node_id in self.provider.alive_node_ids():
            if node_id not in self.nodes:
                self.provider.terminate_node(node_id)
                self.stats["orphans_terminated"] += 1
        for node in self.alive_nodes():
            state = self.provider.describe(node.id)
            if state is NodeState.TERMINATED:
                node.state = NodeState.TERMINATED
                node.ended_at = self.provider.ended_at(node.id)  # when billing really stopped
                for jid in sorted(self._node_jobs[node.id]):
                    job = self.jobs[jid]
                    if job.status is JobStatus.RUNNING:
                        self._finish(job, JobStatus.FAILED)
                        job.ended_at = node.ended_at  # it could not run past its node
                    else:
                        self._node_jobs[node.id].discard(jid)
                        job.node_id = None
                node.team = None
                self.stats["nodes_lost"] += 1
        self.step()

    def rebuild_indexes(self) -> None:
        """Rebuild lookups from jobs, after loading saved state."""
        self._keys = {(j.team, j.client_key): j.id for j in self.jobs.values() if j.client_key is not None}
        self._node_jobs = {node_id: set() for node_id in self.nodes}
        for job in self.jobs.values():
            if job.node_id is not None and not job.is_terminal:
                self._node_jobs[job.node_id].add(job.id)


def _hash_request(team: str, gpus: int, estimated_minutes: int, priority: Priority) -> str:
    body = json.dumps([team, gpus, estimated_minutes, priority.name.lower()])
    return hashlib.sha256(body.encode()).hexdigest()[:16]
