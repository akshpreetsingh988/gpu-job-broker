"""Data types shared by the broker: node types, jobs, nodes and settings."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum


@dataclass(frozen=True)
class NodeType:
    name: str
    gpus: int
    price_per_hour: float

    @property
    def price_per_gpu_second(self) -> float:
        return self.price_per_hour / self.gpus / 3600


# Facts from the brief. Listed cheapest-per-node first.
NODE_TYPES: dict[str, NodeType] = {
    "gpu-s": NodeType("gpu-s", 1, 1.00),
    "gpu-m": NodeType("gpu-m", 4, 4.50),
    "gpu-l": NodeType("gpu-l", 8, 8.50),
}

VALID_GPUS = (1, 2, 4, 8)  # assumption A6


class Priority(IntEnum):
    LOW = 0
    NORMAL = 1
    HIGH = 2

    @classmethod
    def parse(cls, value: str) -> Priority:
        try:
            return cls[value.strip().upper()]
        except KeyError:
            raise ValueError(f"priority must be low, normal or high, got {value!r}") from None


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED})


class NodeState(StrEnum):
    BOOTING = "booting"
    READY = "ready"
    TERMINATED = "terminated"  # we gave it back
    FAILED = "failed"  # never became ready; the provider gave up after 15 minutes


ALIVE_NODE_STATES = frozenset({NodeState.BOOTING, NodeState.READY})


@dataclass
class Job:
    id: str
    team: str
    gpus: int
    estimated_minutes: int
    priority: Priority
    submitted_at: int
    status: JobStatus = JobStatus.QUEUED
    # Idempotency (A1): the client's key and a hash of the request it came with.
    client_key: str | None = None
    request_hash: str | None = None
    # Simulation only (A4): how long the job really runs and how it ends.
    # The scheduler never reads these; it sees only estimated_minutes.
    sim_minutes: int | None = None
    sim_outcome: JobStatus = JobStatus.SUCCEEDED
    # Placement. A queued job with a node_id has GPUs reserved on a booting node.
    node_id: str | None = None
    started_at: int | None = None
    ended_at: int | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


@dataclass
class Node:
    """The broker's view of a node. The provider keeps its own record (provider.py)."""

    id: str
    type: str
    launched_at: int
    launched_for: str  # team whose job caused the launch; pays for boot time (A22)
    state: NodeState = NodeState.BOOTING
    team: str | None = None  # team whose jobs are on it now; None when empty (A8)
    last_team: str | None = None  # team that used it last; pays for idle time (A22)
    ready_at: int | None = None
    ended_at: int | None = None
    idle_since: int | None = None

    @property
    def gpus(self) -> int:
        return NODE_TYPES[self.type].gpus

    @property
    def is_alive(self) -> bool:
        return self.state in ALIVE_NODE_STATES


@dataclass(frozen=True)
class Config:
    """Broker settings. Defaults follow the assumptions in PLAN.md."""

    max_nodes: int = 10
    idle_timeout_minutes: int = 10  # A10
    min_billing_seconds: int = 600  # A20
    aging_minutes: int = 60  # A17: one priority level per 60 minutes waited
    starvation_minutes: int = 30  # A19: stop skipping ahead after this wait
    fair_share_half_life_hours: float = 24.0  # A18
    policy: str = "fair"  # "fair" (fair share) or "fifo" (priority then submit time)
    backoff_base_seconds: int = 60  # after a capacity failure, wait before retrying that type
    backoff_max_seconds: int = 900
